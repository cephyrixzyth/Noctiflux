"""Sign-in through a real OpenLDAP server when slapd is installed, and with a stand-in otherwise."""
from contextlib import closing
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from importlib.util import find_spec

import app
import auth
import credential_store
import directory_sign_in as directory
import local_accounts
from test_two_step import TwoStep

SLAPD = shutil.which("slapd") or shutil.which("/usr/sbin/slapd")


class Stand:
    """Stands in for the directory: name to (password, role)."""

    people, down = {}, False

    def __init__(self, values):
        self.values = values

    def __enter__(self):
        if self.down:
            raise directory.Unreachable("no answer")
        return self

    def __exit__(self, *_):
        pass

    def check(self):
        pass

    def person(self, name):
        found = next((own for own in self.people if own.casefold() == name.casefold()), None)
        return {"dn": "uid=" + found, "name": found} if found else None

    def role(self, person):
        return self.people[person["name"]][1]

    def sign_in(self, name, password):
        person = self.person(name)
        if not person or not password or self.people[person["name"]][0] != password or not self.role(person):
            return None
        return {**person, "role": self.role(person)}


class SignInTests(TwoStep):
    def setUp(self):
        super().setUp()
        Stand.people, Stand.down = {"Anna": ("pw", "operator"), "owner": ("other", "admin")}, False
        self.enterContext(patch.object(directory, "Directory", Stand))
        self.con = self.enterContext(closing(app.db()))
        directory.save(self.con, {"enabled": True, "address": "ldaps://d.example", "base": "dc=x", "admins": "cn=a"})
        self.con.commit()

    def attempt(self, name, password):
        """The status, and who is signed in afterwards."""
        import http.client
        from urllib.parse import urlencode, urlsplit

        with closing(http.client.HTTPConnection(urlsplit(self.origin).netloc, timeout=20)) as con:
            con.request("POST", "/login", urlencode({"user": name, "password": password}), {"Content-Type": "application/x-www-form-urlencoded", "Origin": self.origin})
            response = con.getresponse()
            response.read()
            return response.status

    def role(self, name):
        row = self.con.execute("SELECT role FROM users WHERE name=?", (name,)).fetchone()
        self.con.commit()
        return row and row[0]

    def sessions(self, name):
        count = self.con.execute('SELECT COUNT(*) FROM sessions WHERE "user"=?', (name,)).fetchone()[0]
        self.con.commit()
        return count

    def test_people_of_the_directory_are_let_in(self):
        self.assertEqual(self.attempt("anna", "wrong"), 401)
        self.assertIsNone(self.role("Anna"))
        self.assertEqual(self.attempt("anna", "pw"), 303)
        self.assertEqual((self.role("Anna"), self.sessions("Anna")), ("operator", 1))
        self.assertTrue(next(row for row in local_accounts.list_accounts(self.con) if row["name"] == "Anna")["directory"])
        Stand.people["Anna"] = ("new", "viewer")
        self.assertEqual((self.attempt("ANNA", "pw"), self.attempt("ANNA", "new"), self.role("Anna")), (401, 303, "viewer"))

    def test_a_local_account_keeps_its_own_password(self):
        self.assertEqual(self.attempt("owner", "other"), 401)
        self.assertEqual(self.attempt("OWNER", "other"), 401)
        self.assertEqual(self.attempt("owner", "local fixture password"), 303)
        Stand.down = True
        self.assertEqual(self.attempt("owner", "local fixture password"), 303)
        self.assertEqual(self.attempt("anna", "pw"), 401)

    def test_who_leaves_is_signed_out(self):
        self.attempt("anna", "pw")
        Stand.down = True
        with self.assertRaises(ValueError):
            directory.refresh(app.db)
        self.assertEqual(self.sessions("Anna"), 1)
        Stand.down, Stand.people["Anna"] = False, ("pw", "admin")
        directory.refresh(app.db)
        self.assertEqual((self.sessions("Anna"), self.role("Anna")), (1, "admin"))
        del Stand.people["Anna"]
        directory.refresh(app.db)
        self.assertEqual(self.sessions("Anna"), 0)

    def test_turned_off(self):
        self.attempt("anna", "pw")
        directory.save(self.con, {"enabled": False})
        self.con.commit()
        self.assertEqual((self.sessions("Anna"), self.attempt("Anna", "pw")), (0, 401))

    def test_settings(self):
        directory.save(self.con, {"bind_name": "cn=r", "bind_password": "secret"})
        self.assertNotIn("secret", str(directory.details(self.con)) + self.con.execute("SELECT document FROM directory_settings").fetchone()[0])
        directory.save(self.con, {"bind_name": "cn=r", "bind_password": ""})
        self.assertEqual(directory.settings(self.con)["bind_password"], "secret")
        self.assertEqual(directory.save(self.con, {"try_user": "anna", "try_password": "pw", "only_try": True})["tried"], "Anna can sign in as operator.")
        for wrong in ({"address": "http://x"}, {"address": "ldap://a/b"}, {"filter": "(uid=x)"}, {"base": ""}, {"admins": ""}, {"enabled": 1}, {"bind_name": "cn=other", "bind_password": ""}):
            with self.subTest(wrong), self.assertRaises(ValueError):
                directory.save(self.con, wrong)


