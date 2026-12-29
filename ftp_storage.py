"""Files on FTP servers, encrypted unless the address says otherwise."""
import ftplib
import hashlib
import posixpath
import re
import ssl
from contextlib import suppress
from urllib.parse import urlsplit
from uuid import uuid4

import child_process
import outbound_guard
from storage_clients import MOST_FILES, TIMEOUT, Remote, StorageError, blocks, copy, join, parts

Error = ftplib.Error
# What servers without MLSD answer: rights, links, owner, group, size, three words of date, name.
LISTED = re.compile(r"([-dl])\S+\s+\d+\s+\S+\s+\S+\s+(\d+)\s+\S+\s+\S+\s+\S+ (.+)")
TRUSTED = "trusted"


class Plain(ftplib.FTP):
    def open(self, host, port):
        self.host, self.port, self.timeout = host, port, TIMEOUT
        self.sock = outbound_guard.dial((host, port), TIMEOUT)
        self.secure_first()
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()

    def secure_first(self):
        pass


class Encrypted(Plain, ftplib.FTP_TLS):
    def secure_first(self):
        if self.port == 990:  # The one port where encryption starts at once.
            self.sock = self.context.wrap_socket(self.sock, server_hostname=self.host)

    def ntransfercmd(self, cmd, rest=None):
        connection, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        try:  # Many servers insist that the second connection continues the first one's session.
            return self.context.wrap_socket(connection, server_hostname=self.host, session=self.sock.session), size
        except BaseException:
            connection.close()
            raise


def address(value):
    parsed = urlsplit(value if "://" in value else "ftps://" + value)
    if parsed.scheme not in ("ftp", "ftps") or not parsed.hostname or parsed.username or parsed.path.strip("/"):
        raise ValueError("Enter the server as name, name:port or ftp://name")
    return parsed.scheme == "ftps", parsed.hostname, parsed.port or 21


