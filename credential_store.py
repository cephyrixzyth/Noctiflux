"""Protect plugin credentials with an authenticated, database-adjacent key."""

import base64
import binascii
import json
import os
from pathlib import Path
import stat
import tempfile
from uuid import uuid4


KEY_SUFFIX = ".plugin-key"
KEY_NAME = "queue.sqlite" + KEY_SUFFIX
MARKER = "$noctiflux-sealed-v1"
TABLES = {"plugin_settings": ("package", "document"), "media_connections": ("service", "config"),
          "fenrus_settings": ("name", "document"), "storage_connections": ("name", "document"),
          "monitoring_settings": ("name", "document"), "sign_in_codes": ("account", "config"),
          "event_addresses": ("uid", "document"), "directory_settings": ("name", "document"),
          "torrent_settings": ("name", "document")}
# The fields that are encrypted. None stands for all of them.
SEALED = {"plugin_settings": None, "media_connections": ("access_token",), "fenrus_settings": ("access_token",),
          "storage_connections": ("secret", "private_key", "passphrase", "token"), "monitoring_settings": ("password",),
          "sign_in_codes": ("secret", "next"), "event_addresses": ("url", "secret", "headers"), "directory_settings": ("bind_password",),
          "torrent_settings": ("proxy_password",)}


def key_path(database):
    path = Path(database)
    return path.with_name(path.name + KEY_SUFFIX)


def database_key_path(con):
    if (data := getattr(con, "data", None)) is not None:
        return data / KEY_NAME
    filename = con.execute("PRAGMA database_list").fetchone()[2]
    return key_path(filename) if filename else None


def publish_key(path, key):
    if os.name == "nt":
        from library_inputs import parent_directory
        from windows_files import move_write_through
        from windows_permissions import open_private

        with parent_directory(path.parent):
            staged = path.parent / (".plugin-key-" + uuid4().hex)
            try:
                with os.fdopen(open_private(staged, create=True), "wb") as output:
                    output.write(key)
                    output.flush()
                    os.fsync(output.fileno())
                move_write_through(staged, path)
            finally:
                staged.unlink(missing_ok=True)
        return
    # Link a complete owner-only file in place before any dependent transaction commits.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".plugin-key-") as staged:
        staged.write(key)
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, path)
        try:
            parent = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
        except OSError:
            path.unlink()
            raise


