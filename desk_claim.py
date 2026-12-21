"""Claim a new desk.

A desk without accounts treats whoever opens it as its administrator. That suits
the machine it runs on, but not a desk published on a network. A visitor from
elsewhere must first enter the claim key, which is printed where only the person
running the server can read it, and create the first administrator with it.

NOCTIFLUX_CLAIM_KEY  choose the key instead of using the printed one
NOCTIFLUX_UNCLAIMED  set to "open" to skip this on a network you trust
"""
import hmac
import os
import secrets
import time
from html import escape
from urllib.parse import parse_qs

import desk_gate
import forms_security
import oidc_login

PATH = "/claim"
FORM_LIMIT = 8192
# No vowels or lookalikes: the key is read from a log and typed by hand.
LETTERS = "BCDFGHJKMNPQRTVWXYZ2346789"
SHORTEST = 8
minted = None


def tidy(value):
    return "".join(char for char in value.upper() if char.isalnum())


def key():
    global minted
    chosen = os.environ.get("NOCTIFLUX_CLAIM_KEY")
    if chosen:
        if len(tidy(chosen)) < SHORTEST:
            raise ValueError(f"NOCTIFLUX_CLAIM_KEY needs at least {SHORTEST} letters or digits")
        return chosen
    if minted is None:
        minted = "-".join("".join(secrets.choice(LETTERS) for _ in range(4)) for _ in range(3))
    return minted


def unclaimed(con):
    return not oidc_login.enabled(con) and not con.execute("SELECT 1 FROM users LIMIT 1").fetchone()


def admits(handler):
    """Whether an unclaimed desk may treat this caller as its owner."""
    return desk_gate.at_the_machine(handler) or os.environ.get("NOCTIFLUX_UNCLAIMED", "").lower() == "open"


def announce(con):
    if unclaimed(con) and os.environ.get("NOCTIFLUX_UNCLAIMED", "").lower() != "open":
        origin = "NOCTIFLUX_CLAIM_KEY" if os.environ.get("NOCTIFLUX_CLAIM_KEY") else key()
        key()
        print(f"This desk has no owner yet. Claim key for a browser on another machine: {origin}", flush=True)


def page(handler, notice="", code=200):
    alert = f'<p role="alert">{escape(notice)}</p>' if notice else ""
    return handler.reply(f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Claim this desk · Noctiflux</title>
<style>body{{background:#171715;color:#f5f1e9;font:16px system-ui;padding:24px;max-width:420px;margin:8vh auto}}
label,input{{display:block}}input,button{{font:inherit;padding:10px;margin:8px 0;box-sizing:border-box}}
input{{width:100%}}</style>
<h1>Claim this desk</h1><p>Nobody owns this Noctiflux desk yet. Enter the claim key from the server's output,
for example <code>docker logs noctiflux</code>, and choose the administrator's sign-in.</p>{alert}
<form method="post" action="{PATH}"><label>Claim key<input name="key" required autocomplete="off"></label>
<label>Username<input name="user" required maxlength="254" autocomplete="username"></label>
<label>Password (12 characters or more)<input name="password" type="password" required minlength="12"
 autocomplete="new-password"></label><button>Claim desk</button></form></html>""".encode(),
                         "text/html; charset=utf-8", code=code, headers={"Cache-Control": "no-store"})


def redeem(handler, con):
    import auth
    import local_accounts

    size = int(handler.headers.get("Content-Length", "0"))
    if not 0 < size <= FORM_LIMIT:
        return handler.send_error(400)
    form = parse_qs(handler.rfile.read(size).decode(), max_num_fields=8)
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
    if not unclaimed(con):
        con.rollback()
        return handler.send_error(404)
    address = handler.client_address[0]
    guard = forms_security.scope(con, ("claim", address))
    matched = hmac.compare_digest(tidy(form.get("key", [""])[0]).encode(), tidy(key()).encode())
    wait = forms_security.finish(guard, matched, forms_security.settings(con))
    if wait:
        con.rollback()
        return page(handler, f"Too many tries. Try again in {forms_security.spoken(wait)}.", 429)
    if not matched:
        con.rollback()
        return page(handler, "That claim key is not right.", 401)
    name = form.get("user", [""])[0].strip()
    try:
        local_accounts.save_account(con, {"action": "create", "name": name, "role": "admin",
                                          "password": form.get("password", [" "])[0]}, (name, "admin"), address)
    except ValueError as error:
        con.rollback()
        return page(handler, str(error), 400)
    return auth.open_session(handler, con, name, time.time(), observe=auth.sign_in_observer(handler, con))
