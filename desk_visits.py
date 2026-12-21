"""Where an account is signed in, and a limit on how long one sign-in can last."""
import hashlib
import re

import forms_security

LONGEST = 30 * 86400
NOTE_EVERY = 300
BROWSERS = (("Edg", "Edge"), ("OPR", "Opera"), ("Firefox", "Firefox"), ("Chrome", "Chrome"), ("Safari", "Safari"))
SYSTEMS = (("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"),
           ("Mac OS X", "macOS"), ("CrOS", "ChromeOS"), ("Linux", "Linux"))


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS desk_visits(
        session TEXT PRIMARY KEY, opened REAL NOT NULL, seen REAL NOT NULL, address TEXT NOT NULL,
        device TEXT NOT NULL)""")


def device(agent):
    agent = agent or ""
    browser = next((label for mark, label in BROWSERS if re.search(rf"\b{mark}\w*/", agent)), None)
    system = next((label for mark, label in SYSTEMS if mark in agent), None)
    return " on ".join(part for part in (browser or "Another client", system) if part)


def caller(handler):
    return getattr(handler, "client_address", ("",))[0], device(handler.headers.get("User-Agent"))


def opened(con, session, now, handler):
    con.execute("DELETE FROM desk_visits WHERE session NOT IN (SELECT session FROM console_session_lifetimes)")
    con.execute("INSERT INTO desk_visits VALUES(?,?,?,?,?)", (session, now, now, *caller(handler)))


def still_valid(con, session, now, handler):
    """Note activity, or return False once a sign-in has reached its age limit."""
    row = con.execute("SELECT opened,seen,address FROM desk_visits WHERE session=?", (session,)).fetchone()
    commit = not con.in_transaction
    address, label = caller(handler)
    if row is None:
        con.execute("INSERT INTO desk_visits VALUES(?,?,?,?,?)", (session, now, now, address, label))
    elif now - row[0] >= max(LONGEST, forms_security.settings(con)["tokenExpiryMinutes"] * 60):
        return False
    elif now - row[1] >= NOTE_EVERY or row[2] != address:
        con.execute("UPDATE desk_visits SET seen=?,address=?,device=? WHERE session=?", (now, address, label, session))
    else:
        return True
    if commit:
        con.commit()
    return True


def handle_for(session):
    # The page gets a derived name, never the stored session key.
    return hashlib.sha256(b"desk visit " + session.encode()).hexdigest()[:20]


def rows(con, account, now):
    return con.execute("""SELECT v.session,v.opened,v.seen,v.address,v.device FROM desk_visits v
        WHERE v.session IN (SELECT id FROM sessions WHERE "user"=? AND expires>?)
           OR v.session IN (SELECT id FROM oidc_sessions WHERE COALESCE(account,"user")=? AND expires>?)
        ORDER BY v.seen DESC,v.session""", (account, now, account, now)).fetchall()


def listing(con, account, current, now):
    return [{"id": handle_for(session), "opened": started, "seen": seen, "address": address, "device": label,
             "current": session == current} for session, started, seen, address, label in rows(con, account, now)]


def end(con, account, current, target, now):
    """Sign out one other device by its listed id, or all of them with "others"."""
    if not isinstance(target, str) or not target:
        raise ValueError("Choose a device to sign out")
    chosen = [row[0] for row in rows(con, account, now)
              if row[0] != current and target in ("others", handle_for(row[0]))]
    if not chosen and target != "others":
        raise ValueError("That device is already signed out")
    for session in chosen:
        for table in ("sessions", "oidc_sessions"):
            con.execute(f"DELETE FROM {table} WHERE id=?", (session,))
        con.execute("DELETE FROM desk_visits WHERE session=?", (session,))
    return len(chosen)
