"""Download torrents: a client inside the server, off until an administrator turns it on.

What people choose is kept in ``torrents.settings`` and written by the console. ``torrents.state`` belongs to
one background thread, which owns the libtorrent session and brings it in line with the table every few seconds.

A torrent downloads into the fetch folder of its destination, which library scans pass over. When it is complete,
its files get a second name (a hard link) in the destination, so a library can take them while they are still shared.
"""
import base64
import binascii
from contextlib import closing, suppress
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import stat
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request

import arrivals
import audit_log
import credential_store
import outbound_guard
import path_filters
import transfer_limits

try:
    import libtorrent as lt
except ImportError:  # An installation without the package can use everything else.
    lt = None

SETTINGS = "torrent_settings"
STORAGE_SCHEMAS = (
    ("torrents", """CREATE TABLE torrents(
        id INTEGER PRIMARY KEY, hash TEXT NOT NULL UNIQUE, source TEXT NOT NULL, folder TEXT NOT NULL,
        settings TEXT NOT NULL, state TEXT NOT NULL)"""),
    (SETTINGS, f"CREATE TABLE {SETTINGS}(name TEXT PRIMARY KEY, document TEXT NOT NULL)"),
)
DEFAULTS = {"enabled": False, "folder": "", "watch": "", "port": 6881, "download": 0, "upload": 0, "active": 3,
            "ratio": 1, "hours": 72, "discover": True, "open_port": False, "encrypted": False, "interface": "",
            "proxy_host": "", "proxy_port": 1080, "proxy_user": "", "proxy_password": ""}
CHOICES = {"skip": [], "choose": False, "paused": False, "stop": False, "removed": False}
LARGEST_TORRENT = 10 * 2**20
MOST = 2000
ROUND_SECONDS = 2
IDLE_SECONDS = 60
WATCH_SECONDS = 10
SAVE_SECONDS = 60
RETRY_SECONDS = 300
FLUSH_SECONDS = 30
TYPE = "application/x-bittorrent"
COMMANDS = ("recheck", "announce", "first", "retry")
PRIVATE = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "100.64.0.0/10",
                                           "::1/128", "fc00::/7")))
log = logging.getLogger(__name__)


