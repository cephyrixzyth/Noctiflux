"""Sign in with the names and passwords of an LDAP directory, such as OpenLDAP, lldap, FreeIPA or Active Directory.

The directory decides who may sign in and as what. Each of its people gets an account here without a password of its own,
so that settings, two-step sign-in and the audit log work as usual. A local account always keeps its own password, also
while the directory is out of reach.
"""
from contextlib import closing
import json
import logging
import ssl
import threading
import time
from urllib.parse import urlsplit

import credential_store
import ldap_client
import outbound_guard

TABLE = "directory_settings"
STORAGE_SCHEMAS = (
    (TABLE, f"CREATE TABLE {TABLE}(name TEXT PRIMARY KEY, document TEXT NOT NULL)"),
    ("directory_accounts", "CREATE TABLE directory_accounts(name TEXT PRIMARY KEY, dn TEXT NOT NULL, checked INTEGER NOT NULL)"),
)
KEY = "ldap"
GROUPS = ("admins", "operators", "viewers")
ROLES = dict(zip(GROUPS, ("admin", "operator", "viewer")))
TEXTS = ("address", "certificate", "bind_name", "bind_password", "base", "filter", *GROUPS)
DEFAULTS = {**dict.fromkeys(TEXTS, ""), "enabled": False, "starttls": False, "everybody": False, "filter": "(|(uid={user})(sAMAccountName={user}))"}
NAMES = ("sAMAccountName", "uid", "cn")
TIMEOUT = 10
AGAIN = 3600
NESTED = "1.2.840.113556.1.4.1941"  # Active Directory follows groups inside groups with this rule.
log = logging.getLogger(__name__)


class Unreachable(ValueError):
    """The directory could not answer, which says nothing about the password."""


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def settings(con):
    return {**DEFAULTS, **(credential_store.load(con, TABLE, KEY) or {})}


def details(con):
    values = settings(con)
    return {**{name: value for name, value in values.items() if name != "bind_password"}, "has_password": bool(values["bind_password"]),
            "accounts": con.execute("SELECT COUNT(*) FROM directory_accounts").fetchone()[0]}


def read(con, obj):
    saved = settings(con)
    values = {**saved, **{name: obj[name] for name in DEFAULTS if name in obj}}
    for name in TEXTS:
        limit = 100_000 if name == "certificate" else 2000
        if not isinstance(values[name], str) or len(values[name]) > limit or name != "certificate" and any(ord(char) < 32 for char in values[name]):
            raise ValueError("Enter a valid text in each field")
        if name != "bind_password":
            values[name] = values[name].strip()
    for name in ("enabled", "starttls", "everybody"):
        if type(values[name]) is not bool:
            raise ValueError("Choose yes or no")
    if not values["bind_password"] and values["bind_name"] and (values["bind_name"], values["address"]) == (saved["bind_name"], saved["address"]) and not obj.get("forget_password"):
        values["bind_password"] = saved["bind_password"]
    if values["enabled"]:
        split(values["address"])
        if not values["base"]:
            raise ValueError("Enter where the people are, such as ou=people,dc=example,dc=org")
        if values["filter"].count("{user}") < 1 or not values["filter"].startswith("("):
            raise ValueError("The filter needs {user} at the place of the name, such as (uid={user})")
        ldap_client.compile_filter(values["filter"].replace("{user}", "x"))
        if not values["everybody"] and not any(values[name] for name in GROUPS):
            raise ValueError("Enter at least one group, or let everybody in the directory look")
        if values["bind_name"] and not values["bind_password"]:
            raise ValueError("Enter the password of the account that searches the directory")
    return values


def split(address):
    url = urlsplit(address)
    if url.scheme not in ("ldap", "ldaps") or not url.hostname or url.path.strip("/") or url.username:
        raise ValueError("Enter an address such as ldaps://directory.example.org")
    return url.hostname, url.port or (636 if url.scheme == "ldaps" else 389), url.scheme == "ldaps"