class Ftp:
    def __init__(self, config):
        self.config, self.base, self.host_key = config, config.get("folder", ""), ""
        encrypted, host, port = address(config["address"])
        self.client = None
        try:
            if not encrypted:
                self.sign_in(Plain(), host, port)
            else:
                self.sign_in_encrypted(host, port)
            self.home = self.client.pwd()
            self.client.voidcmd("TYPE I")
        except BaseException:
            self.close()
            raise

    def sign_in(self, client, host, port, before=lambda: None):
        self.client = client
        client.open(host, port)
        before()
        try:
            client.login(self.config.get("user", ""), self.config.get("secret", ""))
        except ftplib.error_perm as error:
            raise StorageError("The server refused the user name or password" if str(error).startswith("530")
                               else f"The server refused: {error}") from None

    def sign_in_encrypted(self, host, port):
        known = self.config.get("host_key")
        try:
            client = Encrypted(context=ssl.create_default_context())
            self.sign_in(client, host, port, lambda: self.encrypt(client))
            self.host_key = TRUSTED
        except ssl.SSLCertVerificationError:
            self.close()
            if known == TRUSTED:
                raise StorageError("The server's certificate is no longer valid. Save the connection again to accept it.") from None
            context = ssl.create_default_context()
            context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
            client = Encrypted(context=context)

            def compare():
                self.encrypt(client)
                self.host_key = hashlib.sha256(client.sock.getpeercert(binary_form=True)).hexdigest()
                if known and known != self.host_key:
                    raise StorageError("The server shows another certificate than when it was added. If it was "
                                       "replaced, save the connection again to accept the new one.")
            self.sign_in(client, host, port, compare)
        self.client.prot_p()

    @staticmethod
    def encrypt(client):
        if not isinstance(client.sock, ssl.SSLSocket):
            try:
                client.auth()
            except ftplib.error_perm:
                raise StorageError("The server cannot encrypt. Start the address with ftp:// to connect anyway.") from None

    def close(self):
        if self.client is not None:
            self.client.close()

    def full(self, path):
        return posixpath.join("/" if self.base.startswith("/") else self.home, join(self.base, path)) or "/"

    def enter(self, path):
        try:
            self.client.cwd(self.full(path))
        except ftplib.error_perm:
            raise FileNotFoundError(path) from None

    def inside(self, folder):
        """Kind, name, size and time of what a folder holds."""
        self.enter(folder)
        try:
            for name, facts in list(self.client.mlsd(facts=["type", "size", "modify"])):
                yield facts.get("type", "").lower(), name, int(facts.get("size", 0)), facts.get("modify", "")
        except ftplib.error_perm:
            lines = []
            self.client.retrlines("LIST -a", lines.append)
            self.client.voidcmd("TYPE I")
            for line in lines:
                if found := LISTED.fullmatch(line):
                    mark, size, name = found.groups()
                    yield {"d": "dir", "-": "file"}.get(mark, "link"), name, int(size), None

    def time(self, path):
        with suppress(ftplib.error_perm):
            return self.client.voidcmd("MDTM " + self.full(path)).split()[-1]
        return ""

    def files(self, folder=""):
        waiting, count = [join(folder)], 0
        while waiting:
            child_process.check_cancelled()
            here = waiting.pop()
            for kind, name, size, changed in list(self.inside(here)):
                count += 1
                if count > MOST_FILES:
                    raise StorageError(f"The folder holds more than {MOST_FILES:,} files")
                path = posixpath.join(here, name)
                if name in (".", "..") or "/" in name:
                    continue
                if kind == "dir":
                    waiting.append(path)
                elif kind == "file":  # Links are passed over: they can lead in circles.
                    yield Remote(path, size, self.time(path) if changed is None else changed)

    def size(self, path):
        self.client.voidcmd("TYPE I")  # Listings switch to text, where servers refuse to tell a size.
        try:
            return self.client.size(self.full(path))
        except ftplib.error_perm:
            return None

    def finish(self, connection):
        if isinstance(connection, ssl.SSLSocket):
            with suppress(OSError):  # Some servers do not wait for a proper end.
                connection.unwrap()
        connection.close()
        self.client.voidresp()

    def fetch(self, path, size, writer):
        self.client.voidcmd("TYPE I")
        try:
            connection = self.client.transfercmd("RETR " + self.full(path))
        except ftplib.error_perm as error:
            raise FileNotFoundError(str(error)) from None
        try:
            with connection.makefile("rb") as source:
                copy(source, writer, size)
        except BaseException:
            connection.close()
            raise
        self.finish(connection)

    def send(self, path, reader, size):
        names = parts(path)
        base = self.full("")
        for depth in range(1, len(names)):
            with suppress(ftplib.error_perm):  # It is there already, or the upload says what is wrong.
                self.client.mkd(posixpath.join(base, *names[:depth]))
        target = self.full(path)
        partial = posixpath.join(posixpath.dirname(target), f".{uuid4().hex}.part")
        self.client.voidcmd("TYPE I")
        try:
            connection = self.client.transfercmd("STOR " + partial)
            try:
                for block in blocks(reader, size):
                    connection.sendall(block)
            except BaseException:
                connection.close()
                with suppress(Exception):  # The answer to the broken upload, so that the clean-up gets its own.
                    self.client.voidresp()
                raise
            self.finish(connection)
            if self.client.size(partial) != size:
                raise StorageError("The server did not store the whole file")
            try:
                self.client.rename(partial, target)
            except ftplib.error_perm:
                # Some servers do not replace a file by renaming.
                self.client.delete(target)
                self.client.rename(partial, target)
        except BaseException:
            with suppress(Exception):
                self.client.delete(partial)
            raise

    def remove(self, path):
        try:
            self.client.delete(self.full(path))
        except ftplib.error_perm:
            if self.size(path) is not None:
                raise

    def check(self):
        list(self.inside(""))
