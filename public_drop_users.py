"""Signed FileDrop administration over the portal's account records."""
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs
from uuid import UUID

import audit_log
import drop_accounts
from drop_pictures import data_uri
from public_files import boolean, fields
from public_statistics import integer

ROOT = "/api/file-drop/user"
ROUTES = [
    f"GET {ROOT}", f"POST {ROOT}", f"DELETE {ROOT}",
    f"PUT {ROOT}/state/{{uid}}", f"POST {ROOT}/{{uid}}/give-tokens/{{tokens}}",
    f"POST {ROOT}/{{uid}}/set-tokens/{{tokens}}",
]


def timestamp(seconds):
    if seconds is None:
        return "0001-01-01T00:00:00"
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def documents(con, uid=None):
    from drop_sso import LABELS, settings
    labels = {**LABELS, "custom": settings(con)["custom"]["name"] or LABELS["custom"]}
    query = """SELECT u.id,email,name,enabled,tokens,created,last_grant,modified,s.provider,s.subject,p.mime,p.data
        FROM drop_users u LEFT JOIN drop_sso_links s ON s.user_id=u.id
        LEFT JOIN drop_sso_pictures p ON p.user_id=u.id"""
    values = ()
    if uid is not None:
        query += " WHERE u.id=?"
        values = (uid,)
    rows = sorted(con.execute(query, values), key=lambda row: (row[1] or "").casefold())
    return [
        dict(uid=str(UUID(id)), name=email, dateCreated=timestamp(created),
             dateModified=timestamp(modified if modified is not None else created),
             provider=labels.get(provider,"Forms"), providerUid=subject, displayName=name, passwordHash=None,
             enabled=bool(enabled), tokens=tokens, picture=None, pictureBase64=data_uri(mime,data),
             lastAutoTokensUtc=timestamp(grant))
        for id, email, name, enabled, tokens, created, grant, modified, provider, subject, mime, data in rows
    ]


def audit(con, handler, uid, action, field):
    audit_log.observed(con, "FileDrop user", uid, action, field, actor="Signed API",
                       role="api", ip=handler.client_address[0])


def serve(handler, con, suffix, body):
    method = handler.command
    try:
        if not suffix and method == "GET":
            return handler.reply(documents(con))
        if not suffix and method in ("POST", "DELETE"):
            model = fields(body)
            if method == "POST":
                uid = UUID(model.get("uid", str(UUID(int=0)))).hex
                tokens = model.get("tokens", 0)
                if type(tokens) is not int or not -(1 << 31) <= tokens < 1 << 31:
                    raise ValueError("Tokens must be a signed 32-bit integer")
                with con:
                    con.execute("BEGIN IMMEDIATE")
                    if drop_accounts.set_balance(con, uid, tokens) is None:
                        return handler.reply(b"", code=404)
                    audit(con, handler, uid, "Updated", "Token balance")
                    result = documents(con, uid)[0]
                return handler.reply(result)
            uids = model.get("uids")
            if uids is None:
                return handler.reply(b"")
            if not isinstance(uids, list):
                raise ValueError("Provide a Uids array")
            selected = list(dict.fromkeys(UUID(uid).hex for uid in uids))
            with con:
                con.execute("BEGIN IMMEDIATE")
                for uid in selected:
                    if con.execute("DELETE FROM drop_users WHERE id=?", (uid,)).rowcount:
                        con.execute("DELETE FROM drop_sso_pictures WHERE user_id=?", (uid,))
                        con.execute("DELETE FROM drop_sso_links WHERE user_id=?", (uid,))
                        con.execute('DELETE FROM drop_sessions WHERE "user"=?', (uid,))
                        con.execute('DELETE FROM drop_resets WHERE "user"=?', (uid,))
                        audit(con, handler, uid, "Removed", "Account")
            return handler.reply(b"")
        if method == "PUT" and suffix.startswith("state/"):
            uid = UUID(suffix.removeprefix("state/")).hex
            query = {k.casefold(): v[-1] for k, v in parse_qs(handler.path.partition("?")[2]).items()}
            enable = boolean(query["enable"]) if "enable" in query else None
            with con:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute("SELECT enabled FROM drop_users WHERE id=?", (uid,)).fetchone()
                if row is None:
                    return handler.reply(b"FileDrop User not found.", code=400, kind="text/plain; charset=utf-8")
                if enable is not None and enable != bool(row[0]):
                    con.execute("UPDATE drop_users SET enabled=?,modified=? WHERE id=?", (enable, time.time(), uid))
                    if not enable:
                        con.execute('DELETE FROM drop_sessions WHERE "user"=?', (uid,))
                    audit(con, handler, uid, "Updated", "Enabled")
            return handler.reply(b"")
        balance = re.fullmatch(r"([^/]+)/(give-tokens|set-tokens)/([^/]+)", suffix)
        if method == "POST" and balance:
            uid = UUID(balance[1]).hex
            add = balance[2] == "give-tokens"
            amount = integer(balance[3], "Tokens")
            error = "Tokens must be greater than zero." if add and amount <= 0 else ""
            if amount < 0 and not add:
                error = "Tokens can not be negative."
            if error:
                return handler.reply(error.encode(), code=400, kind="text/plain; charset=utf-8")
            with con:
                con.execute("BEGIN IMMEDIATE")
                updated = drop_accounts.set_balance(con, uid, amount, add=add)
                if updated is None:
                    return handler.reply(b"FileDrop User not found.", code=404, kind="text/plain; charset=utf-8")
                audit(con, handler, uid, "Updated", "Token balance")
            return handler.reply(updated)
    except (ValueError, TypeError, AttributeError) as error:
        return handler.reply({"error": str(error)}, code=400)
    return handler.reply({"error": "Unknown endpoint"}, code=404)
