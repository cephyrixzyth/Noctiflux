"""Storage connections for the Forge queue."""

import hashlib
import re
import sqlite3
import threading
from urllib.parse import parse_qsl, unquote, urlsplit


OWNER_LOCK = 0x48464F5247450001
WRITE_LOCK = OWNER_LOCK + 1
POSTGRES_FIELDS = {
    "host": "host", "server": "host", "port": "port", "database": "dbname",
    "username": "user", "user": "user", "userid": "user",
    "password": "password", "pwd": "password", "sslmode": "sslmode",
    "sslrootcert": "sslrootcert", "rootcertificate": "sslrootcert",
    "timeout": "connect_timeout", "connecttimeout": "connect_timeout",
}
MYSQL_FIELDS = {
    "host":"host", "server":"host", "port":"port", "database":"database", "username":"user",
    "user":"user", "userid":"user", "uid":"user", "password":"password", "pwd":"password",
    "timeout":"connect_timeout", "connecttimeout":"connect_timeout", "sslmode":"sslmode",
    "sslca":"ssl_ca", "sslrootcert":"ssl_ca", "rootcertificate":"ssl_ca", "unixsocket":"unix_socket",
}
CONNECTION_ENTRY = re.compile(
    r'''\s*([^;=]+?)\s*=\s*(?:'((?:[^']|'')*)'|"((?:[^"]|"")*)"|([^;"']*))\s*(?:;|$)'''
)


class DatabaseError(Exception):
    pass


def connection_fields(connection, *, setting="FORGE_DB_CONNECTION"):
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


def postgres_parameters(connection, *, setting="FORGE_DB_CONNECTION"):
    if connection.lower().startswith(("postgresql://", "postgres://")):
        return connection, {"connect_timeout": 5}
    fields = connection_fields(connection, setting=setting)
    provider = fields.pop("provider", "postgres").casefold()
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


def mysql_parameters(connection, *, setting="FORGE_DB_CONNECTION"):
    try:
        if connection.lower().startswith(("mysql://", "mariadb://")):
            url = urlsplit(connection)
            fields = {key.casefold().replace("_",""):value for key,value in parse_qsl(url.query)}
            fields.update(host=url.hostname or "",port=str(3306 if url.port is None else url.port),
                          database=unquote(url.path.removeprefix("/")),user=unquote(url.username or ""),
                          password=unquote(url.password or ""))
            if url.fragment:
                raise ValueError
        else:
            fields = connection_fields(connection, setting=setting)
        provider = fields.pop("provider","mysql").casefold()
        if provider not in ("mysql","mariadb") or fields.keys() - MYSQL_FIELDS.keys():
            raise ValueError
        params = {MYSQL_FIELDS[key]:value for key,value in fields.items()}
        if not params.get("user") or not params.get("database") or not (params.get("host") or params.get("unix_socket")):
            raise ValueError
        params["port"] = int(params.get("port",3306))
        params["connect_timeout"] = int(params.get("connect_timeout",5))
        if not (1 <= params["port"] <= 65535 and 1 <= params["connect_timeout"] <= 120):
            raise ValueError
        tls = params.pop("sslmode","preferred").casefold().replace("-","").replace(" ","")
        if tls not in ("preferred","none","disable","disabled","require","required","verifyca","verifyfull"):
            raise ValueError
    except ValueError:
        raise ValueError(f"Invalid MySQL or MariaDB {setting} setting") from None
    if tls in ("none","disable","disabled"):
        params["ssl_disabled"] = True
    elif tls in ("require","required"):
        params["ssl"] = {"verify_mode":False,"check_hostname":False}
    elif tls != "preferred":
        params["ssl_verify_cert"] = tls.startswith("verify")
        params["ssl_verify_identity"] = tls=="verifyfull"
    return params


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
    """Execute the queue's bound statements through either server driver."""

    def __init__(self, backend, error, connection, lock_name):
        self.backend = backend
        self.error = error
        self.connection = connection
        self.lock_name = lock_name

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
        return DatabaseError(f"Forge {self.backend} operation failed ({code or 'connection error'})")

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
        self.lock_name = None
        self.owner = None
        self.owner_lock = threading.Lock()
        if connection:
            if "://" in connection.split(";",1)[0]:
                mysql = connection.lower().startswith(("mysql://","mariadb://"))
            else:
                fields = connection_fields(connection)
                provider = fields.get("provider","").casefold()
                mysql = provider in ("mysql","mariadb") or (not provider and ("uid" in fields or fields.get("port")=="3306"))
            if mysql:
                self.backend = "MySQL"
                self.options = mysql_parameters(connection)
                try:
                    import pymysql
                except ImportError:
                    raise ValueError("Install requirements-forge-mysql.txt for MySQL or MariaDB support") from None
                self.driver = pymysql
                self.error = pymysql.MySQLError
            else:
                self.backend = "PostgreSQL"
                self.dsn,self.options = postgres_parameters(connection)
                try:
                    import psycopg
                except ImportError:
                    raise ValueError("Install requirements-forge-postgres.txt and libpq for PostgreSQL support") from None
                self.driver = psycopg
                self.error = psycopg.Error

    def open_server(self, *, autocommit=False):
        try:
            if self.backend=="MySQL":
                connection = self.driver.connect(**self.options,charset="utf8mb4",autocommit=autocommit)
            else:
                connection = self.driver.connect(self.dsn, **self.options, autocommit=autocommit)
        except (self.error, OSError, ValueError, RuntimeError):
            raise DatabaseError(f"Could not connect to the configured Forge {self.backend} database") from None
        return Connection(self.backend,self.error,connection,self.lock_name)

    def acquire(self):
        if self.driver is None:
            return
        owner = self.open_server(autocommit=True)
        try:
            if self.backend=="MySQL":
                database, ignore_case = owner.execute("SELECT DATABASE(), @@lower_case_table_names").fetchone()
                identity = database.casefold() if ignore_case else database
                self.lock_name = "hf-forge:"+hashlib.sha256(identity.encode()).hexdigest()[:48]
                available, = owner.execute("SELECT GET_LOCK(?,0)", (self.lock_name+":owner",)).fetchone()
            else:
                available, = owner.execute("SELECT pg_try_advisory_lock(?)", (OWNER_LOCK,)).fetchone()
            if not available:
                raise DatabaseError(f"Another Forge service owns this {self.backend} database")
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
            if self.owner is None:
                raise DatabaseError(f"Forge no longer owns its {self.backend} database")
            self.owner.execute("SELECT 1").fetchone()

    def close(self):
        with self.owner_lock:
            if self.owner is not None:
                self.owner.close()
                self.owner = None


