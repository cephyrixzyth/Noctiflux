"""Password recovery over the console's configured SMTP relay."""

from html import escape
import re
import secrets
import string
import time
from urllib.parse import parse_qs

import audit_log
import auth
import desk_gate
import forms_security
import native_email


FORM = "/forgot-password"
RESET = "/authorize/reset-password"
LINK = RESET + "/"
LIFETIME = 2 * 60 * 60
CODE = re.compile(r"[A-Za-z0-9_-]{43}\Z", re.ASCII)
REQUESTED = "If the account has a recovery email, a reset link will be sent."


def addresses(con):
    return [{"name": name, "email": email or ""} for name, email in
            con.execute("""SELECT name,email FROM users LEFT JOIN forms_recovery_emails ON user=name
                           ORDER BY name COLLATE NOCASE,name""")]


def page(handler, title, body, *, status=200, referrer="no-referrer"):
    content = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)} · Noctiflux</title>
<style>body{{background:#171715;color:#f5f1e9;font:16px system-ui;padding:24px;max-width:420px;margin:8vh auto}}
label,input{{display:block}}input,button{{font:inherit;padding:10px;margin:8px 0;max-width:100%;box-sizing:border-box}}
input{{width:100%}}a{{color:#ffa17b}}</style>
<h1>{escape(title)}</h1>{body}<p><a href="/">Back to sign in</a></p></html>"""
    return handler.reply(content.encode(), "text/html; charset=utf-8", code=status,
                         headers={"Cache-Control": "no-store", "Referrer-Policy": referrer})


def request_page(handler, con):
    config = native_email.settings(con)
    if not config.get("HOST") or not config.get("FROM"):
        return page(handler, "Reset password", "<p>Password recovery requires a configured email server.</p>",
                    status=503)
    body = f'<form method="post" action="{RESET}"><label>Username or email<input name="identity" required ' \
           'autocomplete="username" maxlength="254"></label><button>Send reset link</button></form>'
    return page(handler, "Reset password", body, referrer="same-origin")


def receive_request(handler, con):
    if handler.headers.get("Content-Type", "").split(";")[0].strip() != "application/x-www-form-urlencoded":
        return handler.send_error(415)
    size = int(handler.headers.get("Content-Length", "0"))
    if not 0 < size <= 4096:
        return handler.send_error(400)
    values = parse_qs(handler.rfile.read(size).decode(), max_num_fields=4).get("identity", [])
    identity = values[0].strip() if len(values) == 1 else ""
    if identity and may_request(con, identity, handler.client_address[0]):
        request_link(con, identity, desk_gate.base_url(handler), handler.client_address[0])
    return page(handler, "Reset password", f"<p>{REQUESTED}</p>")


def may_request(con, identity, address):
    """Limit reset mail per recipient and per caller. The page answers the same either way."""
    checks = ((("reset", identity.casefold()), 3), (("reset from", address), 12))
    keys = [(forms_security.scope(con, name), limit) for name, limit in checks]
    if any(forms_security.retry_after(key) for key, _ in keys):
        return False
    for key, limit in keys:
        forms_security.finish(key, False, {"maxAttempts": limit, "lockoutMinutes": 15})
    return True


def request_link(con, identity, base, ip):
    config = native_email.settings(con)
    if not config.get("HOST") or not config.get("FROM"):
        return
    row = con.execute("""SELECT u.name,r.email FROM users u
                          LEFT JOIN forms_recovery_emails r ON r.user=u.name
                          WHERE u.name=? OR r.email=? COLLATE NOCASE
                          ORDER BY (u.name=?) DESC LIMIT 1""", (identity, identity, identity)).fetchone()
    if row is None or not row[1]:
        return
    name, destination = row
    code = secrets.token_urlsafe(32)
    digest = auth.digest(code)
    now = time.time()
    with con:
        con.execute("DELETE FROM forms_password_resets WHERE expires<=?", (now,))
        con.execute("INSERT INTO forms_password_resets VALUES(?,?,?,?)", (digest, name, destination, now + LIFETIME))
    link = base + LINK + code
    subject = "Noctiflux Password Reset"
    body = f"Open this link within two hours to reset your Noctiflux password:\n\n{link}\n"
    html = f'<p><a href="{escape(link)}">Reset your password</a></p><p>The link expires in two hours.</p>'
    delivered = native_email.send_configured(config, [destination], subject, body, html_body=html) == 1
    with con:
        if delivered:
            audit_log.observed(con, "Authentication", name, "Password reset requested", "Forms recovery",
                               name, "forms", ip)
        else:
            con.execute("DELETE FROM forms_password_resets WHERE digest=?", (digest,))


def temporary_password():
    symbols = "!@#$%^&*()-_=+"
    count = 2 + secrets.randbelow(2)
    letters = string.ascii_letters + string.digits
    chars = [secrets.choice(letters) for _ in range(20 - count)]
    chars.extend(secrets.choice(symbols) for _ in range(count))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def redeem(handler, con, code):
    if CODE.fullmatch(code) is None:
        return page(handler, "Reset password", "<p>This password reset link is invalid or has expired.</p>", status=400)
    def pending():
        return con.execute("""SELECT u.name,r.email FROM forms_password_resets r JOIN users u ON u.name=r.user
            JOIN forms_recovery_emails e ON e.user=u.name AND e.email=r.email
            WHERE r.digest=? AND r.expires>?""", (auth.digest(code), time.time())).fetchone()

    with con:
        row = pending()
        if row is None:
            return page(handler, "Reset password", "<p>This password reset link is invalid or has expired.</p>", status=400)
        name, address = row
        password = temporary_password()
        credentials = auth.new_password(password)
        subject = "Noctiflux Temporary Password"
        body = f"Username: {name}\nTemporary password: {password}\n\nChange your password after signing in.\n"
        html = f"<p>Username: {escape(name)}</p><p>Temporary password: <strong>{escape(password)}</strong></p>"
        if native_email.send_configured(native_email.settings(con), [address], subject, body, html_body=html) != 1:
            return page(handler, "Reset password", "<p>The temporary password could not be delivered. Try the link again.</p>",
                        status=503)
        # The mail was sent without the write lock. The link is checked again before the password changes.
        con.execute("BEGIN IMMEDIATE")
        if pending() != row:
            return page(handler, "Reset password", "<p>This password reset link is invalid or has expired.</p>", status=400)
        auth.replace_password(con, name, credentials)
        audit_log.observed(con, "Authentication", name, "Password reset", "Forms recovery",
                           name, "forms", handler.client_address[0])
    return page(handler, "Password reset", "<p>A temporary password was sent to your recovery email.</p>")