def read_key(path):
    if os.name == "nt":
        from library_inputs import parent_directory
        from windows_permissions import open_private

        with parent_directory(path.parent):
            fd = open_private(path)
    else:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as saved:
        info = os.fstat(saved.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != 32 or (os.name != "nt" and info.st_mode & 0o077):
            raise ValueError("The plugin credential key must be a private 32-byte file")
        key = saved.read(33)
        if len(key) != 32:
            raise ValueError("The plugin credential key changed during read")
        return key


def key_for(con, *, create=False):
    path = database_key_path(con)
    if path is None:
        con.execute("CREATE TEMP TABLE IF NOT EXISTS hf_plugin_key(key BLOB NOT NULL)")
        row = con.execute("SELECT key FROM hf_plugin_key").fetchone()
        if row:
            return row[0]
        if create and not requires_key(con):
            key = os.urandom(32)
            con.execute("INSERT INTO hf_plugin_key VALUES(?)", (key,))
            return key
        raise ValueError("The plugin credential key is missing")
    try:
        return read_key(path)
    except FileNotFoundError as error:
        if not create or requires_key(con):
            raise ValueError("The plugin credential key is missing") from error
    try:
        publish_key(path, os.urandom(32))
    except FileExistsError:
        pass
    return read_key(path)


def aes_gcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as error:
        raise ValueError("Install requirements-plugin-settings.txt to use saved plugin credentials") from error
    return AESGCM


def associated_data(table, identity, field):
    return json.dumps([MARKER, table, identity.casefold(), field], ensure_ascii=False).encode("utf-8")


def encrypted(value):
    return isinstance(value, dict) and set(value) == {MARKER}


def decode(con, table, identity, raw, *, key=None):
    model = json.loads(raw)
    if not isinstance(model, dict):
        raise ValueError("Invalid saved plugin settings")
    cipher = None
    for field, value in model.items():
        if not encrypted(value):
            continue
        if cipher is None:
            cipher = aes_gcm()(key if key is not None else key_for(con))
        from cryptography.exceptions import InvalidTag
        try:
            payload = base64.b64decode(value[MARKER], validate=True)
            if len(payload) < 28:
                raise ValueError("Invalid encrypted value")
            plain = cipher.decrypt(payload[:12], payload[12:], associated_data(table, identity, field))
            model[field] = json.loads(plain)
        except (InvalidTag, binascii.Error, TypeError, ValueError) as error:
            raise ValueError("Saved plugin credentials failed authentication") from error
    return model


def encode(con, table, identity, model, *, retained=None):
    protected = dict(model)
    retained = retained or {}
    selected = SEALED[table] or protected.keys()
    cipher = None
    for field in selected:
        if field not in protected or protected[field] in ("", None):
            continue
        if field in retained:
            protected[field] = retained[field]
            continue
        if cipher is None:
            cipher = aes_gcm()(key_for(con, create=True))
        nonce = os.urandom(12)
        raw = json.dumps(protected[field], ensure_ascii=False).encode("utf-8")
        ciphertext = cipher.encrypt(nonce, raw, associated_data(table, identity, field))
        protected[field] = {MARKER: base64.b64encode(nonce + ciphertext).decode("ascii")}
    return json.dumps(protected, sort_keys=True)


def rows(con):
    present = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, (identifier, document) in TABLES.items():
        if table in present:
            for identity, raw in con.execute(f"SELECT {identifier},{document} FROM {table}"):
                yield table, identity, raw


def requires_key(con):
    return any(MARKER in raw and any(encrypted(value) for value in json.loads(raw).values()) for _, _, raw in rows(con))


def load(con, table, identity):
    identifier, document = TABLES[table]
    row = con.execute(f"SELECT {document} FROM {table} WHERE {identifier}=?", (identity,)).fetchone()
    return decode(con, table, identity, row[0]) if row else None


def save(con, table, identity, model):
    identifier, document = TABLES[table]
    row = con.execute(f"SELECT {document} FROM {table} WHERE {identifier}=?", (identity,)).fetchone()
    retained = {}
    if row:
        previous = decode(con, table, identity, row[0])
        if previous == model:
            return
        retained = {field: sealed for field, sealed in json.loads(row[0]).items()
                    if encrypted(sealed) and field in model and model[field] == previous[field]}
    con.execute(f"""INSERT INTO {table}({identifier},{document}) VALUES(?,?)
        ON CONFLICT({identifier}) DO UPDATE SET {document}=excluded.{document}""",
                (identity, encode(con, table, identity, model, retained=retained)))


def validate(con, *, key=None):
    for table, identity, raw in rows(con):
        decode(con, table, identity, raw, key=key)


def migrate(con):
    con.execute("PRAGMA secure_delete=ON")
    with con:
        con.execute("""CREATE TABLE IF NOT EXISTS plugin_credential_cleanup(
            id INTEGER PRIMARY KEY CHECK(id=1))""")
        for table, identity, raw in list(rows(con)):
            model = decode(con, table, identity, raw)
            stored = json.loads(raw)
            selected = SEALED[table] or stored.keys()
            if not any(stored.get(field) not in ("", None) and not encrypted(stored[field]) for field in selected):
                continue
            identifier, document = TABLES[table]
            con.execute(f"UPDATE {table} SET {document}=? WHERE {identifier}=?",
                        (encode(con, table, identity, model), identity))
            con.execute("INSERT OR IGNORE INTO plugin_credential_cleanup VALUES(1)")
    if con.execute("SELECT 1 FROM plugin_credential_cleanup").fetchone():
        con.execute("VACUUM")
        if con.execute("PRAGMA journal_mode").fetchone()[0].casefold() == "wal":
            busy, _, _ = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy:
                raise ValueError("Could not finish removing legacy plugin credentials from the SQLite journal")
        with con:
            con.execute("DELETE FROM plugin_credential_cleanup")
