"""Two-step sign-in: a code from an authenticator app after the password, and recovery codes.

Someone who has lost the phone and the recovery codes is let back in by an administrator under
Sign-in settings, Local accounts, or by running this on the server:

    python3 two_step.py off USERNAME
"""
import argparse
import base64
from contextlib import closing
import hashlib
import hmac
import os
import secrets
import struct
import time
from urllib.parse import quote, urlencode

import audit_log
import console_sessions
import credential_store
import desk_gate
import forms_security
import passkeys

TABLE, RECOVERY = "sign_in_codes", "sign_in_recovery"
STORAGE_SCHEMAS = (
    (TABLE, f"""CREATE TABLE {TABLE}(account TEXT PRIMARY KEY, config TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 0, step INTEGER NOT NULL DEFAULT 0)"""),
    (RECOVERY, f"CREATE TABLE {RECOVERY}(digest TEXT PRIMARY KEY, account TEXT NOT NULL)"),
    (passkeys.TABLE, passkeys.SCHEMA),
)
PERIOD, DIGITS = 30, 6
PENDING = 300
# Six digits can be guessed, so a known password earns few tries.
TRIES = 5
CODES = 10
LETTERS = "BCDFGHJKMNPQRTVWXYZ2346789"


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def active(con, account):
    return con.execute(f"SELECT 1 FROM {TABLE} WHERE account=? AND active=1", (account,)).fetchone() is not None


def code_at(secret, step):
    mark = hmac.digest(base64.b32decode(secret), struct.pack(">Q", step), "sha1")
    start = mark[-1] & 15
    return f"{(int.from_bytes(mark[start:start + 4], 'big') & 0x7FFFFFFF) % 10 ** DIGITS:0{DIGITS}}"