def save(con, obj):
    values = read(con, obj)
    con.commit()  # Hold nothing while the directory answers.
    answer = {}
    if values["enabled"]:
        with Directory(values) as directory:
            directory.check()
            if obj.get("try_user"):
                found = directory.sign_in(str(obj["try_user"]), str(obj.get("try_password") or ""))
                answer["tried"] = f"{found['name']} can sign in as {found['role']}." if found else "This name and password would not be let in."
                if obj.get("only_try"):
                    return answer
    if obj.get("only_try"):
        raise ValueError("Turn the directory on and enter a name to try")
    with con:
        before = settings(con)
        credential_store.save(con, TABLE, KEY, values)
        if any(before[name] != values[name] for name in DEFAULTS if name != "certificate"):
            for name, in con.execute("SELECT name FROM directory_accounts").fetchall():
                end_sessions(con, name)
    return answer


def end_sessions(con, name):
    con.execute('DELETE FROM sessions WHERE "user"=?', (name,))


class Directory:
    """One connection for the account that searches, and one for each password that is tried."""

    def __init__(self, values):
        self.values, self.con = values, None
        self.host, self.port, self.encrypted = split(values["address"])

    def __enter__(self):
        try:
            outbound_guard.checked_addresses(self.host, self.port)
        except OSError as error:
            raise Unreachable(f"The directory could not be found: {error.strerror or error}") from None
        self.con = self.bind(self.values["bind_name"], self.values["bind_password"])
        if self.con is None:
            raise ValueError("The directory refused the account that searches it")
        return self

    def __exit__(self, *_):
        if self.con is not None:
            self.con.close()

    def guarded(self, work):
        try:
            return work()
        except ssl.SSLCertVerificationError as error:
            if error.verify_code in (62, 64):  # The name or the address does not match.
                raise Unreachable("The certificate of the directory is for another name. Enter the address that it names") from None
            raise Unreachable("The certificate of the directory is not trusted. Enter the one of its authority") from None
        except ldap_client.Refused as error:
            raise Unreachable(f"The directory answered: {error}") from None
        except OSError as error:
            raise Unreachable(f"The directory could not be asked: {str(error)[:200] or type(error).__name__}") from None

    def bind(self, name, password):
        """A signed-in connection, or None when the name or password is wrong."""
        def work():
            con = ldap_client.Connection(self.host, self.port, encrypted=self.encrypted, starttls=self.values["starttls"], certificate=self.values["certificate"], timeout=TIMEOUT)
            try:
                if con.bind(name, password if name else ""):
                    return con
            except BaseException:
                con.close()
                raise
            con.close()
            return None

        return self.guarded(work)

    def search(self, base, text, attributes=(), scope=ldap_client.BELOW):
        return self.guarded(lambda: self.con.search(base, text, attributes, scope, most=3))

    def check(self):
        if not self.search(self.values["base"], "(objectClass=*)", scope=ldap_client.HERE):
            raise ValueError(f"The directory has no place called {self.values['base']}, or the account may not see it")
        for group in GROUPS:
            if self.values[group] and not self.search(self.values[group], "(objectClass=*)", scope=ldap_client.HERE):
                raise ValueError(f"The directory has no group called {self.values[group]}, or the account may not see it")

    def person(self, name):
        """The one entry with this name, or None."""
        found = self.search(self.values["base"], self.values["filter"].replace("{user}", ldap_client.escape(name)), ("*", "memberOf"))
        if len(found) != 1:
            return None
        dn, values = found[0]
        values = {key: [value.decode(errors="replace") for value in held] for key, held in values.items()}
        own = next((values[key.lower()][0] for key in NAMES if values.get(key.lower())), name)
        return {"dn": dn, "name": own, "groups": {group.casefold() for group in values.get("memberof", [])}, "nested": "samaccountname" in values}

    def role(self, person):
        dn, name = ldap_client.escape(person["dn"]), ldap_client.escape(person["name"])
        for group in GROUPS:
            place = self.values[group]
            if place and (place.casefold() in person["groups"]
                          or self.search(place, f"(|(member={dn})(uniqueMember={dn})(memberUid={name}))", scope=ldap_client.HERE)
                          or person["nested"] and self.search(person["dn"], f"(memberOf:{NESTED}:={ldap_client.escape(place)})", scope=ldap_client.HERE)):
                return ROLES[group]
        return "viewer" if self.values["everybody"] else None

    def sign_in(self, name, password):
        """Who this is and as what they may sign in, or None."""
        # A directory answers an empty password with a connection for nobody, which looks like success.
        if not name.strip() or not password or "\0" in name + password:
            return None
        person = self.person(name.strip())
        if person is None:
            return None
        own = self.bind(person["dn"], password)
        if own is None:
            return None
        own.close()
        role = self.role(person)
        return {**person, "role": role} if role else None


