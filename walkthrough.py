"""Which accounts have already been offered the console walkthroughs."""

import time

EDITOR = "editor"


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS walkthroughs_seen(
        account TEXT NOT NULL, tour TEXT NOT NULL, seen REAL NOT NULL, PRIMARY KEY(account,tour))""")


def tours(role):
    # Someone who becomes an administrator later is still offered the administrator's tour.
    return ("admin" if role == "admin" else "user", EDITOR)


def pending(con, account, role):
    seen = {tour for tour, in con.execute("SELECT tour FROM walkthroughs_seen WHERE account=?", (account,))}
    return [tour for tour in tours(role) if tour not in seen]


def state(con, account, role):
    return {"role": role if role in ("viewer", "operator", "admin") else "custom", "tour": tours(role)[0],
            "pending": pending(con, account, role)}


def mark(con, account, role, chosen):
    if not isinstance(chosen, list) or not chosen or any(tour not in tours(role) for tour in chosen):
        raise ValueError("Choose a walkthrough")
    now = time.time()
    con.executemany("INSERT INTO walkthroughs_seen VALUES(?,?,?) ON CONFLICT(account,tour) DO UPDATE SET seen=excluded.seen",
                    [(account, tour, now) for tour in chosen])


def forget(con, account):
    con.execute("DELETE FROM walkthroughs_seen WHERE account=?", (account,))


def rename(con, old, new):
    forget(con, new)
    con.execute("UPDATE walkthroughs_seen SET account=? WHERE account=?", (new, old))
