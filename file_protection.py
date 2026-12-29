"""Blueprint elements that protect files: encrypt and decrypt, repair files (PAR2), and a virus scan."""
from contextlib import ExitStack, closing
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import tempfile

import age_format
import child_process
import file_clone
import library_inputs
import native_files
import native_tmdb
import outbound_guard
import plugin_settings
from native_files import FileOperation
from native_variables import expand

ENCRYPT, DECRYPT = "file.encrypt", "file.decrypt"
PROTECT, REPAIR, SCAN = "file.save_repair_data", "file.repair", "file.virus_scan"
TYPES = {
    ENCRYPT: ("Encrypt File", 1, 1, 2, "fas fa-lock"),
    DECRYPT: ("Decrypt File", 1, 2, 2, "fas fa-lock-open"),
    PROTECT: ("Save Repair Data", 1, 2, 2, "fas fa-life-ring"),
    REPAIR: ("Check and Repair", 1, 3, 2, "fas fa-first-aid"),
    SCAN: ("Virus Scan", 1, 2, 3, "fas fa-shield-virus"),
}
SETTINGS = {ENCRYPT: {"use": ("passphrase", "public_keys")}, DECRYPT: {}, PROTECT: {"percent": int, "replace_existing": bool, "destination_path": str}, REPAIR: {"repair_folder": str}, SCAN: {}}
ENCRYPTION, CLAMAV = "Encryption", "ClamAV"
PROVIDERS = {ENCRYPT: ENCRYPTION, DECRYPT: ENCRYPTION, SCAN: CLAMAV}


def supports(kind, model):
    for name, value in model.items():
        wanted = SETTINGS[kind].get(name)
        if wanted is None or value is not None and (value not in ("", *wanted) if isinstance(wanted, tuple) else type(value) is not wanted):
            return False
    return 1 <= (model.get("percent") or 10) <= 100


# Encryption

class Encrypt(FileOperation):
    def __init__(self, options):
        self.options = options

    def run(self, src, dst, name):
        with Path(src).open("rb") as reader, Path(dst).open("wb") as writer:
            age_format.encrypt(reader, writer, **self.options)
        return name + ".age"


class Decrypt(FileOperation):
    def __init__(self, options):
        self.options = options

    def run(self, src, dst, name):
        with Path(src).open("rb") as reader, Path(dst).open("wb") as writer:
            age_format.decrypt(reader, writer, **self.options)
        return name[:-4] if name.lower().endswith(".age") and len(name) > 4 else name


def keys(text):
    return [part for part in re.split(r"[\s,;]+", text or "") if part]


def encryption(kind, model, path, log):
    saved = plugin_settings.current(ENCRYPTION)
    passphrase = saved.get("passphrase") or None
    if kind == DECRYPT:
        with Path(path).open("rb") as reader:
            if reader.read(len(age_format.INTRO)) != age_format.INTRO:
                log("Info: This file is not encrypted")
                return 2
        if not passphrase and not saved.get("private_key"):
            raise ValueError("Enter a passphrase or a private key under Integrations → Encryption")
        return Decrypt({"passphrase": passphrase, "identities": keys(saved.get("private_key"))})
    if model.get("use") == "public_keys":
        recipients = keys(saved.get("public_keys"))
        if not recipients:
            raise ValueError("Enter at least one public key under Integrations → Encryption")
        for recipient in recipients:
            age_format.key(recipient, "age")
        return Encrypt({"recipients": recipients})
    if not passphrase:
        raise ValueError("Enter a passphrase under Integrations → Encryption")
    return Encrypt({"passphrase": passphrase})


# Repair data

def par2():
    if not (program := shutil.which("par2")):
        raise ValueError("Repair data needs par2 on this worker")
    return program


def duplicate(src, dst):
    with Path(src).open("rb") as reader, Path(dst).open("xb") as writer:
        file_clone.copy(reader, writer)


def protect(model, path, name, variables, source_name, provenance, log):
    from music_tools import exists

    program = par2()
    with ExitStack() as stack:
        folder, _, _ = native_tmdb.sidecar_folder(stack, name, expand(model.get("destination_path") or "", variables), source_name, provenance, what="repair data")
        if not native_files.leaf(name) or name.startswith("-"):
            raise ValueError("The file name cannot be used for repair data")
        if exists(folder, name + ".par2") and not model.get("replace_existing"):
            log(f"Info: {name}.par2 is already there")
            return 2
        if not Path(path).stat().st_size:
            log("Info: An empty file needs no repair data")
            return 2
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix=".repair-", dir=Path(path).parent)))
        try:
            os.link(path, work / name)
        except OSError:
            duplicate(path, work / name)
        result = child_process.run([program, "create", "-q", "-q", f"-r{model.get('percent') or 10}", "-n1", name + ".par2", name], cwd=work, stdin=subprocess.DEVNULL, capture_output=True, timeout=None)
        if result.returncode:
            raise ValueError("The repair data could not be made: " + (result.stderr or result.stdout).decode("utf-8", "replace").strip()[-500:])
        made = sorted((entry for entry in work.iterdir() if entry.name != name), key=lambda entry: entry.name == name + ".par2")
        for entry in made:
            native_files.publish_sidecar(entry, folder, entry.name)
        if not isinstance(folder, Path):
            for other in set(os.listdir(folder)) - {entry.name for entry in made}:
                if other.startswith(name + ".vol") and re.fullmatch(r"\.vol\d+\+\d+\.par2", other[len(name):]):  # Left from the data that was replaced.
                    os.unlink(other, dir_fd=folder)
        log(f"Info: Saved {name}.par2 and its data, {sum(entry.stat().st_size for entry in made) / 1e6:.1f} MB")
    return 1