def setup(con):
    for _, schema in STORAGE_SCHEMAS:
        con.execute(schema.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def config(con):
    return {**DEFAULTS, **(credential_store.load(con, SETTINGS, "client") or {})}


def enabled(con):
    return lt is not None and config(con)["enabled"]


COLUMNS = "id,hash,source,folder,settings,state"


def entry_of(row):
    key, digest, source, folder, settings, state = row
    return {"id": key, "hash": digest, "source": source, "folder": folder, "settings": {**CHOICES, **json.loads(settings)},
            "state": json.loads(state)}


def entries(con):
    return [entry_of(row) for row in con.execute(f"SELECT {COLUMNS} FROM torrents ORDER BY id").fetchall()]


def find(con, key):
    row = con.execute(f"SELECT {COLUMNS} FROM torrents WHERE id=?", (key,)).fetchone() if type(key) is int else None
    if row is None or (entry := entry_of(row))["settings"]["removed"]:
        raise ValueError("This download is no longer in the list")
    return entry


# ----- adding

def is_magnet(text):
    return text[:7].lower() == "magnet:"


def is_link(address, media=""):
    """Whether an address leads to a torrent, as far as it can be told without opening it."""
    return (is_magnet(address) or media.partition(";")[0].strip().lower() == TYPE
            or urlsplit(address).path.lower().endswith(".torrent"))


def digests(params):
    """The version 1 and version 2 identities, as far as they are known. Either one is enough to find a torrent."""
    found = params.info_hashes
    return [str(value) for known, value in ((found.has_v1(), found.v1), (found.has_v2(), found.v2)) if known]


def read_magnet(link):
    try:
        params = lt.parse_magnet_uri(link)
    except RuntimeError:
        raise ValueError("This magnet link is not valid") from None
    return digests(params), link, params.name, 0


def read_file(raw):
    if len(raw) > LARGEST_TORRENT:
        raise ValueError("This torrent file is too large")
    try:
        params = lt.load_torrent_buffer(raw)
    except RuntimeError:
        raise ValueError("This is not a torrent file") from None
    return digests(params), base64.b64encode(raw).decode(), params.ti.name(), params.ti.total_size()


def read_address(address):
    parsed = urlsplit(address)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or any(ord(letter) <= 32 for letter in address):
        raise ValueError("Enter a magnet link, or the HTTP or HTTPS address of a torrent file")
    try:
        with outbound_guard.urlopen(Request(address, headers={"User-Agent": "Noctiflux"}), timeout=60) as response:
            raw = response.read(LARGEST_TORRENT + 1)
    except HTTPError as error:
        error.close()
        location = error.headers.get("Location") or ""
        if error.code in (301, 302, 303, 307, 308) and is_magnet(location):  # Search programs do this.
            return read_magnet(location)
        raise ValueError(f"The torrent file could not be fetched: {outbound_guard.reason(error)}") from None
    except (OSError, HTTPException) as error:
        raise ValueError(f"The torrent file could not be fetched: {outbound_guard.reason(error)}") from None
    return read_file(raw)


def read_source(source):
    """``source`` is a magnet link, an address, or the content of a torrent file."""
    if lt is None:
        raise ValueError("Torrents need the libtorrent package, which is not installed on this server")
    if isinstance(source, bytes):
        return read_file(source)
    if not isinstance(source, str) or not source.strip() or len(source) > 65536:
        raise ValueError("Enter a magnet link, or the HTTP or HTTPS address of a torrent file")
    source = source.strip()
    return read_magnet(source) if is_magnet(source) else read_address(source)


def add(con, data, source, folder="", *, label="", choose=False, paused=False, actor=("", ""), ip=""):
    """Put a torrent in the list and answer its id. ``data`` may be None for a folder that was checked before."""
    chosen = config(con)
    con.commit()  # Hold nothing while an address answers.
    if not chosen["enabled"]:
        raise ValueError("Torrents are turned off. An administrator can turn them on under Torrents")
    folder = folder or chosen["folder"]
    folder = str(arrivals.check_folder(folder, data) if data is not None else Path(folder))
    found, content, name, size = read_source(source)
    if not found:
        raise ValueError("This torrent has no identity")
    with con:
        for digest in found:
            row = con.execute("SELECT id,settings FROM torrents WHERE hash=?", (digest,)).fetchone()
            if row and json.loads(row[1]).get("removed"):
                raise ValueError("This torrent is being removed. Try again in a moment")
            if row:
                return row[0]
        if con.execute("SELECT COUNT(*) FROM torrents").fetchone()[0] >= MOST:
            raise ValueError(f"The list holds {MOST} torrents at most. Remove some that are complete")
        key = con.execute("INSERT INTO torrents(hash,source,folder,settings,state) VALUES(?,?,?,?,?) RETURNING id", (
            found[0], content, folder, json.dumps({"choose": choose, "paused": paused}),
            json.dumps({"name": name or label, "size": size, "added": time.time()}))).fetchone()[0]
        if actor[0]:
            audit_log.observed(con, "System", f"torrent-{key}", "Added", name or label or "Torrent", *actor, ip)
    engine.changed.set()
    return key


def look_in(con, folder):
    """Take the torrent files and magnet links that somebody puts into the watch folder."""
    for path in sorted(folder.iterdir()):
        if path.suffix.lower() not in (".torrent", ".magnet") or not stat.S_ISREG((about := path.lstat()).st_mode):
            continue
        if time.time() - about.st_mtime < ROUND_SECONDS:
            continue  # It may still be written.
        try:
            if about.st_size > LARGEST_TORRENT:
                raise ValueError("This torrent file is too large")
            source = path.read_bytes()
            if path.suffix.lower() == ".magnet":
                source = source.decode("utf-8", "replace").strip()
                if not is_magnet(source):
                    raise ValueError("There is no magnet link in it")
            add(con, None, source, label=path.stem)
            ending = ".added"
        except ValueError as error:
            log.warning("Could not take %s: %s", path.name, error)
            ending = ".failed"
        os.replace(path, path.with_name(path.name + ending))


# ----- the files of a torrent

def clean(part):
    """One part of a path. Names that mean something to Noctiflux itself lose that meaning."""
    part = re.sub(r"[\x00-\x1f/\\]", "_", part)
    while part.lower().startswith(".noctiflux"):
        part = part[1:]
    return "_" + part if part in ("", ".", "..") or path_filters.control_file(part) else part


def files_of(about):
    """The real files in a torrent: no padding and no symbolic links."""
    layout = about.layout()
    for index in range(layout.num_files()):
        if not layout.file_flags(index) & (layout.flag_pad_file | layout.flag_symlink):
            yield index, layout.file_path(index).replace("\\", "/"), layout.file_size(index)


def wanted_files(about, choices):
    skip = set(choices["skip"])
    return [] if choices["choose"] else [item for item in files_of(about) if item[0] not in skip]


def staging(entry):
    return Path(entry["folder"]) / path_filters.FETCH_FOLDER / ("torrent-" + entry["hash"])


def erase_staging(entry):
    own = staging(entry)
    shutil.rmtree(own, ignore_errors=True)
    with suppress(OSError):
        own.parent.rmdir()


def can_link(source, own):
    probe = own / ".link-test"
    try:
        probe.unlink(missing_ok=True)
        os.link(source, probe)
        probe.unlink()
    except OSError:
        return False
    return True


def free_name(folder, name, is_folder):
    """A name in the destination that nothing has yet."""
    stem, suffix = (name, "") if is_folder else (Path(name).stem, Path(name).suffix)
    for number in range(1, 1000):
        candidate = stem + (f" ({number})" if number > 1 else "") + suffix
        if not os.path.lexists(folder / candidate):
            return candidate
    raise ValueError(f"Too many files are called {name}")


def deliver(own, folder, target, files):
    """Name the complete files below ``target``. After an interruption it goes on where it stopped."""
    for _, inside, _ in files:
        source = own / inside
        parts = [clean(part) for part in inside.split("/")]
        goal = folder.joinpath(target, *parts[1:])
        if not os.path.lexists(source):
            if os.path.lexists(goal):
                continue  # It was moved before the interruption.
            raise ValueError(f"{parts[-1]} is missing from the download")
        while not arrivals.place(source, goal, folder):
            if os.path.samefile(source, goal):
                break
            goal = goal.with_name(free_name(goal.parent, goal.name, False))


# ----- the client

def ip_rules():
    """The rules of outbound_guard, for the addresses that other people in a swarm hand out."""
    public, exempt = outbound_guard.settings()
    rules = lt.ip_filter()
    for networks, blocked in ((outbound_guard.NEVER, 1), (PRIVATE if public else (), 1), (exempt, 0)):
        for network in networks:
            rules.add_rule(str(network[0]), str(network[-1]), blocked)
    return rules


def rate(name, chosen):
    """Bytes in a second, 0 for no limit. The common speed limit of the server counts as well."""
    return int(min((value for value in (chosen * transfer_limits.MEGABYTE, transfer_limits.limit(name)) if value), default=0))


def is_missing(name):
    """Whether a network connection is gone. A missing one stops all traffic, it does not take another way."""
    try:
        ipaddress.ip_address(name)
    except ValueError:
        return bool(name) and name not in interfaces()
    return False


def session_settings(chosen):
    name = chosen["interface"]
    everywhere = f"0.0.0.0:{chosen['port']},[::]:{chosen['port']}"
    if name and ":" in name:
        listen = f"[{name}]:{chosen['port']}"
    else:
        listen = f"{name}:{chosen['port']}" if name else everywhere
    proxy = bool(chosen["proxy_host"])
    kind = lt.proxy_type_t.socks5_pw if chosen["proxy_user"] else lt.proxy_type_t.socks5
    policy = lt.enc_policy.pe_forced if chosen["encrypted"] else lt.enc_policy.pe_enabled
    return {"listen_interfaces": listen, "outgoing_interfaces": name, "listen_system_port_fallback": False,
            "enable_dht": chosen["discover"], "enable_lsd": chosen["discover"] and not name and not proxy,
            "enable_upnp": chosen["open_port"] and not proxy, "enable_natpmp": chosen["open_port"] and not proxy,
            "out_enc_policy": int(policy), "in_enc_policy": int(policy),
            "active_downloads": chosen["active"], "active_seeds": max(5, chosen["active"]), "active_limit": MOST,
            "download_rate_limit": rate(transfer_limits.DOWN, chosen["download"]),
            "upload_rate_limit": rate(transfer_limits.UP, chosen["upload"]),
            "proxy_type": int(kind if proxy else lt.proxy_type_t.none), "proxy_hostname": chosen["proxy_host"],
            "proxy_port": chosen["proxy_port"] if proxy else 0, "proxy_username": chosen["proxy_user"],
            "proxy_password": chosen["proxy_password"], "stop_tracker_timeout": 2, "min_reconnect_time": 10, "ignore_limits_on_local_network": False,
            "alert_mask": lt.alert_category.error | lt.alert_category.status | lt.alert_category.storage}


class Engine:
    def __init__(self):
        self.changed, self.lock = threading.Event(), threading.RLock()
        self.data = self.session = None
        self.problem, self.live, self.asked = None, {}, []
        self.forget()

    def forget(self):
        self.handles, self.applied, self.flushed, self.broken, self.leaving = {}, {}, {}, {}, {}
        self.missing = False
        self.used, self.rules, self.saved, self.looked = None, None, time.time(), 0

    def ask(self, key, command):
        self.asked.append((key, command))
        self.changed.set()

    # What is kept of a download between two starts

    def record(self, digest):
        return self.data / "torrents" / (digest + ".resume")

    def save_all(self):
        self.saved = time.time()
        asked = 0
        for handle in self.handles.values():
            if handle.is_valid() and handle.need_save_resume_data():
                handle.save_resume_data(lt.torrent_handle.save_info_dict)
                asked += 1
        return asked

    def keep(self, params):
        path = self.record(Path(params.save_path).name.removeprefix("torrent-"))
        path.parent.mkdir(exist_ok=True)
        partial = path.with_suffix(".partial")
        partial.write_bytes(lt.write_resume_data_buf(params))
        os.replace(partial, path)

    # The session

    def open(self, chosen, choosing=False):
        # Who has everything is kept while somebody chooses files, or nobody would be left to ask for them.
        wanted, rules = {**session_settings(chosen), "close_redundant_connections": not choosing}, outbound_guard.settings()
        if self.session is None:
            self.session = lt.session(wanted)
            self.problem = None
        elif wanted != self.used:
            if wanted["listen_interfaces"] != self.used["listen_interfaces"]:
                self.problem = None
            self.session.apply_settings(wanted)
        if rules != self.rules:
            self.session.set_ip_filter(ip_rules())
        missing = is_missing(chosen["interface"])
        if self.missing and not missing:
            self.session.reopen_network_sockets(lt.session.reopen_map_ports)  # A VPN is back.
        self.missing = missing
        self.used, self.rules = wanted, rules

    def close(self, wait=5):
        if self.session is None:
            return
        self.session.pause()
        left, until = self.save_all(), time.monotonic() + wait
        while left > 0 and time.monotonic() < until:
            self.session.wait_for_alert(200)
            left -= self.read_alerts()
        self.session = None
        self.live = {}
        self.forget()

    def key_of(self, handle):
        return next((key for key, known in self.handles.items() if known == handle), None)

    def read_alerts(self):
        """Take in what happened. Answers how many records of downloads were settled."""
        settled = 0
        for alert in self.session.pop_alerts():
            if isinstance(alert, lt.save_resume_data_alert):
                settled += 1
                if self.key_of(alert.handle) is not None:
                    self.keep(alert.params)
            elif isinstance(alert, lt.save_resume_data_failed_alert):
                settled += 1
            elif isinstance(alert, lt.cache_flushed_alert):
                if (key := self.key_of(alert.handle)) in self.flushed:
                    self.flushed[key] = True
            elif isinstance(alert, lt.listen_failed_alert):
                self.problem = f"Port {self.used and session_port(self.used)} cannot be used: {alert.error.message()}"
            elif isinstance(alert, lt.listen_succeeded_alert):
                self.problem = None
        return settled

    def take(self, entry):
        """Hand a torrent to the session, with what is known of it from before."""
        choices, params = entry["settings"], None
        with suppress(OSError, RuntimeError):
            params = lt.read_resume_data(self.record(entry["hash"]).read_bytes())
            if entry["hash"] not in digests(params):
                params = None
        if params is None or params.ti is None and not is_magnet(entry["source"]):
            params = (lt.parse_magnet_uri(entry["source"]) if is_magnet(entry["source"])
                      else lt.load_torrent_buffer(base64.b64decode(entry["source"])))
        own = staging(entry)
        own.mkdir(parents=True, exist_ok=True)
        params.save_path = str(own)
        flags = lt.torrent_flags
        params.flags |= flags.paused | flags.apply_ip_filter
        # It starts when the round has seen that there is room for it.
        params.flags &= ~(flags.auto_managed | flags.default_dont_download | flags.duplicate_is_error)
        if params.ti is not None:
            params.file_priorities = priorities(params.ti, choices)
            self.applied[entry["id"]] = params.file_priorities
        elif choices["choose"] or choices["skip"]:
            params.flags |= flags.default_dont_download
        self.handles[entry["id"]] = self.session.add_torrent(params)

    def drop(self, key):
        handle = self.handles.pop(key, None)
        if handle is not None and handle.is_valid():
            self.session.remove_torrent(handle)
        for known in (self.applied, self.flushed, self.broken):
            known.pop(key, None)

    # One round

    def round(self, con):
        with self.lock:
            chosen, rows = config(con), entries(con)
            con.commit()
            if chosen["enabled"] and lt is not None:
                self.open(chosen, any(entry["settings"]["choose"] for entry in rows)
                          or any(now["status"] == "Choose files" for now in self.live.values()))
                self.read_alerts()
            else:
                self.close()
            present = {entry["id"] for entry in rows}
            for key in [key for key in self.handles if key not in present]:
                self.drop(key)
            asked, self.asked = self.asked, []
            live, need, busy = {}, {}, False
            for entry in rows:
                if entry["settings"]["removed"]:
                    busy = True
                    self.remove(con, entry)
                elif self.session is not None and entry["state"].get("phase") != "done":
                    try:
                        live[entry["id"]] = self.follow(con, chosen, entry, need, [what for key, what in asked if key == entry["id"]])
                    except (OSError, ValueError, RuntimeError) as error:
                        if self.live.get(entry["id"], {}).get("error") != str(error):
                            log.warning("Torrent %s: %s", entry["state"].get("name") or entry["hash"], error)
                        live[entry["id"]] = {"status": "Error", "error": str(error)}
            self.live = live
            if self.session is not None and time.time() - self.saved > SAVE_SECONDS:
                self.save_all()
            if self.session is not None and chosen["watch"] and time.time() - self.looked > WATCH_SECONDS:
                self.looked = time.time()
                try:
                    look_in(con, Path(chosen["watch"]))
                except OSError as error:
                    log.warning("The watch folder for torrents cannot be read: %s", error)
            return busy or self.session is not None

    def remove(self, con, entry):
        """Forget a torrent. Its unfinished parts go once the session has closed them."""
        key = entry["id"]
        if key in self.handles:
            self.drop(key)
            self.leaving[key] = time.monotonic()
            return
        if time.monotonic() - self.leaving.get(key, 0) < ROUND_SECONDS / 2:
            return
        self.leaving.pop(key, None)
        erase_staging(entry)
        self.record(entry["hash"]).unlink(missing_ok=True)
        with con:
            con.execute("DELETE FROM torrents WHERE id=?", (key,))

    def store(self, con, entry, **values):
        if any(entry["state"].get(name) != value for name, value in values.items()):
            entry["state"].update(values)
            with con:
                con.execute("UPDATE torrents SET state=? WHERE id=?", (json.dumps(entry["state"]), entry["id"]))

    def follow(self, con, chosen, entry, need, asked):
        key, choices, state, folder = entry["id"], entry["settings"], entry["state"], Path(entry["folder"])
        arrivals.available(folder)
        if key not in self.handles:
            self.take(entry)
        handle = self.handles[key]
        about = handle.torrent_file()
        if about is not None:
            self.store(con, entry, name=about.name(), size=sum(size for *_, size in files_of(about)))
            if self.applied.get(key) != (levels := priorities(about, choices)):
                handle.prioritize_files(levels)
                handle.force_reannounce()
                self.applied[key] = levels
                self.flushed.pop(key, None)
        self.obey(handle, key, asked)
        status = handle.status()
        failure = status.errc.message() if status.errc.value() else None
        if failure:
            since = self.broken.setdefault(key, time.monotonic())
            if time.monotonic() - since > RETRY_SECONDS:  # A disk may have come back.
                self.broken.pop(key)
                handle.clear_error()
        files = wanted_files(about, choices) if about is not None else []
        placed = set(state.get("placed", ()))
        complete = False
        if files and not choices["choose"]:
            progress = handle.file_progress()
            complete = all(progress[index] >= size for index, _, size in files) and status.state not in CHECKING
        left = 0 if complete else max(0, status.total_wanted - status.total_wanted_done)
        hold = self.no_room(folder, need, left) if left else None
        self.run(handle, choices["paused"] or bool(hold), bool(failure))
        if complete and (new := [item for item in files if item[0] not in placed]):
            if not self.is_flushed(key, handle):
                return self.report(entry, status, "Finishing", None)
            self.hand_over(con, chosen, entry, new)
        elif complete and self.shared_enough(chosen, choices, status):
            self.finish(con, entry)
        if entry["state"].get("phase") == "done":
            return {"status": "Complete", "error": None}
        if status.all_time_upload != state.get("uploaded", 0) and time.time() - self.saved > SAVE_SECONDS:
            self.store(con, entry, uploaded=status.all_time_upload)
        return self.report(entry, status, said(status, choices, complete, hold), failure or hold)

    def obey(self, handle, key, asked):
        for command in asked:
            if command == "recheck":
                self.flushed.pop(key, None)
                handle.clear_error()
                handle.force_recheck()
            elif command == "announce":
                handle.force_reannounce()
                with suppress(RuntimeError):
                    handle.force_dht_announce()
            elif command == "first":
                handle.queue_position_top()
            elif command == "retry":
                self.broken.pop(key, None)
                handle.clear_error()

    def run(self, handle, paused, broken):
        managed = bool(handle.flags() & lt.torrent_flags.auto_managed)
        if paused and (managed or not handle.flags() & lt.torrent_flags.paused):
            handle.unset_flags(lt.torrent_flags.auto_managed)
            handle.pause()
        elif not paused and not managed and not broken:
            handle.set_flags(lt.torrent_flags.auto_managed)  # From here on the queue decides.

    def no_room(self, folder, need, left):
        disk = os.stat(folder).st_dev
        need[disk] = need.get(disk, 0) + left
        if shutil.disk_usage(folder).free < need[disk] + arrivals.SPARE_BYTES:
            need[disk] -= left
            return f"Not enough free space in {folder}. It goes on when there is room."
        return None

    def is_flushed(self, key, handle):
        """Whether everything is on the disk, and not only in the memory of the client."""
        if self.flushed.get(key) is True:
            return True
        if time.monotonic() - self.flushed.get(key, -FLUSH_SECONDS) >= FLUSH_SECONDS:
            self.flushed[key] = time.monotonic()
            handle.flush_cache()
        return False

    def hand_over(self, con, chosen, entry, files):
        state, folder, own = entry["state"], Path(entry["folder"]), staging(entry)
        top = clean(files[0][1].split("/")[0])
        if not state.get("target"):
            # Written down first, so that an interruption does not lead to a second copy under another name.
            self.store(con, entry, target=free_name(folder, top, any("/" in inside for _, inside, _ in files)))
        share = chosen["ratio"] > 0 and not entry["settings"]["stop"]
        note = None
        if share and not can_link(own / files[0][1], own):
            share, note = False, "Not shared, because this disk cannot give a file two names."
        if not share:
            self.drop(entry["id"])
        deliver(own, folder, state["target"], files)
        log.info("Torrent %s is complete", state["name"])
        self.store(con, entry, phase="sharing" if share else "done", placed=sorted({*state.get("placed", ()), *(item[0] for item in files)}),
                   finished=time.time(), note=note)
        if not share:
            self.clear(entry)

    def shared_enough(self, chosen, choices, status):
        return (choices["stop"] or status.all_time_upload >= chosen["ratio"] * status.total_wanted_done
                or bool(chosen["hours"]) and status.finished_duration.total_seconds() >= chosen["hours"] * 3600)

    def finish(self, con, entry):
        uploaded = self.handles[entry["id"]].status().all_time_upload
        self.drop(entry["id"])
        self.store(con, entry, phase="done", uploaded=uploaded)
        self.clear(entry)

    def clear(self, entry):
        erase_staging(entry)
        self.record(entry["hash"]).unlink(missing_ok=True)

    def report(self, entry, status, word, error):
        return {"status": word, "error": error, "progress": status.progress, "done": status.total_wanted_done, "wanted": status.total_wanted,
                "down": status.download_payload_rate, "up": status.upload_payload_rate, "peers": status.num_peers, "seeds": status.num_seeds,
                "known_seeds": max(status.num_complete, status.list_seeds), "uploaded": status.all_time_upload}

    def look(self, key):
        """The files, trackers and progress of one torrent."""
        with self.lock:
            handle = self.handles.get(key)
            if handle is None or not handle.is_valid():
                return {"files": [], "trackers": []}
            about = handle.torrent_file()
            progress = handle.file_progress() if about is not None else []
            return {"files": [{"index": index, "name": "/".join(clean(part) for part in inside.split("/")), "size": size, "done": progress[index]}
                              for index, inside, size in (files_of(about) if about is not None else ())],
                    "private": about is not None and about.priv(),
                    "trackers": [tracker_view(tracker) for tracker in handle.trackers()]}


CHECKING = () if lt is None else (lt.torrent_status.states.checking_files, lt.torrent_status.states.checking_resume_data)


def session_port(used):
    return used["listen_interfaces"].rpartition(":")[2]


def tracker_view(tracker):
    """Only the host: the rest of the address can hold a personal key."""
    tries = [half for endpoint in tracker.get("endpoints", ()) for half in endpoint.get("info_hashes", ())]
    message = next((half["message"] for half in tries if half.get("message")), "")
    failure = next((half["last_error"] for half in tries if half.get("last_error", {}).get("value")), None)
    return {"host": urlsplit(tracker["url"]).hostname or "?", "message": message,
            "error": failure_text(failure)}


def failure_text(failure):
    if not failure:
        return None
    with suppress(KeyError, TypeError, RuntimeError):
        return failure["message"] if "message" in failure else f"Error {failure['value']}"
    return "Error"


def priorities(about, choices):
    wanted = {index for index, *_ in wanted_files(about, choices)}
    return [4 if index in wanted else 0 for index in range(about.layout().num_files())]


def said(status, choices, complete, hold):
    if status.errc.value():
        return "Error"
    if status.has_metadata and choices["choose"]:
        return "Choose files"
    if choices["paused"]:
        return "Paused"
    if hold:
        return "Waiting"
    if status.state in CHECKING:
        return "Checking"
    if complete:
        return "Sharing"
    if status.flags & lt.torrent_flags.paused:
        return "Queued"
    return "Downloading" if status.has_metadata else "Looking for details"


engine = Engine()


def start(database, data):
    engine.data = Path(data)

    def work():
        while not engine.stopped.is_set():
            engine.changed.clear()
            active = True
            try:
                with closing(database()) as con:
                    active = engine.round(con)
            except Exception:
                log.exception("Torrents: could not look after the downloads")
            engine.changed.wait(ROUND_SECONDS if active else IDLE_SECONDS)

    engine.stopped = threading.Event()
    engine.worker = threading.Thread(target=work, name="torrents", daemon=True)
    engine.worker.start()


def stop():
    """Before the server ends: write down how far each download is."""
    worker = getattr(engine, "worker", None)
    if worker is None:
        return
    engine.stopped.set()
    engine.changed.set()
    worker.join(timeout=10)
    if engine.lock.acquire(timeout=5):
        try:
            engine.close()
        finally:
            engine.lock.release()


# ----- for the rest of Noctiflux

def status(con, key):
    """How a download is doing, or None when it is no longer in the list."""
    try:
        entry = find(con, key)
    except ValueError:
        return None
    state, now = entry["state"], engine.live.get(key, {})
    complete = state.get("phase") in ("sharing", "done")
    word = ("complete" if complete else "failed" if now.get("status") == "Error" else "paused" if entry["settings"]["paused"] or not now
            else "downloading" if now["status"] in ("Downloading", "Finishing", "Checking") else "waiting")
    return {"status": word, "name": state.get("name") or "", "progress": 1 if complete else now.get("progress") or 0, "error": now.get("error"),
            "path": str(Path(entry["folder"]) / state["target"]) if complete else None}


def trouble(chosen):
    """What keeps the whole client from working."""
    if is_missing(chosen["interface"]):
        return f"The network connection {chosen['interface']} is missing. Nothing is transferred until it is back"
    return engine.problem


def problems(con):
    chosen = config(con)
    con.commit()
    if not chosen["enabled"]:
        return []
    if lt is None:
        return [{"name": "Torrents", "reason": "The libtorrent package is not installed"}]
    found = [{"name": "Torrents", "reason": reason}] if (reason := trouble(chosen)) else []
    live = engine.live
    return found + [{"name": entry["state"].get("name") or "Torrent", "reason": live[entry["id"]]["error"]}
                    for entry in entries(con) if live.get(entry["id"], {}).get("error")]


# ----- the console page

def interfaces():
    try:
        return [name for _, name in socket.if_nameindex()]
    except (AttributeError, OSError):
        return []


def details(con):
    chosen = config(con)
    listed, live = [], engine.live
    for entry in entries(con):
        choices, state = entry["settings"], entry["state"]
        if choices["removed"]:
            continue
        done = state.get("phase") == "done"
        now = live.get(entry["id"], {})
        listed.append({"id": entry["id"], "folder": entry["folder"], "name": state.get("name") or "Unnamed torrent", "size": state.get("size") or 0,
                       "added": state.get("added"), "finished": state.get("finished"), "target": state.get("target"), "note": state.get("note"),
                       "paused": choices["paused"], "choose": choices["choose"], "skip": choices["skip"], "uploaded": state.get("uploaded", 0),
                       "error": None, "progress": 1 if done else 0,
                       **now, "status": "Complete" if done else now.get("status") or ("Starting" if chosen["enabled"] else "Off")})
    shown = {key: value for key, value in chosen.items() if key != "proxy_password"}
    return {"available": lt is not None, "settings": {**shown, "has_password": bool(chosen["proxy_password"])},
            "problem": trouble(chosen) if chosen["enabled"] else None, "interfaces": interfaces(), "torrents": listed}


def read_settings(con, data, obj):
    previous, result = config(con), {}
    for name, default in DEFAULTS.items():
        value = obj.get(name)
        if type(default) is bool:
            if type(value) is not bool:
                raise ValueError("Invalid settings for torrents")
        elif type(default) is str:
            if not isinstance(value, str) or len(value) > 4096 or any(ord(letter) < 32 for letter in value):
                raise ValueError("Invalid settings for torrents")
            value = value if name == "proxy_password" else value.strip()
        result[name] = value
    for name, called, least, most in (("port", "a port", 1, 65535), ("proxy_port", "a port for the proxy", 1, 65535),
                                      ("active", "a number of downloads at a time", 1, 100), ("hours", "a number of hours", 0, 100000)):
        if type(result[name]) is not int or not least <= result[name] <= most:
            raise ValueError(f"Enter {called} from {least} to {most}")
    for name, called, most in (("download", "a download speed", 100000), ("upload", "an upload speed", 100000), ("ratio", "a share ratio", 1000)):
        if type(result[name]) not in (int, float) or not 0 <= result[name] <= most:
            raise ValueError(f"Enter {called} from 0 to {most}")
    if re.search(r"[\s/@]", result["proxy_host"]):
        raise ValueError("Enter only the name or the IP address of the proxy")
    if not result["proxy_password"] and all(previous[name] == result[name] for name in ("proxy_host", "proxy_port", "proxy_user")):
        result["proxy_password"] = previous["proxy_password"]
    if not re.fullmatch(r"[\w.:-]*", result["interface"]):
        raise ValueError("Enter the name or the IP address of a network connection, such as tun0")
    if result["enabled"]:
        if lt is None:
            raise ValueError("Torrents need the libtorrent package, which is not installed on this server")
        result["folder"] = str(arrivals.check_folder(result["folder"], data))
        if result["watch"]:
            result["watch"] = str(arrivals.check_folder(result["watch"], data))
    return result


def choose_files(con, entry, skip):
    if not isinstance(skip, list) or any(type(index) is not int or index < 0 for index in skip) or len(skip) > 200000:
        raise ValueError("Choose the files again")
    known = {item["index"] for item in engine.look(entry["id"])["files"]}
    if not known:
        raise ValueError("The files of this torrent are not known yet")
    if known <= set(skip):
        raise ValueError("Choose at least one file")
    if set(skip) & set(entry["state"].get("placed", ())):
        raise ValueError("Files that are already here cannot be left out")
    return {**entry["settings"], "skip": sorted(known & set(skip)), "choose": False}


def act(con, data, obj, actor, ip):
    action = obj.get("action")

    def note(what, name, target):
        audit_log.observed(con, "System", name, what, target, *actor, ip)

    if action == "settings":
        chosen = read_settings(con, data, obj)
        with con:
            credential_store.save(con, SETTINGS, "client", chosen)
            note("Saved", "torrents", "Settings for torrents")
    elif action == "add":
        raw = obj.get("file")
        if raw is not None:
            try:
                source = base64.b64decode(raw, validate=True)
            except (TypeError, ValueError, binascii.Error):
                raise ValueError("This is not a torrent file") from None
        else:
            source = obj.get("source")
        folder = obj.get("folder") or ""
        if not isinstance(folder, str) or type(obj.get("choose")) is not bool:
            raise ValueError("Invalid settings for the download")
        add(con, data, source, folder.strip(), choose=obj["choose"], actor=actor, ip=ip)
    elif action in ("pause", "resume", "stop", "remove", "files"):
        # Read before the transaction: the files come from the running client, which may be waiting for the database.
        entry = find(con, obj.get("id"))
        con.commit()
        choices = (choose_files(con, entry, obj.get("skip")) if action == "files"
                   else {**entry["settings"], **{"pause": {"paused": True}, "resume": {"paused": False}, "stop": {"stop": True},
                                                 "remove": {"removed": True}}[action]})
        with con:
            con.execute("UPDATE torrents SET settings=? WHERE id=?", (json.dumps(choices), entry["id"]))
            if action == "remove":
                note("Removed", f"torrent-{entry['id']}", entry["state"].get("name") or "Torrent")
        if action == "resume":
            engine.ask(entry["id"], "retry")
    elif action in COMMANDS:
        engine.ask(find(con, obj.get("id"))["id"], action)
    else:
        raise ValueError("Unknown action")
    engine.changed.set()
