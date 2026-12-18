"""Recurring reports with server-calendar or custom UTC delivery times."""
from statistics import median
from calendar import monthrange
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from email.errors import HeaderParseError
from email.headerregistry import Address
from heapq import heappush, heappushpop
import json
from collections import Counter
import logging
from operator import attrgetter
import re
import sqlite3
import threading
import time
from uuid import UUID

import report_charts
from native_collation import culture_day_month, culture_number, culture_sort_key, invariant_lower
import native_email
from native_media import NAMED_VIDEO_RESOLUTIONS, duration_ticks, named_video_resolution
import reporting
import report_transfer_order
from reporting import SERVER_CALENDAR_PERIOD


CONTROL_COLUMNS = {
    "name": "TEXT", "recipients": "TEXT", "enabled": "INTEGER NOT NULL DEFAULT 1", "filters": "TEXT",
    "timing": "TEXT NOT NULL DEFAULT 'utc'",
}
FILTER_TYPES = {
    "files": ("agents", "libraries", "flows", "tags"),
    "files-processed": ("libraries",),
    "flow-element-execution": ("libraries",),
    "languages": ("libraries",),
    "library-savings": ("libraries",),
    "optimize-summary": ("agents", "libraries", "flows"),
    "optimized-files": ("agents", "libraries", "flows"),
    "processing-summary": ("agents", "libraries", "flows", "breakdown"),
}


def next_due(after,frequency,day,hour,minute):
    start = datetime.fromtimestamp(after,timezone.utc)
    due = start.replace(hour=hour,minute=minute,second=0,microsecond=0)
    if frequency=="monthly":
        due = due.replace(day=min(day,monthrange(due.year,due.month)[1]))
        if due<=start:
            following = (due.replace(day=28)+timedelta(days=4)).replace(day=1)
            due = following.replace(day=min(day,monthrange(following.year,following.month)[1]))
    elif frequency=="weekly":
        due += timedelta(days=(day-due.isoweekday())%7)
        if due<=start:
            due += timedelta(days=7)
    elif due<=start:
        due += timedelta(days=1)
    return int(due.timestamp())


def monthly_day(value, day, offset=0):
    year, month_index = divmod(value.year * 12 + value.month - 1 + offset, 12)
    month = month_index + 1
    return value.replace(year=year, month=month, day=min(day, monthrange(year, month)[1]))


def calendar_window(local, frequency, day, last_sent):
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if frequency == "weekly" and midnight.isoweekday() != day:
        return None
    if frequency == "monthly":
        if midnight != monthly_day(midnight, day):
            return None
        previous = monthly_day(midnight, day, -1)
    else:
        previous = midnight - timedelta(days=7 if frequency == "weekly" else 1)
    start = int(previous.timestamp())
    if last_sent is not None:
        if last_sent > local.timestamp() - 12 * 3600:
            return None
        if last_sent >= start - 86400 and local.hour != 1:
            return None
    return start, int(midnight.timestamp()) - 0.001


