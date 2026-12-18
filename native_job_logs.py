"""Import job logs and thumbnails stored beside SQLite backup."""

import gzip
from itertools import islice
import os
import re
import time
import zlib

import library_inputs
import native_files
THUMBNAIL_LIMIT = 4 * 1024 * 1024
LOG_ESCAPE = str.maketrans({"&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;",
                            **{chr(code): f"&#{code};" for code in range(160, 256)}})
LOG_TIMESTAMP = r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]+"
JOINED_LOG_TIMESTAMP = re.compile(r"(?<=\S)(?=" + LOG_TIMESTAMP + r")")
LOG_PREFIX = re.compile(
    r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{4})"
    r" - (?P<level>INFO|WARN|DBUG|ERRR) -> (?P<message>.*)"
)
LOG_PROPERTY = re.compile(r"(?P<name>[^\s\[][^:]+[^\s:]):(?P<value>\s.*)?")
LOG_INLINE = re.compile(
    r"(?P<time>[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]+)"
    r"|(?P<quote>'[^'<>]+')"
    r"|(?P<http_method>\[(?:GET|POST|PUT|DELETE)\])"
    r"|(?P<url>(?:https?|ftps?)://[^\s<>\"]+)"
)
RUNNER_BOUNDARY_TABLE = "runner_log_boundaries"
RUNNER_BOUNDARY_START = "start_runner_log_attempt"
RUNNER_BOUNDARY_SCHEMA = """CREATE TABLE runner_log_boundaries(
    job TEXT PRIMARY KEY, after_event INTEGER NOT NULL)"""
RUNNER_BOUNDARY_TRIGGERS = {
    "delete_runner_log_boundary": """CREATE TRIGGER delete_runner_log_boundary AFTER DELETE ON jobs
BEGIN
    DELETE FROM runner_log_boundaries WHERE job=OLD.id;
END""",
    RUNNER_BOUNDARY_START: """CREATE TRIGGER start_runner_log_attempt AFTER UPDATE OF status ON jobs
WHEN NEW.status='Running' AND COALESCE(OLD.status,'')<>'Running'
AND (EXISTS(SELECT 1 FROM events WHERE job=NEW.id AND source IN ('runner','legacy'))
     OR EXISTS(SELECT 1 FROM native_job_logs WHERE job=NEW.id AND kind IN ('runner','runner-html')))
BEGIN
    DELETE FROM runner_log_boundaries WHERE job=NEW.id;
    INSERT INTO runner_log_boundaries(job,after_event)
    VALUES(NEW.id,(SELECT COALESCE(MAX(rowid),0) FROM events WHERE job=NEW.id));
END""",
}


def setup(con):
    con.execute("""CREATE TABLE IF NOT EXISTS native_job_logs(
        job TEXT NOT NULL, kind TEXT NOT NULL, content BLOB NOT NULL, written_at REAL NOT NULL,
        PRIMARY KEY(job,kind))""")
    if "written_at" not in {row[1] for row in con.execute("PRAGMA table_info(native_job_logs)")}:
        con.execute("ALTER TABLE native_job_logs ADD COLUMN written_at REAL")
        con.execute("UPDATE native_job_logs SET written_at=unixepoch()")
    con.execute("""CREATE TRIGGER IF NOT EXISTS delete_native_job_logs AFTER DELETE ON jobs
        BEGIN DELETE FROM native_job_logs WHERE job=OLD.id; END""")
    con.execute(RUNNER_BOUNDARY_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    cleanup = RUNNER_BOUNDARY_TRIGGERS["delete_runner_log_boundary"]
    con.execute(cleanup.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))
    if {"rowid", "source"} <= {row[1] for row in con.execute("PRAGMA table_info(events)")}:
        install_runner_boundary_start(con)


def install_runner_boundary_start(con):
    start = RUNNER_BOUNDARY_TRIGGERS[RUNNER_BOUNDARY_START]
    con.execute(start.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))


def text(con, key, kind):
    row = con.execute("SELECT content FROM native_job_logs WHERE job=? AND kind=?", (key,kind)).fetchone()
    return zlib.decompress(row[0]).decode("utf-8") if row else None


