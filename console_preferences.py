"""How each account has arranged and dressed the console: its look, and the panels of every page that has them."""

import json
import time

# "look" is the Look and density page; the others are pages made of panels.
PARTS = ("look", "dashboard", "queue", "editor")
LIMIT = 64_000
TABLE = "console_preferences"
SCHEMA = f"""CREATE TABLE {TABLE}(
        account TEXT NOT NULL, part TEXT NOT NULL, value TEXT NOT NULL, changed REAL NOT NULL, PRIMARY KEY(account,part))"""


def setup(con):
    con.execute(SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def state(con, account):
    return {"account": account, "values": {part: json.loads(value) for part, value in con.execute(
        "SELECT part,value FROM console_preferences WHERE account=?", (account,)) if part in PARTS}}


def save(con, account, part, value):
    # The console checks each choice when it reads it, so only the shape and size matter here.
    if part not in PARTS or not isinstance(value, dict):
        raise ValueError("Choose which console preferences to save")
    if len(json.dumps(value, separators=(",", ":"))) > LIMIT:
        raise ValueError("Too many saved layouts. Delete one and try again.")
    put(con, account, part, value)


def put(con, account, part, value):
    con.execute("""INSERT INTO console_preferences VALUES(?,?,?,?) ON CONFLICT(account,part)
                   DO UPDATE SET value=excluded.value,changed=excluded.changed""", (account, part, json.dumps(value, separators=(",", ":")), time.time()))


def forget(con, account):
    con.execute("DELETE FROM console_preferences WHERE account=?", (account,))


def rename(con, old, new):
    forget(con, new)
    con.execute("UPDATE console_preferences SET account=? WHERE account=?", (new, old))
