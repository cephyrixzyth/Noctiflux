"""Expire aged FileDrop-owned copies while retaining job and receipt metadata."""

from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timedelta
import errno
import json
import logging
import os
from pathlib import Path
import stat
import uuid

import drop_credits
import library_inputs
import native_files


LOG = logging.getLogger(__name__)
ARCHIVE_OUTPUTS = "restored-filedrop"
PREVIOUS_OUTPUTS_TABLE = "drop_previous_outputs"
RETAINED_SOURCE = ""
RETAINED_REPORTED_PATH = "/:"
PREVIOUS_OUTPUTS_SCHEMA = f"CREATE TABLE {PREVIOUS_OUTPUTS_TABLE}(job TEXT PRIMARY KEY, name TEXT NOT NULL)"
PREVIOUS_OUTPUT_TRIGGERS = {
    "retain_drop_previous_output": ("jobs", f"""CREATE TRIGGER retain_drop_previous_output AFTER UPDATE OF status ON jobs
        WHEN NEW.status='Queued' AND OLD.status='Complete' AND OLD.result<>''
        BEGIN
            INSERT INTO {PREVIOUS_OUTPUTS_TABLE}(job,name)
            SELECT NEW.id,OLD.result FROM drop_submissions s JOIN drop_owners o ON o.job=s.job
            WHERE s.job=NEW.id AND s.relative IS NOT NULL AND s.digest NOT LIKE '{drop_credits.ARCHIVED_RECEIPT_PREFIX}%'
            ON CONFLICT(job) DO UPDATE SET name=excluded.name;
        END"""),
    "remove_drop_previous_output": ("drop_submissions", f"""CREATE TRIGGER remove_drop_previous_output
        AFTER DELETE ON drop_submissions BEGIN DELETE FROM {PREVIOUS_OUTPUTS_TABLE} WHERE job=OLD.job; END"""),
}


def setup(con):
    con.execute(PREVIOUS_OUTPUTS_SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))
    for _, ddl in PREVIOUS_OUTPUT_TRIGGERS.values():
        con.execute(ddl.replace("CREATE TRIGGER ", "CREATE TRIGGER IF NOT EXISTS ", 1))


TERMINAL = f"""SELECT j.id,o.user,
    CASE WHEN s.digest LIKE '{drop_credits.ARCHIVED_RECEIPT_PREFIX}%' THEN 1 ELSE 0 END
    FROM jobs j LEFT JOIN drop_owners o ON o.job=j.id LEFT JOIN drop_submissions s ON s.job=j.id
    WHERE (o.job IS NOT NULL OR s.job IS NOT NULL) AND j.status IN ('Complete','Failed','Cancelled')
      AND NOT EXISTS (SELECT 1 FROM failure_runs r WHERE r.job=j.id
                      AND r.status NOT IN ('Complete','Failed'))"""
MISSING_PATH = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}
UPLOAD_RECORD = ".filedrop-upload.json"