def runner_boundary(con, key):
    row = con.execute("SELECT after_event FROM runner_log_boundaries WHERE job=?", (key,)).fetchone()
    return row[0] if row else None


def keep_retired_logs(con, key, logs):
    con.executemany(
        "INSERT INTO native_job_logs(job,kind,content,written_at) VALUES(?,?,?,?)",
        [(key, "retired-" + kind, zlib.compress(content.encode()), time.time())
         for kind, content in logs.items() if content or kind == "runner-plain"],
    )


def log_section(line):
    if line.startswith("===="):
        return '<span class="heading">' + line.translate(LOG_ESCAPE) + "</span>"
    if line.startswith("=== ") and line.endswith(" ==="):
        value = line[4:-4].translate(LOG_ESCAPE)
        return '<span class="heading">=== <span class="inner">' + value + "</span> ===</span>"
    if prefix := LOG_PREFIX.fullmatch(line):
        date, level, message = prefix.groups()
        return (f'<span class="line-prefix"><span class="date">{date}</span> - '
                f'<span class="logtype logtype-{level}">{level}</span> '
                '<span class="arrow">-&gt;</span></span> ' + log_section(message))
    if property_ := LOG_PROPERTY.fullmatch(line):
        name, value = property_.groups()
        return (f'<span class="key">{name.translate(LOG_ESCAPE)}:</span>'
                f'<span class="value">{log_section(value or "")}</span>')
    chunks = []
    end = 0
    for match in LOG_INLINE.finditer(line):
        chunks.append(line[end:match.start()].translate(LOG_ESCAPE))
        kind, value = match.lastgroup.replace("_", "-"), match[0]
        if kind == "quote":
            value = value[1:-1].translate(LOG_ESCAPE)
            chunks.append(f'&#39;<span class="quote">{value}</span>&#39;')
        else:
            chunks.append(f'<span class="{kind}">{value.translate(LOG_ESCAPE)}</span>')
        end = match.end()
    chunks.append(line[end:].translate(LOG_ESCAPE))
    return "".join(chunks)


def render_html(text, lines=0, *, completed=False):
    if lines and not completed:
        source = [line for line in text.split("\n") if line.rstrip("\r")]
        text = "\n".join(source[-lines:])
    text = JOINED_LOG_TIMESTAMP.sub("\n", text.replace("\r\n", "\n"))
    rows = (f'<div class="line">{log_section(line)}</div>\n' for line in text.split("\n") if line.strip())
    if lines and completed:
        rows = islice(rows, lines)
    return "".join(rows)


def html_prefix(content, lines):
    if not lines or not content:
        return content
    logical = content.replace("\r\n", "\n").replace("\r", "\n").removesuffix("\n")
    return "".join(line + "\n" for line in logical.split("\n", lines)[:lines])


def read_artifact(fd, name, limit, *, compressed=False):
    before = library_inputs.current_file_stat(fd, name)
    signature = native_files.signature(before)
    if before.st_size > limit:
        raise ValueError("Archived file exceeds its size limit")
    with library_inputs.open_file(fd, name, signature) as source:
        if compressed:
            with gzip.GzipFile(fileobj=source) as decoder:
                content = decoder.read(limit+1)
        else:
            content = source.read(limit+1)
        if native_files.signature(os.fstat(source.fileno())) != signature:
            raise ValueError("Archived file changed during import")
        if len(content) > limit:
            raise ValueError("Archived file exceeds its size limit")
        return content, before.st_mtime


def plain_log(content):
    text = content.decode("utf-8-sig").replace("\r\n","\n").replace("\r","\n")
    return (text if not text or text.endswith("\n") else text+"\n").encode("utf-8")


def thumbnail(fd, uid):
    image, written_at = read_artifact(fd,uid+".webp",THUMBNAIL_LIMIT)
    if (len(image) < 20 or image[:4] != b"RIFF" or image[8:12] != b"WEBP"
            or int.from_bytes(image[4:8],"little") != len(image)-8):
        raise ValueError("Invalid archived WebP thumbnail")
    return image, written_at