def belongs(con, name):
    """The account here that belongs to the directory and has this name, or None."""
    row = con.execute("SELECT name FROM directory_accounts WHERE lower(name)=lower(?)", (name,)).fetchone()
    return row and row[0]


def asks(con, name):
    """Whether the directory decides about this name. Local accounts decide for themselves."""
    if not settings(con)["enabled"]:
        return False
    return belongs(con, name) is not None or not con.execute("SELECT 1 FROM users WHERE lower(name)=lower(?)", (name,)).fetchone()


def verify(con, name, password):
    """Ask the directory. The answer is kept in the accounts only when `admit` is called."""
    values = settings(con)
    con.commit()
    try:
        with Directory(values) as directory:
            return directory.sign_in(name, password)
    except ValueError as error:
        log.warning("Sign-in with the directory failed: %s", error)
        return None


def admit(con, found):
    """Make or update the account of somebody the directory let in. Answers its name, or None when a local account has it."""
    import auth
    import secrets

    now, name = int(time.time()), belongs(con, found["name"])
    if name is None:
        name = found["name"]
        if con.execute("SELECT 1 FROM users WHERE lower(name)=lower(?)", (name,)).fetchone():
            log.warning("%s was not let in, because a local account has the same name", name)
            return None
        con.execute("INSERT INTO users(name,salt,digest,role) VALUES(?,?,?,?)", (name, *auth.new_password(secrets.token_urlsafe(48)), found["role"]))
    else:
        old, = con.execute("SELECT role FROM users WHERE name=?", (name,)).fetchone() or (None,)
        if old is None:
            con.execute("INSERT INTO users(name,salt,digest,role) VALUES(?,?,?,?)", (name, *auth.new_password(secrets.token_urlsafe(48)), found["role"]))
        elif old != found["role"]:
            con.execute("UPDATE users SET role=? WHERE name=?", (found["role"], name))
    con.execute("INSERT INTO directory_accounts(name,dn,checked) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET dn=excluded.dn,checked=excluded.checked", (name, found["dn"], now))
    return name


def refresh(database):
    """Sign out people who have left the directory or its groups, and follow changed groups."""
    with closing(database()) as con:
        values = settings(con)
        names = [row[0] for row in con.execute("SELECT name FROM directory_accounts").fetchall()]
        con.commit()
        if not names:
            return
        if not values["enabled"]:
            with con:
                for name in names:
                    end_sessions(con, name)
            return
        with Directory(values) as directory:
            roles = {}
            for name in names:
                person = directory.person(name)
                roles[name] = directory.role(person) if person else None
        with con:
            for name, role in roles.items():
                if role is None:
                    end_sessions(con, name)
                else:
                    con.execute("UPDATE users SET role=? WHERE name=? AND role<>?", (role, name, role))


def start(database):
    def work():
        while True:
            try:
                refresh(database)
            except Exception as error:
                log.warning("The accounts of the directory could not be checked: %s", error)
            time.sleep(AGAIN)

    threading.Thread(target=work, name="directory", daemon=True).start()
