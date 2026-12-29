"""Encrypted files in the age format (age-encryption.org/v1), so that any age program can open them as well.

Everything cryptographic comes from the package cryptography. This only puts the parts in the order that the format asks for.
"""
import base64
import hashlib
import hmac
import os
import re

import child_process

INTRO = b"age-encryption.org/v1"
CHUNK = 64 * 1024
WORK = 18  # A guess of the passphrase costs about a second.
MOST_WORK = 22
LETTERS = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


class WrongKey(ValueError):
    pass


def kinds():
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    except ImportError as error:
        raise ValueError("Encryption needs the Python package cryptography on this worker. Install it with: python3 -m pip install -r requirements-sign-in.txt") from error
    return ChaCha20Poly1305, X25519PrivateKey, X25519PublicKey, InvalidTag


def derive(secret, salt, info):
    first = hmac.digest(salt or bytes(32), secret, "sha256")
    return hmac.digest(first, info + b"\x01", "sha256")


def text(raw):
    return base64.b64encode(raw).rstrip(b"=")


def data(value):
    value = bytes(value)
    raw = base64.b64decode(value + b"=" * (-len(value) % 4), validate=True)
    if text(raw) != value:
        raise ValueError("This is not a valid age file")
    return raw


def checksum(values):
    total = 1
    for value in values:
        top = total >> 25
        total = (total & 0x1ffffff) << 5 ^ value
        for bit, part in enumerate((0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)):
            total ^= part if top >> bit & 1 else 0
    return total


def regroup(values, before, after, pad):
    number = bits = 0
    result = []
    for value in values:
        number, bits = number << before | value, bits + before
        while bits >= after:
            bits -= after
            result.append(number >> bits & (1 << after) - 1)
        number &= (1 << bits) - 1
    if pad and bits:
        result.append(number << after - bits & (1 << after) - 1)
    elif not pad and (bits >= before or number):
        raise ValueError
    return result


def key(value, prefix):
    """The 32 bytes of a key such as age1… or AGE-SECRET-KEY-1…"""
    value = value.strip()
    lower = value.lower()
    name, _, rest = lower.rpartition("1")
    try:
        if value not in (lower, value.upper()) or name != prefix:
            raise ValueError
        values = [LETTERS.index(letter) for letter in rest]
        if checksum([ord(letter) >> 5 for letter in name] + [0] + [ord(letter) & 31 for letter in name] + values) != 1:
            raise ValueError
        raw = bytes(regroup(values[:-6], 5, 8, False))
        if len(raw) != 32:
            raise ValueError
    except ValueError:
        raise ValueError("This is not an age key: " + (value if prefix == "age" else "the private key starts with AGE-SECRET-KEY-1")) from None
    return raw


def write_key(raw, prefix):
    values = regroup(raw, 8, 5, True)
    end = checksum([ord(letter) >> 5 for letter in prefix] + [0] + [ord(letter) & 31 for letter in prefix] + values + [0] * 6) ^ 1
    return prefix + "1" + "".join(LETTERS[value] for value in values + [end >> 5 * (5 - place) & 31 for place in range(6)])


def new_pair():
    """A private key and its public key."""
    from cryptography.hazmat.primitives import serialization

    private = kinds()[1].generate()
    public = private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return write_key(private.private_bytes_raw(), "age-secret-key-").upper(), write_key(public, "age")


def scrypt(passphrase, salt, work):
    return hashlib.scrypt(passphrase.encode(), salt=b"age-encryption.org/v1/scrypt" + salt, n=1 << work, r=8, p=1, maxmem=(1 << work) * 8 * 160, dklen=32)


