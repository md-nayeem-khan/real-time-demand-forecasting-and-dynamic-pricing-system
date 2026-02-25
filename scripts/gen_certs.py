"""Local certificate authority + service certificates for TLS in the dev stack (issue #18).

    python -m scripts.gen_certs                 # -> deployments/docker/certs/ (git-ignored)
    python -m scripts.gen_certs --force         # re-issue everything

Creates a self-signed CA (ECDSA P-256, 2 years) and one leaf certificate per service (90 days,
serverAuth + clientAuth so the same pair can do mTLS) with DNS SANs for the Compose service name
and localhost. Production uses cert-manager (Helm values: tls.issuer), not this script.
Private keys are written with 0600 permissions; never commit the output directory.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

OUT = Path(__file__).resolve().parents[1] / "deployments" / "docker" / "certs"
SERVICES = {
    "gateway": ["gateway", "api.localhost"],
    "pricing-api": ["pricing-api"],
    "pricing-engine": ["pricing-engine"],
    "ml-inference": ["ml-inference"],
    "vault": ["vault"],
}


def _name(cn: str) -> x509.Name:
    return x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "pricing-system dev"),
            x509.NameAttribute(NameOID.COMMON_NAME, cn),
        ]
    )


def _write_key(path: Path, key) -> None:
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    os.chmod(path, 0o600)


def make_ca(now: dt.datetime):
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name("pricing-system local CA"))
        .issuer_name(_name("pricing-system local CA"))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=730))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(False, False, False, False, False, True, True, False, False),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return key, cert


def make_leaf(ca_key, ca_cert, cn: str, dns: list[str], now: dt.datetime):
    key = ec.generate_private_key(ec.SECP256R1())
    sans = [x509.DNSName(d) for d in [*dns, "localhost"]] + [
        x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
    ]
    cert = (
        x509.CertificateBuilder()
        .subject_name(_name(cn))
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=90))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage(
                [ExtendedKeyUsageOID.SERVER_AUTH, ExtendedKeyUsageOID.CLIENT_AUTH]
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, cert


def generate(out: Path = OUT, force: bool = False) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.UTC)
    pem = serialization.Encoding.PEM
    ca_crt, ca_key_path = out / "ca.crt", out / "ca.key"
    if force or not ca_crt.exists():
        ca_key, ca_cert = make_ca(now)
        _write_key(ca_key_path, ca_key)
        ca_crt.write_bytes(ca_cert.public_bytes(pem))
    else:
        ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), None)
        ca_cert = x509.load_pem_x509_certificate(ca_crt.read_bytes())
    written = [ca_crt]
    for svc, dns in SERVICES.items():
        crt = out / f"{svc}.crt"
        if crt.exists() and not force:
            continue
        key, cert = make_leaf(ca_key, ca_cert, svc, dns, now)
        _write_key(out / f"{svc}.key", key)
        crt.write_bytes(cert.public_bytes(pem) + ca_cert.public_bytes(pem))  # leaf + chain
        written.append(crt)
    (out / ".gitignore").write_text("*\n!.gitignore\n", encoding="utf-8")
    return written


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--out", type=Path, default=OUT)
    p.add_argument("--force", action="store_true")
    a = p.parse_args()
    for path in generate(a.out, a.force):
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
