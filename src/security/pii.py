"""PII handling primitives (issues #17, #19).

* ``hash_identifier``  keyed HMAC-SHA256 pseudonym. The SAME function and key the ingestion API
                       uses for events_raw.user_hash, so pricing experiments and analytics join
                       on one pseudonym -- and nobody without the key can recompute it from a
                       user id (a plain SHA-256 of an id is trivially reversible by enumeration).
* ``mask_*``           display-safe forms for logs and support tooling
* ``scrub``            removes PII keys from structured payloads before they are logged/stored
* ``generalise_*``     k-anonymity style coarsening for analytics exports
"""

from __future__ import annotations

import hashlib
import hmac
import re

PII_KEYS = frozenset(
    {"user_id", "email", "phone", "phone_number", "name", "full_name", "address", "ip", "ip_address",
     "device_id", "lat", "lon", "latitude", "longitude", "card_number", "password", "token"}  # fmt: skip
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"\+?\d[\d\s().-]{7,}\d")


def hash_identifier(value: str, key: str) -> str:
    """128-bit (32 hex) truncation, byte-identical to IngestionService._hash: GDPR erasure finds a
    subject's events only if both sides derive the same pseudonym (tested)."""
    if not value:
        raise ValueError("empty identifier")
    return hmac.new(key.encode(), value.encode(), hashlib.sha256).hexdigest()[:32]


def mask_email(email: str) -> str:
    local, _, domain = email.partition("@")
    if not domain:
        return "***"
    return f"{local[:1]}***@{domain}"


def mask_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    return f"***{digits[-2:]}" if len(digits) >= 4 else "***"


def redact_text(text: str) -> str:
    """Free text (support notes, error messages): emails and phone numbers replaced."""
    return _PHONE.sub("[phone]", _EMAIL.sub("[email]", text))


def scrub(payload, keys: frozenset[str] = PII_KEYS):
    """Recursively replace PII-keyed values with '[redacted]' (dicts / lists, copies)."""
    if isinstance(payload, dict):
        return {
            k: ("[redacted]" if k.lower() in keys else scrub(v, keys)) for k, v in payload.items()
        }
    if isinstance(payload, list):
        return [scrub(v, keys) for v in payload]
    if isinstance(payload, str):
        return redact_text(payload)
    return payload


def generalise_coordinates(lat: float, lon: float, decimals: int = 2) -> tuple[float, float]:
    """2 decimals ~ 1.1 km: enough for regional demand analysis, not enough to find a home."""
    return round(lat, decimals), round(lon, decimals)


def generalise_timestamp(epoch_s: float, bucket_s: int = 900) -> int:
    return int(epoch_s // bucket_s * bucket_s)
