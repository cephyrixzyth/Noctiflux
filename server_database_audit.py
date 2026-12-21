"""Install transaction-scoped, redacted PostgreSQL audit observers."""

import json

import audit_log


MASK = """
BEGIN
    IF value = 'null'::jsonb THEN
        RETURN value;
    ELSIF policy = '"bool"'::jsonb AND value IN ('0', '1', 'false', 'true') THEN
        RETURN to_jsonb(value IN ('1', 'true'));
    ELSIF policy = '"int"'::jsonb AND jsonb_typeof(value)='number' AND value::text ~ '^-?[0-9]+$' THEN
        RETURN value;
    ELSIF jsonb_typeof(policy)='array' AND jsonb_typeof(value)='string' AND policy @> jsonb_build_array(value) THEN
        RETURN value;
    END IF;
    RETURN to_jsonb('[redacted]'::text);
END;
"""

APPEND = """
BEGIN
    IF action='Updated' AND prior=current THEN
        RETURN changes;
    END IF;
    IF action<>'Created' THEN
        entry := entry || jsonb_build_object('before',hf_audit_mask(prior,policy));
    END IF;
    IF action<>'Deleted' THEN
        entry := entry || jsonb_build_object('after',hf_audit_mask(current,policy));
    END IF;
    RETURN changes || jsonb_build_array(entry);
END;
"""

CAPTURE = """
DECLARE
    scope jsonb := nullif(current_setting('noctiflux.audit_context',true),'')::jsonb;
    previous_row jsonb;
    current_row jsonb;
    changes jsonb := '[]'::jsonb;
    action text;
    object_kind text := TG_ARGV[0];
    identity_key text;
    object_uid text;
    version bigint;
    field text;
    policy jsonb;
    prior jsonb;
    present jsonb;
    fields jsonb;
    old_object jsonb;
    new_object jsonb;
    member text;
    member_names text[];
    touched boolean := false;
    member_policy jsonb;
    old_private jsonb;
    new_private jsonb;
BEGIN
    IF scope IS NULL OR NOT coalesce(scope->'tables' ? TG_TABLE_NAME,false) THEN
        RETURN NULL;
    END IF;
    action := CASE TG_OP WHEN 'INSERT' THEN 'Created' WHEN 'UPDATE' THEN 'Updated' ELSE 'Deleted' END;
    previous_row := CASE TG_OP WHEN 'INSERT' THEN '{}'::jsonb ELSE to_jsonb(OLD) END;
    current_row := CASE TG_OP WHEN 'DELETE' THEN '{}'::jsonb ELSE to_jsonb(NEW) END;
    identity_key := coalesce(current_row->>TG_ARGV[1], previous_row->>TG_ARGV[1]);
    FOR field, policy IN SELECT value->>0, value->1 FROM jsonb_array_elements(TG_ARGV[2]::jsonb) LOOP
        prior := coalesce(previous_row->field,'null'::jsonb);
        present := coalesce(current_row->field,'null'::jsonb);
        IF action='Updated' AND prior=present THEN
            CONTINUE;
        END IF;
        touched := true;
        fields := TG_ARGV[3]::jsonb -> (policy #>> '{}');
        IF fields IS NOT NULL THEN
            BEGIN
                old_object := coalesce(nullif(prior #>> '{}','')::jsonb,'{}'::jsonb);
                new_object := coalesce(nullif(present #>> '{}','')::jsonb,'{}'::jsonb);
            EXCEPTION WHEN data_exception THEN
                old_object := NULL;
                new_object := NULL;
            END;
            IF jsonb_typeof(old_object)='object' AND jsonb_typeof(new_object)='object' THEN
                FOR member, member_policy IN SELECT key,value FROM jsonb_each(fields) ORDER BY key COLLATE "C" LOOP
                    IF old_object ? member OR new_object ? member THEN
                        changes := hf_audit_append(changes, field || '.' || member, action,
                              coalesce(old_object->member,'null'),coalesce(new_object->member,'null'),member_policy);
                    END IF;
                END LOOP;
                SELECT ARRAY(SELECT jsonb_object_keys(fields)) INTO member_names;
                old_private := old_object - member_names;
                new_private := new_object - member_names;
                IF old_private<>'{}' OR new_private<>'{}' THEN
                    changes := hf_audit_append(changes, field || '.other', action,
                        coalesce(nullif(old_private,'{}'),'null'),coalesce(nullif(new_private,'{}'),'null'),'null');
                END IF;
                CONTINUE;
            END IF;
        END IF;
        changes := hf_audit_append(changes,field,action,prior,present,policy);
    END LOOP;
    IF NOT touched AND action='Updated' THEN
        RETURN NULL;
    END IF;
    INSERT INTO audit_objects(kind,object_key,uid) VALUES(object_kind,identity_key,replace(gen_random_uuid()::text,'-',''))
        ON CONFLICT DO NOTHING;
    SELECT a.uid INTO object_uid FROM audit_objects a WHERE a.kind=object_kind AND a.object_key=identity_key;
    IF TG_TABLE_NAME='flows' THEN
        SELECT count(*) INTO version FROM revisions WHERE flow=identity_key::bigint;
    END IF;
    INSERT INTO audit_events(actor,actor_type,ip,action,kind,object_key,uid,revision,changes,parameters)
        VALUES(scope->>'actor',scope->>'role',scope->>'ip',action,object_kind,identity_key,object_uid,version,
               changes::text,(scope->'params')::text);
    IF TG_OP='DELETE' THEN
        DELETE FROM audit_objects a WHERE a.kind=object_kind AND a.object_key=identity_key;
    END IF;
    RETURN NULL;
END;
"""


def policy_json(value):
    return json.dumps(value, default=sorted, separators=(",", ":"))


def install(connection):
    from psycopg import sql

    schema, = connection.execute("SELECT current_schema()").fetchone()
    for name, args, output, definition in (
        ("hf_audit_mask", "value jsonb, policy jsonb", "jsonb", MASK),
        ("hf_audit_append", "changes jsonb, field text, action text, prior jsonb, current jsonb, policy jsonb",
         "jsonb", "DECLARE entry jsonb := jsonb_build_object('field',field);\n" + APPEND),
        ("hf_audit_capture", "", "trigger", CAPTURE),
    ):
        connection.execute(sql.SQL("""
            CREATE OR REPLACE FUNCTION {}({}) RETURNS {} LANGUAGE plpgsql
            SET search_path TO pg_catalog, {} AS {}
        """).format(sql.Identifier(schema, name), sql.SQL(args), sql.SQL(output),
                    sql.Identifier(schema), sql.Literal(definition)))
    nested = policy_json({"library": audit_log.LIB_FIELDS, "smtp": audit_log.SMTP_FIELDS,
                          "media": audit_log.MEDIA_FIELDS, "webhook": audit_log.HOOK_FIELDS})
    trigger = sql.Identifier("hf_console_audit")
    for table, (kind, columns) in audit_log.TABLES.items():
        target = sql.Identifier(schema, table)
        key = "service" if table == "media_connections" else "id"
        connection.execute(sql.SQL("DROP TRIGGER IF EXISTS {} ON {}").format(trigger, target))
        connection.execute(sql.SQL("""CREATE TRIGGER {} AFTER INSERT OR UPDATE OR DELETE ON {}
            FOR EACH ROW EXECUTE FUNCTION {}({},{},{},{})""").format(
                trigger, target, sql.Identifier(schema, "hf_audit_capture"), sql.Literal(kind), sql.Literal(key),
                sql.Literal(policy_json(list(columns.items()))), sql.Literal(nested)))
