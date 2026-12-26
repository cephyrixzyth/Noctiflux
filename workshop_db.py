"""Storage connections for the Workshop queue."""

import re
import sqlite3
import threading
import time


# Shared with 1.0, so that two versions never serve one database.
OWNER_LOCK = 0x48464F5247450001
WRITE_LOCK = OWNER_LOCK + 1
POSTGRES_FIELDS = {
    "host": "host", "server": "host", "port": "port", "database": "dbname",
    "username": "user", "user": "user", "userid": "user",
    "password": "password", "pwd": "password", "sslmode": "sslmode",
    "sslrootcert": "sslrootcert", "rootcertificate": "sslrootcert",
    "timeout": "connect_timeout", "connecttimeout": "connect_timeout",
}
# Waiting requests share one connection attempt instead of queueing up for their own.
RECLAIM_SECONDS = 5
CONNECTION_ENTRY = re.compile(
    r'''\s*([^;=]+?)\s*=\s*(?:'((?:[^']|'')*)'|"((?:[^"]|"")*)"|([^;"']*))\s*(?:;|$)'''
)


UNSUPPORTED = "MySQL and MariaDB are no longer supported. Use SQLite or PostgreSQL."


class DatabaseError(Exception):
    pass


def connection_fields(connection, *, setting="WORKSHOP_DB_CONNECTION"):
    fields = {}
    while connection.strip(" ;\t\r\n"):
        connection = connection.lstrip(" ;\t\r\n")
        match = CONNECTION_ENTRY.match(connection)
        if not match:
            raise ValueError(f"Invalid {setting} setting")
        key, single, double, plain = match.groups()
        key = "".join(key.casefold().split())
        if single is not None:
            value = single.replace("''", "'")
        elif double is not None:
            value = double.replace('""', '"')
        else:
            value = plain.strip()
        fields[key] = value
        connection = connection[match.end():]
    return fields


def postgres_parameters(connection, *, setting="WORKSHOP_DB_CONNECTION"):
    if connection.lower().startswith(("mysql://", "mariadb://")):
        raise ValueError(UNSUPPORTED)
    if connection.lower().startswith(("postgresql://", "postgres://")):
        return connection, {"connect_timeout": 5}
    fields = connection_fields(connection, setting=setting)
    provider = fields.pop("provider", "postgres").casefold()
    if provider in ("mysql", "mariadb"):
        raise ValueError(UNSUPPORTED)
    if provider not in ("postgres", "postgresql") or fields.keys() - POSTGRES_FIELDS.keys():
        raise ValueError(f"Use a PostgreSQL connection string or URL for {setting}")
    params = {POSTGRES_FIELDS[key]: value for key, value in fields.items()}
    if not {"host", "user", "dbname"} <= params.keys() or any(not params[key] for key in ("host","user","dbname")):
        raise ValueError("The PostgreSQL connection needs a host, database and username")
    if "sslmode" in params:
        mode = params["sslmode"].strip().casefold().replace(" ", "-")
        params["sslmode"] = {"verifyca":"verify-ca", "verifyfull":"verify-full"}.get(mode,mode)
    params.setdefault("connect_timeout", 5)
    return "", params


class Result:
    def __init__(self, rows, rowcount):
        self.rows = iter(rows)
        self.rowcount = rowcount

    def __iter__(self):
        return self.rows

    def fetchone(self):
        return next(self.rows,None)

    def fetchall(self):
        return list(self.rows)


