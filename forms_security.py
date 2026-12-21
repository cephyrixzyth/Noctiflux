"""Console sign-in policy, session lifetimes and process-local lockouts."""

import math
import threading
import time


DEFAULT_ATTEMPTS = 10
DEFAULT_MINUTES = 20
DEFAULT_EXPIRY = 1440
# One household or proxy can share an address, so it gets more room than an account.
ADDRESS_ALLOWANCE = 5
TRACKED = 20_000
MAX_SETTING = 2**31 - 1
attempts = {}
guard = threading.Lock()


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS forms_security(
        id INTEGER PRIMARY KEY CHECK(id=1), max_attempts INTEGER NOT NULL, lockout_minutes INTEGER NOT NULL,
        token_expiry_minutes INTEGER NOT NULL DEFAULT 1440)""")
    if "token_expiry_minutes" not in {column[1] for column in con.execute("PRAGMA table_info(forms_security)")}:
        con.execute("ALTER TABLE forms_security ADD COLUMN token_expiry_minutes INTEGER NOT NULL DEFAULT 1440")
    con.execute("""INSERT OR IGNORE INTO forms_security VALUES(1,?,?,?)""",
                (DEFAULT_ATTEMPTS, DEFAULT_MINUTES, DEFAULT_EXPIRY))


def settings(con):
    tries, minutes, expiry = con.execute(
        "SELECT max_attempts,lockout_minutes,token_expiry_minutes FROM forms_security WHERE id=1").fetchone()
    return {"maxAttempts": tries, "lockoutMinutes": minutes, "tokenExpiryMinutes": expiry}


def configure(con, options):
    tries, minutes = options.get("maxAttempts"), options.get("lockoutMinutes")
    expiry = options.get("tokenExpiryMinutes", settings(con)["tokenExpiryMinutes"])
    if any(type(value) is not int or not 1 <= value <= MAX_SETTING for value in (tries, minutes, expiry)):
        raise ValueError("Choose positive whole numbers for the sign-in settings")
    con.execute("UPDATE forms_security SET max_attempts=?,lockout_minutes=?,token_expiry_minutes=? WHERE id=1",
                (tries, minutes, expiry))


def scope(con, username):
    data = getattr(con, "data", None)
    database = str(data) if data is not None else con.execute("PRAGMA database_list").fetchone()[2]
    return (database or con, username)


def address_scope(con, address):
    return scope(con, ("address", address))


def address_limits(options):
    return {**options, "maxAttempts": options["maxAttempts"] * ADDRESS_ALLOWANCE}


def tries_left(key, options):
    with guard:
        state = attempts.get(key)
        recent = state and state[1] >= time.time() - options["lockoutMinutes"] * 60
        return max(0, options["maxAttempts"] - (state[0] if recent else 0))


def spoken(seconds):
    count, unit = (seconds, "second") if seconds < 60 else (math.ceil(seconds / 60), "minute")
    return f"{count} {unit}" + ("" if count == 1 else "s")


def make_room(now):
    # Sign-in names come from strangers, so the table has to stay bounded.
    if len(attempts) < TRACKED:
        return
    oldest = sorted(attempts, key=lambda key: (attempts[key][2] > now, attempts[key][1]))
    for key in oldest[:TRACKED // 10]:
        del attempts[key]


def clear(key):
    with guard:
        attempts.pop(key, None)


def seconds_left(state, now):
    return max(0, math.ceil(state[2] - now)) if state else 0


def retry_after(key):
    with guard:
        return seconds_left(attempts.get(key), time.time())


def finish(key, verified, options):
    """Serialize a sign-in result and return any lockout already in effect."""
    with guard:
        now = time.time()
        previous = attempts.get(key)
        wait = seconds_left(previous, now)
        if wait:
            return wait
        if verified:
            attempts.pop(key, None)
        else:
            window = options["lockoutMinutes"] * 60
            count = previous[0] + 1 if previous and previous[1] >= now - window else 1
            until = now + window if count >= options["maxAttempts"] else 0
            make_room(now)
            attempts[key] = (count, now, until)
        return 0
