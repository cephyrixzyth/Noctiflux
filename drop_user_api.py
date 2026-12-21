"""Signed routes for the people who have a drop portal account.

    GET    /api/drop-users                 every account
    GET    /api/drop-users/<id>            one account
    PUT    /api/drop-users/<id>            change "tokens" and "enabled"
    POST   /api/drop-users/<id>/tokens     {"add": 5} or {"set": 20}; answers {"tokens"}
    POST   /api/drop-users/<id>/enable     let the account sign in
    POST   /api/drop-users/<id>/disable    sign the account out and keep it out
    DELETE /api/drop-users/<id>            remove an account
    POST   /api/drop-users/delete          remove several: {"ids": [...]}
"""
import time
from datetime import datetime, timezone
from uuid import UUID

import audit_log
import drop_accounts
from drop_pictures import data_uri
from signed_common import Missing, body, guarded, ids, key, routes

ROOT = "/api/drop-users"
ROUTES = routes(__doc__)
LIMIT = (1 << 31) - 1


def _time(seconds):
    if seconds is None:
        return None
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
        dict(id=str(UUID(id)), email=email, name=name, enabled=bool(enabled), tokens=tokens,
             sign_in=labels.get(provider, "password"), sign_in_subject=subject,
             picture=data_uri(mime, data), last_token_grant=_time(grant), created=_time(created),
             modified=_time(modified if modified is not None else created))
        for id, email, name, enabled, tokens, created, grant, modified, provider, subject, mime, data in rows
    ]


def _one(con, uid):
    found = documents(con, uid)
    if not found:
        raise Missing("No account has this id")
    return found[0]


def _audit(con, handler, uid, action, field):
    audit_log.observed(con, "Drop user", uid, action, field, actor="Signed API",
                       role="api", ip=handler.client_address[0])


def _amount(value, least=0):
    if type(value) is not int or not least <= value <= LIMIT:
        raise ValueError(f"A token amount is a whole number from {least} to {LIMIT}")
    return value


def _enable(con, handler, uid, enable):
    row = con.execute("SELECT enabled FROM drop_users WHERE id=?", (uid,)).fetchone()
    if row is None:
        raise Missing("No account has this id")
    if type(enable) is not bool:
        raise ValueError("enabled is true or false")
    if enable != bool(row[0]):
        con.execute("UPDATE drop_users SET enabled=?,modified=? WHERE id=?", (enable, time.time(), uid))
        if not enable:
            con.execute('DELETE FROM drop_sessions WHERE "user"=?', (uid,))
        _audit(con, handler, uid, "Updated", "Enabled")


def _balance(con, handler, uid, amount, add=False):
    updated = drop_accounts.set_balance(con, uid, amount, add=add)
    if updated is None:
        raise Missing("No account has this id")
    _audit(con, handler, uid, "Updated", "Token balance")
    return updated


def _remove(con, handler, selected):
    for uid in selected:
        if con.execute("DELETE FROM drop_users WHERE id=?", (uid,)).rowcount:
            con.execute("DELETE FROM drop_sso_pictures WHERE user_id=?", (uid,))
            con.execute("DELETE FROM drop_sso_links WHERE user_id=?", (uid,))
            con.execute('DELETE FROM drop_sessions WHERE "user"=?', (uid,))
            con.execute('DELETE FROM drop_resets WHERE "user"=?', (uid,))
            _audit(con, handler, uid, "Removed", "Account")


def _route(handler, con, suffix, raw):
    method = handler.command
    identifier, _, action = suffix.partition("/")
    if method == "GET" and not suffix:
        return handler.reply(documents(con))
    if method == "POST" and suffix == "delete":
        selected = [UUID(value).hex for value in ids(raw, "an account id")]
        with con:
            con.execute("BEGIN IMMEDIATE")
            _remove(con, handler, selected)
        return handler.reply(b"", code=204)
    if not identifier:
        return NotImplemented
    uid = UUID(key(identifier, "an account id")).hex
    if method == "GET" and not action:
        return handler.reply(_one(con, uid))
    with con:
        con.execute("BEGIN IMMEDIATE")
        if method == "PUT" and not action:
            model = body(raw, ("tokens", "enabled"))
            _one(con, uid)
            if "enabled" in model:
                _enable(con, handler, uid, model["enabled"])
            if "tokens" in model:
                _balance(con, handler, uid, _amount(model["tokens"]))
            return handler.reply(_one(con, uid))
        if method == "POST" and action == "tokens":
            model = body(raw, ("add", "set"))
            if len(model) != 1:
                raise ValueError('Send {"add": n} or {"set": n}')
            add = "add" in model
            return handler.reply({"tokens": _balance(con, handler, uid, _amount(model["add" if add else "set"], int(add)), add)})
        if method == "POST" and action in ("enable", "disable"):
            _enable(con, handler, uid, action == "enable")
            return handler.reply(b"", code=204)
        if method == "DELETE" and not action:
            _one(con, uid)
            _remove(con, handler, [uid])
            return handler.reply(b"", code=204)
    return NotImplemented


def serve(handler, con, suffix, raw):
    return guarded(handler, lambda: _route(handler, con, suffix, raw))