for own in dir(TwoStep):
    if own.startswith("test"):
        setattr(SignInTests, own, None)


@unittest.skipUnless(SLAPD and find_spec("ldap3"), "slapd and ldap3 are required")
class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        (cls.base / "db").mkdir()
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", cls.base / "k.pem", "-out", cls.base / "c.pem", "-days", "2", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost"], check=True, capture_output=True)
        schemas = "".join(f"include /etc/ldap/schema/{name}.schema\n" for name in ("core", "cosine", "nis", "inetorgperson"))
        (cls.base / "s.conf").write_text(f"""{schemas}modulepath /usr/lib/ldap
moduleload back_mdb
TLSCertificateFile {cls.base}/c.pem
TLSCertificateKeyFile {cls.base}/k.pem
database mdb
suffix dc=ex,dc=org
rootdn cn=admin,dc=ex,dc=org
rootpw searcher
directory {cls.base}/db
access to attrs=userPassword by anonymous auth by * none
access to * by * none
""")
        entries = ["dn: dc=ex,dc=org\nobjectClass: dcObject\nobjectClass: organization\no: ex\ndc: ex", *(f"dn: ou={name},dc=ex,dc=org\nobjectClass: organizationalUnit\nou: {name}" for name in ("people", "groups")),
                   *(f"dn: cn={name} L,ou=people,dc=ex,dc=org\nobjectClass: inetOrgPerson\ncn: {name} L\nsn: L\nuid: {name}\nuserPassword: pw-{name}" for name in ("anna", "ben", "cleo", "d*(x")),
                   "dn: cn=bosses,ou=groups,dc=ex,dc=org\nobjectClass: groupOfNames\ncn: bosses\nmember: cn=anna L,ou=people,dc=ex,dc=org",
                   "dn: cn=staff,ou=groups,dc=ex,dc=org\nobjectClass: posixGroup\ncn: staff\ngidNumber: 5\nmemberUid: ben\nmemberUid: anna"]
        (cls.base / "e.ldif").write_text("\n\n".join(entries) + "\n")
        slapadd = shutil.which("slapadd") or "/usr/sbin/slapadd"
        subprocess.run([slapadd, "-f", cls.base / "s.conf", "-l", cls.base / "e.ldif"], check=True, capture_output=True)
        ports = []
        for _ in range(2):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                ports.append(probe.getsockname()[1])
        cls.plain, cls.secure = ports
        server = subprocess.Popen([SLAPD, "-d", "0", "-f", cls.base / "s.conf", "-h", f"ldap://127.0.0.1:{ports[0]} ldaps://127.0.0.1:{ports[1]}"], stderr=subprocess.DEVNULL)
        cls.addClassCleanup(lambda: (server.terminate(), server.wait()))
        for _ in range(100):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", ports[1])) == 0:
                    break
            time.sleep(.05)

    def ask(self, *people, **values):
        settings = {**directory.DEFAULTS, "enabled": True, "address": f"ldaps://localhost:{self.secure}", "certificate": (self.base / "c.pem").read_text(), "bind_name": "cn=admin,dc=ex,dc=org", "bind_password": "searcher",
                    "base": "ou=people,dc=ex,dc=org", "admins": "cn=bosses,ou=groups,dc=ex,dc=org", "operators": "cn=staff,ou=groups,dc=ex,dc=org", **values}
        with directory.Directory(settings) as found:
            found.check()
            return [(found.sign_in(*person) or {}).get("role") for person in people]

    def test_passwords_and_groups(self):
        self.assertEqual(self.ask(("anna", "pw-anna"), ("ANNA", "pw-anna"), ("ben", "pw-ben"), ("cleo", "pw-cleo"), ("d*(x", "pw-d*(x")), ["admin", "admin", "operator", None, None])
        self.assertEqual(self.ask(("anna", "no"), ("anna", ""), ("*", "pw-anna"), ("nobody", "x"), ("a*", "pw-anna")), [None] * 5)
        self.assertEqual(self.ask(("cleo", "pw-cleo"), ("d*(x", "pw-d*(x"), everybody=True), ["viewer", "viewer"])
        self.assertEqual(self.ask(("anna", "pw-anna"), address=f"ldap://localhost:{self.plain}", starttls=True), ["admin"])

    def test_what_is_refused(self):
        for text, values in (("not trusted", {"certificate": ""}), ("another name", {"address": f"ldaps://127.0.0.1:{self.secure}"}), ("another name", {"address": f"ldap://127.0.0.1:{self.plain}", "starttls": True}),
                             ("refused the account", {"bind_password": "x"}), ("no place", {"base": "ou=x,dc=ex,dc=org"}), ("no group", {"admins": "cn=x,dc=ex,dc=org"}), ("could not be asked", {"address": "ldap://localhost:1"}),
                             ("could not be found", {"address": "ldap://no.such.invalid"})):
            with self.subTest(text, values=values), self.assertRaisesRegex(ValueError, text):
                self.ask(**values)


del TwoStep  # Its own tests run in their own file.

if __name__ == "__main__":
    unittest.main()