def mysql_connection(connection):
    return isinstance(connection,Connection) and connection.backend=="MySQL"


def write_lock(connection):
    if mysql_connection(connection):
        acquired, = connection.execute("SELECT GET_LOCK(?,10)",(connection.lock_name+":write",)).fetchone()
        if not acquired:
            raise DatabaseError("Timed out waiting to update the Forge MySQL database")
    elif isinstance(connection, Connection):
        connection.execute("SELECT pg_advisory_xact_lock(?)", (WRITE_LOCK,))
    else:
        connection.execute("BEGIN IMMEDIATE")


def table_columns(connection, table):
    if isinstance(connection, Connection):
        schema = "DATABASE()" if mysql_connection(connection) else "current_schema()"
        return {row[0] for row in connection.execute(f"""SELECT column_name FROM information_schema.columns
                  WHERE table_name=? AND table_schema={schema}""",(table,))}
    return {row[0] for row in connection.execute("SELECT name FROM pragma_table_info(?)",(table,))}


def json_field(connection, column, field, *, integer=False):
    if mysql_connection(connection):
        value = f"JSON_UNQUOTE(JSON_EXTRACT({column},'$.{field}'))"
        return f"CAST({value} AS SIGNED)" if integer else value
    if isinstance(connection, Connection):
        value = f"({column}::jsonb ->> '{field}')"
        return f"{value}::integer" if integer else value
    return f"json_extract({column},'$.{field}')"


def task_index(connection, name, columns, where=""):
    if mysql_connection(connection):
        present = connection.execute("""SELECT 1 FROM information_schema.statistics
            WHERE table_schema=DATABASE() AND table_name='tasks' AND index_name=?""",(name,)).fetchone()
        if not present:
            connection.execute(f"CREATE INDEX {name} ON tasks({columns})")
    else:
        connection.execute(f"CREATE INDEX IF NOT EXISTS {name} ON tasks({columns}){where}")