def next_calendar_check(local, frequency, day):
    # The reference checks on whole hours, at least three minutes ahead.
    upcoming = local.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    if upcoming < local + timedelta(minutes=3):
        upcoming += timedelta(hours=1)
    delay = (upcoming - local).total_seconds()
    upcoming = datetime.fromtimestamp(local.timestamp() + delay, local.tzinfo)
    midnight = upcoming.replace(hour=0)
    if frequency == "weekly":
        if offset := (day - upcoming.isoweekday()) % 7:
            upcoming = midnight + timedelta(days=offset)
    elif frequency == "monthly":
        scheduled = monthly_day(midnight, day)
        if scheduled < midnight:
            upcoming = monthly_day(midnight, day, 1)
        elif scheduled > midnight:
            upcoming = scheduled
    return int(upcoming.timestamp())


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS report_schedules(
        id INTEGER PRIMARY KEY AUTOINCREMENT,recipient TEXT,frequency TEXT,day INTEGER,hour INTEGER,
        minute INTEGER,since REAL,due INTEGER,status TEXT,last_due INTEGER)""")
    columns = {row[1] for row in con.execute("PRAGMA table_info(report_schedules)")}
    for name, definition in {
        "agent": "TEXT",
        "direction": "TEXT NOT NULL DEFAULT 'both'",
        "report_type": "TEXT NOT NULL DEFAULT 'processing-summary'",
        **CONTROL_COLUMNS,
    }.items():
        if name not in columns:
            con.execute(f"ALTER TABLE report_schedules ADD COLUMN {name} {definition}")
    con.execute("UPDATE report_schedules SET status='Delivery unknown' WHERE status='Sending'")


def snapshot(con):
    rows = con.execute("""SELECT id,name,recipient,recipients,enabled,frequency,day,hour,minute,due,status,
                          report_type,direction,agent,filters,timing FROM report_schedules ORDER BY id""")
    fields = [field[0] for field in rows.description]
    reports = []
    for row in rows:
        report = dict(zip(fields, row))
        report["enabled"] = bool(report["enabled"])
        report["recipients"] = json.loads(report["recipients"]) if report["recipients"] else [report["recipient"]]
        report["filters"] = json.loads(report["filters"]) if report["filters"] else {}
        reports.append(report)
    return sorted(reports, key=lambda report: (report["name"] or report["recipient"] or "").casefold())


def recipient_addresses(obj):
    values = obj.get("recipients", [obj.get("recipient")])
    if not isinstance(values, list) or not values:
        raise ValueError("Enter at least one email recipient")
    addresses = []
    for value in values:
        if not isinstance(value, str) or any(ord(char) < 32 for char in value):
            raise ValueError("Enter a valid email address for each recipient")
        address = value.strip()
        try:
            valid = Address(addr_spec=address).domain
        except (HeaderParseError, ValueError):
            valid = False
        if not valid or len(address) > 254:
            raise ValueError("Enter a valid email address for each recipient")
        addresses.append(address)
    return addresses


RESOLUTION_REPORTS = ("optimized-files", "optimize-summary")
REPORT_RESOLUTIONS = {"sd": "SD", "720p": "720p", "1080p": "1080p", "4k": "4K"}
ON_DEMAND_FILTER_TYPES = {**FILTER_TYPES, **{kind: (*FILTER_TYPES[kind], "resolutions") for kind in RESOLUTION_REPORTS}}
REPORT_PERIODS_WITH_INCLUSIVE_CUTOFF = ("today", "yesterday", "last3months", "last6months", "last12months", "custom")
ROLLING_REPORT_PERIODS = {"last24": timedelta(hours=24), "last7": timedelta(days=7), "last31": timedelta(days=31)}
FIRST_REPORT_SECOND = -62135596800
LAST_REPORT_SECOND = 253402300799


def epoch_milliseconds(stamp):
    whole_second = int(stamp.replace(microsecond=0).timestamp())
    return whole_second * 1000 + stamp.microsecond // 1000


def report_periods(now=None):
    now = datetime.now() if now is None else now
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow = today + timedelta(days=1)
    rolling_end = now + timedelta(minutes=10)
    rolling_starts = {key: now - distance for key, distance in ROLLING_REPORT_PERIODS.items()}
    recent_end = int(rolling_end.timestamp()) + 1
    periods = [
        ("any", "Any time", FIRST_REPORT_SECOND, LAST_REPORT_SECOND),
        ("today", "Today", int(today.timestamp()), int(tomorrow.timestamp())),
        ("yesterday", "Yesterday", int((today-timedelta(days=1)).timestamp()), int(today.timestamp())),
        ("last24", "Last 24 hours", int(rolling_starts["last24"].timestamp()), recent_end),
        ("last7", "Last 7 days", int(rolling_starts["last7"].timestamp()), recent_end),
        ("last31", "Last 31 days", int(rolling_starts["last31"].timestamp()), recent_end),
    ]
    for months in (3, 6, 12):
        year, index = divmod(today.year*12 + today.month-1 - months, 12)
        month = index+1
        start = today.replace(year=year, month=month, day=min(today.day,monthrange(year,month)[1]))
        periods.append((f"last{months}months", f"Last {months} months", int(start.timestamp()), int(tomorrow.timestamp())))
    options = [{"id": identifier, "name": name, "since": since, "until": until}
               for identifier,name,since,until in periods]
    for option in options:
        if option["id"] in rolling_starts:
            option["sinceMs"] = epoch_milliseconds(rolling_starts[option["id"]])
            option["untilMs"] = epoch_milliseconds(rolling_end)
    return options


def filter_options(con):
    from libraries import MANUAL_LIBRARY_UID
    from public_api import objects
    from public_files import agent_guid
    from public_workflows import flow_catalog

    registered = {name: uid or agent_guid(name) for name, uid in con.execute("SELECT name,uid FROM nodes")}
    agents = {uid: name for name, uid in registered.items() if uid}
    reports = con.execute("""SELECT r.agent,json_extract(h.document,'$.agentUid') FROM report_jobs r
        LEFT JOIN native_job_history h ON h.job=r.job
        WHERE r.agent IS NOT NULL AND r.agent!=''
        UNION SELECT agent,NULL FROM report_schedules WHERE agent IS NOT NULL AND agent!=''""")
    for name, stored_uid in reports:
        uid = stored_uid or registered.get(name) or agent_guid(name)
        if uid:
            agents.setdefault(uid, name)
    libraries = {uid: name for name, uid in con.execute(
        "SELECT name,json_extract(options,'$.library_uid') FROM libraries") if uid}
    for uid, name in con.execute("SELECT uid,max(name) FROM report_library WHERE uid IS NOT NULL GROUP BY uid"):
        libraries.setdefault(uid, name or uid)
    libraries[MANUAL_LIBRARY_UID] = "Manually Added"
    catalog = {
        "agents": [dict(name=name, uid=uid) for uid,name in agents.items()],
        "libraries": [dict(name=name, uid=uid) for uid,name in libraries.items()],
        "flows": [dict(name=doc["Name"],uid=doc["Uid"]) for doc in flow_catalog(con).values()],
        "tags": [dict(name=doc["name"],uid=doc["uid"]) for doc in objects(con,"tag")],
        "resolutions": [dict(name=label,uid=code) for code,label in REPORT_RESOLUTIONS.items()],
    }
    for field, entries in catalog.items():
        if field != "resolutions":
            entries.sort(key=lambda item: item['name'].casefold())
    return {"options":catalog,"types":FILTER_TYPES,"onDemandTypes":ON_DEMAND_FILTER_TYPES,"periods":report_periods()}


REPORT_KINDS = (*FILTER_TYPES, "codecs", "detected-file-types")
NO_MATCHING_DATA = "No matching data"
PROCESSING_BREAKDOWN = ("agents", "libraries")


def report_title(kind):
    return ("flow-element-execution" if kind == "elements" else kind).replace("-", " ").title()


def server_report_minute(value):
    if type(value) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}", value):
        raise ValueError("Invalid report period")
    try:
        clock = datetime.fromisoformat(value)
        seconds = clock.timestamp()
        if seconds != clock.replace(fold=1).timestamp():
            # The date picker uses the server's standard offset at repeated or skipped clocks.
            seconds = time.mktime((*clock.timetuple()[:8], 0))
        return int(seconds)
    except (OverflowError, OSError, ValueError):
        raise ValueError("Invalid report period") from None


def on_demand_bounds(model):
    period = model.get("period")
    if model.keys() & {"sinceLocal", "untilLocal"}:
        if period != "custom" or model.keys() & {"since", "until", "sinceMs", "untilMs"}:
            raise ValueError("Invalid report period")
        model = dict(model)
        if "sinceLocal" in model:
            model["since"] = server_report_minute(model["sinceLocal"])
        if "untilLocal" in model:
            model["until"] = server_report_minute(model["untilLocal"]) + 60
    if "sinceMs" in model or "untilMs" in model:
        since, until = model.get("sinceMs"), model.get("untilMs")
        if (type(period) is not str or period not in ROLLING_REPORT_PERIODS or "since" in model or "until" in model
                or type(since) is not int or type(until) is not int
                or not FIRST_REPORT_SECOND * 1000 <= since < until <= LAST_REPORT_SECOND * 1000 + 999):
            raise ValueError("Invalid report period")
        return since / 1000, until / 1000, "rolling"
    since, until = model.get("since", 0), model.get("until", LAST_REPORT_SECOND)
    if type(since) is not int or type(until) is not int or not FIRST_REPORT_SECOND <= since < until <= LAST_REPORT_SECOND:
        raise ValueError("Invalid report period")
    return since, until, period if "until" in model and period in REPORT_PERIODS_WITH_INCLUSIVE_CUTOFF else None


def on_demand(con, model, *, file_links=None):
    kind = model.get("report")
    if kind == "elements":
        kind = "flow-element-execution"
    if kind not in REPORT_KINDS:
        raise ValueError("Unknown report type")
    since, until, period = on_demand_bounds(model)
    direction = model.get("direction", "both")
    if direction not in ("input", "output", "both"):
        raise ValueError("Invalid media direction")
    filters = filter_values(kind, model.get("filters", {}), on_demand=True)
    return compose(con, kind, since, until, direction=direction, filters=filters, show_no_data=True,
                   period_id=period, file_links=file_links)


def filter_values(kind, raw, *, on_demand=False):
    types = ON_DEMAND_FILTER_TYPES if on_demand else FILTER_TYPES
    if not isinstance(raw, dict) or set(raw) - set(types.get(kind, ())):
        raise ValueError("Unsupported report filters")
    filters = {}
    for field, values in raw.items():
        if not isinstance(values, list) or any(not isinstance(value,str) for value in values):
            raise ValueError("Choose existing report filter values")
        if field == "breakdown":
            identifiers = list(dict.fromkeys(values))
            if set(identifiers) - set(PROCESSING_BREAKDOWN):
                raise ValueError("Choose a supported Processing Summary breakdown")
        elif field == "resolutions":
            identifiers = list(dict.fromkeys(value.casefold() for value in values))
            if set(identifiers)-REPORT_RESOLUTIONS.keys():
                raise ValueError("Choose a supported resolution")
        else:
            try:
                identifiers = list(dict.fromkeys(str(UUID(value)) for value in values))
            except ValueError:
                raise ValueError("Choose existing report filter values") from None
        if identifiers:
            filters[field] = identifiers
    return filters


def configure(con,obj):
    if obj.get("action")=="delete":
        con.execute("DELETE FROM report_schedules WHERE id=?",(obj["id"],))
        return
    enabled = obj.get("enabled")
    if "enabled" in obj and type(enabled) is not bool:
        raise ValueError("Choose an enabled or disabled state")
    if obj.get("action") == "state":
        if enabled is None:
            raise ValueError("Choose an enabled or disabled state")
        con.execute("UPDATE report_schedules SET enabled=? WHERE id=? AND enabled<>?", (enabled, obj["id"], enabled))
        return
    name = obj.get("name")
    if name is not None:
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 200
                or any(ord(char) < 32 for char in name)):
            raise ValueError("Enter a report name up to 200 characters")
        name = name.strip()
    kind=obj.get("report_type","processing-summary")
    if kind not in REPORT_KINDS:
        raise ValueError("Unknown report type")
    filters = json.dumps(filter_values(kind, obj["filters"])) if "filters" in obj else None
    agent=obj.get("agent") if kind=="processing-summary" else None
    if agent is not None and (not isinstance(agent,str) or len(agent)>255 or any(ord(c)<32 for c in agent)):
        raise ValueError("Invalid processing agent")
    agent=agent or None
    timing = obj.get("timing", "utc")
    if timing not in ("server", "utc"):
        raise ValueError("Choose a report delivery time")
    default_direction = "input" if kind in ("codecs", "languages") and timing == "server" else "both"
    direction = obj.get("direction", default_direction)
    if direction not in ("input","output","both"):
        raise ValueError("Invalid media direction")
    addresses = recipient_addresses(obj)
    recipient = addresses[0]
    recipients = json.dumps(addresses) if len(addresses) > 1 else None
    freq,day=obj["frequency"],obj["day"]
    if freq not in ("daily","weekly","monthly") or type(day) is not int or not 1<=day<={"daily":1,"weekly":7,"monthly":31}[freq]:
        raise ValueError("Invalid report schedule")
    hour, minute = 1, 0
    start=time.time()
    if timing == "server":
        due = next_calendar_check(datetime.fromtimestamp(start), freq, day)
    else:
        clock = obj.get("time")
        if not isinstance(clock, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
            raise ValueError("Enter a UTC time")
        hour,minute=map(int,clock.split(":"))
        due=next_due(start,freq,day,hour,minute)
    if "id" in obj:
        updated = con.execute("""UPDATE report_schedules SET name=COALESCE(?,name),recipient=?,recipients=?,
                filters=CASE WHEN report_type=? THEN COALESCE(?,filters) ELSE ? END,
                report_type=?,direction=?,agent=?,enabled=COALESCE(?,enabled),
                due=CASE WHEN frequency=? AND day=? AND hour=? AND minute=? AND timing=? THEN due ELSE ? END,
                frequency=?,day=?,hour=?,minute=?,timing=? WHERE id=?""",
                (name,recipient,recipients,kind,filters,filters,kind,direction,agent,enabled,
                 freq,day,hour,minute,timing,due,freq,day,hour,minute,timing,obj["id"]))
        if not updated.rowcount and not con.execute(
                "SELECT 1 FROM report_schedules WHERE id=?", (obj["id"],)).fetchone():
            raise ValueError("Report schedule no longer exists")
        return
    con.execute("""INSERT INTO report_schedules(name,recipient,recipients,enabled,frequency,day,hour,minute,since,
                   due,report_type,direction,agent,filters,timing,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'Scheduled')""",
                (name,recipient,recipients,enabled is not False,freq,day,hour,minute,start,due,kind,direction,agent,filters,
                 timing))


def report_agent_name(name):
    return "Internal Agent" if not name or name in ("Local", "HellfilesServer") else name


def calendar_agent_name(name):
    return "Internal Agent" if name == "HellfilesServer" else name or ""


def processing_trend_data(con, period, bounds, since, due, *, by_agent=False, rows=None, precise=False,
                          period_id=None, hourly_buckets=False, agent_label=report_agent_name):
    def local_day(value):
        stamp = datetime.fromtimestamp(value, timezone.utc)
        try:
            return stamp.astimezone().date()
        except (OverflowError, ValueError, OSError):
            return stamp.date()

    # Calendar presets and custom ranges send an exclusive upper bound.
    picker_range = period_id in REPORT_PERIODS_WITH_INCLUSIVE_CUTOFF
    utc_axis = picker_range or period_id == "rolling"
    last_second = due - 1 if picker_range else due
    hourly = utc_axis and last_second - since <= 86_400
    if utc_axis:
        opening, closing = (datetime.fromtimestamp(value, timezone.utc) for value in (since, last_second))
        first, last = (opening, closing) if hourly else (opening.date(), closing.date())
    else:
        first, last = local_day(since), local_day(last_second)
    series = {}
    if precise:
        from public_files import TICKS_PER_SECOND, date_ticks

    if rows is None:
        clock_columns = ",started,reported_finished" if precise else ""
        rows = con.execute(period + f"""SELECT started_epoch,NULL,input_bytes,seconds{clock_columns} FROM period
            WHERE started_epoch IS NOT NULL ORDER BY started_epoch,id""", bounds)
    for started, agent, size, seconds, *exact_times in rows:
        if started is None:
            continue
        wall_clock = datetime.fromtimestamp(started, timezone.utc).astimezone()
        label = agent_label(agent) if by_agent else "All agents"
        if utc_axis:
            series.setdefault(label, {})
        if hourly:
            # The chart axis uses UTC bounds and the report buckets use the server clock.
            day = wall_clock.replace(hour=wall_clock.hour if hourly_buckets else 0, minute=0,
                                     second=0, microsecond=0, tzinfo=timezone.utc)
            if (day - first).total_seconds() % 3600:
                continue
        else:
            day = wall_clock.date()
        if first <= day <= last:
            if precise and seconds is not None:
                began, ended = exact_times
                elapsed = max(0, date_ticks(ended) - date_ticks(began))
                seconds = elapsed // TICKS_PER_SECOND
            days = series.setdefault(label, {})
            count, total, elapsed = days.get(day, (0, 0, 0))
            days[day] = count + 1, total + (size or 0), elapsed + (seconds or 0)
    return first, last, series


def completed_report_period(con, since, due, filters, *, include_agent=False, agent=None, period_id=None,
                            include_attempt=False, signed_sizes=False):
    selection, parameters = reporting.file_filter(con, filters)
    finish, bounds = reporting.report_time_window(con, since, due, period_id)
    agent_column = ",r.agent" if include_agent else ""
    attempt = "r.attempt" if include_attempt else "NULL"
    input_size = "COALESCE(r.input_bytes,-1)" if signed_sizes else "r.input_bytes"
    output_size = "COALESCE(r.output_bytes,-1)" if signed_sizes else "r.output_bytes"
    started, reported_finished = "r.started", "r.finished"
    started_epoch = "unixepoch(r.started)"
    elapsed = "unixepoch(r.finished)-unixepoch(r.started)"
    if period_id == SERVER_CALENDAR_PERIOD:
        if oracle_started := reporting.oracle_mysql_calendar_clock(con, "r.started"):
            oracle_finished = reporting.oracle_mysql_calendar_clock(con, "r.finished")
            started, reported_finished = f"CAST({oracle_started} AS CHAR)", f"CAST({oracle_finished} AS CHAR)"
            started_epoch = f"FLOOR(UNIX_TIMESTAMP({oracle_started}))"
            elapsed = f"TIMESTAMPDIFF(SECOND,{oracle_started},{oracle_finished})"
    # The transfer order uses the stored finishing timestamp as its key.
    period = f"""WITH period AS (
        SELECT j.id,j.rowid AS file_order,j.name,{input_size} AS input_bytes,{output_size} AS output_bytes,
               {started} AS started,{started_epoch} AS started_epoch,
               {attempt} AS attempt,r.finished,{reported_finished} AS reported_finished,
               {input_size}-{output_size} AS saved,
               CASE WHEN {started}<={reported_finished} THEN {elapsed} END AS seconds{agent_column}
        FROM jobs j JOIN report_jobs r ON j.id=r.job
        WHERE j.status='Complete' AND {finish}"""
    if agent:
        period += " AND r.agent=?"
    period += selection + ") "
    bounds = (*bounds, *((agent,) if agent else ()), *parameters)
    return period, bounds


def processing_breakdown_rows(con, period, bounds, ranks, by_agent, by_library, *, precise=False,
                              calendar_labels=False):
    agent = "p.agent" if by_agent else "NULL"
    library = "l.uid" if by_library else "NULL"
    clock = ",p.started,p.reported_finished" if precise else ""
    join = "LEFT JOIN report_library l ON l.job=p.id" if by_library else ""
    if by_library and calendar_labels:
        library = "COALESCE(json_extract(h.document,'$.libraryName'),l.name,'')"
        join += " LEFT JOIN native_job_history h ON h.job=p.id"
    rows = con.execute(period + f"""SELECT p.id,p.attempt,p.finished,p.started_epoch,{agent},
            p.input_bytes,p.seconds{clock},{library} FROM period p {join} ORDER BY p.file_order""", bounds).fetchall()
    if not ranks:
        return rows
    return report_transfer_order.apply_positions(rows, lambda row: ranks.get(row[:3]))


def preview_file_size(value):
    if value is None:
        return "Unknown"
    units = ("B", "KB", "MB", "GB", "TB")
    scaled = float(value)
    unit = 0
    while abs(scaled) >= 1000 and unit < len(units) - 1:
        scaled /= 1000
        unit += 1
    return f"{scaled:.2f} {units[unit]}"


def preview_duration(ticks):
    from public_files import TICKS_PER_SECOND

    for seconds, name in ((604800, "week"), (86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
        if amount := ticks // (seconds * TICKS_PER_SECOND):
            return f"{amount} {name}" + ("s" if amount != 1 else "")
    amount = ticks // (TICKS_PER_SECOND // 1000)
    return f"{amount} millisecond" + ("s" if amount != 1 else "")


def preview_processing_rankings(con, period, bounds, positions):
    from public_files import date_ticks

    rows = con.execute(period + """SELECT p.id,p.attempt,p.finished,p.name,p.started,p.reported_finished,p.seconds,
        p.input_bytes,p.output_bytes
        FROM period p ORDER BY p.file_order""", bounds)
    if positions:
        rows = report_transfer_order.apply_positions(rows, lambda row: positions.get(row[:3]))
    largest, savings, slowest = [], [], []
    count = total = longest = 0
    shortest = None

    def retain(ranked, value, position, name):
        entry = (value, -position, name)
        if len(ranked) < 6:
            heappush(ranked, entry)
        else:
            heappushpop(ranked, entry)

    for index, (_, _, _, name, started, finished, seconds, original, final) in enumerate(rows):
        retain(largest, original, index, name)
        if original >= final:
            retain(savings, original - final, index, name)
        if seconds is not None:
            ticks = max(0, date_ticks(finished) - date_ticks(started))
            count += 1
            total += ticks
            shortest = ticks if shortest is None else min(shortest, ticks)
            longest = max(longest, ticks)
            retain(slowest, ticks, index, name)

    ranked = [(title, [(name, value) for value, _, name in sorted(heap, reverse=True)], formatter)
              for title, heap, formatter in (("Largest inputs", largest, preview_file_size),
                                             ("Top storage savings", savings, preview_file_size),
                                             ("Longest runs", slowest, preview_duration))]
    return (count, total, shortest, total // count if count else 0, longest), ranked


def processing_summary(con, since, due, charts=None, agent=None, *, filters=None, show_no_data=False, period_id=None):
    breakdown = (filters or {}).get("breakdown", ())
    by_agent = "agents" in breakdown
    by_library = "libraries" in breakdown
    ranks = (report_transfer_order.processing_positions(con, since, due, period_id,
                                                        (filters or {}).get("libraries", ()))
             if by_agent or by_library or show_no_data else {})
    period, bounds = completed_report_period(con, since, due, filters, include_agent=by_agent, agent=agent,
                                             period_id=period_id, signed_sizes=show_no_data,
                                             include_attempt=bool(ranks) and not isinstance(con, sqlite3.Connection))
    stats = con.execute(period + """SELECT count(*),sum(input_bytes),avg(input_bytes),
        sum(saved),count(seconds),sum(seconds),min(seconds),avg(seconds),max(seconds) FROM period""", bounds).fetchone()
    if show_no_data and not stats[0]:
        return NO_MATCHING_DATA
    finish, failed_bounds = reporting.report_time_window(con, since, due, period_id)
    failed, = con.execute(f"""SELECT count(*) FROM jobs j JOIN report_jobs r ON j.id=r.job
        WHERE j.status='Failed' AND {finish}""", failed_bounds).fetchone()

    def stamp(value):
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    def measure(value):
        return "Unknown" if value is None else f"{value:,.2f}".rstrip("0").rstrip(".")

    lines = [f"Processing summary for {stamp(since)} to {stamp(due)}", "", f"Files processed: {stats[0]}", f"Failed: {failed}"]
    if show_no_data:
        lines.extend([f"Bytes processed: {preview_file_size(stats[1])}", f"Average size: {preview_file_size(stats[2])}",
                      f"Storage saved: {preview_file_size(stats[3])}"])
    else:
        lines.extend([f"Measured input bytes: {measure(stats[1])}", f"Average input bytes: {measure(stats[2])}",
                      f"Net bytes saved on measured completions: {measure(stats[3])}"])
    if agent:
        lines.insert(1, f"Agent: {agent}")
    if show_no_data:
        (count, total, shortest, average, longest), ranked = preview_processing_rankings(con, period, bounds, ranks)
        if count:
            lines.extend(["", f"Processing time across {count} timed files", f"Total: {preview_duration(total)}   "
                          f"Shortest: {preview_duration(shortest)}   Average: {preview_duration(average)}   "
                          f"Longest: {preview_duration(longest)}"])
    elif stats[4]:
        lines.extend(["", f"Processing time across {stats[4]} timed files (seconds)",
                      f"Total: {measure(stats[5])}   Shortest: {measure(stats[6])}   "
                      f"Average: {measure(stats[7])}   Longest: {measure(stats[8])}"])
    ordered = (processing_breakdown_rows(con, period, bounds, ranks, by_agent, by_library, precise=show_no_data)
               if by_agent or by_library else None)
    first, last, series = processing_trend_data(con, period, bounds, since, due, by_agent=by_agent,
                                               rows=None if ordered is None else (row[3:-1] for row in ordered),
                                               precise=show_no_data, period_id=period_id, hourly_buckets=True)
    if series:
        hourly = isinstance(first, datetime)
        lines.extend(["", "Hourly totals" if hourly else "Daily totals (server local time)",
                      "Date | Agent | Files | Original bytes | Processing seconds"])
        for label, points in series.items():
            lines.extend(f"{day} | {label} | {count} | {measure(size)} | {measure(seconds)}"
                         for day, (count, size, seconds) in sorted(points.items()))
        if charts is not None:
            charts.extend(report_charts.processing_trends(series, first, last, complete_days=period_id == "custom"))
    if stats[0]:
        if by_library:
            groups = con.execute(period + """SELECT l.uid,coalesce(max(l.name), l.uid, 'Manually Added'),
                count(*),sum(p.input_bytes) FROM period p LEFT JOIN report_library l ON l.job=p.id
                GROUP BY l.uid""", bounds)
            counts = {uid: (name, count, size) for uid, name, count, size in groups}
            libraries = [counts[uid] for uid in dict.fromkeys(row[-1] for row in ordered)]
        else:
            libraries = [("All Libraries", stats[0], stats[1])]
        lines.extend(["", "Library distribution", "Library | Files processed | Original bytes"])
        lines.extend(f"{name} | {count} | {measure(size)}"
                     for name, count, size in sorted(libraries, key=lambda row: row[1], reverse=True))
        if charts is not None:
            charts.extend(report_charts.library_distribution(libraries))
    if not show_no_data:
        ranked = []
        for title, column, condition in (
            ("Largest inputs (bytes)", "input_bytes", "input_bytes IS NOT NULL"),
            ("Top storage savings (bytes)", "saved", "saved>0"),
            ("Longest runs (seconds)", "seconds", "seconds IS NOT NULL"),
        ):
            rows = con.execute(period + f"SELECT name,{column} FROM period WHERE {condition} "
                               f"ORDER BY {column} DESC,name,id LIMIT 6", bounds).fetchall()
            ranked.append((title, rows, measure))
    for title, rows, formatter in ranked:
        if rows:
            lines.extend(["", title])
            lines.extend(f"{name} — {formatter(amount)}" for name, amount in rows)
    return "\n".join(lines)


def scheduled_processing_summary(con, since, until, filters, *, agent=None):
    subject = "Hellfiles processing summary"
    filters = filters or {}
    by_agent = bool(filters.get("agents")) or "agents" in filters.get("breakdown", ())
    by_library = bool(filters.get("libraries")) or "libraries" in filters.get("breakdown", ())
    ranks = report_transfer_order.processing_positions(con, since, until, SERVER_CALENDAR_PERIOD,
                                                       filters.get("libraries", ()))
    period, bounds = completed_report_period(
        con, since, until, filters, include_agent=by_agent, agent=agent, signed_sizes=True,
        period_id=SERVER_CALENDAR_PERIOD,
        include_attempt=bool(ranks) and not isinstance(con, sqlite3.Connection),
    )
    count, size, average, saved = con.execute(period + """SELECT count(*),sum(input_bytes),avg(input_bytes),
        sum(saved) FROM period""", bounds).fetchone()
    if not count:
        return subject, "", [], None

    finish, failed_bounds = reporting.report_time_window(con, since, until, SERVER_CALENDAR_PERIOD)
    failed, = con.execute(f"""SELECT count(*) FROM jobs j JOIN report_jobs r ON j.id=r.job
        WHERE j.status='Failed' AND {finish}""", failed_bounds).fetchone()
    (timed, total, shortest, average_time, longest), rankings = preview_processing_rankings(con, period, bounds, ranks)
    metrics = [
        ("period", "Period", library_savings_period(since, until, None)),
        ("files", "Total Files", culture_number(count)),
        ("least", "Failed Files", culture_number(failed)),
    ]
    section_metrics = {
        "Biggest Savings": [
            ("storage", "Bytes Processed", preview_file_size(size)),
            ("average", "Average Size", preview_file_size(average)),
            ("top", "Storage Sized", preview_file_size(saved)),
        ],
    }
    if timed:
        section_metrics["Longest Running"] = [
            ("period", "Processing Time", preview_duration(total)),
            ("time-shortest", "Shortest Time", preview_duration(shortest)),
            ("time-average", "Average Time", preview_duration(average_time)),
            ("time-longest", "Longest Time", preview_duration(longest)),
        ]
    sections = [(caption, ("Name", column), [(name, formatter(value)) for name, value in rows])
                for (caption, column), (_, rows, formatter) in zip(
                    (("Largest Files", "Size"), ("Biggest Savings", "Savings"), ("Longest Running", "Time")),
                    rankings, strict=True)]

    ordered = (processing_breakdown_rows(con, period, bounds, ranks, by_agent, by_library, precise=True,
                                         calendar_labels=True)
               if by_agent or by_library else None)
    first, last, series = processing_trend_data(con, period, bounds, since, until, by_agent=by_agent,
                                               rows=None if ordered is None else (row[3:-1] for row in ordered),
                                               precise=True, period_id="rolling", hourly_buckets=True,
                                               agent_label=calendar_agent_name)
    trends = report_charts.processing_trends(series, first, last) if series else []
    if by_library:
        library_counts = Counter()
        library_sizes = Counter()
        for _, _, _, _, _, size, _, _, _, library in ordered:
            library_counts[library] += 1
            library_sizes[library] += size
        libraries = [(name, total, library_sizes[name]) for name, total in library_counts.items()]
    else:
        libraries = [("All Libraries", count, size)]
    charts = trends + report_charts.library_distribution(libraries, titles=("Libraries", "Library Size"))
    chart_sections = []
    for (caption, _, _), chart in zip(sections, trends):
        unit = chart.plot["unit"]
        if unit in ("count", "seconds") and not any(any(line["values"]) for line in chart.plot["series"]):
            # Empty file-count and time plots share one related image.
            unit = None
        chart_sections.append((caption, unit))
    summary = "\n".join(f"{label}: {value}" for _, label, value in metrics)
    return subject, summary, charts, {"summary": summary, "metrics": metrics, "sections": sections,
                                     "section_metrics": section_metrics, "chart_sections": chart_sections}


def library_savings_period(since, due, period_id):
    if period_id in REPORT_PERIODS_WITH_INCLUSIVE_CUTOFF:
        due -= 1
    start, end = (datetime.fromtimestamp(value, timezone.utc) for value in (since, due))
    if start.year < 2000 and end.year > datetime.now().year + 10:
        return "All Time"

    def local_day(value):
        try:
            return value.astimezone().date()
        except (OverflowError, ValueError):
            return value.date()

    return f"{culture_day_month(local_day(start))} - {culture_day_month(local_day(end))}"


def library_savings_rows(con, since, due, filters, period_id):
    from libraries import MANUAL_LIBRARY_UID

    selection, parameters = reporting.file_filter(con, filters)
    finish, bounds = reporting.report_time_window(con, since, due, period_id)
    return con.execute(f"""WITH completed AS (
        SELECT coalesce(l.uid, ?) AS library, l.name, r.input_bytes, r.output_bytes
        FROM jobs j JOIN report_jobs r ON r.job=j.id LEFT JOIN report_library l ON l.job=j.id
        WHERE j.status='Complete' AND {finish}{selection}
    ) SELECT library, max(name), count(*), count(input_bytes-output_bytes),
        sum(input_bytes-output_bytes),
        sum(CASE WHEN output_bytes IS NOT NULL THEN input_bytes END)
        FROM completed GROUP BY library
    """, (MANUAL_LIBRARY_UID, *bounds, *parameters)).fetchall()


def library_savings(con, since, due, *, filters=None, show_no_data=False, period_id=None):
    from libraries import MANUAL_LIBRARY_UID

    rows = library_savings_rows(con, since, due, filters, period_id)
    if show_no_data and not rows:
        return NO_MATCHING_DATA
    saved_values = [saved for _, _, _, _, saved, _ in rows if saved is not None]
    total = culture_number(sum(saved_values)) if saved_values else "Unknown"
    watched = culture_number(sum(row[2] for row in rows if row[0] != MANUAL_LIBRARY_UID))
    complete = culture_number(sum(row[2] for row in rows))
    lines = [f"Library savings for {library_savings_period(since, due, period_id)}", "",
             f"Files processed in libraries: {watched}", f"Total files processed: {complete}",
             f"Net bytes saved on measured completions: {total}"]
    entries = sorted(
        (("Manually Added" if uid == MANUAL_LIBRARY_UID else name or uid, uid, count, samples, saved, original)
         for uid, name, count, samples, saved, original in rows),
        key=lambda row: (culture_sort_key(invariant_lower(row[0])), row[1]),
    )
    for title, _, count, samples, saved, original in entries:
        amount, percent = "Unknown", "Unknown"
        if samples:
            amount = culture_number(saved)
            fraction = Decimal(saved) / Decimal(original) if original else Decimal(0)
            percent = culture_number(fraction, percent=True)
        lines.extend(["", title, f"Processed: {culture_number(count)}   Measured completions: {culture_number(samples)}   Net bytes saved: {amount}",
                      f"Storage saved: {percent}"])
    return "\n".join(lines)


def scheduled_library_savings(con, since, until, filters):
    from libraries import MANUAL_LIBRARY_UID

    subject = "Hellfiles library savings"
    rows = library_savings_rows(con, since, until, filters, SERVER_CALENDAR_PERIOD)
    if not rows:
        return subject, "", [], None

    total = sum(row[4] or 0 for row in rows)
    label = "Total Savings" if total >= 0 else "Total Loss"
    metrics = [
        ("period", "Period", library_savings_period(since, until, None)),
        ("files", "Total Files", culture_number(sum(row[2] for row in rows))),
        ("storage", label, preview_file_size(abs(total))),
    ]
    groups = []
    ordered = sorted(rows, key=lambda row: (row[0] != MANUAL_LIBRARY_UID,
                                             culture_sort_key(invariant_lower(row[1] or "")), row[0]))
    for uid, name, count, _, saved, original in ordered:
        manual = uid == MANUAL_LIBRARY_UID
        caption = "Manually Added" if manual else name or uid
        magnitude, unit = preview_file_size(abs(saved or 0)).split()
        size = f"{magnitude.rstrip('0').rstrip('.')} {unit}"
        ratio = Decimal(saved or 0) / Decimal(original) if original else Decimal(0)
        groups.append((caption, [
            ("manual" if manual else "library", "Total Files", culture_number(count)),
            (None, "Storage Saved", size),
            (None, "Savings percentage", culture_number(ratio, percent=True)),
        ]))
    summary = "\n".join(f"{label}: {value}" for _, label, value in metrics)
    return subject, summary, [], {"summary": summary, "metrics": metrics, "groups": groups}


def optimization_filter(con, filters):
    selection, parameters = reporting.file_filter(con, filters)
    resolutions = (filters or {}).get("resolutions")
    if not resolutions:
        return selection, parameters
    width = "CAST(json_extract(r.optimization,'$.width') AS INTEGER)"
    height = "CAST(json_extract(r.optimization,'$.height') AS INTEGER)"
    longer = f"(CASE WHEN {width} >= {height} THEN {width} ELSE {height} END)"
    fallback = "CASE " + " ".join(f"WHEN {longer} BETWEEN {low} AND {high} THEN '{label.casefold()}'"
                                 for low,high,label in NAMED_VIDEO_RESOLUTIONS) + " ELSE '' END"
    slots = ",".join("?" for _ in resolutions)
    resolution = f"LOWER(COALESCE(json_extract(r.optimization,'$.Resolution'),{fallback}))"
    return selection + f" AND {resolution} IN ({slots})", (*parameters,*resolutions)


def files_processed(con, since, due, charts, *, filters=None, period_id=None):
    period, bounds = completed_report_period(con, since, due, filters, include_agent=True, period_id=period_id)
    count, size, seconds = con.execute(period + "SELECT count(*),sum(input_bytes),sum(seconds) FROM period", bounds).fetchone()
    start, end = (datetime.fromtimestamp(value, timezone.utc) for value in (since, due))

    def measure(value):
        return "Unknown" if value is None else f"{value:,.2f}".rstrip("0").rstrip(".")

    summary = [f"Files processed from {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC",
               f"Files processed: {count}", f"Measured original bytes: {measure(size)}",
               f"Processing minutes: {measure(seconds / 60 if seconds is not None else None)}"]
    if not count:
        return "\n".join(summary), None

    first, last, trends = processing_trend_data(con, period, bounds, since, due, period_id=period_id)
    if "All agents" in trends:
        points = trends["All agents"]
        charts.extend(report_charts.processing_trends(trends, first, last, complete_days=period_id == "custom"))
        hourly = isinstance(first, datetime)
        summary.extend(["", "Hourly totals" if hourly else "Daily totals (server local time)",
                        "Date | Files | Original bytes | Processing seconds"])
        summary.extend(f"{day} | {n} | {measure(size)} | {measure(sec)}" for day, (n,size,sec) in sorted(points.items()))

    agents = Counter()
    for agent_name, processed in con.execute(period + "SELECT agent,count(*) FROM period GROUP BY agent", bounds):
        agents[report_agent_name(agent_name)] += processed
    agent_rows = [(name, str(total)) for name, total in sorted(agents.items(), key=lambda item: (-item[1], item[0].casefold()))]
    sections = [("Files by agent", ("Agent", "Files"), agent_rows)]
    for title, column, heading, divisor in (("Largest files", "input_bytes", "Original bytes", 1),
                                             ("Longest runs", "seconds", "Processing minutes", 60)):
        top = con.execute(period + f"""SELECT name,agent,{column} FROM period
            WHERE {column} IS NOT NULL ORDER BY {column} DESC,id LIMIT 6""", bounds).fetchall()
        rows = [(name, report_agent_name(agent_name), measure(amount if divisor == 1 else amount / divisor))
                for name,agent_name,amount in top]
        if rows:
            sections.append((title, ("File", "Agent", heading), rows))
    fallback = summary.copy()
    for title, headings, rows in sections:
        fallback.extend(["", title, " | ".join(headings)])
        fallback.extend(" | ".join(row) for row in rows)
    return "\n".join(fallback), {"summary":"\n".join(summary), "sections":sections}


def calendar_processing_duration(seconds):
    visible = []
    remaining = abs(seconds)
    for unit, width in (("week", 604800), ("day", 86400), ("hour", 3600), ("minute", 60), ("second", 1)):
        count, remaining = divmod(remaining, width)
        if count:
            visible.append(f"{count} {unit}" + ("s" if count != 1 else ""))
            if len(visible) == 2:
                break
    return ", ".join(visible) or "0 milliseconds"


def scheduled_files_processed(con, since, until, filters):
    from public_files import TICKS_PER_SECOND, date_ticks

    subject = "Hellfiles files processed"
    external = not isinstance(con, sqlite3.Connection)
    period, bounds = completed_report_period(con, since, until, filters, include_agent=True,
                                             period_id=SERVER_CALENDAR_PERIOD,
                                             include_attempt=external, signed_sizes=True)
    rows = con.execute(period + """SELECT id,attempt,finished,name,agent,started,input_bytes,started_epoch,reported_finished
        FROM period ORDER BY file_order""", bounds).fetchall()
    if not rows:
        return subject, "", [], None

    positions = report_transfer_order.processing_positions(con, since, until, SERVER_CALENDAR_PERIOD,
                                                           (filters or {}).get("libraries", ()))
    if positions:
        rows = report_transfer_order.apply_positions(rows, lambda row: positions.get(row[:3]))
    agents = Counter()
    points, ranked = [], []
    for _, _, _, name, agent, started, size, start_epoch, ended in rows:
        seconds = int((date_ticks(ended) - date_ticks(started)) / TICKS_PER_SECOND) if started else 0
        builtin = agent in ("HellfilesServer", "Local")
        agents[agent or ""] += 1
        ranked.append((name, "Internal Agent" if builtin else agent or "", size))
        points.append((start_epoch, None, size, seconds))

    # The licensed mail uses the same UTC axis as rolling date charts.
    # Its samples are grouped into local-day buckets before plotting.
    first, last, trends = processing_trend_data(con, period, bounds, since, until, rows=points, period_id="rolling")
    charts = report_charts.processing_trends(trends, first, last) if trends else []
    metrics = [
        ("period", "Period", library_savings_period(since, until, None)),
        ("files", "Total Files", culture_number(len(rows))),
        ("storage", "Total Size", preview_file_size(sum(row[2] for row in ranked))),
        ("period", "Total Time", calendar_processing_duration(sum(row[3] for row in points))),
    ]
    most = [("Internal Processing Agent" if name in ("HellfilesServer", "Local") else name, culture_number(count))
            for name, count in agents.most_common(6)]
    largest = [(name, agent, preview_file_size(size))
               for name, agent, size in sorted(ranked, key=lambda row: -row[2])[:6]]
    sections = [("Most Files", ("Agent", "Count"), most),
                ("Top Savings", ("Name", "Agent", "Size"), largest),
                ("Longest Time Taken", ("Name", "Agent", "Size"), largest)]
    summary = "\n".join(f"{label}: {value}" for _, label, value in metrics)
    chart_sections = []
    for (caption, _, _), chart in zip(sections, charts):
        unit = chart.plot["unit"]
        if unit != "bytes" and not any(any(series["values"]) for series in chart.plot["series"]):
            # A blank count plot and a blank time plot share the same image.
            unit = None
        chart_sections.append((caption, unit))
    return subject, summary, charts, {"summary": summary, "metrics": metrics, "sections": sections,
                                     "chart_sections": chart_sections}


def optimized_files_overview(con,since,due,charts=None,*,filters=None,period_id=None):
    selection, parameters = optimization_filter(con, filters)
    finish, bounds = reporting.report_time_window(con, since, due, period_id, inclusive_end=False)
    period=f"""WITH period AS (
        SELECT j.name,r.agent,date(r.finished) AS day,r.input_bytes,
        CASE WHEN r.finished>=r.started THEN (unixepoch(r.finished)-unixepoch(r.started))/60.0 END AS minutes
        FROM jobs j JOIN report_jobs r ON r.job=j.id WHERE j.status='Complete' AND r.optimization IS NOT NULL
        AND {finish}{selection}) """
    bounds=(*bounds,*parameters)
    def measure(value):
        return "Unknown" if value is None else f"{value:,.2f}".rstrip("0").rstrip(".")
    count,size,minutes=con.execute(period+"SELECT count(*),sum(input_bytes),sum(minutes) FROM period",bounds).fetchone()
    start,end=(datetime.fromtimestamp(t,timezone.utc) for t in (since,due))
    lines=[f"Optimized files from {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC",
           f"Files processed: {count}",f"Measured original bytes: {measure(size)}",f"Processing minutes: {measure(minutes)}"]
    if not count:
        return "\n".join(lines)
    lines.extend(["","Files by agent"])
    agents=con.execute(period+"SELECT agent,count(*) FROM period GROUP BY agent ORDER BY count(*) DESC,agent",bounds)
    lines.extend(f"{agent or 'Unknown agent'}: {n}" for agent,n in agents)
    daily=con.execute(period+"SELECT day,count(*),sum(input_bytes),sum(minutes) FROM period GROUP BY day ORDER BY day",bounds).fetchall()
    if charts is not None:
        charts.extend(report_charts.daily_charts(daily))
    lines.extend(["","Daily totals (UTC)","Date | Files | Original bytes | Processing minutes"])
    lines.extend(f"{day} | {n} | {measure(b)} | {measure(m)}" for day,n,b,m in daily)
    for title,column in (("Largest files (original bytes)","input_bytes"),("Longest runs (minutes)","minutes")):
        top=con.execute(period+f"SELECT name,{column} FROM period WHERE {column} IS NOT NULL ORDER BY {column} DESC,name LIMIT 10",bounds).fetchall()
        if top:
            lines.extend(["",title])
            lines.extend(f"{name}: {measure(value)}" for name,value in top)
    return "\n".join(lines)


def optimization_minutes(sample):
    seconds = sample.get("elapsed_seconds")
    if isinstance(seconds,(int,float)):
        return seconds/60
    duration = sample.get("Time")
    if type(duration) is int:
        return duration / 600_000_000
    if not isinstance(duration, str):
        return None
    matched = re.fullmatch(r"(-)?(?:(\d+)\.)?(\d{2}):(\d{2}):(\d{2}(?:\.\d+)?)", duration)
    if not matched:
        return None
    negative, days, hours, minutes, seconds = matched.groups()
    value = int(days or 0) * 1440 + int(hours) * 60 + int(minutes) + float(seconds) / 60
    return -value if negative else value


OPTIMIZATION_DISTRIBUTIONS = {
    "Encoding value": (10, 1),
    "VMAF": (2, 1),
    "Evaluations": (1, 0),
    "Optimization minutes": (1, 0),
    "Estimated size (%)": (1, 0),
}

OPTIMIZATION_RANK_FIELDS = (*OPTIMIZATION_DISTRIBUTIONS, "Final size (%)")


def optimization_distribution(label, values):
    scale, decimals = OPTIMIZATION_DISTRIBUTIONS[label]
    if label == "VMAF":
        groups = Counter(int((Decimal(str(value)) * scale).to_integral_value(rounding=ROUND_HALF_UP)) for value in values)
    else:
        groups = Counter(round(value * scale) for value in values)
    return {f"{bucket / scale:.{decimals}f}": groups[bucket] for bucket in sorted(groups)}


def optimization_rows(con, since, due, filters, period_id, *, detailed=False, display_names=False):
    selection, parameters = optimization_filter(con, filters)
    finish, bounds = reporting.report_time_window(con, since, due, period_id, inclusive_end=False)
    transferred = report_transfer_order.positions(con, since, due, period_id)
    attempt = "r.attempt" if transferred else "NULL"
    name = "j.name"
    display_join = ""
    if display_names:
        name = "COALESCE(NULLIF(display.name,''),json_extract(h.document,'$.name'),j.name)"
        display_join = "LEFT JOIN file_display_names display ON display.job=j.id"
    order = "j.name COLLATE NOCASE,j.rowid" if detailed and not display_names else "j.rowid"
    rows = con.execute(f"""SELECT j.id,{name},r.agent,r.optimization,r.input_bytes,r.output_bytes,
            CASE WHEN r.finished>=r.started THEN (unixepoch(r.finished)-unixepoch(r.started))/60.0 END,
            CASE WHEN r.input_bytes>0 THEN 100.0*(r.input_bytes-r.output_bytes)/r.input_bytes END,
            CAST(json_extract(h.document,'$.optimizationSourcePosition') AS BIGINT),{attempt},r.finished
        FROM jobs j JOIN report_jobs r ON r.job=j.id LEFT JOIN native_job_history h ON h.job=j.id
        {display_join}
        WHERE j.status='Complete' AND r.optimization IS NOT NULL
        AND {finish}{selection} ORDER BY {order}""", (*bounds,*parameters))
    # Preserve the source order within equal names in details and within
    # ranking ties in the summary. Native rows keep their local positions.
    records = rows.fetchall()
    groups = {}
    placements = {}
    for row in records:
        job_id, source = row[0], row[-3]
        order = transferred.get((job_id, row[-2], row[-1]))
        if order is None and source is None:
            continue
        tied_name = row[1] if detailed else None
        if display_names and tied_name is not None:
            tied_name = invariant_lower(tied_name)
        group = tied_name, order is not None
        placements[job_id] = group
        groups.setdefault(group, []).append((source if order is None else order, row))
    imported = {group: iter(sorted(items, key=lambda item: item[0])) for group, items in groups.items()}
    return (next(imported[placements[row[0]]])[1] if row[0] in placements else row for row in records)


def optimization_report(con,since,due,kind,charts,*,filters=None,show_no_data=False,period_id=None,file_links=None):
    detailed = kind == "optimized-files"
    start,end=(datetime.fromtimestamp(t,timezone.utc) for t in (since,due))
    lines=[optimized_files_overview(con,since,due,charts,filters=filters,period_id=period_id) if detailed else
           f"Optimize summary from {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC"]
    rows = optimization_rows(con, since, due, filters, period_id, detailed=detailed)
    metrics = {}
    details = []
    detail_headings = {}
    count = 0
    for job_id,name,agent,raw,original_size,final_size,minutes,saved,_,_,_ in rows:
        count += 1
        sample=json.loads(raw)
        values={"Encoding value":sample.get("Quality",sample.get("quality")),
                "VMAF":sample.get("Vmaf",sample.get("vmaf")),
                "Evaluations":sample.get("Evaluations",sample.get("evaluations")),
                "Optimization minutes":optimization_minutes(sample),
                "Processing minutes":minutes,"Storage saved (%)":saved,
                "Estimated size (%)":sample.get("EstimatedSizePercent",sample.get("estimated_size_percent")),
                "Final size (%)":100*final_size/original_size if original_size and final_size is not None else None,
                "Bytes saved":original_size-final_size if original_size is not None and final_size is not None else None}
        if detailed:
            width, height = sample.get("width"), sample.get("height")
            dimensions = f"{width}×{height}" if type(width) is int and type(height) is int else ""
            resolution = sample.get("Resolution")
            if resolution is None and dimensions:
                resolution = named_video_resolution(width,height)
            encoder = sample.get("Encoder",sample.get("encoder"))
            if file_links is not None:
                detail_headings[len(details) + 1] = job_id
            details.extend(["", name, " · ".join(filter(None, (agent or "Unknown agent", encoder, resolution or dimensions)))])
            forced = sample.get("Forced", sample.get("forced"))
            if isinstance(forced, bool):
                details.append("Forced encode: " + ("Yes" if forced else "No"))
        for label,value in values.items():
            if isinstance(value,(int,float,Decimal)):
                metrics.setdefault(label, []).append((value, name, values, job_id))
            if detailed:
                details.append(f"{label}: {value:,.2f}" if isinstance(value, (int, float, Decimal)) else f"{label}: Unknown")
    if show_no_data and not count:
        return NO_MATCHING_DATA, None
    if count:
        times = metrics.get("Optimization minutes", [])
        savings = metrics.get("Bytes saved", [])
        average_time = f"{sum(value for value, _, _, _ in times) / len(times):,.2f}" if times else "Unknown"
        total_saved = f"{sum(value for value, _, _, _ in savings):,}" if savings else "Unknown"
        lines.extend(["", f"Optimized files: {count}", f"Average optimization minutes: {average_time}",
                      f"Net bytes saved: {total_saved}"])
    if detailed:
        if detail_headings:
            position = len("\n".join(lines)) + 1
            for index, line in enumerate(details):
                if index in detail_headings:
                    file_links.append({"start": position, "length": len(line), "id": detail_headings[index]})
                position += len(line) + 1
        lines.extend(details)
    if not metrics:
        lines.append("No measured optimized files during this period.")
    if detailed or not metrics:
        return "\n".join(lines), None

    summary = lines.copy()
    tables = []
    for label, entries in metrics.items():
        values = sorted(value for value, _, _, _ in entries)
        statistics = ["", label, f"Lowest: {values[0]:,.2f}   Highest: {values[-1]:,.2f}",
                      f"Average: {sum(values)/len(values):,.2f}   Median: {median(values):,.2f}"]
        if label in OPTIMIZATION_DISTRIBUTIONS:
            buckets = optimization_distribution(label, values)
            statistics.append("Distribution: " + ", ".join(f"{value} ({count})" for value, count in buckets.items()))
            charts.append(report_charts.optimization_bars(f"{label} distribution", buckets))
        summary.extend(statistics)
        lines.extend(statistics)

        limit = 6 if label in OPTIMIZATION_DISTRIBUTIONS else 10
        for title, reverse in (("Lowest", False), ("Highest", True)):
            ranked = sorted(entries, key=lambda entry: entry[0], reverse=reverse)[:limit]
            heading = f"{title} files by {label.lower()}"
            lines.append(heading)
            if label in OPTIMIZATION_DISTRIBUTIONS:
                fields = ("File", *OPTIMIZATION_RANK_FIELDS)
                rows = []
                for _, name, measurements, job_id in ranked:
                    if file_links is not None:
                        file_links.append({"section": len(tables), "row": len(rows), "id": job_id})
                    values = [measurements[field] for field in OPTIMIZATION_RANK_FIELDS]
                    rows.append((name, *(f"{value:,.2f}" if isinstance(value, (int, float, Decimal)) else "Unknown"
                                         for value in values)))
                tables.append((heading, fields, rows))
                lines.extend(" | ".join(row) for row in (fields, *rows))
            else:
                listing = [f"{name}: {value:,.2f}" for value, name, _, _ in ranked]
                lines.extend(listing)
                summary.extend([heading, *listing])
    return "\n".join(lines), {"summary": "\n".join(summary), "sections": tables}


OPTIMIZED_FILES_COLUMNS = (
    "Name", "Node", "Uid", "Forced", "Vmaf", "Encoder", "Quality", "Resolution",
    "Evaluations", "Savings", "Original Size", "Final Size", "EstimatedSizePercent",
    "FinalPercentage", "Time",
)


def optimization_time_ticks(sample):
    duration = sample.get("Time")
    if type(duration) is int:
        return duration
    if isinstance(duration, str):
        try:
            return duration_ticks(duration)
        except ValueError:
            pass
    seconds = sample.get("elapsed_seconds")
    return round(seconds * 10_000_000) if type(seconds) in (int, float) else 0


@dataclass(frozen=True)
class CalendarOptimizedFile:
    uid: str
    name: str
    agent: str
    original: int
    final: int
    forced: bool
    quality: float
    vmaf: float
    encoder: str
    resolution: str
    evaluations: int
    estimated_percent: float
    duration: int

    @property
    def saved(self):
        return self.original - self.final

def calendar_optimized_files(con, since, until, filters, *, details=False):
    from native_variables import Single

    files = optimization_rows(con, since, until, filters, SERVER_CALENDAR_PERIOD,
                              detailed=details, display_names=True)
    for uid, name, agent, raw, original, final, *_ in files:
        sample = json.loads(raw)
        resolution = sample.get("Resolution")
        width, height = sample.get("width"), sample.get("height")
        if resolution is None and type(width) is int and type(height) is int:
            resolution = named_video_resolution(width, height)
        yield CalendarOptimizedFile(
            uid, name, agent or "", original or 0, final or 0,
            sample.get("Forced", sample.get("forced")) is True,
            Single(sample.get("Quality", sample.get("quality")) or 0),
            Single(sample.get("Vmaf", sample.get("vmaf")) or 0),
            sample.get("Encoder", sample.get("encoder")) or "", resolution or "",
            sample.get("Evaluations", sample.get("evaluations")) or 0,
            Single(sample.get("EstimatedSizePercent", sample.get("estimated_size_percent")) or 0),
            optimization_time_ticks(sample),
        )


def optimization_overview_metrics(files, since, until):
    average_ticks = int(Decimal(sum(file.duration for file in files)) / len(files))
    return [
        ("period", "Period", library_savings_period(since, until, None)),
        ("files", "Total Files", culture_number(len(files))),
        ("period", "Average Time", preview_duration(average_ticks)),
        ("storage", "Total Savings", preview_file_size(sum(file.saved for file in files))),
    ]


def zero_source_ratio(final):
    if final:
        return "∞" if final > 0 else "-∞"
    return "NaN"


def scheduled_optimized_files(con, since, until, filters):
    from public_files import timespan

    subject = "Hellfiles optimized files"
    files = sorted(calendar_optimized_files(con, since, until, filters, details=True),
                   key=lambda record: culture_sort_key(invariant_lower(record.name)))
    if not files:
        return subject, "", [], None

    records = []
    for file in files:
        if file.original:
            percent = culture_number(Decimal(file.final) / Decimal(file.original), percent=True)
        else:
            percent = zero_source_ratio(file.final)
        records.append((
            file.name, file.agent, file.uid.replace("-", ""), str(file.forced),
            culture_number(float(file.vmaf), digits=3), file.encoder, culture_number(float(file.quality), digits=3),
            file.resolution, culture_number(file.evaluations),
            culture_number(file.saved), culture_number(file.original), culture_number(file.final),
            culture_number(float(file.estimated_percent), digits=3), percent, timespan(file.duration),
        ))
    metrics = optimization_overview_metrics(files, since, until)
    summary = "\n".join(f"{label}: {value}" for _, label, value in metrics)
    return subject, summary, [], {"summary": summary, "metrics": metrics,
                                  "sections": [("Files", OPTIMIZED_FILES_COLUMNS, records)]}


OPTIMIZATION_SUMMARY_GROUPS = (
    ("quality", "Compression Levels", "Compression", "Compression Values", True),
    ("vmaf", "VMAF Scores", "VMAF", "VMAF", True),
    ("evaluations", "Evaluations", "Evaluations", "Evaluations", False),
    ("duration", "Times", "Time", "Times", True),
    ("estimated_percent", "Percent of Original", "Percent", "Percent of Original", False),
)


def optimization_summary_time(ticks, *, whole_minutes=False):
    minutes, seconds = divmod(abs(int(ticks)) // 10_000_000, 60)
    if whole_minutes:
        minutes = -minutes if ticks < 0 else minutes
        seconds = -seconds if ticks < 0 else seconds
    else:
        minutes %= 60
    return f"{minutes}:{seconds:02d}"


def optimization_summary_metrics(values, label, has_icons):
    lowest, highest = values[0], values[-1]
    samples = (sum(values) / len(values), median(values), lowest, highest)
    if label == "Time":
        names = ("Average", "Median", "Shortest", "Longest")
        glyphs = ("period", "time-median", "time-shortest", "time-longest")
        formatted = [optimization_summary_time(value) for value in samples]
    else:
        names = ("Average", "Median", "Lowest", "Highest")
        glyphs = ("files", "average", "least", "top") if has_icons else (None,) * 4
        formatted = [culture_number(float(value), digits=int(value % 1 != 0), grouping=False) for value in samples]
    return [(glyph, f"{name} {label}", value) for glyph, name, value in zip(glyphs, names, formatted)]


def optimization_summary_row(file):
    quality = culture_number(float(file.quality), digits=1, grouping=False)
    vmaf = culture_number(float(file.vmaf), digits=1, grouping=False)
    estimated = culture_number(float(file.estimated_percent), digits=1, grouping=False)
    if file.original:
        final = culture_number(file.final / file.original * 100, digits=1, grouping=False)
    else:
        final = zero_source_ratio(file.final)
    return (file.name, f"{quality} / {vmaf} / {file.evaluations}", f"{estimated} % / {final} %",
            optimization_summary_time(file.duration, whole_minutes=True))


def optimization_summary_chart(field, label, values):
    if field == "quality":
        buckets = Counter(f"{value:.1f}" for value in values)
    elif field == "vmaf":
        buckets = optimization_distribution("VMAF", values)
    elif field == "duration":
        buckets = Counter(str(round(value / 600_000_000)) for value in values)
    else:
        buckets = Counter(str(round(value)) for value in values)
    return report_charts.optimization_bars(label, buckets)


def scheduled_optimize_summary(con, since, until, filters):
    subject = "Hellfiles optimize summary"
    files = list(calendar_optimized_files(con, since, until, filters))
    if not files:
        return subject, "", [], None

    metrics = optimization_overview_metrics(files, since, until)
    charts, chart_sections, sections, section_metrics = [], [], [], {}
    headers = ("Name", "Result", "Percent", "Time")
    for field, title, metric_name, table_name, has_icons in OPTIMIZATION_SUMMARY_GROUPS:
        order = attrgetter(field)
        lowest_caption, highest_caption = "Lowest " + table_name, "Highest " + table_name
        lowest = sorted(files, key=order)
        highest = sorted(files, key=order, reverse=True)
        values = [order(file) for file in lowest]
        section_metrics[lowest_caption] = optimization_summary_metrics(values, metric_name, has_icons)
        charts.append(optimization_summary_chart(field, title, values))
        chart_sections.append((lowest_caption, title))
        sections.extend((caption, headers, [optimization_summary_row(file) for file in ranked[:6]])
                        for caption, ranked in ((lowest_caption, lowest), (highest_caption, highest)))
    summary = "\n".join(f"{label}: {value}" for _, label, value in metrics)
    return subject, summary, charts, {"summary": summary, "metrics": metrics, "sections": sections,
                                      "section_metrics": section_metrics, "chart_sections": chart_sections}


FILE_REPORT_COLUMNS = ("Source file", "Agent", "Library", "Flow", "Original bytes", "Final bytes", "Final size (%)")
CALENDAR_FILE_COLUMNS = ("Name", "Node", "Library", "Flow", "Original Size", "Final Size", "Percentage")


def file_report_rows(con, since, due, filters, period_id, *, calendar=False):
    selection, parameters = reporting.file_filter(con, filters)
    library = "l.name"
    original, final = "r.input_bytes", "r.output_bytes"
    order = "filename COLLATE NOCASE,id"
    source_position = "NULL"
    if calendar:
        period_id = SERVER_CALENDAR_PERIOD
        library = "COALESCE(json_extract(h.document,'$.libraryName'),l.name)"
        original = """COALESCE(r.input_bytes,
            CAST(json_extract(h.document,'$.unmeasuredOriginalBytes') AS BIGINT),-1)"""
        final = """COALESCE(r.output_bytes,
            CAST(json_extract(h.document,'$.unmeasuredFinalBytes') AS BIGINT),-1)"""
        source_position = "COALESCE(CAST(json_extract(h.document,'$.processingSourcePosition') AS BIGINT),j.rowid)"
        order = "filename,source_position,id"
    finish, bounds = reporting.report_time_window(con, since, due, period_id)
    return con.execute(f"""WITH file_rows AS (
        SELECT j.id,{source_position} AS source_position,
               coalesce(json_extract(h.document,'$.name'),s.path,j.name) AS filename,
               j.flow,r.agent,{library} AS library,r.finished,{original} AS input_bytes,{final} AS output_bytes
        FROM jobs j JOIN report_jobs r ON r.job=j.id
        LEFT JOIN job_sources s ON s.job=j.id
        LEFT JOIN report_library l ON l.job=j.id
        LEFT JOIN native_job_history h ON h.job=j.id
        WHERE j.status='Complete' AND {finish}{selection}
    ) SELECT filename,flow,agent,library,finished,input_bytes,output_bytes
    FROM file_rows ORDER BY {order}""", (*bounds, *parameters))


def files_report(con, since, due, table_rows=None, *, filters=None, period_id=None):
    rows = file_report_rows(con, since, due, filters, period_id)
    start, end = (datetime.fromtimestamp(value, timezone.utc) for value in (since, due))
    lines = [f"Processed files from {start:%Y-%m-%d %H:%M} to {end:%Y-%m-%d %H:%M} UTC"]
    for name, flow, agent, library, finished, original, final in rows:
        agent_name = report_agent_name(agent)
        library_name = library or "Manually Added"
        original_text, final_text = (f"{size:,}" if size is not None else "Unknown" for size in (original, final))
        if original is None or final is None:
            percentage = "Unknown"
        elif original:
            percentage = f"{final / original * 100:.1f}%"
        else:
            percentage = "∞" if final else "NaN"
        if table_rows is not None:
            table_rows.append((name, agent_name, library_name, flow or "", original_text, final_text, percentage))
        lines.extend(["", name, " · ".join((agent_name, library_name, flow or "Unknown flow", f"{finished} UTC")),
                      f"Original bytes: {original_text}", f"Final bytes: {final_text}", f"Final size: {percentage}"])
    if len(lines) == 1:
        lines.append("No processed files during this period.")
    return "\n".join(lines)


def scheduled_files(con, since, until, filters):
    subject = "Hellfiles processed files"
    rows = []
    for name, flow, agent, library, _, original, final in file_report_rows(
        con, since, until, filters, None, calendar=True
    ):
        percentage = culture_number(Decimal(final) / Decimal(original), percent=True) if original else zero_source_ratio(final)
        rows.append((name, agent or "", library or "", flow or "",
                     culture_number(original), culture_number(final), percentage))
    return subject, "", [], ("Files", CALENDAR_FILE_COLUMNS, rows) if rows else None


STREAM_REPORT_METADATA_KEY = re.compile(r"(video|audio|subtitle)(?: [0-9]+)? (codec|language)", re.IGNORECASE)
CALENDAR_LANGUAGE_KEY = re.compile(r"(video|audio|subtitle)[\s\S]* language", re.IGNORECASE)


def stream_report_values(metadata, raw, field, *, calendar_languages=False):
    found = False
    pattern = CALENDAR_LANGUAGE_KEY if calendar_languages else STREAM_REPORT_METADATA_KEY
    for key, value in (metadata or {}).items():
        match = pattern.fullmatch(key)
        if match and (calendar_languages or match[2].lower() == field) and isinstance(value, str) and value.strip():
            found = True
            yield match[1].lower(), value.strip()
    if found or (calendar_languages and metadata is not None):
        return
    media = json.loads(raw) if raw else {}
    for stream in media.get("streams", ()):
        kind, value = stream.get("kind"), stream.get(field)
        if kind in ("video", "audio", "subtitle") and isinstance(value, str) and value and not stream.get("attached_picture"):
            yield kind, value


def stream_report_counts(con, since, due, field, selected_direction, filters, period_id, *, calendar_languages=False):
    from native_builder import LANGUAGE_NAMES, canon

    selection, parameters = reporting.file_filter(con, filters)
    finish, bounds = reporting.report_time_window(con, since, due, period_id)
    counts = {}
    ranks = report_transfer_order.processing_positions(con, since, due, period_id,
                                                        (filters or {}).get("libraries", ()))
    attempt = "NULL" if isinstance(con, sqlite3.Connection) else "r.attempt"
    rows = con.execute(f"""SELECT j.id,{attempt},r.finished,r.input_media,r.output_media,h.document,w.original,w.final
        FROM report_jobs r JOIN jobs j ON j.id=r.job
        LEFT JOIN native_job_history h ON h.job=j.id
        LEFT JOIN file_workflow_metadata w ON w.job=j.id
        WHERE j.status='Complete' AND {finish}{selection}
        ORDER BY r.rowid""",
        (*bounds,*parameters))
    if ranks:
        rows = report_transfer_order.apply_positions(rows, lambda row: ranks.get(row[:3]))
    for _, _, _, input_media, output_media, archived, original, final in rows:
        if archived:
            metadata = json.loads(archived)
            original, final = metadata.get("originalMetadata"), metadata.get("finalMetadata")
        else:
            original, final = (json.loads(raw) if raw else None for raw in (original, final))
        for direction, metadata, raw in (("Input",original,input_media),("Output",final,output_media)):
            if selected_direction not in ("both",direction.lower()):
                continue
            for kind, value in stream_report_values(metadata, raw, field, calendar_languages=calendar_languages):
                if field == "language":
                    value = LANGUAGE_NAMES.get(canon(value), value)
                counts.setdefault((direction,kind),Counter())[value] += 1
    return counts


def stream_report(con,since,due,report_type,selected_direction="both",charts=None,*,filters=None,show_no_data=False,
                  period_id=None):
    field = "codec" if report_type == "codecs" else "language"
    counts = stream_report_counts(con, since, due, field, selected_direction, filters, period_id)
    if show_no_data and not counts and field == "language":
        return NO_MATCHING_DATA
    lines = [report_type.capitalize()]
    if show_no_data and not counts and field == "codec":
        lines.extend(f"{kind} codecs: 0" for kind in ("Video","Audio","Subtitle"))
    media_order = {"video": 0, "audio": 1, "subtitle": 2}
    for (direction,kind),group in sorted(counts.items(), key=lambda item: (item[0][0], media_order[item[0][1]])):
        if field == "language" and len(group)<2:
            continue
        lines.extend(["",f"{direction} {kind} {report_type}"])
        entries = sorted(group.items(), key=lambda item: -item[1])
        lines.append(f"Distinct {report_type}: {len(group):,}")
        if charts is not None:
            charts.append(report_charts.media_treemap(f"{direction} {kind} {report_type} · numbered by occurrence count",
                                                       entries))
        for number,(value,count) in enumerate(entries,1):
            prefix = f"{number}. " if charts is not None else ""
            lines.append(f"{prefix}{value}: {count}")
        if field == "codec":
            most = max(group, key=group.get)
            least = min(group, key=group.get)
            lines.extend([f"Most frequent: {most}", f"Least frequent: {least}",
                          f"Average occurrences: {sum(group.values()) / len(group):,.0f}"])
    if len(lines)==1:
        lines.append("No matching stream groups during this period.")
    return "\n".join(lines)


def scheduled_codec_report(con, since, until, filters):
    counts = stream_report_counts(con, since, until, "codec", "input", filters, SERVER_CALENDAR_PERIOD)
    start, end = datetime.fromtimestamp(since), datetime.fromtimestamp(until)
    period = f"{start.day} {start:%b} - {end.day} {end:%b}"
    summary = [f"Period: {period}"]
    groups = [(kind, counts.get(("Input", kind), {})) for kind in ("video", "audio", "subtitle")]
    summary.extend(f"{kind.title()} codecs: {len(group):,}" for kind, group in groups)
    metrics = [("period", "Period", period)]
    metrics.extend((kind, f"{kind.title()} codecs", f"{len(group):,}") for kind, group in groups)
    section_metrics = {}
    charts, sections, details = [], [], []
    for kind, group in groups:
        if len(group) < 2:
            continue
        entries = sorted(group.items(), key=lambda entry: -entry[1])
        top, least = max(group, key=group.get), min(group, key=group.get)
        average = sum(group.values()) / len(group)
        summary.extend([f"Top {kind} codec: {top}", f"Least {kind} codec: {least}",
                        f"Average {kind} occurrences: {average:,.0f}"])
        title = f"{kind.title()} codecs"
        section_metrics[title] = (
            ("top", f"Top {kind} codec", top),
            ("least", f"Least {kind} codec", least),
            ("average", f"Average {kind} occurrences", f"{average:,.0f}"),
        )
        sections.append((title, ("Codec", "Count"), entries))
        charts.append(report_charts.media_treemap(title, entries))
        details.extend(["", title, *(f"{name}: {count:,}" for name, count in entries)])
    body = "\n".join(summary + details)
    return "Hellfiles codecs", body, charts, {
        "summary": "\n".join(summary), "sections": sections, "metrics": metrics, "section_metrics": section_metrics,
    }


def scheduled_language_report(con, since, until, filters):
    counts = stream_report_counts(con, since, until, "language", "input", filters, SERVER_CALENDAR_PERIOD,
                                 calendar_languages=True)
    subject = "Hellfiles languages"
    if not counts:
        return subject, "", [], None
    period = library_savings_period(since, until, None)
    metrics = [("period", "Period", period)]
    charts, sections = [], []
    for kind in ("video", "audio", "subtitle"):
        group = counts.get(("Input", kind), {})
        title = f"{kind.title()} Languages"
        if group or kind != "video":
            metrics.append((kind, title, f"{len(group):,}"))
        if group:
            entries = sorted(group.items(), key=lambda entry: -entry[1])
            sections.append((f"Top {title}", ("Language", "Count"), entries[:6]))
            charts.append(report_charts.media_treemap(title, entries))
    summary = "\n".join(f"{label}: {value}" for _, label, value in metrics)
    return subject, summary, charts, {"summary": summary, "sections": sections, "metrics": metrics}


def element_report_message(counts):
    rows = [(row["element"],row["count"]) for row in counts]
    table = ("Flow element execution", ("Flow element", "Execution count"), rows) if rows else None
    lines = [f"{label}: {count}" for label,count in rows]
    return "Flow element execution\n\n"+"\n".join(lines or ["No recorded executions during this period."]), table


def scheduled_flow_elements(con, since, until, filters):
    counts = reporting.completed_element_counts(con, since, until, filters=filters, calendar=True)
    rows = [(item["element"] or "", culture_number(item["count"])) for item in counts]
    return "Hellfiles flow element execution", "", [], ("Flow Element Execution", ("Name", "Count"), rows) if rows else None


def detected_report_message(detected):
    lines = ["Detected file types", f"Total files: {detected['totalFiles']:,}"]
    charts = []
    for media in reporting.DETECTED_MEDIA_KINDS:
        rows = detected[media]
        lines.extend(["", f"{media.title()} codecs: {len(rows)}"])
        lines.extend(f"{i}. {row['codec']}: {row['count']:,}" for i, row in enumerate(rows, 1))
        if rows:
            charts.append(report_charts.media_treemap(f"{media.title()} codecs",
                [(row["codec"], row["count"]) for row in rows]))
    return "\n".join(lines), charts


def scheduled_detected_report(con, since, until, _filters):
    detected = reporting.detected_file_types(con, since, until, period_id=SERVER_CALENDAR_PERIOD)
    metrics = [(None, "Total Files", culture_number(detected["totalFiles"]))]
    charts, sections, section_metrics = [], [], {}
    for kind in reporting.DETECTED_MEDIA_KINDS:
        title = f"{kind.title()} Codecs"
        rows = detected[kind]
        metrics.append((kind, title, culture_number(len(rows))))
        if not rows:
            continue
        entries = sorted(((row["codec"], row["count"]) for row in rows), key=lambda entry: -entry[1])
        caption = f"Top {title}"
        top = entries[0][0]
        least = min(entries, key=lambda entry: entry[1])[0]
        average = round(sum(count for _, count in entries) / len(entries))
        section_metrics[caption] = (
            ("top", f"Top {kind.title()} Codec", top),
            ("least", f"Least {kind.title()} Codec", least),
            ("average", "Average Times", culture_number(average)),
        )
        sections.append((caption, ("Codec", "Count"), entries[:6]))
        charts.append(report_charts.media_treemap(title, entries))
    summary = "\n".join(f"{label}: {value}" for _, label, value in metrics)
    return "Hellfiles detected file types", summary, charts, {
        "summary": summary, "metrics": metrics, "sections": sections, "section_metrics": section_metrics,
    }


def compose(con, kind, since, due, *, direction="both", agent=None, filters=None, show_no_data=False,
            period_id=None, file_links=None):
    charts=[]
    table=None
    if kind=="detected-file-types":
        subject = "Hellfiles detected file types"
        body, charts = detected_report_message(reporting.detected_file_types(con, since, due, period_id=period_id))
    elif kind=="library-savings":
        subject="Hellfiles library savings"
        body=library_savings(con,since,due,filters=filters,show_no_data=show_no_data,period_id=period_id)
    elif kind=="flow-element-execution":
        subject="Hellfiles flow element execution"
        body, table = element_report_message(reporting.completed_element_counts(
            con, since, due, filters=filters, period_id=period_id))
    elif kind in ("optimized-files","optimize-summary"):
        subject="Hellfiles "+kind.replace("-"," ")
        body, table = optimization_report(con, since, due, kind, charts, filters=filters, show_no_data=show_no_data,
                                          period_id=period_id, file_links=file_links)
    elif kind=="files-processed":
        subject="Hellfiles files processed"
        body, table = files_processed(con, since, due, charts, filters=filters, period_id=period_id)
        if show_no_data and table is None:
            body = NO_MATCHING_DATA
    elif kind=="files":
        subject="Hellfiles processed files"
        rows=[]
        body=files_report(con,since,due,rows,filters=filters,period_id=period_id)
        if rows:
            table=("Processed files",FILE_REPORT_COLUMNS,rows)
        elif show_no_data:
            body = NO_MATCHING_DATA
    elif kind in ("codecs","languages"):
        subject="Hellfiles "+kind
        body=stream_report(con,since,due,kind,direction,charts,filters=filters,show_no_data=show_no_data,
                           period_id=period_id)
    else:
        subject="Hellfiles processing summary"
        body=processing_summary(con,since,due,charts,agent,filters=filters,show_no_data=show_no_data,period_id=period_id)
    return subject, body, charts, table


SERVER_CALENDAR_REPORTS = {
    "codecs": scheduled_codec_report,
    "languages": scheduled_language_report,
    "detected-file-types": scheduled_detected_report,
    "library-savings": scheduled_library_savings,
    "files-processed": scheduled_files_processed,
    "optimized-files": scheduled_optimized_files,
    "optimize-summary": scheduled_optimize_summary,
    "files": scheduled_files,
    "flow-element-execution": scheduled_flow_elements,
}


def deliver_one(db,now):
    with closing(db()) as con,con:
        con.execute("BEGIN IMMEDIATE")
        row=con.execute("""SELECT id,recipient,recipients,frequency,day,hour,minute,since,due,report_type,
                                  direction,agent,filters,timing,last_due,name
                           FROM report_schedules WHERE enabled=1 AND due<=? ORDER BY due,id LIMIT 1""",(now,)).fetchone()
        if not row:
            return False
        key,recipient,recipients,freq,day,hour,minute,since,due,kind,direction,agent,saved,timing,last_sent,name=row
        if timing == "server":
            local = datetime.fromtimestamp(now)
            upcoming = next_calendar_check(local, freq, day)
            period = calendar_window(local, freq, day, last_sent)
            if period is None:
                con.execute("UPDATE report_schedules SET due=? WHERE id=?", (upcoming,key))
                return True
            since, until = period
            attempt = int(now)
        else:
            until = attempt = due
            upcoming = next_due(due, freq, day, hour, minute)
        filters = json.loads(saved) if saved else None
        report = SERVER_CALENDAR_REPORTS.get(kind) if timing == "server" else None
        if kind == "processing-summary" and timing == "server":
            subject, body, charts, table = scheduled_processing_summary(con, since, until, filters, agent=agent)
        elif report:
            subject, body, charts, table = report(con, since, until, filters)
        else:
            subject, body, charts, table = compose(con, kind, since, until, direction=direction, agent=agent, filters=filters)
        con.execute("UPDATE report_schedules SET since=?,due=?,last_due=?,status='Sending' WHERE id=?",
                    (until,upcoming,attempt,key))
    attachments={"report_title":report_title(kind), "require_all_recipients": True, "html_only": True}
    if charts: attachments["charts"]=charts
    if table: attachments["table"]=table
    addresses = json.loads(recipients) if recipients else [recipient]
    result=native_email.send(addresses,name or subject,body,**attachments)
    with closing(db()) as con,con:
        con.execute("UPDATE report_schedules SET status=? WHERE id=? AND last_due=?",
                    ("Delivered" if result==1 else "Delivery failed",key,attempt))
    return True


def start(db):
    def run():
        try:
            now = int(time.time())
            with closing(db()) as con, con:
                con.execute("UPDATE report_schedules SET due=? WHERE timing='server' AND enabled=1 AND due>?", (now,now))
        except (sqlite3.Error,OSError,ValueError):
            logging.exception("Could not initialize server-calendar report checks")
        while True:
            delay = 15
            try:
                with closing(db()) as con:
                    due, = con.execute("SELECT MIN(due) FROM report_schedules WHERE enabled=1").fetchone()
                if due is not None:
                    now = time.time()
                    if due > now:
                        delay = min(delay, due - now)
                    elif deliver_one(db, now):
                        continue
            except (sqlite3.Error,OSError,ValueError):
                logging.exception("Scheduled report delivery failed")
            time.sleep(delay)
    threading.Thread(target=run,name="scheduled-reports",daemon=True).start()
