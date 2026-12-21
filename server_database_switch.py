"""Persist database selection and apply a queued switch under the server's data lock."""

import base64
from contextlib import closing
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import stat
import tempfile
from uuid import uuid4

import audit_log
from backup import SERVER_SELECTION_DIRECTORY
import credential_store
from forge_db import mysql_parameters, postgres_parameters
import maintenance
import server_backups
import server_database
import server_database_recreate
import server_restore


PROVIDERS = ("sqlite", "mysql", "postgres")


def state_folder(data, *, create=False):
    folder = data / SERVER_SELECTION_DIRECTORY
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    try:
        info = folder.lstat()
    except FileNotFoundError:
        return folder
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError("The database selection must be stored in a local directory")
    return folder


def read(data):
    state = server_restore.read_document(state_folder(data) / "selection.json")
    if state is None:
        return {"active": {"provider": "sqlite"}, "pending": None, "last": None}
    if state.get("version") != 1:
        raise ValueError("Unknown database selection format")
    return state


def write(data, state):
    folder = state_folder(data, create=True)
    server_restore.write_document(folder / "selection.json", {**state, "version": 1})
    server_restore.sync_directory(data)


def key(folder, *, create=False):
    path = folder / "key"
    try:
        return credential_store.read_key(path)
    except FileNotFoundError:
        if not create:
            raise ValueError("The database connection key is missing") from None
    try:
        credential_store.publish_key(path, os.urandom(32))
    except FileExistsError:
        pass
    return credential_store.read_key(path)


def context(provider):
    return ("Noctiflux database settings v1 " + provider).encode("ascii")


def pack(data, form):
    provider = form["provider"]
    if provider == "sqlite":
        return {"provider": provider}
    folder = state_folder(data, create=True)
    cipher = credential_store.aes_gcm()(key(folder, create=True))
    nonce = os.urandom(12)
    encrypted = cipher.encrypt(nonce, json.dumps(form).encode("utf-8"), context(provider))
    return {"provider": provider, "credentials": base64.b64encode(nonce + encrypted).decode("ascii")}


def unpack(data, selected):
    provider = selected["provider"]
    if provider == "sqlite":
        return selected
    cipher = credential_store.aes_gcm()(key(state_folder(data)))
    from cryptography.exceptions import InvalidTag

    try:
        encrypted = base64.b64decode(selected["credentials"], validate=True)
        form = json.loads(cipher.decrypt(encrypted[:12], encrypted[12:], context(provider)))
        if form["provider"] != provider:
            raise ValueError("Provider changed")
        return server_database.panel_form(form)
    except (InvalidTag, KeyError, TypeError, ValueError, UnicodeError):
        raise ValueError("The database connection settings could not be authenticated") from None


def config(form):
    if form["provider"] == "sqlite":
        return None
    fields = {"provider": form["provider"], "host": form["host"], "port": form["port"],
              "database": form["name"], "user": form["user"], "password": form["password"]}
    quoted = {name: str(value).replace("'", "''") for name, value in fields.items()}
    return ";".join(f"{name}='{value}'" for name, value in quoted.items())


def status(data, environment):
    state = read(data)
    skip = state.get("skipBackupOnUpgrade", False)
    if environment:
        return {**server_database.panel_status(environment), "managedByEnvironment": True,
                "switchAvailable": False, "restartPending": False, "last": None, "skipBackupOnUpgrade": skip}
    return {"provider": state["active"]["provider"], "managedByEnvironment": False,
            "switchAvailable": maintenance.restart_supported, "restartPending": state["pending"] is not None,
            "last": state["last"], "skipBackupOnUpgrade": skip}


def skip_upgrade_backup(data):
    return read(data).get("skipBackupOnUpgrade") is True


def backup_preference(data, value):
    if type(value) is not bool:
        raise ValueError("Choose whether to skip the external database backup")
    with maintenance.restart_lock:
        state = read(data)
        if maintenance.draining.is_set() or state["pending"]:
            raise server_backups.Busy("The server is preparing to restart")
        write(data, {**state, "skipBackupOnUpgrade": value})