class Connection:
    """Execute the queue's bound statements through the PostgreSQL driver."""

    def __init__(self, backend, error, connection):
        self.backend = backend
        self.error = error
        self.connection = connection

    def execute(self, statement, params=None):
        try:
            with self.connection.cursor() as cursor:
                cursor.execute(statement.replace("?", "%s"), params)
                return Result(cursor.fetchall() if cursor.description else (), cursor.rowcount)
        except self.error as error:
            raise self.operation_error(error) from None

    def executemany(self, statement, values):
        try:
            with self.connection.cursor() as cursor:
                cursor.executemany(statement.replace("?", "%s"), values)
        except self.error as error:
            raise self.operation_error(error) from None

    def operation_error(self, error):
        code = getattr(error,"sqlstate",None)
        if code is None and error.args and type(error.args[0]) is int:
            code = error.args[0]
        return DatabaseError(f"Workshop {self.backend} operation failed ({code or 'connection error'})")

    def executescript(self, script):
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)

    def __enter__(self):
        return self

    def __exit__(self, error, value, traceback):
        try:
            if error is None:
                self.connection.commit()
            else:
                self.connection.rollback()
        except self.error as problem:
            if error is None:
                raise self.operation_error(problem) from None

    def close(self):
        self.connection.close()


class Database:
    def __init__(self, path, connection):
        self.path = path
        self.driver = None
        self.backend = "SQLite"
        self.owner = None
        self.lost = False
        self.next_claim = 0
        self.owner_lock = threading.Lock()
        if connection:
            self.backend = "PostgreSQL"
            self.dsn,self.options = postgres_parameters(connection)
            try:
                import psycopg
            except ImportError:
                raise ValueError("Install requirements-workshop-postgres.txt and libpq for PostgreSQL support") from None
            self.driver = psycopg
            self.error = psycopg.Error

    def open_server(self, *, autocommit=False):
        try:
            connection = self.driver.connect(self.dsn, **self.options, autocommit=autocommit)
        except (self.error, OSError, ValueError, RuntimeError):
            raise DatabaseError(f"Could not connect to the configured Workshop {self.backend} database") from None
        return Connection(self.backend,self.error,connection)

    def acquire(self):
        if self.driver is None:
            return
        owner = self.open_server(autocommit=True)
        try:
            available, = owner.execute("SELECT pg_try_advisory_lock(?)", (OWNER_LOCK,)).fetchone()
            if not available:
                raise DatabaseError(f"Another Workshop service owns this {self.backend} database")
        except BaseException:
            owner.close()
            raise
        self.owner = owner

    def connect(self):
        if self.driver is None:
            return sqlite3.connect(self.path, timeout=10)
        self.check_owner()
        return self.open_server()

    def check_owner(self):
        if self.driver is None:
            return
        with self.owner_lock:
            if self.owner is not None:
                try:
                    self.owner.execute("SELECT 1").fetchone()
                    return
                except DatabaseError:
                    self.owner.close()
                    self.owner = None
                    self.lost = True
            if not self.lost or time.monotonic() < self.next_claim:
                raise DatabaseError(f"The Workshop does not hold its {self.backend} database")
            # The database restarted or the connection dropped, which also released the lock.
            self.next_claim = time.monotonic() + RECLAIM_SECONDS
            self.acquire()
            self.lost = False

    def close(self):
        with self.owner_lock:
            self.lost = False
            if self.owner is not None:
                self.owner.close()
                self.owner = None


def write_lock(connection):
    if isinstance(connection, Connection):
        connection.execute("SELECT pg_advisory_xact_lock(?)", (WRITE_LOCK,))
    else:
        connection.execute("BEGIN IMMEDIATE")


def table_columns(connection, table):
    if isinstance(connection, Connection):
        return {row[0] for row in connection.execute("""SELECT column_name FROM information_schema.columns
                  WHERE table_name=? AND table_schema=current_schema()""",(table,))}
    return {row[0] for row in connection.execute("SELECT name FROM pragma_table_info(?)",(table,))}


def json_field(connection, column, field, *, integer=False):
    if isinstance(connection, Connection):
        value = f"({column}::jsonb ->> '{field}')"
        return f"{value}::integer" if integer else value
    return f"json_extract({column},'$.{field}')"


def task_index(connection, name, columns, where=""):
    connection.execute(f"CREATE INDEX IF NOT EXISTS {name} ON tasks({columns}){where}")
