"""Native FileDrop TLS using the deployment's PKCS#12 identity."""

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import ssl
from tempfile import NamedTemporaryFile, TemporaryDirectory


CERTIFICATE = Path("certificates/filedrop.pfx")


def self_signed():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Noctiflux")])
    now = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        expires = now.replace(year=now.year + 5)
    except ValueError:
        expires = now.replace(year=now.year + 5, day=28)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(expires)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    return pkcs12.serialize_key_and_certificates(None, key, certificate, None, serialization.NoEncryption())


def save_new(path, contents):
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    file = NamedTemporaryFile(dir=path.parent, prefix=".filedrop-", delete=False)
    temp = Path(file.name)
    try:
        with file:
            file.write(contents)
        try:
            os.link(temp, path)
        except FileExistsError:
            return path.read_bytes()
        return contents
    finally:
        temp.unlink(missing_ok=True)


def context(data, *, generate=False):
    path = data / CERTIFICATE
    try:
        contents = path.read_bytes()
    except FileNotFoundError:
        if path.is_symlink():
            raise ValueError(f"FileDrop TLS certificate link has no target: {path}") from None
        if not generate:
            return None
        contents = None
    try:
        import cryptography  # noqa: F401
    except ImportError:
        raise ValueError("FileDrop TLS requires cryptography from requirements-oidc.txt") from None

    if contents is None:
        contents = save_new(path, self_signed())
    return server_context(contents, path, "FileDrop")


def server_context(contents, path, purpose):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12

    try:
        key, certificate, extra = pkcs12.load_key_and_certificates(contents, None)
        if key is None or certificate is None:
            raise ValueError("The PKCS#12 file needs a certificate and its private key")
        identity = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption())
        chain = b"".join(cert.public_bytes(serialization.Encoding.PEM) for cert in (certificate, *extra))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with TemporaryDirectory(prefix="noctiflux-tls-") as folder:
            combined = Path(folder) / "identity.pem"
            with os.fdopen(os.open(combined, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
                stream.write(chain + identity)
            tls.load_cert_chain(combined)
        return tls
    except (OSError, ValueError, TypeError) as error:
        raise ValueError(f"Could not load {purpose} TLS identity from {path}: {error}") from None
