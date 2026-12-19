"""Reissue an adopted camera identity without changing its private key."""

import os
import tempfile
from datetime import UTC, datetime
from ipaddress import IPv4Address
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed448, ed25519

# The validity window observed on adopted UniFi cameras.
NOT_BEFORE = datetime(2000, 1, 1, tzinfo=UTC)
NOT_AFTER = datetime(2099, 12, 7, tzinfo=UTC)


def sign(key, subject, address):
    algorithm = (
        None
        if isinstance(key, (ed25519.Ed25519PrivateKey, ed448.Ed448PrivateKey))
        else hashes.SHA256()
    )
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOT_BEFORE)
        .not_valid_after(NOT_AFTER)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(address)]), critical=False
        )
        .sign(key, algorithm)
    )


def write_identity(path, key, certificate):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            out.write(
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            )
            out.write(certificate.public_bytes(serialization.Encoding.PEM))
            out.flush()
            os.fsync(out.fileno())
            os.link(temporary, path)
        finally:
            temporary.unlink()


def reissue(source, destination, address: IPv4Address):
    pem = source.read_bytes()
    key = serialization.load_pem_private_key(pem, password=None)
    certificate, *chain = x509.load_pem_x509_certificates(pem)
    if chain or certificate.issuer != certificate.subject:
        raise ValueError("Recovery requires a single self-signed device certificate")
    if (
        not certificate.not_valid_before_utc
        <= datetime.now(UTC)
        < certificate.not_valid_after_utc
    ):
        raise ValueError("Recovery requires a currently valid device certificate")
    if certificate.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ) != key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    ):
        raise ValueError("The existing certificate does not match its private key")
    write_identity(destination, key, sign(key, certificate.subject, address))