class OwnedUpload:
    """Bind the FileDrop input to its account directory and original file identity."""

    def __init__(self, data, key, storage, record):
        self.data = data.resolve()
        self.key = key
        self.storage = storage
        self.record = record

    @property
    def path(self):
        return self.data / self.storage

    @property
    def marker(self):
        return self.data / self.key / UPLOAD_RECORD

    def matches_output_dir(self, folder):
        return folder == str(self.path.parents[2] / "processed" / self.path.parent.name)

    @classmethod
    def load(cls, data, key, *, owner=None, relative=None):
        from drop import storage_relative

        if canonical_uuid(key) is None:
            return None
        try:
            with library_inputs.parent_directory(data.resolve() / key) as parent:
                with library_inputs.open_file(parent, UPLOAD_RECORD) as reader:
                    record = json.load(reader)
        except FileNotFoundError:
            return None
        if not isinstance(record, dict):
            raise ValueError("Invalid FileDrop upload record")
        storage = storage_relative(record.get("relative"), record.get("owner"), key)
        identity = record.get("identity")
        if (storage is None or not isinstance(identity, list) or len(identity) != 2
                or any(type(value) is not int or value < 0 for value in identity)
                or (owner is not None and storage != storage_relative(relative, owner, key))):
            raise ValueError("FileDrop upload record does not match its submission")
        return cls(data, key, storage, record)

    @classmethod
    def create(cls, data, key, owner, relative):
        from drop import storage_relative
        from libraries import save_receipt

        storage = storage_relative(relative, owner, key)
        if storage is None:
            raise ValueError("Invalid FileDrop upload path")
        upload = cls(data, key, storage, {"owner": owner, "relative": storage.as_posix()})
        parent_path = upload.data / key
        with ExitStack() as stack:
            source = stack.enter_context(library_inputs.parent_directory(parent_path))
            destination = stack.enter_context(library_inputs.parent_directory(upload.data))
            for part in storage.parts[:-1]:
                destination = library_inputs.open_child(destination, part, stack, create=True)
            with library_inputs.open_file(source, "input") as reader:
                expected = native_files.identity(os.fstat(reader.fileno()))
                upload.record["identity"] = expected
                if isinstance(destination, Path):
                    # A Windows reader can deny delete access through another hard link.
                    native_files.publish_filedrop_file(reader, destination, storage.name)
                    expected = native_files.identity(library_inputs.current_file_stat(destination, storage.name))
                    upload.record["identity"] = expected
                else:
                    os.link("input", storage.name, src_dir_fd=source, dst_dir_fd=destination, follow_symlinks=False)
                try:
                    info = library_inputs.current_file_stat(destination, storage.name)
                    if native_files.identity(info) != expected:
                        raise ValueError("FileDrop upload changed while creating its owned path")
                    save_receipt(upload.marker, upload.record)
                except BaseException:
                    upload.remove_source()
                    raise
        return upload

    @contextmanager
    def source(self):
        with library_inputs.parent_directory(self.path.parent) as parent:
            with library_inputs.open_file(parent, self.storage.name) as reader:
                info = os.fstat(reader.fileno())
                if native_files.identity(info) != self.record["identity"]:
                    raise ValueError("The FileDrop source was replaced")
            yield parent, info

    def exists(self):
        try:
            with self.source():
                return True
        except FileNotFoundError:
            return False

    def open_source(self):
        with self.source() as (parent, info):
            return library_inputs.open_file(parent, self.storage.name, native_files.signature(info))

    def remove_source(self):
        try:
            with self.source() as (parent, info):
                expected = native_files.signature(info)
                if isinstance(parent, Path):
                    from windows_files import remove_open_file

                    with library_inputs.open_file(parent, self.storage.name, expected, delete=True) as source:
                        remove_open_file(source.fileno())
                else:
                    native_files.remove_verified(parent, self.storage.name, expected)
        except FileNotFoundError:
            pass

    def consume(self, destination, filename, working):
        from libraries import save_receipt

        with self.source() as (parent, info):
            expected = native_files.signature(info)
            self.record["moved_to"] = filename
            save_receipt(self.marker, self.record)
            if native_files.identity(os.fstat(working.fileno())) == self.record["identity"] and isinstance(parent, int):
                with native_files.claim_verified(parent, self.storage.name, expected) as (held, _):
                    os.replace("claimed", filename, src_dir_fd=held, dst_dir_fd=destination)
                    try:
                        os.unlink("claimed", dir_fd=held)
                    except FileNotFoundError:
                        pass
            else:
                native_files.publish_filedrop_file(working, destination, filename)
                self.remove_source()

    def rebind_restored_input(self):
        from libraries import save_receipt
        from library_output import same_bytes

        try:
            with library_inputs.parent_directory(self.path.parent) as source:
                with library_inputs.open_file(source, self.storage.name) as original:
                    with library_inputs.parent_directory(self.marker.parent) as workspace:
                        with library_inputs.open_file(workspace, "input") as backup:
                            if not same_bytes(original, backup):
                                raise ValueError("Restored FileDrop source differs from its snapshot")
                    self.record["identity"] = native_files.identity(os.fstat(original.fileno()))
        except FileNotFoundError:
            return
        save_receipt(self.marker, self.record)

    def consume_staged_move(self, filename):
        from libraries import save_receipt

        if not published_path(self.data, self.record["owner"], self.key, filename):
            raise ValueError("The FileDrop publication is missing")
        self.record["moved_to"] = filename
        save_receipt(self.marker, self.record)
        self.remove_source()