class Repaired(FileOperation):
    def __init__(self, folder):
        self.folder = folder  # Kept until the repaired file has been taken over.

    def run(self, src, dst, name):
        with self.folder:
            shutil.move(Path(self.folder.name) / name, dst)
        return name


def repair(model, path, name, variables, source_name, provenance, log):
    program = par2()
    with ExitStack() as stack:
        folder, _, _ = native_tmdb.sidecar_folder(stack, name, expand(model.get("repair_folder") or "", variables), source_name, provenance, what="repair data")
        names = library_inputs.list_directory(folder)
        wanted = [other for other in names if other == name + ".par2" or other.startswith(name + ".vol") and other.endswith(".par2")]
        if not wanted:
            raise ValueError(f"There is no repair data for {name}. Use Save Repair Data while the file is good")
        work = tempfile.TemporaryDirectory(prefix=".repair-", dir=Path(path).parent)
        keep = False
        try:
            for other in wanted:
                with library_inputs.open_file(folder, other) as reader, (Path(work.name) / other).open("xb") as writer:
                    file_clone.copy(reader, writer)
            duplicate(path, Path(work.name) / name)  # A repair writes into the file, so this may not be a link.
            first = name + ".par2" if name + ".par2" in wanted else sorted(wanted)[0]
            result = child_process.run([program, "repair", "-q", "-q", first], cwd=work.name, stdin=subprocess.DEVNULL, capture_output=True, timeout=None)
            if result.returncode:
                log("Warning: This file is damaged beyond repair" if result.returncode == 2 else "Warning: The repair failed: " + (result.stderr or result.stdout).decode("utf-8", "replace").strip()[-300:])
                return 3
            if not (Path(work.name) / (name + ".1")).exists():
                log("Info: This file is undamaged")
                return 1
            log("Info: This file was damaged and has been repaired")
            keep = True
            return Repaired(work)
        finally:
            if not keep:
                work.cleanup()


# Virus scan

def scan_with_service(address, path, log):
    """Hand the file to clamd. It answers with one line."""
    address = address.strip().removeprefix("tcp://")
    if address.startswith("/") or address.startswith("unix:"):
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(300)
        connection.connect(address.removeprefix("unix:"))
    else:
        host, _, port = address.rpartition(":") if ":" in address.rpartition("]")[2] else (address, "", "3310")
        if not host or not port.isdigit():
            raise ValueError("Enter the address of clamd as host:3310, or as the path of its socket")
        connection = outbound_guard.dial((host.strip("[]"), int(port)), 300)
    with closing(connection), Path(path).open("rb") as reader:
        answer = b""
        try:
            connection.sendall(b"zINSTREAM\0")
            while chunk := reader.read(256 * 1024):
                child_process.check_cancelled()
                connection.sendall(struct.pack(">I", len(chunk)) + chunk)
            connection.sendall(struct.pack(">I", 0))
        except (BrokenPipeError, ConnectionResetError):
            pass  # It stops listening when the file is over its limit, and says so.
        try:
            while b"\0" not in answer and len(answer) < 65536 and (part := connection.recv(4096)):
                answer += part
        except ConnectionResetError:
            pass
    text = answer.partition(b"\0")[0].decode("utf-8", "replace").strip()
    if "size limit exceeded" in text or not text:
        raise ValueError("ClamAV refused this file because it is too large. Raise StreamMaxLength, MaxFileSize and MaxScanSize in clamd.conf")
    if text.endswith("OK"):
        return None
    if found := re.fullmatch(r"(?:[^:]*: )?(.+) FOUND", text):
        return found[1]
    raise ValueError("ClamAV could not check this file: " + text[:300])


def scan_here(path):
    program = shutil.which("clamscan")
    if not program:
        raise ValueError("Enter the address of ClamAV under Integrations → ClamAV, or install clamscan on this worker")
    result = child_process.run([program, "--no-summary", "--stdout", "--max-filesize=4000M", "--max-scansize=4000M", "--alert-exceeds-max=yes", str(path)], stdin=subprocess.DEVNULL, capture_output=True, timeout=None)
    text = result.stdout.decode("utf-8", "replace")
    if result.returncode == 0:
        return None
    if result.returncode == 1 and (found := re.search(r": (.+) FOUND", text)):
        return found[1]
    raise ValueError("ClamAV could not check this file: " + (result.stderr.decode("utf-8", "replace").strip() or text.strip())[-300:])


def virus_scan(path, variables, log):
    address = (plugin_settings.current(CLAMAV).get("address") or "").strip()
    try:
        found = scan_with_service(address, path, log) if address else scan_here(path)
    except OSError as error:
        raise ValueError(f"ClamAV could not be reached: {outbound_guard.reason(error)}") from None
    if found:
        variables["virus.name"] = found
        log(f"Warning: Found {found}")
        return 2
    variables.pop("virus.name", None)
    log("Info: No virus found")
    return 1


def evaluate(kind, model, path, name, variables, source_name=None, provenance=None, log=lambda message: None):
    """The operation that changes the file, or the number of the output to follow."""
    if kind in (ENCRYPT, DECRYPT):
        return encryption(kind, model, path, log)
    if kind == SCAN:
        return virus_scan(path, variables, log)
    return (protect if kind == PROTECT else repair)(model, path, name, variables, source_name, provenance, log)
