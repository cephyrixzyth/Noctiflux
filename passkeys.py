"""Passkeys: sign in with a fingerprint, a face, a PIN or a security key instead of a password.

The browser hands over the public key as plain DER, so no attestation or CBOR is read. A passkey is
added by someone who is signed in and has just entered the password, and belongs to one host name.
"""
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import secrets
import threading
import time
from urllib.parse import urlsplit

import console_sessions
import desk_visits

TABLE = "sign_in_passkeys"
SCHEMA = f"""CREATE TABLE {TABLE}(id TEXT PRIMARY KEY, account TEXT NOT NULL, handle TEXT NOT NULL,
    label TEXT NOT NULL, host TEXT NOT NULL, public_key TEXT NOT NULL, uses INTEGER NOT NULL,
    added REAL NOT NULL, used REAL)"""
ALGORITHMS = (-7, -8, -257)
LIFETIME = 300
LIMIT = 20
PRESENT, VERIFIED, ATTACHED = 1, 4, 64
spent = {}
guard = threading.Lock()


def setup(con):
    con.execute(SCHEMA.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ", 1))


def pack(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unpack(text, limit=2048):
    if not isinstance(text, str) or not text or len(text) > limit:
        raise ValueError("The browser sent an incomplete passkey")
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("The browser sent an incomplete passkey") from None


def crypto():
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
    except ImportError as error:
        raise ValueError("Install requirements-sign-in.txt to use passkeys") from error
    return InvalidSignature, hashes, serialization, ec, ed25519, padding, rsa


def challenge(con, purpose, now=None):
    """A random value with its own expiry and signature, so nothing has to be kept for strangers."""
    text = f"{secrets.token_urlsafe(24)}.{int((now or time.time()) + LIFETIME)}"
    return pack(f"{text}.{console_sessions.signature(con, f'passkey:{purpose}:{text}')}".encode())


def challenge_valid(con, purpose, value, now):
    try:
        token, expires, supplied = unpack(value).decode("ascii").split(".")
        until = int(expires)
    except ValueError:
        return False
    expected = console_sessions.signature(con, f"passkey:{purpose}:{token}.{expires}")
    return hmac.compare_digest(expected, supplied) and now < until


def spend(value, now):
    """Accept each signed challenge once."""
    with guard:
        for old in [key for key, until in spent.items() if until < now]:
            del spent[old]
        if value in spent:
            return False
        spent[value] = now + LIFETIME
        return True


def host_of(origin):
    """The host name passkeys can be tied to at this address, or an explanation why there is none."""
    url = urlsplit(origin)
    host = url.hostname or ""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if url.scheme == "https" or host == "localhost":
            return host
        raise ValueError("Browsers allow passkeys only over HTTPS. Open the desk at an https:// address.") from None
    raise ValueError("Browsers do not allow passkeys at a numeric address. Open the desk at a host name with HTTPS, "
                     "or at localhost on the server itself.")


def client_data(con, raw, kind, purpose, origin, now):
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if (not isinstance(data, dict) or data.get("type") != kind or data.get("origin") != origin
            or data.get("crossOrigin") is True or not isinstance(data.get("challenge"), str)
            or not challenge_valid(con, purpose, data["challenge"], now)):
        raise ValueError("That passkey answer is not valid here or came too late. Try again.")
    return data["challenge"]


def device_data(raw, host):
    if len(raw) < 37 or not hmac.compare_digest(raw[:32], hashlib.sha256(host.encode()).digest()):
        raise ValueError("That passkey belongs to another address")
    if raw[32] & (PRESENT | VERIFIED) != PRESENT | VERIFIED:
        raise ValueError("The device did not check who you are. Set a PIN or screen lock on it first.")
    return raw[32], int.from_bytes(raw[33:37], "big")


def load_key(der):
    _, _, serialization, ec, ed25519, _, rsa = crypto()
    try:
        key = serialization.load_der_public_key(der)
    except Exception:
        key = None
    if (isinstance(key, ec.EllipticCurvePublicKey) and isinstance(key.curve, ec.SECP256R1)
            or isinstance(key, ed25519.Ed25519PublicKey)
            or isinstance(key, rsa.RSAPublicKey) and 2048 <= key.key_size <= 4096):
        return key
    raise ValueError("That kind of passkey is not supported")


def signed_by(der, signature, message):
    InvalidSignature, hashes, _, ec, ed25519, padding, _ = crypto()
    key = load_key(der)
    try:
        if isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
        elif isinstance(key, ed25519.Ed25519PublicKey):
            key.verify(signature, message)
        else:
            key.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature:
        return False
    return True


def listing(con, account):
    return [{"id": identity, "label": label, "host": host, "added": added, "used": used}
            for identity, label, host, added, used in con.execute(
                f"SELECT id,label,host,added,used FROM {TABLE} WHERE account=? ORDER BY added,id", (account,))]


def any_known(con):
    return con.execute(f"SELECT 1 FROM {TABLE} LIMIT 1").fetchone() is not None


def adding(account, session):
    return "add:" + hashlib.sha256(json.dumps([account, session]).encode()).hexdigest()


def offer(con, account, session, origin):
    """What the browser needs to make a new passkey."""
    host = host_of(origin)
    crypto()
    rows = con.execute(f"SELECT id,handle,host FROM {TABLE} WHERE account=?", (account,)).fetchall()
    if len(rows) >= LIMIT:
        raise ValueError(f"An account can have up to {LIMIT} passkeys. Remove one first.")
    return {"challenge": challenge(con, adding(account, session)), "host": host, "account": account,
            "handle": rows[0][1] if rows else pack(secrets.token_bytes(32)), "algorithms": ALGORITHMS,
            "known": [identity for identity, _, at in rows if at == host]}


def add(con, account, session, origin, data, agent):
    now, host = time.time(), host_of(origin)
    client_data(con, unpack(data.get("client")), "webauthn.create", adding(account, session), origin, now)
    raw = unpack(data.get("device"), 4096)
    flags, uses = device_data(raw, host)
    identity = unpack(data.get("id"), 1400)
    length = int.from_bytes(raw[53:55], "big")
    if not flags & ATTACHED or raw[55:55 + length] != identity:
        raise ValueError("The browser sent an incomplete passkey")
    key = unpack(data.get("key"), 4096)
    load_key(key)
    handle = data.get("handle")
    if len(unpack(handle, 64)) != 32:
        raise ValueError("The browser sent an incomplete passkey")
    label = data.get("label") or ""
    if not isinstance(label, str) or len(label) > 80 or any(ord(char) < 32 for char in label):
        raise ValueError("Give the passkey a name of up to 80 characters")
    if con.execute(f"SELECT 1 FROM {TABLE} WHERE id=?", (pack(identity),)).fetchone():
        raise ValueError("This passkey has been added already")
    if con.execute(f"SELECT COUNT(*) FROM {TABLE} WHERE account=?", (account,)).fetchone()[0] >= LIMIT:
        raise ValueError(f"An account can have up to {LIMIT} passkeys. Remove one first.")
    con.execute(f"INSERT INTO {TABLE} VALUES(?,?,?,?,?,?,?,?,NULL)",
                (pack(identity), account, handle, label.strip() or desk_visits.device(agent), host,
                 base64.b64encode(key).decode(), uses, now))


def remove(con, account, identity):
    if not isinstance(identity, str) or not con.execute(
            f"DELETE FROM {TABLE} WHERE account=? AND id=?", (account, identity)).rowcount:
        raise ValueError("That passkey is already removed")


def request(con, origin):
    """What the browser needs to sign in with a passkey it holds."""
    return {"challenge": challenge(con, "sign-in"), "host": host_of(origin)}


def redeem(con, origin, fields):
    """Return the account a passkey answer proves, or raise ValueError. Needs a write transaction."""
    now, host = time.time(), host_of(origin)
    raw_client, raw_device = unpack(fields.get("client")), unpack(fields.get("device"))
    signature, identity = unpack(fields.get("signature")), pack(unpack(fields.get("id")))
    used = client_data(con, raw_client, "webauthn.get", "sign-in", origin, now)
    _, uses = device_data(raw_device, host)
    row = con.execute(f"""SELECT account,public_key,uses FROM {TABLE} JOIN users ON users.name=account
                          WHERE id=? AND host=?""", (identity, host)).fetchone()
    if row is None:
        raise ValueError("This desk does not know that passkey. It may have been removed.")
    account, key, before = row
    if not signed_by(base64.b64decode(key), signature, raw_device + hashlib.sha256(raw_client).digest()):
        raise ValueError("That passkey answer is not valid")
    # A counter that does not grow means a second copy of a key that should exist once.
    if (uses or before) and uses <= before:
        raise ValueError("That passkey may have been copied. Sign in another way and replace it.")
    if not spend(used, now):
        raise ValueError("That passkey answer was used already. Try again.")
    con.execute(f"UPDATE {TABLE} SET uses=?,used=? WHERE id=?", (uses, now, identity))
    return account