class RemoteUpload:
    def __init__(self, path, output, report):
        self.path = Path(path)
        self.output = output
        self.report = report
        self.available = True

    def matches_output_dir(self, folder):
        return folder == self.output

    def exists(self):
        return self.available

    def consume(self, destination, filename, working):
        native_files.publish_filedrop_file(working, destination, filename)
        self.report(filename)
        self.available = False


def owned_upload(con, data, job):
    if canonical_uuid(job) is None or not (data / job / UPLOAD_RECORD).exists():
        return None
    row = con.execute("""SELECT o.user,s.relative FROM drop_submissions s
                         JOIN drop_owners o ON o.job=s.job WHERE s.job=?""", (job,)).fetchone()
    return OwnedUpload.load(data, job, owner=row[0], relative=row[1]) if row else None


def rebind_restored_uploads(con, data):
    for marker in data.glob(f"*/{UPLOAD_RECORD}"):
        if upload := owned_upload(con, data, marker.parent.name):
            upload.rebind_restored_input()


def check_queued_upload(con, data, job, steps, agent_name):
    try:
        upload = owned_upload(con, data, job)
        if upload is None and con.execute("SELECT 1 FROM drop_submissions WHERE job=? AND digest=?",
                                          (job, drop_credits.MISSING_RESTORED_SOURCE_PREFIX + job)).fetchone():
            con.execute("UPDATE jobs SET status='Running' WHERE id=?", (job,))
            con.execute("UPDATE report_jobs SET agent=?, output_bytes=0 WHERE job=?", (agent_name, job))
            con.execute("UPDATE jobs SET status='Failed',stage='' WHERE id=?", (job,))
            con.execute("INSERT INTO events(job,message,source) VALUES(?, 'Library file does not exist', 'runner')",
                        (job,))
            return False
        if upload is None and isinstance(steps, str) and '"blueprint"' in steps and (data / job / "input").is_file():
            from agent_flow_plans import native_document

            definition = native_document(json.loads(steps))
        else:
            definition = None
        if definition and definition.get("kind") == "drop":
            row = con.execute("""SELECT o.user,s.relative FROM drop_submissions s
                JOIN drop_owners o ON o.job=s.job JOIN jobs j ON j.id=s.job
                JOIN report_jobs r ON r.job=j.id
                WHERE j.id=? AND r.attempt=0 AND s.relative IS NOT NULL
                  AND json_extract(j.steps,'$.blueprint.kind')='drop'
                  AND NOT EXISTS(SELECT 1 FROM report_previous_job_times WHERE job=j.id)""", (job,)).fetchone()
            if row:
                upload = OwnedUpload.create(data, job, *row)
        if upload is None or upload.exists():
            return True
    except (OSError, ValueError):
        con.execute("UPDATE jobs SET status='Failed',stage='The FileDrop source was replaced' WHERE id=?", (job,))
        return False
    refunded = con.execute("SELECT 1 FROM drop_refunds WHERE job=?", (job,)).fetchone()
    con.execute("UPDATE jobs SET status='Failed',stage='' WHERE id=?", (job,))
    con.execute("""UPDATE report_jobs SET
        started=(SELECT started FROM report_previous_job_times WHERE job=report_jobs.job),
        finished=COALESCE((SELECT finished FROM report_previous_job_times WHERE job=report_jobs.job), finished)
        WHERE job=?""", (job,))
    filename = upload.record.get("moved_to")
    if refunded and published_path(data, upload.record["owner"], job, filename):
        from time import time

        con.execute("""UPDATE drop_users SET tokens=tokens+
            (SELECT cost FROM drop_owners WHERE job=?),modified=?
            WHERE id=(SELECT user FROM drop_owners WHERE job=?)""", (job, time(), job))
    con.execute("""INSERT INTO events(job,message,source)
                   VALUES(?, 'Library file does not exist', 'runner')""", (job,))
    return False


