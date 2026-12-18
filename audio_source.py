"""Preserve inode identity when adding inferred tags to a watched audio source."""

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
from tempfile import TemporaryDirectory

import native_files as fs


CONTEXT = "watchedAudioSource"
CAPABILITY = "X-Watched-Audio-Source"
ACTION = "tag-watched-audio-source"
STAMP_HEADER = "X-Watched-Audio-Stamp"
HASH_HEADER = "X-Watched-Audio-SHA256"
RESULT_HEADER = "X-Watched-Audio-Result"
ROOT = ".watched-audio-source"
CHUNK = 1024 * 1024
SUFFIXES = {".flac", ".aiff", ".aif", ".aifc", ".wav"}
JOB_KEY = re.compile(r"[0-9a-f]{32}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def nodes(plan):
    if isinstance(plan, dict):
        definitions = plan["definitions"].values() if "definitions" in plan else (plan,)
        for definition in definitions:
            yield from definition.get("nodes", ())


def source_step(kind, suffix):
    from native_convert import AUDIO_FILE, AUDIO_FLAC, AUDIO_PREDICATES

    return kind in (AUDIO_FILE, AUDIO_FLAC) or suffix == ".wav" and kind in AUDIO_PREDICATES


def enabled(plan, facts):
    if (os.name != "posix" or not isinstance(plan, dict) or "formulaDocument" in plan
            or not facts or facts.get("input_type") == "folder"):
        return False
    suffix = Path(facts.get("relative", "")).suffix.casefold()
    return suffix in SUFFIXES and any(source_step(node.get("native"), suffix) for node in nodes(plan))


def read(fd, offset, count):
    value = os.pread(fd, count, offset)
    if len(value) != count:
        raise ValueError("Audio source bytes changed during the tag update")
    return value


def checksum(fd, start, end):
    digest = sha256()
    for offset in range(start, end, CHUNK):
        digest.update(read(fd, offset, min(CHUNK, end - offset)))
    return digest.hexdigest()


def equal_range(first, second, start, end):
    for offset in range(start, end, CHUNK):
        count = min(CHUNK, end - offset)
        if read(first, offset, count) != read(second, offset, count):
            return False
    return True


def difference_span(before, after, old_size, new_size):
    common = min(old_size, new_size)
    start, end = common, new_size
    for offset in range(0, common, CHUNK):
        count = min(CHUNK, common - offset)
        left, right = read(before, offset, count), read(after, offset, count)
        if left != right:
            start = offset + next(i for i in range(count) if left[i] != right[i])
            break
    if old_size == new_size:
        while end > start:
            offset = max(start, end - CHUNK)
            left, right = read(before, offset, end - offset), read(after, offset, end - offset)
            if left != right:
                end = offset + next(i for i in reversed(range(end - offset)) if left[i] != right[i]) + 1
                break
            end = offset
    return start, end


def preserved_audio(fd, size):
    """Bind the encoding and sound data around an inferred tag update."""
    kind = read(fd, 0, 4)
    if kind == b"fLaC":
        offset = 4
        stream_info = None
        while offset + 4 <= size:
            header = read(fd, offset, 4)
            length = int.from_bytes(header[1:], "big")
            if offset == 4 and header[0] & 127 == 0 and length == 34 and offset + 4 + length <= size:
                stream_info = read(fd, offset + 4, length)
            offset += 4 + length
            if header[0] & 128 and stream_info is not None and offset < size:
                return kind, stream_info, checksum(fd, offset, size)
    if kind in (b"FORM", b"RIFF"):
        header = read(fd, 4, 8)
        form = header[4:]
        if kind == b"FORM" and form in (b"AIFF", b"AIFC"):
            byte_order, required, optional = "big", {b"COMM", b"SSND"}, set()
        elif kind == b"RIFF" and form == b"WAVE":
            byte_order, required, optional = "little", {b"fmt ", b"data"}, {b"fact"}
        else:
            raise ValueError("The encoded audio in the tag update could not be verified")
        offset, end = 12, int.from_bytes(header[:4], byte_order) + 8
        if offset <= end <= size:
            chunks = []
            while offset + 8 <= end:
                chunk = read(fd, offset, 8)
                content = offset + 8
                boundary = content + int.from_bytes(chunk[4:], byte_order)
                if boundary > end:
                    break
                if chunk[:4] in required or chunk[:4] in optional:
                    chunks.append((chunk, checksum(fd, content, boundary)))
                offset = boundary + (boundary - content) % 2
            if offset == end and required.issubset(chunk[:4] for chunk, _ in chunks):
                return form, chunks
    raise ValueError("The encoded audio in the tag update could not be verified")


def replay(source, before, after, record, persist):
    """Resume a write after checking every byte outside the active block."""
    old_size, new_size = record["sizes"]
    start, end = record["span"]
    cursor = record["cursor"]
    if not 0 <= start <= cursor <= end <= new_size:
        raise ValueError("Invalid audio source update cursor")
    state = os.fstat(source)
    size = state.st_size
    if size == new_size and equal_range(source, after, 0, new_size):
        return state
    uncertain = min(end, cursor + CHUNK)
    if not old_size <= size <= max(old_size, uncertain):
        raise ValueError("The source size changed outside the prepared tag update")
    if not equal_range(source, after, 0, cursor) or not equal_range(source, before, uncertain, size):
        raise ValueError("The source changed outside the prepared tag update")
    observed = read(source, cursor, max(0, min(size, uncertain) - cursor))
    previous = read(before, cursor, max(0, min(size, old_size, uncertain) - cursor))
    expected = read(after, cursor, len(observed))
    if (any(value != expected[i] and value != previous[i] for i, value in enumerate(observed[:len(previous)]))
            or observed[len(previous):] != expected[len(previous):]):
        raise ValueError("The source changed within the prepared tag update")
    while cursor < end:
        if fs.signature(os.fstat(source)) != fs.signature(state):
            raise ValueError("The source changed during the tag update")
        block = read(after, cursor, min(CHUNK, end - cursor))
        if os.pwrite(source, block, cursor) != len(block):
            raise OSError("Audio tagging wrote only part of the prepared block")
        os.fsync(source)
        state = os.fstat(source)
        cursor += len(block)
        record["cursor"] = cursor
        persist()
    if fs.signature(os.fstat(source)) != fs.signature(state):
        raise ValueError("The source changed during the tag update")
    os.ftruncate(source, new_size)
    os.fsync(source)
    if not equal_range(source, after, 0, new_size):
        raise ValueError("The completed tag update differs from the verified audio")
    return os.fstat(source)


def stage_fields(snapshot, path):
    from native_convert import AUDIO_FILE, audio_info, prepare, probe

    data = probe(snapshot)
    _, _, stream = audio_info(snapshot, data)
    format_name = data["format"].get("format_name")
    if format_name not in ("flac", "aiff", "wav"):
        return None
    _, operation = prepare(AUDIO_FILE, {}, snapshot, path.name, {}, original_name=str(path))
    if format_name == "wav":
        return dict(operation.model) if operation else {}
    tags = {key.casefold(): value for key, value in data["format"].get("tags", {}).items()}
    tags.update({key.casefold(): value for key, value in stream.get("tags", {}).items()})
    fields = {key: value for key, value in (operation.model if operation else {}).items()
              if key not in ("album", "album_artist")}
    if not tags.get("album") and path.parent.name:
        fields["Album"] = (operation.model.get("album") if operation else None) or path.parent.name
    if not tags.get("artist") and (artist := tags.get("album_artist") or path.parent.parent.name):
        fields["AlbumArtist"] = artist
    return fields


def load_job(con, job):
    from libraries import job_provenance, tracked_source

    row = con.execute("""SELECT j.steps,j.status,s.path,s.relative FROM jobs j
                         JOIN job_sources s ON s.job=j.id WHERE j.id=?""", (job,)).fetchone()
    facts = job_provenance(con, job)
    if not row or not facts or not tracked_source(con, job):
        raise ValueError("Audio tagging requires a watched library file")
    plan, status, path, relative = row
    expected = Path(facts["root"], *fs.relative_parts(facts["relative"]))
    if not expected.is_absolute() or relative != facts["relative"] or Path(path) != expected:
        raise ValueError("Audio tagging source differs from the queued library file")
    return json.loads(plan), status, expected, facts


def current_watched_generation(con, job):
    from libraries import tracked_source

    return tracked_source(con, job) is not None


@contextmanager
def open_source(path, facts, *, writable=True):
    import fcntl
    from library_output import source_parent_for_output

    with ExitStack() as stack:
        parent = source_parent_for_output(Path(facts["root"]), fs.relative_parts(facts["relative"])[:-1],
                                          facts["directories"], stack, removed=False)
        mode = os.O_RDWR if writable else os.O_RDONLY
        fd = os.open(path.name, mode | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        stack.callback(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def verify_entry():
            current = os.fstat(fd)
            child = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(current.st_mode) or fs.signature(current) != fs.signature(child):
                raise ValueError("The selected audio source identity changed")
            return current

        verify_entry()
        yield fd, verify_entry


def checkpoint(data, job):
    if not isinstance(job, str) or not JOB_KEY.fullmatch(job):
        raise ValueError("Invalid audio source job")
    return data / ROOT / job


def prepare_write(source, state, location, path):
    from libraries import save_receipt
    from native_convert import AUDIO_FILE, ConvertOperation

    location.parent.mkdir(mode=0o700, exist_ok=True)
    parent = os.open(location.parent.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)
    with TemporaryDirectory(prefix=".prepare-", dir=location.parent) as temporary:
        temp = Path(temporary)
        with (temp / "before").open("xb") as snapshot:
            for offset in range(0, state.st_size, CHUNK):
                snapshot.write(read(source, offset, min(CHUNK, state.st_size - offset)))
            snapshot.flush()
            os.fsync(snapshot.fileno())
        fields = stage_fields(temp / "before", path)
        if not fields:
            return fields is not None
        ConvertOperation(AUDIO_FILE, fields).run(temp / "before", temp / "after", path.name)
        with (temp / "before").open("rb") as old, (temp / "after").open("rb") as new:
            before, after = old.fileno(), new.fileno()
            os.fsync(after)
            sizes = [state.st_size, os.fstat(after).st_size]
            if preserved_audio(before, sizes[0]) != preserved_audio(after, sizes[1]):
                raise ValueError("Preparing source tags changed the encoded audio")
            hashes = [checksum(fd, 0, size) for fd, size in zip((before, after), sizes)]
            if hashes[0] == hashes[1]:
                return True
            if fs.signature(os.fstat(source)) != fs.signature(state):
                raise ValueError("The selected source changed while preparing its tags")
            span = difference_span(before, after, *sizes)
            save_receipt(temp / "receipt.json", {"signature": fs.signature(state), "identity": fs.identity(state),
                         "sizes": sizes, "hashes": hashes, "span": span, "cursor": span[0]})
        temp.rename(location)
        directory = os.open(location.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return True


def apply_prepared(con, job, source, state, location, facts, verify_entry, working, worker_digest=None):
    from libraries import save_receipt
    from library_output import marker

    receipt = location / "receipt.json"
    record = json.loads(receipt.read_bytes())
    if (fs.identity(state) != record["identity"]
            or facts["signature"] not in (record["signature"], record.get("finished"))):
        raise ValueError("Prepared tags belong to a different library file")
    if worker_digest is not None and worker_digest not in record["hashes"]:
        raise ValueError("The worker input differs from the prepared audio source")
    with (location / "before").open("rb") as old, (location / "after").open("rb") as new:
        before, after = old.fileno(), new.fileno()
        for fd, size, digest in zip((before, after), record["sizes"], record["hashes"], strict=True):
            if os.fstat(fd).st_size != size or checksum(fd, 0, size) != digest:
                raise ValueError("Prepared audio tag data changed")
        if working is not None:
            with working.open("rb") as original:
                fd = original.fileno()
                size = os.fstat(fd).st_size
                if not any(size == size_record and equal_range(fd, snapshot, 0, size)
                           for snapshot, size_record in zip((before, after), record["sizes"], strict=True)):
                    raise ValueError("The processing copy differs from the prepared audio source")
        if previous := record.get("finished"):
            if fs.signature(state) != previous or not equal_range(source, after, 0, state.st_size):
                raise ValueError("The updated audio source has been changed")
        else:
            if not record.get("active"):
                if fs.signature(state) != record["signature"]:
                    raise ValueError("The selected audio source changed before applying tags")
                record["active"] = True
                save_receipt(receipt, record)
            replay(source, before, after, record, lambda: save_receipt(receipt, record))
        final = verify_entry()
        record["finished"] = fs.signature(final)
        save_receipt(receipt, record)
    if working is not None:
        with TemporaryDirectory(prefix="audio-source-", dir=working.parent) as temporary:
            staged = Path(temporary) / "input"
            shutil.copyfile(location / "after", staged)
            staged.chmod(stat.S_IMODE(working.stat().st_mode))
            os.replace(staged, working)
    facts["signature"] = record["finished"]
    if "modified_ns" in facts:
        facts["modified_ns"] = final.st_mtime_ns
    con.execute("UPDATE job_provenance SET facts=? WHERE job=?", (json.dumps(facts), job))
    marker(con, job, Path(facts["relative"]), final, source_root=facts["root"])
    return facts["signature"]


def edit(con, data, job, part, working=None, *, worker_digest=None):
    from queue_controls import stopped

    plan, status, path, facts = load_job(con, job)
    if (status != "Running" or stopped(con, job) or not enabled(plan, facts)
            or not any(node.get("id") == part and source_step(node.get("native"), path.suffix.casefold())
                       for node in nodes(plan))):
        raise ValueError("Audio tagging is outside the running flow")
    location = checkpoint(data, job)
    prepared = not location.exists()
    if prepared:
        with open_source(path, facts, writable=False) as (source, verify_entry):
            state = verify_entry()
            if fs.signature(state) != facts["signature"]:
                raise ValueError("The selected audio source changed since enqueue")
            if worker_digest is not None and checksum(source, 0, state.st_size) != worker_digest:
                raise ValueError("The worker input differs from the queued audio source")
            if not prepare_write(source, state, location, path):
                return None
            if not location.exists():
                if fs.signature(verify_entry()) != facts["signature"]:
                    raise ValueError("The selected audio source changed while checking tags")
                return facts["signature"]
    with open_source(path, facts) as (source, verify_entry):
        return apply_prepared(con, job, source, verify_entry(), location, facts, verify_entry, working, worker_digest)


@contextmanager
def tagged_snapshot(con, data, job):
    """Open the verified result of a source edit for the active job."""
    if not finished(con, data, job):
        yield None
        return
    location = checkpoint(data, job)
    record = json.loads((location / "receipt.json").read_bytes())
    with (location / "after").open("rb") as reader:
        fd = reader.fileno()
        initial, final = record["sizes"]
        expected = record["hashes"][1]
        if os.fstat(fd).st_size != final or checksum(fd, 0, final) != expected:
            raise ValueError("Prepared audio tag data changed")
        yield reader, initial, final, expected


def verified_result(con, data, job, output):
    from library_output import same_bytes

    with tagged_snapshot(con, data, job) as snapshot:
        if snapshot is None:
            return None
        reference, original_size, _, _ = snapshot
        with output.open("rb") as collected:
            return original_size if same_bytes(reference, collected) else None


def clear(data, job):
    location = checkpoint(data, job)
    if location.is_dir():
        shutil.rmtree(location)


def finished(con, data, job):
    from libraries import job_provenance

    if not isinstance(job, str) or not JOB_KEY.fullmatch(job):
        return False
    receipt = checkpoint(data, job) / "receipt.json"
    if receipt.is_file():
        completed = json.loads(receipt.read_bytes()).get("finished")
        facts = job_provenance(con, job)
        return bool(completed and facts and facts["signature"] == completed)
    return False


def recover(con, data):
    root = data / ROOT
    completed = []
    if os.name != "posix" or not root.is_dir():
        return completed
    for location in root.iterdir():
        if not location.is_dir() or location.is_symlink():
            continue
        if location.name.startswith(".prepare-"):
            shutil.rmtree(location)
            continue
        if not JOB_KEY.fullmatch(location.name):
            continue
        job = location.name
        try:
            _, status, path, facts = load_job(con, job)
            terminal = status not in ("Running", "Queued")
            if not terminal or not finished(con, data, job):
                with open_source(path, facts) as (source, verify_entry):
                    apply_prepared(con, job, source, verify_entry(), location, facts, verify_entry, None)
        except (OSError, ValueError) as error:
            logging.getLogger("server").warning("Pending audio tag update for %s needs attention: %s", job, error)
        else:
            if terminal:
                completed.append(job)
    return completed
