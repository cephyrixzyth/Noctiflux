"""Install MySQL-family counterparts for trusted queue and revision triggers."""

from collections import defaultdict
import hashlib
import re

from reporting import JOB_CLOCK_SQL
from server_database_triggers import TRIGGER, lookup
from server_mysql import identifier
import server_mysql_audit
from server_mysql_runtime import UTC_MILLISECONDS, statement


def compile_trigger(name, ddl, collation):
    match = TRIGGER.fullmatch(ddl.strip())
    if not match:
        raise ValueError("Unsupported bundled trigger definition")
    _, event, table, condition, body = match.groups()
    event, _, columns = event.partition(" OF ")
    condition = re.sub(r"(OLD\.\w+) IS NOT (NEW\.\w+)", r"NOT (\1 <=> \2)", condition or "")
    condition = statement(condition, collation)
    if name == "reset_report_optimization":
        # UPDATE OF status also fires when the application writes the same value.
        condition += " AND (@hf_job_status_write=1 OR NOT (OLD.status <=> NEW.status))"
    if columns and not condition:
        raise ValueError("A column-specific trigger needs a condition")
    body = body.replace("MAX(revision+1,CAST((julianday('now') - 2440587.5) * 86400000 AS INTEGER))",
                        f"GREATEST(revision+1,{UTC_MILLISECONDS})")
    body = body.replace("lower(hex(randomblob(16)))", "REPLACE(UUID(),'-','')")
    body = body.replace("NEW.user", 'NEW."user"').replace("SELECT user FROM drop_owners", 'SELECT "user" FROM drop_owners')
    if name == "audit_legacy_event":
        body = re.sub(r"NEW.action LIKE '([^']*)'",
                      lambda found: "LOWER(NEW.action) LIKE '" + found[1].lower() + "'", body)
    timing = "AFTER"
    if name == "reset_file_flow_used":
        # MySQL-family AFTER triggers cannot update the row that fired them.
        timing = "BEFORE"
        body = ("SET NEW.flow=COALESCE((SELECT original_flow FROM file_flow_used WHERE job=NEW.id),NEW.flow);\n"
                "DELETE FROM file_flow_used WHERE job=NEW.id;")
    body = body.replace(JOB_CLOCK_SQL, "DATE_FORMAT(UTC_TIMESTAMP(6),'%Y-%m-%d %H:%i:%s.%f')")
    body = statement(body, collation)
    if condition:
        body = f"IF {condition} THEN\n{body}\nEND IF;"
    return table, event, timing, body


def install(connection, entries, collation, *, tables=None, restore_id=None):
    groups = defaultdict(list)
    for _, name, ddl in lookup(entries):
        table, event, timing, body = compile_trigger(name, ddl, collation)
        groups[table, event, timing].append(body)
    for table, event, body in server_mysql_audit.triggers():
        groups[table, event, "AFTER"].append(body)
    with connection.cursor() as cursor:
        for (table, event, timing), bodies in groups.items():
            name = f"hf_{table}_{timing.lower()}_{event.lower()}"
            if restore_id is not None:
                suffix = hashlib.sha256(name.encode()).hexdigest()[:16]
                name = f"hf_{restore_id}_{suffix}"
            key = identifier(name)
            if tables is None:
                cursor.execute(f"DROP TRIGGER IF EXISTS {key}")
            target = identifier(table if tables is None else tables[table])
            body = "\n".join(bodies)
            cursor.execute(f"CREATE TRIGGER {key} {timing} {event} ON {target} "
                           f"FOR EACH ROW BEGIN\n{body}\nEND")