def canonical_uuid(value):
    try:
        identifier = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    return str(identifier) if value in (identifier.hex, str(identifier)) else None


@contextmanager
def open_directory(path):
    with ExitStack() as stack:
        try:
            descriptor = stack.enter_context(library_inputs.parent_directory(path))
        except OSError as error:
            if error.errno not in MISSING_PATH:
                raise
            descriptor = None
        yield descriptor


def age_candidates(descriptor, names, cutoff):
    candidates = []
    for name in names:
        try:
            info = library_inputs.stat_child(descriptor, name)
            if not stat.S_ISREG(info.st_mode):
                continue
            if isinstance(descriptor, Path):
                info = library_inputs.current_file_stat(descriptor, name)
            created = native_files.creation_ns(info, (descriptor, name))
            if created is not None and created <= cutoff:
                candidates.append((name, native_files.signature(info)))
        except FileNotFoundError:
            continue
    return candidates


def directory_candidates(root, terminal, cutoff, stack):
    key, owner, archived = terminal
    # A submission made without an account has no owner; its job folder still expires.
    job_id, user_id = canonical_uuid(key), canonical_uuid(owner) if owner else None
    if not job_id or (owner and not user_id):
        return []
    if archived:
        folders = [(root / ARCHIVE_OUTPUTS / key, None)]
    else:
        folders = [(root / key, ("input", "output"))]
        if user_id:
            user = root / "file-drop-users" / user_id
            folders += [(user / area / job_id, None) for area in ("unprocessed", "processed")]
    pending = []
    for folder, names in folders:
        descriptor = stack.enter_context(open_directory(folder))
        if descriptor is None:
            continue
        children = names if names is not None else library_inputs.list_directory(descriptor)
        for name, identity in age_candidates(descriptor, children, cutoff):
            pending.append((descriptor, name, identity))
    return pending


def sweep(database, data, *, now):
    cutoff = int((datetime.fromtimestamp(now) - timedelta(days=7)).timestamp() * 1_000_000_000)
    root = data.resolve()
    with closing(database()) as con:
        terminal = con.execute(TERMINAL).fetchall()
    removed = 0
    for job in terminal:
        try:
            with ExitStack() as stack:
                pending = directory_candidates(root, job, cutoff, stack)
                if not pending:
                    continue
                with closing(database()) as con, con:
                    con.execute("BEGIN IMMEDIATE")
                    current = (con.execute(TERMINAL + " AND j.id=? AND o.user=?", job[:2]) if job[1] is not None
                               else con.execute(TERMINAL + " AND j.id=? AND o.user IS NULL", job[:1])).fetchone()
                    if current is None or tuple(current) != tuple(job):
                        continue
                    unlinked = set()
                    for descriptor, name, identity in pending:
                        try:
                            original = identity.rsplit(":", 1)[0]
                            if original in unlinked:
                                actual = native_files.signature(library_inputs.current_file_stat(descriptor, name))
                                if actual.rsplit(":", 1)[0] == original:
                                    identity = actual
                            if isinstance(descriptor, Path):
                                from windows_files import remove_open_file

                                with library_inputs.open_file(descriptor, name, identity, delete=True) as source:
                                    remove_open_file(source.fileno())
                            else:
                                native_files.remove_verified(descriptor, name, identity)
                            removed += 1
                            unlinked.add(original)
                        except FileNotFoundError:
                            continue
                        except (OSError, ValueError):
                            LOG.warning("Could not expire a FileDrop file for job %s", job[0])
        except OSError:
            LOG.warning("Could not inspect FileDrop storage for job %s", job[0])
    return removed


