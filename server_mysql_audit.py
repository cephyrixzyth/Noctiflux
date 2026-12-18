"""Collect statement-local audit changes and redact them before persisting."""

import json
from uuid import uuid4

import audit_log
from server_mysql import identifier


ACTIONS = {"INSERT": "Created", "UPDATE": "Updated", "DELETE": "Deleted"}


def triggers():
    for table, (_, columns) in audit_log.TABLES.items():
        for event, action in ACTIONS.items():
            ref = "OLD" if event == "DELETE" else "NEW"
            key = "service" if table == "media_connections" else "id"
            fields = []
            for column in columns:
                fields.extend(("NULL" if event == "INSERT" else f"OLD.{identifier(column)}",
                               "NULL" if event == "DELETE" else f"NEW.{identifier(column)}"))
            dirty = ""
            if event == "UPDATE":
                differences = [f"NOT (OLD.{identifier(c)} <=> NEW.{identifier(c)})" for c in columns]
                dirty = " AND (" + " OR ".join(differences) + ")"
            revision = f"(SELECT count(*) FROM revisions WHERE flow={ref}.id)" if table == "flows" else "NULL"
            values = ", ".join(fields)
            yield table, event, f"""
                IF JSON_CONTAINS(@hf_audit_tables,JSON_QUOTE('{table}')){dirty} THEN
                    SET @hf_audit_changes=JSON_ARRAY_APPEND(@hf_audit_changes,'$',
                        JSON_ARRAY('{table}','{action}',CAST({ref}.{identifier(key)} AS CHAR),
                                   {revision},{values}));
                END IF;
            """


def record(cursor, context):
    cursor.execute("SELECT @hf_audit_changes")
    changes = json.loads(cursor.fetchone()[0])
    cursor.execute("SET @hf_audit_changes=NULL")
    params = json.dumps(context["params"])
    for table, action, key, revision, *values in changes:
        kind, _ = audit_log.TABLES[table]
        delta = audit_log.delta(table, action, *values)
        cursor.execute("INSERT IGNORE INTO audit_objects(kind,object_key,uid) VALUES(%s,%s,%s)",
                       (kind, key, uuid4().hex))
        cursor.execute("SELECT uid FROM audit_objects WHERE kind=%s AND object_key=%s", (kind, key))
        uid, = cursor.fetchone()
        cursor.execute("""INSERT INTO audit_events(actor,actor_type,ip,action,kind,object_key,uid,revision,changes,parameters)
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                       (context["actor"], context["role"], context["ip"], action, kind, key, uid,
                        revision, delta, params))
        if action == "Deleted":
            cursor.execute("DELETE FROM audit_objects WHERE kind=%s AND object_key=%s", (kind, key))
