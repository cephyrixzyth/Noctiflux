"""Signed routes for statistics: named counters, number samples and storage saved per library.

    GET    /api/statistics/counts/<name>    how often each text value was recorded: {value: count}
    POST   /api/statistics/counts/<name>    record one text value: {"value": "..."}
    GET    /api/statistics/samples/<name>   how often each whole number was recorded: {number: count}
    POST   /api/statistics/samples/<name>   record one whole number: {"value": 12}
    GET    /api/statistics/storage          bytes before and after per library; period=month for 31 days
    GET    /api/statistics/storage/chart    the same as chart series, largest savings first
    DELETE /api/statistics/counts/<name>    forget one series
    DELETE /api/statistics/samples/<name>   forget one series
    DELETE /api/statistics/storage          hide the storage totals until the next finished file
    DELETE /api/statistics                  forget everything
"""
from urllib.parse import parse_qs, unquote

import public_statistics as store
from signed_common import body, guarded, routes

ROUTES = routes(__doc__)
KINDS = {"counts": "running-totals", "samples": "average"}


def _storage(rows):
    return [dict(library=row["library"], files=row["totalFiles"], original_bytes=row["originalSize"],
                 final_bytes=row["finalSize"]) for row in rows]


def _chart(rows):
    chart = store.storage_chart(rows)
    series = {entry["name"]: entry["data"] for entry in chart["series"]}
    return dict(labels=chart["labels"], files=chart["items"], final_bytes=series["Final Size"],
                saved_bytes=series["Savings"], grown_bytes=series["Increase"])


def _name(text):
    name = unquote(text)
    if not name.strip() or len(name) > 255:
        raise ValueError("A statistic name has 1 to 255 characters")
    return name


def _route(handler, con, suffix, raw):
    method, address = handler.command, handler.client_address[0]
    kind, _, rest = suffix.partition("/")
    if kind == "storage":
        if method == "DELETE" and not rest:
            for name in store.STORAGE:
                store.clear(con, name, address)
            return handler.reply(b"", code=204)
        if method != "GET" or rest not in ("", "chart"):
            return NotImplemented
        query = parse_qs(handler.path.partition("?")[2])
        period = query.get("period", ["all"])[-1]
        if set(query) - {"period"} or period not in ("all", "month"):
            raise ValueError("period is all or month")
        rows = store.storage(con, 31 if period == "month" else 0)
        return handler.reply(_chart(rows) if rest else _storage(rows))
    if not suffix and method == "DELETE":
        store.clear(con, "", address)
        return handler.reply(b"", code=204)
    if kind not in KINDS or not rest:
        return NotImplemented
    name = _name(rest)
    if method == "GET":
        return handler.reply(store.values(con, name, KINDS[kind]))
    if method == "DELETE":
        store.clear(con, name, address)
        return handler.reply(b"", code=204)
    if method == "POST":
        value = body(raw, ("value",), ("value",))["value"]
        if kind == "samples":
            if type(value) is not int or not -(2**31) <= value < 2**31:
                raise ValueError("value is a whole number that fits in 32 bits")
        elif not isinstance(value, str) or not value.strip():
            raise ValueError("value is text")
        with con:
            con.execute("BEGIN IMMEDIATE")
            store.record(con, name, KINDS[kind], str(value))
        return handler.reply(b"", code=204)
    return NotImplemented


def serve(handler, con, suffix, raw):
    return guarded(handler, lambda: _route(handler, con, suffix, raw))