def validate(document):
    provider = document.get("provider")
    if provider not in PROVIDERS:
        raise ValueError("Choose SQLite, MySQL or PostgreSQL")
    if provider == "sqlite":
        return {"provider": "sqlite"}
    form = server_database.panel_form(document)
    name = form["name"]
    if provider == "postgres" and len(name.encode("utf-8")) > 63:
        raise ValueError("A PostgreSQL database name can use up to 63 UTF-8 bytes")
    if provider == "mysql" and (len(name) > 64 or any(char in name for char in "/\\.")):
        raise ValueError("Enter a valid MySQL database name of up to 64 characters")
    return form


def stage(con, data, document, actor, ip, *, environment=None):
    if environment:
        raise server_backups.Busy("Database selection is managed by the server environment")
    if not maintenance.restart_supported:
        raise server_backups.Busy("A database switch requires a restartable server")
    form = validate(document)
    skip = document.get("skipBackupOnUpgrade")
    if "skipBackupOnUpgrade" in document and type(skip) is not bool:
        raise ValueError("Choose whether to skip the external database backup")
    recreate = document.get("recreate", False)
    if type(recreate) is not bool or (recreate and form["provider"] == "sqlite"):
        raise ValueError("Merging the current database requires an external target")
    with maintenance.restart_lock:
        if not server_backups.gate.acquire(blocking=False):
            raise server_backups.Busy("A backup or restore is already running")
        try:
            state = read(data)
            if maintenance.draining.is_set() or state["pending"]:
                raise server_backups.Busy("The server is preparing to restart")
            if unpack(data, state["active"]) == form:
                raise ValueError("Choose a different database")
            request = {"id": uuid4().hex, "target": pack(data, form), "recreate": recreate}
            with con:
                con.execute("BEGIN IMMEDIATE")
                audit_log.observed(con, "System", request["id"], "Requested", "Database switch", *actor, ip)
            if skip is not None and form["provider"] != "sqlite":
                state["skipBackupOnUpgrade"] = skip
            write(data, {**state, "pending": request})
            maintenance.draining.set()
        finally:
            server_backups.gate.release()
    return {"id": request["id"], "restartPending": True, "bootId": maintenance.BOOT_ID}