def submission_file_available(data, key, filename):
    if not native_files.leaf(key):
        return False
    try:
        with open_directory(data.resolve() / key) as descriptor:
            return descriptor is not None and stat.S_ISREG(
                library_inputs.stat_child(descriptor, filename).st_mode)
    except OSError:
        return False


def publication_directory(data, owner, key, filename):
    if not owner or not native_files.leaf(filename):
        return None
    user, job = canonical_uuid(owner), canonical_uuid(key)
    if not user or not job:
        return None
    return data.resolve() / "file-drop-users" / user / "processed" / job


def published_path(data, owner, key, filename):
    folder = publication_directory(data, owner, key, filename)
    if folder is None:
        return None
    try:
        with open_directory(folder) as descriptor:
            if descriptor is not None and stat.S_ISREG(library_inputs.stat_child(descriptor, filename).st_mode):
                return str(folder / filename)
    except (OSError, ValueError):
        return None
    return None


def open_published_output(data, owner, key, filename):
    folder = publication_directory(data, owner, key, filename)
    if folder is None:
        raise FileNotFoundError(filename)
    with open_directory(folder) as descriptor:
        if descriptor is None:
            raise FileNotFoundError(filename)
        return library_inputs.open_file(descriptor, filename)


def retained_path(con, data, owner, key, selection):
    if selection.startswith(RETAINED_REPORTED_PATH):
        return selection.removeprefix(RETAINED_REPORTED_PATH)
    if selection != RETAINED_SOURCE:
        return published_path(data, owner, key, selection)
    try:
        if (upload := owned_upload(con, data, key)) and upload.exists():
            return str(upload.path)
    except (OSError, ValueError):
        pass
    return None


def open_retained_output(con, data, owner, key, selection):
    if selection.startswith(RETAINED_REPORTED_PATH):
        raise FileNotFoundError(key)
    if selection != RETAINED_SOURCE:
        return open_published_output(data, owner, key, selection), selection
    if upload := owned_upload(con, data, key):
        return upload.open_source(), upload.storage.name
    raise FileNotFoundError(key)


def retain_previous_output(con, key, selection):
    con.execute("""INSERT INTO drop_previous_outputs(job,name) VALUES(?,?)
                   ON CONFLICT(job) DO UPDATE SET name=excluded.name""", (key, selection))


def retain_failed_source(con, upload):
    try:
        available = upload.exists()
    except (OSError, ValueError):
        available = False
    if available:
        retain_previous_output(con, upload.key, RETAINED_SOURCE)


def retain_failed_reported_path(con, key, path):
    retain_previous_output(con, key, RETAINED_REPORTED_PATH + path)


def retain_failed_publication(con, data, key, path):
    if not path:
        return
    owner = con.execute("SELECT user FROM drop_owners WHERE job=?", (key,)).fetchone()
    name = Path(path).name
    if owner and published_path(data, owner[0], key, name) == path:
        retain_previous_output(con, key, name)


def output_available(data, key):
    return submission_file_available(data, key, "output")


def input_available(data, key):
    return submission_file_available(data, key, "input")


def archive_output_name(data, key):
    if not canonical_uuid(key):
        return None
    try:
        with open_directory(data.resolve() / ARCHIVE_OUTPUTS / key) as descriptor:
            if descriptor is None:
                return None
            entries = library_inputs.list_directory(descriptor)
            if len(entries) == 1 and native_files.leaf(entries[0]) and stat.S_ISREG(
                    library_inputs.stat_child(descriptor, entries[0]).st_mode):
                return entries[0]
    except (OSError, ValueError):
        pass
    return None


def open_output(data, key, *, archived_name=None, failed_input=False):
    if not native_files.leaf(key) or (archived_name is not None and not native_files.leaf(archived_name)):
        raise FileNotFoundError(key)
    folder = data.resolve() / key if archived_name is None else data.resolve() / ARCHIVE_OUTPUTS / key
    with open_directory(folder) as descriptor:
        if descriptor is None:
            raise FileNotFoundError(key)
        filename = archived_name if archived_name is not None else ("input" if failed_input else "output")
        return library_inputs.open_file(descriptor, filename)
