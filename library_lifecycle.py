"""Record and watcher changes shared by library lifecycle actions."""
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import job_lifecycle
import library_events
import libraries


def duplicate(con, items, source, name, path):
    if not isinstance(name, str) or not name.strip() or not isinstance(path, str) or not path.strip():
        raise ValueError("No data provided")
    name = name.strip()
    if len(name) > 200 or any(ord(c) < 32 for c in name):
        raise ValueError("Enter a printable library name")
    if any(item["name"].casefold() == name.casefold() for item in items):
        raise ValueError("Library name is already in use")
    folder = libraries.watch_folder(con, path.strip())
    options = json.loads(con.execute("SELECT options FROM libraries WHERE id=?", (source["id"],)).fetchone()[0])
    options.pop(libraries.DISPATCH_POLICY_FIELD, None)
    configured_output = options.get("destination")
    if configured_output and folder.is_relative_to(configured_output):
        raise ValueError("Choose a separate output folder or a subfolder of the watched library")
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    identifier = str(uuid4())
    options.update(library_uid=identifier, native_dates={"created":now, "modified":now})
    library_events.retain_registration(options, folder, source["enabled"])
    con.execute("""INSERT INTO libraries(name,path,flow_id,options,enabled,library_priority)
        SELECT ?,?,flow_id,?,enabled,library_priority FROM libraries WHERE id=?""",
        (name,str(folder),json.dumps(options),source["id"]))
    return next(item for item in libraries.snapshot(con) if item["library_uid"] == identifier)


def finish(con, data, wake, action, scans, *, defer_busy_with=None):
    if data is None:
        return
    if action in ("reset", "delete"):
        job_lifecycle.reap(con, data)
    if scans and wake is not None:
        libraries.scan_pending(con, data, wake, selected=scans, defer_busy_with=defer_busy_with)


def jobs(con, library):
    if library["library_uid"] == libraries.MANUAL_LIBRARY_UID:
        return con.execute(f"""SELECT j.id,j.status FROM jobs j
            LEFT JOIN library_queue q ON q.job_id=j.id
            LEFT JOIN report_library r ON r.job=j.id
            WHERE {libraries.MANUAL_LIBRARY_MEMBERSHIP}""", (libraries.MANUAL_LIBRARY_UID,)).fetchall()
    return con.execute("""SELECT j.id,j.status FROM jobs j
        JOIN library_queue q ON q.job_id=j.id
        WHERE q.library_uid=? OR (q.library_uid IS NULL AND q.library_id=?)""",
        (library["library_uid"], library["id"])).fetchall()


def idle(rows):
    if any(status in ("Running", "Stopping") for _, status in rows):
        raise job_lifecycle.Busy("Stop running library jobs before changing their records")


def reset(con, targets, log, *, delete):
    selected = [(library, jobs(con, library)) for library in targets]
    for library, rows in selected:
        if library["library_uid"] != libraries.MANUAL_LIBRARY_UID:
            idle(rows)
    for library, rows in selected:
        manual = library["library_uid"] == libraries.MANUAL_LIBRARY_UID
        for key, status in rows:
            if not manual or delete or status not in ("Running", "Stopping"):
                job_lifecycle.retire(con, key, log)
        if manual:
            if delete:
                con.execute("DELETE FROM public_objects WHERE kind=? AND uid=?",
                            (libraries.MANUAL_LIBRARY_KIND, libraries.MANUAL_LIBRARY_UID))
            continue
        key = library["id"]
        con.execute("DELETE FROM library_files WHERE library_id=?", (key,))
        if delete:
            con.execute("DELETE FROM libraries WHERE id=?", (key,))
        else:
            libraries.create(con, {"id":key, "action":"rescan"})
    if selected and not delete:
        libraries.rebuild_compact_savings(con)


def move_output_location(con, data, job, old_root, destination, generation):
    current = con.execute("SELECT path FROM library_output_paths WHERE job=?", (job,)).fetchone()
    path = current[0] if current else libraries.delivered_location(data, job, generation)
    if path:
        output = Path(path)
        if output.is_relative_to(old_root):
            relocated = destination / output.relative_to(old_root)
            libraries.remember_output_path(con, job, str(relocated))


def migrate(con, data, library, path, update_output):
    destination = libraries.watch_folder(con, path)
    old_root = Path(library["path"])
    if destination == old_root:
        return
    configured_output = library.get("destination")
    if configured_output and destination.is_relative_to(configured_output):
        raise ValueError("Choose a separate output folder or a subfolder of the watched library")
    rows = jobs(con, library)
    idle(rows)
    for key, status in rows:
        source = con.execute("SELECT path FROM job_sources WHERE job=?", (key,)).fetchone()
        if source:
            recorded = Path(source[0])
            if recorded != old_root and recorded.is_relative_to(old_root):
                moved = destination / recorded.relative_to(old_root)
                con.execute("UPDATE job_sources SET path=? WHERE job=?", (str(moved), key))
                saved = con.execute("SELECT facts FROM job_provenance WHERE job=?", (key,)).fetchone()
                if saved:
                    facts = json.loads(saved[0])
                    if facts.get("root") == str(old_root):
                        facts["root"] = str(destination)
                        con.execute("UPDATE job_provenance SET facts=? WHERE job=?", (json.dumps(facts), key))
        if update_output and status == "Complete":
            delivery = con.execute("SELECT generation FROM library_delivery WHERE job_id=?", (key,)).fetchone()
            move_output_location(con, data, key, old_root, destination, delivery[0] if delivery else None)
        con.execute("""UPDATE library_delivery SET destination=? WHERE job_id=? AND destination=?
            AND EXISTS(SELECT 1 FROM library_output_policy WHERE job=?
                       AND json_extract(policy,'$.output_mode')='replace')""",
            (str(destination),key,str(old_root),key))
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    created = library.get("native_dates", {}).get("created", "0001-01-01T00:00:00")
    raw, enabled = con.execute("SELECT options,enabled FROM libraries WHERE id=?", (library["id"],)).fetchone()
    options = json.loads(raw)
    library_events.retain_registration(options, destination, enabled, (options, old_root, enabled))
    libraries.rebase_tracking_paths(con, library["id"], old_root, destination, relocate=True)
    options["native_dates"] = {"created": created, "modified": stamp}
    con.execute("""UPDATE libraries SET path=?,revision=revision+1,last_scan=0,issue='',options=? WHERE id=?""",
                (str(destination), json.dumps(options), library["id"]))