def ensure_database(form, settings):
    """Create a missing target catalog using the same authenticated account."""
    if form["provider"] == "postgres":
        import psycopg
        from psycopg import sql

        dsn, options = postgres_parameters(settings)
        try:
            with psycopg.connect(dsn, **options):
                return
        except psycopg.OperationalError:
            try:
                with psycopg.connect(dsn, **{**options, "dbname": "postgres"}, autocommit=True) as db:
                    if db.execute("SELECT 1 FROM pg_database WHERE datname=%s", (form["name"],)).fetchone():
                        raise ValueError("Could not connect to the PostgreSQL database")
                    db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(form["name"])))
            except psycopg.errors.DuplicateDatabase:
                return
            except psycopg.Error:
                raise ValueError("Could not create the PostgreSQL database") from None
    else:
        import pymysql

        options = mysql_parameters(settings)
        try:
            with closing(pymysql.connect(**options, read_timeout=10, write_timeout=10)):
                return
        except pymysql.MySQLError as error:
            if not error.args or error.args[0] != 1049:
                raise ValueError("Could not connect to the MySQL database") from None
        name = options.pop("database")
        try:
            with closing(pymysql.connect(**options, read_timeout=10, write_timeout=10, autocommit=True)) as db:
                with db.cursor() as cursor:
                    quoted = name.replace("`", "``")
                    cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{quoted}` CHARACTER SET utf8mb4")
        except pymysql.MySQLError:
            raise ValueError("Could not create the MySQL database") from None


def seed_source(data, previous, temporary):
    snapshot = Path(temporary) / "queue.sqlite"
    server_backups.snapshot_database(data, snapshot, previous)
    return snapshot


def seed_sqlite(data, previous, temporary):
    path = data / "queue.sqlite"
    if not os.path.lexists(path):
        snapshot = seed_source(data, previous, temporary)
        server_restore.sync_tree(snapshot.parent)
        # Same filesystem and an exclusive data lock protect the publication.
        os.link(snapshot, path)
        server_restore.sync_directory(data)


def initial(data, environment):
    if environment:
        return environment, None
    state = read(data)
    return config(unpack(data, state["active"])), state if state["pending"] else None


class Seed:
    def __init__(self, data, previous, temporary, request):
        self.owner = sha256(key(state_folder(data)) + b"Noctiflux database seed").hexdigest()
        self.data = data
        self.previous = previous
        self.temporary = temporary
        self.request = request
        self.created = False

    def snapshot(self):
        snapshot = seed_source(self.data, self.previous, self.temporary)
        self.created = True
        return snapshot

    def activate(self, database):
        if not self.created:
            return
        manifest_table = server_database.identifier(server_database.MANIFEST)
        with closing(database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            manifest = server_database.parse_manifest(db.execute(f"SELECT snapshot FROM {manifest_table}").fetchall())
            if manifest.pop("switch_seed", None) != self.owner:
                raise ValueError("The copied database no longer belongs to this switch")
            db.execute(f"UPDATE {manifest_table} SET snapshot=?", (json.dumps(manifest),))

    @property
    def merge_requested(self):
        return not self.created and self.request.get("recreate", False)

    def merge_existing(self, database, settings):
        from server_mysql_runtime import Connection as MySQLConnection
        import server_mysql_restore

        with closing(database()) as db:
            manifest = server_restore.runtime_manifest(db)
            document = {"database": manifest["database_id"], "id": self.request["id"]}
            mysql = isinstance(db, MySQLConnection)
            committed = manifest.get("restore_id") == document["id"]
            if mysql and not committed:
                server_mysql_restore.cleanup(db, document, committed=committed)
            if committed:
                if mysql:
                    self.cleanup_committed_mysql(db, document)
                return

        source = seed_source(self.data, self.previous, self.temporary)
        candidate = Path(self.temporary) / "merged"
        candidate.mkdir(mode=0o700)
        target = candidate / "queue.sqlite"
        server_backups.snapshot_database(self.data, target, settings)
        server_database_recreate.apply(source, target)
        with closing(database()) as db:
            if not mysql:
                with db:
                    server_database.install_restore(db, candidate, document)
                return
            try:
                with server_mysql_restore.replacement(db, target, document):
                    pass
            except Exception:
                if not server_restore.database_committed(database, document):
                    server_mysql_restore.cleanup(db, document, committed=False)
                    raise
            self.cleanup_committed_mysql(db, document)

    @staticmethod
    def cleanup_committed_mysql(db, document):
        import server_mysql_restore

        try:
            server_mysql_restore.cleanup(db, document, committed=True)
        except Exception:
            logging.getLogger(__name__).warning("Could not remove the prior merged database tables")


def attempt(data, state, previous, open_runtime):
    request = state["pending"]
    form = unpack(data, request["target"])
    settings = config(form)
    with tempfile.TemporaryDirectory(prefix="snapshot-", dir=state_folder(data)) as temporary:
        if settings is None:
            seed_sqlite(data, previous, temporary)
            return open_runtime(settings)
        ensure_database(form, settings)
        return open_runtime(settings, seed=Seed(data, previous, temporary, request))


def complete(data, state, succeeded, *, failure_code=None, failure_message=None):
    request = state["pending"]
    last = {"id": request["id"], "provider": request["target"]["provider"],
            "outcome": "Applied" if succeeded else "Failed"}
    if not succeeded and request["target"]["provider"] == "mysql" and failure_code == 1419:
        last["message"] = "MySQL rejected trigger creation under its binary logging policy."
    if not succeeded and failure_message:
        last["message"] = failure_message
    write(data, {**state, "active": request["target"] if succeeded else state["active"],
                 "pending": None, "last": last})