def matching_step(secret, code, now):
    """The time step a code belongs to. A clock may be one step off either way."""
    current, found = int(now // PERIOD), None
    for step in (current - 1, current, current + 1):
        if hmac.compare_digest(code_at(secret, step), code):
            found = step
    return found


def tidy(code):
    return "".join(char for char in code.upper() if char.isascii() and char.isalnum()) if isinstance(code, str) else ""


def recovery_digest(code):
    # Random codes this long need no salt or slow hash.
    return hashlib.sha256(code.encode()).hexdigest()


def accept(con, account, code, now=None):
    """Use up a code. Returns "code" or "recovery", or None for a wrong one. Needs a write transaction."""
    code, now = tidy(code), now or time.time()
    if not active(con, account):
        return None
    if len(code) != DIGITS:
        used = con.execute(f"DELETE FROM {RECOVERY} WHERE account=? AND digest=?",
                           (account, recovery_digest(code))).rowcount
        return "recovery" if used else None
    secret = credential_store.load(con, TABLE, account).get("secret")
    step = matching_step(secret, code, now)
    # Each code signs in once, also for someone who saw it being typed.
    if step is None or not con.execute(f"UPDATE {TABLE} SET step=? WHERE account=? AND step<?",
                                       (step, account, step)).rowcount:
        return None
    return "code"


def new_recovery_codes(con, account):
    con.execute(f"DELETE FROM {RECOVERY} WHERE account=?", (account,))
    codes = ["-".join("".join(secrets.choice(LETTERS) for _ in range(4)) for _ in range(4)) for _ in range(CODES)]
    con.executemany(f"INSERT INTO {RECOVERY} VALUES(?,?)", [(recovery_digest(tidy(code)), account) for code in codes])
    return codes


def turn_off(con, account):
    con.execute(f"DELETE FROM {TABLE} WHERE account=?", (account,))
    con.execute(f"DELETE FROM {RECOVERY} WHERE account=?", (account,))
    forms_security.clear(guesses(con, account))


def forget(con, account):
    turn_off(con, account)
    con.execute(f"DELETE FROM {passkeys.TABLE} WHERE account=?", (account,))


def rename(con, account, name):
    """Carry everything to a new account name. The key is sealed for one name, so it is sealed again."""
    row = con.execute(f"SELECT active,step FROM {TABLE} WHERE account=?", (account,)).fetchone()
    if row:
        model = credential_store.load(con, TABLE, account)
        con.execute(f"DELETE FROM {TABLE} WHERE account=?", (account,))
        credential_store.save(con, TABLE, name, model)
        con.execute(f"UPDATE {TABLE} SET active=?,step=? WHERE account=?", (*row, name))
    con.execute(f"UPDATE {RECOVERY} SET account=? WHERE account=?", (name, account))
    con.execute(f"UPDATE {passkeys.TABLE} SET account=? WHERE account=?", (name, account))


def guesses(con, account):
    return forms_security.scope(con, ("second step", account))


def limits(options):
    return {**options, "maxAttempts": min(TRIES, options["maxAttempts"])}


# Between the password and the code the browser holds a signed note, so nothing is stored for it.
def note_for(con, account, credentials, now):
    until = int(now + PENDING)
    name = passkeys.pack(account.encode())
    return f"{name}.{until}.{sign_note(con, name, until, credentials)}"


def sign_note(con, name, until, credentials):
    salt, digest = map(bytes, credentials)
    # The password's digest is part of it: changing the password ends a sign-in that is under way.
    return console_sessions.signature(con, f"second step:{name}:{until}:{(salt + digest).hex()}")


def read_note(con, note, find_credentials, now):
    """The account that has just passed the password step, or None."""
    try:
        name, until, supplied = note.split(".")
        account = passkeys.unpack(name).decode()
        fresh = now < int(until)
    except ValueError:
        return None
    credentials = find_credentials(con, account)
    if credentials is None or not fresh or not hmac.compare_digest(sign_note(con, name, int(until), credentials), supplied):
        return None
    return account


def picture(link):
    try:
        import segno
    except ImportError:
        return None
    return segno.make(link, error="m", micro=False).svg_data_uri(scale=5, border=3, dark="#000", light="#fff")


def state(con, account):
    return {"on": active(con, account), "passkeys": passkeys.listing(con, account),
            "recovery": con.execute(f"SELECT COUNT(*) FROM {RECOVERY} WHERE account=?", (account,)).fetchone()[0]}


def begin(con, account, host):
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    # A running secret keeps working until the new one has been confirmed.
    credential_store.save(con, TABLE, account, {**(credential_store.load(con, TABLE, account) or {}), "next": secret})
    issuer = "Noctiflux" if host in ("localhost", "127.0.0.1") else f"Noctiflux ({host})"
    link = f"otpauth://totp/{quote(issuer)}:{quote(account)}?" + urlencode({"secret": secret, "issuer": issuer}, quote_via=quote)
    return {"key": " ".join(secret[at:at + 4] for at in range(0, len(secret), 4)), "link": link, "picture": picture(link)}


def confirm(con, account, code):
    waiting = (credential_store.load(con, TABLE, account) or {}).get("next")
    if not waiting:
        raise ValueError("Start again to get a new key")
    step = matching_step(waiting, tidy(code), time.time())
    if step is None:
        raise ValueError("That code does not match. Check that the clock of your phone and of the server are right.")
    credential_store.save(con, TABLE, account, {"secret": waiting})
    con.execute(f"UPDATE {TABLE} SET active=1,step=? WHERE account=?", (step, account))
    forms_security.clear(guesses(con, account))
    return {"codes": new_recovery_codes(con, account)}


def act(con, handler, data, check_password):
    """An account's own changes. Whatever weakens or adds a way in asks for the password again."""
    account, session = handler.actor[0], handler.forms_session
    action, origin = data.get("action"), desk_gate.base_url(handler)
    note, answer = None, {}
    if action in ("begin", "codes", "off", "passkey"):
        check_password(data.get("password"))
    if action == "begin":
        answer = begin(con, account, desk_gate.urlsplit(origin).hostname)
    elif action == "confirm":
        answer, note = confirm(con, account, data.get("code")), "Two-step sign-in turned on"
    elif action == "codes":
        if not active(con, account):
            raise ValueError("Turn on two-step sign-in first")
        answer, note = {"codes": new_recovery_codes(con, account)}, "Recovery codes replaced"
    elif action == "off":
        turn_off(con, account)
        note = "Two-step sign-in turned off"
    elif action == "passkey":
        answer = {"offer": passkeys.offer(con, account, session, origin)}
    elif action == "add-passkey":
        passkeys.add(con, account, session, origin, data, handler.headers.get("User-Agent"))
        note = "Passkey added"
    elif action == "remove-passkey":
        passkeys.remove(con, account, data.get("id"))
        note = "Passkey removed"
    else:
        raise ValueError("Unknown sign-in action")
    if note:
        audit_log.observed(con, "Authentication", account, note, "Two-step sign-in", *handler.actor, handler.client_address[0])
    return {**state(con, account), **answer}


def reset(con, account, actor, role, ip):
    """Let someone back in who lost their phone: only the password is left."""
    if not con.execute("SELECT 1 FROM users WHERE name=?", (account,)).fetchone():
        raise ValueError("Local account does not exist")
    forget(con, account)
    audit_log.observed(con, "Authentication", account, "Two-step sign-in and passkeys removed", "Two-step sign-in", actor, role, ip)


def main():
    import app
    import server_database
    import server_database_switch

    parser = argparse.ArgumentParser(description="Remove two-step sign-in and passkeys from a local account.")
    parser.add_argument("action", choices=("off",))
    parser.add_argument("name")
    options = parser.parse_args()
    config, _ = server_database_switch.initial(app.DATA, os.environ.get(server_database.SERVER_CONNECTION))
    if config:
        import psycopg
        dsn, extra = server_database.postgres_parameters(config, setting=server_database.SERVER_CONNECTION)
        opened = server_database.PostgresConnection(psycopg.connect(dsn, **extra), data=app.DATA, config=config)
    elif not (app.DATA / "queue.sqlite").is_file():
        parser.exit(1, f"No Noctiflux database in {app.DATA}. Set NOCTIFLUX_DATA to the data folder.\n")
    else:
        opened = app.sqlite_db()
    with closing(opened) as con, con:
        try:
            reset(con, options.name, "terminal", "system", None)
        except ValueError as error:
            parser.exit(1, f"{error}\n")
    print(f"{options.name} can sign in with the password alone.")


if __name__ == "__main__":
    main()