def encrypt(reader, writer, *, passphrase=None, recipients=()):
    cipher, private_key, public_key, _ = kinds()
    secret, zero = os.urandom(16), bytes(12)
    stanzas = []
    if passphrase:
        salt = os.urandom(16)
        stanzas.append(([b"scrypt", text(salt), str(WORK).encode()], cipher(scrypt(passphrase, salt, WORK)).encrypt(zero, secret, None)))
    else:
        for recipient in recipients:
            theirs, ours = key(recipient, "age"), private_key.generate()
            share = ours.public_key().public_bytes_raw()
            wrap = derive(ours.exchange(public_key.from_public_bytes(theirs)), share + theirs, b"age-encryption.org/v1/X25519")
            stanzas.append(([b"X25519", text(share)], cipher(wrap).encrypt(zero, secret, None)))
    if not stanzas:
        raise ValueError("Encryption needs a passphrase or a public key")
    head = INTRO + b"\n" + b"".join(b"-> " + b" ".join(words) + b"\n" + text(body) + b"\n" for words, body in stanzas) + b"---"
    nonce = os.urandom(16)
    writer.write(head + b" " + text(hmac.digest(derive(secret, b"", b"header"), head, "sha256")) + b"\n" + nonce)
    seal, count, chunk = cipher(derive(secret, nonce, b"payload")), 0, reader.read(CHUNK)
    while True:
        if not count % 64:
            child_process.check_cancelled()
        after = reader.read(CHUNK) if len(chunk) == CHUNK else b""
        writer.write(seal.encrypt(count.to_bytes(11) + (b"\x00" if after else b"\x01"), chunk, None))
        if not after:
            return
        chunk, count = after, count + 1


def read_head(reader):
    if reader.readline(200) != INTRO + b"\n":
        raise ValueError("This file is not encrypted in the age format, or it is the text form (armored)")
    head, stanzas = INTRO + b"\n", []
    while True:
        line = reader.readline(4096)
        if not line.endswith(b"\n") or len(head) > 1024 * 1024:
            raise ValueError("This is not a valid age file")
        if line.startswith(b"--- "):
            return head + b"---", stanzas, data(line[4:-1])
        head += line
        if line.startswith(b"-> "):
            stanzas.append((line[3:-1].split(b" "), []))
        elif stanzas:
            stanzas[-1][1].append(line[:-1])
        else:
            raise ValueError("This is not a valid age file")


def open_secret(stanzas, passphrase, identities):
    cipher, private_key, public_key, invalid = kinds()
    zero = bytes(12)
    for words, lines in stanzas:
        body = data(b"".join(lines))
        try:
            if words[0] == b"scrypt" and passphrase and len(words) == 3 and len(stanzas) == 1:
                if not re.fullmatch(rb"[1-9]\d?", words[2]) or int(words[2]) > MOST_WORK:
                    raise ValueError("This file asks for more work than is reasonable to try a passphrase")
                return cipher(scrypt(passphrase, data(words[1]), int(words[2]))).decrypt(zero, body, None)
            if words[0] == b"X25519" and len(words) == 2:
                for identity in identities:
                    ours = private_key.from_private_bytes(key(identity, "age-secret-key-"))
                    share = data(words[1])
                    wrap = derive(ours.exchange(public_key.from_public_bytes(share)), share + ours.public_key().public_bytes_raw(), b"age-encryption.org/v1/X25519")
                    try:
                        return cipher(wrap).decrypt(zero, body, None)
                    except invalid:
                        continue
        except invalid:
            continue
    raise WrongKey("The passphrase or the private key does not fit this file")


def decrypt(reader, writer, *, passphrase=None, identities=()):
    head, stanzas, proof = read_head(reader)
    secret = open_secret(stanzas, passphrase, identities)
    cipher, _, _, invalid = kinds()
    if not hmac.compare_digest(hmac.digest(derive(secret, b"", b"header"), head, "sha256"), proof):
        raise ValueError("The start of this file has been changed")
    seal, count, chunk = cipher(derive(secret, reader.read(16), b"payload")), 0, reader.read(CHUNK + 16)
    while True:
        if not count % 64:
            child_process.check_cancelled()
        after = reader.read(CHUNK + 16) if len(chunk) == CHUNK + 16 else b""
        try:
            plain = seal.decrypt(count.to_bytes(11) + (b"\x00" if after else b"\x01"), chunk, None)
        except (invalid, ValueError):
            raise ValueError("This file is damaged or cut off") from None
        if not plain and count:
            raise ValueError("This file is damaged or cut off")
        writer.write(plain)
        if not after:
            return
        chunk, count = after, count + 1
