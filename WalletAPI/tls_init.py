import ipaddress
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from secrets import token_hex, token_urlsafe

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def write_file(path, data, mode, uid=0):
    if path.is_file() and path.read_bytes() == data:
        if os.name != "nt":
            path.chmod(mode)
            os.chown(path, uid, uid)
        return
    staging = path.with_suffix(path.suffix + ".tmp")
    staging.unlink(missing_ok=True)
    with os.fdopen(os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as output:
        output.write(data)
    if os.name != "nt":
        os.chown(staging, uid, uid)
    staging.replace(path)


def new_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def key_bytes(key):
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    )


def certificate_builder(key, subject, issuer, now, days):
    return (x509.CertificateBuilder().public_key(key.public_key()).subject_name(subject)
            .issuer_name(issuer).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=days)))


def local_ca(directory, now):
    cert_path, key_path = directory / "ca.crt", directory / "ca.key"
    if cert_path.exists() and key_path.exists():
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        if (cert.not_valid_after_utc > now + timedelta(days=30)
                and cert.public_key().public_numbers() == key.public_key().public_numbers()):
            return cert, key
    key = new_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Wallet local development CA")])
    cert = (certificate_builder(key, name, name, now, 1825)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, None, None), critical=True)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))
    write_file(key_path, key_bytes(key), 0o400)
    write_file(cert_path, cert.public_bytes(serialization.Encoding.PEM), 0o644)
    return cert, key


def server_certificate(directory, host, uid, ca, ca_key, now):
    cert_path, key_path = directory / "server.crt", directory / "server.key"
    if cert_path.exists() and key_path.exists():
        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        try:
            cert.verify_directly_issued_by(ca)
            if (cert.not_valid_after_utc > now + timedelta(days=7)
                    and cert.public_key().public_numbers() == key.public_key().public_numbers()):
                return
        except (InvalidSignature, ValueError):
            pass
    key = new_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    names = [x509.DNSName(host), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    cert = (certificate_builder(key, name, ca.subject, now, 90)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName(names), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False)
            .sign(ca_key, hashes.SHA256()))
    write_file(key_path, key_bytes(key), 0o400, uid)
    write_file(cert_path, cert.public_bytes(serialization.Encoding.PEM), 0o644)


def secret(path, supplied=None):
    value = supplied if supplied else (path.read_text(encoding="utf-8") if path.exists() else token_urlsafe(32))
    if any(char in value for char in "\r\n\x00"):
        raise ValueError("Database passwords cannot contain line breaks or null bytes.")
    write_file(path, value.encode(), 0o400)
    return value


def pgpass(directory, user, password, uid):
    escaped = password.replace("\\", "\\\\").replace(":", "\\:")
    write_file(directory / "pgpass", f"db:5432:wallet:{user}:{escaped}\n".encode(), 0o600, uid)


def initialize(root: Path):
    directories = {name: root / name for name in ("ca", "db", "admin", "api", "gateway", "logs")}
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        directories["ca"].chmod(0o700)
        os.chown(directories["logs"], 10001, 10001)
    now = datetime.now(timezone.utc)
    ca, ca_key = local_ca(directories["ca"], now)
    server_certificate(directories["db"], "db", 999, ca, ca_key, now)
    server_certificate(directories["gateway"], "localhost", 0, ca, ca_key, now)
    for name in ("admin", "api", "gateway"):
        write_file(directories[name] / "ca.crt", ca.public_bytes(serialization.Encoding.PEM), 0o644)
    admin_password = secret(directories["db"] / "postgres-password", os.environ.get("WALLET_DB_PASSWORD"))
    app_password = secret(directories["admin"] / "application-password")
    pgpass(directories["admin"], "wallet", admin_password, 0)
    pgpass(directories["api"], "wallet_api", app_password, 10001)
    signing_keys = directories["api"] / "idempotency-signing-keys.json"
    if not signing_keys.exists():
        config = {"active_key_id": "local1", "keys": {"local1": token_hex(32)}}
        write_file(signing_keys, json.dumps(config).encode("utf-8"), 0o400, 10001)


if __name__ == "__main__":
    initialize(Path("/run/wallet"))
