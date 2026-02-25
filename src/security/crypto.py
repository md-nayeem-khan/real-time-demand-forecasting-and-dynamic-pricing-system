"""Application-level encryption for sensitive fields (issue #18): AES-256-GCM envelope encryption.

    plaintext --AES-256-GCM(DEK, aad)--> ciphertext        DEK: fresh random 256-bit key per value
    DEK       --AES-256-GCM(KEK, aad)--> wrapped DEK        KEK: from Vault / DATA_ENCRYPTION_KEY

Token format (ASCII, safe for TEXT columns / JSON):  ``v1.<kek_id>.<wrapped_dek>.<ciphertext>``
(base64url, each part carrying its own 96-bit nonce). The AAD binds a value to its place --
e.g. ``"privacy_requests.contact"`` -- so a ciphertext copied into another column fails to
decrypt instead of silently decrypting there.

KEK rotation: add the new key to the keyring and make it active; new values use it, old values
still decrypt (the token names its KEK), and ``rewrap`` re-encrypts only the small wrapped DEK --
no bulk re-encryption of data. In production the KEK can stay inside Vault: ``VaultTransitKek``
wraps / unwraps DEKs through the Transit engine so the key never leaves Vault.
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass
from typing import Protocol

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

VERSION = "v1"
NONCE = 12


class DecryptionError(ValueError):
    pass


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _seal(key: bytes, data: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(NONCE)
    return nonce + AESGCM(key).encrypt(nonce, data, aad)


def _open(key: bytes, blob: bytes, aad: bytes) -> bytes:
    return AESGCM(key).decrypt(blob[:NONCE], blob[NONCE:], aad)


class Kek(Protocol):
    kek_id: str

    def wrap(self, dek: bytes, aad: bytes) -> bytes: ...
    def unwrap(self, blob: bytes, aad: bytes) -> bytes: ...


@dataclass
class LocalKek:
    kek_id: str
    key: bytes

    def __post_init__(self) -> None:
        if len(self.key) != 32:
            raise ValueError("KEK must be 32 bytes (AES-256)")

    def wrap(self, dek: bytes, aad: bytes) -> bytes:
        return _seal(self.key, dek, b"kek|" + aad)

    def unwrap(self, blob: bytes, aad: bytes) -> bytes:
        return _open(self.key, blob, b"kek|" + aad)


class VaultTransitKek:
    """KEK held by Vault Transit (``transit/encrypt|decrypt/<key>``). The DEK travels to Vault
    base64-encoded over TLS; the KEK itself never leaves Vault."""

    def __init__(self, client, key_name: str):
        self.client = client  # src.security.secrets.VaultClient
        self.key_name = key_name
        self.kek_id = f"vault-{key_name}"

    def wrap(self, dek: bytes, aad: bytes) -> bytes:
        body = {
            "plaintext": base64.b64encode(dek).decode(),
            "context": base64.b64encode(aad).decode(),
        }
        return self.client.post(f"transit/encrypt/{self.key_name}", body)["data"][
            "ciphertext"
        ].encode()

    def unwrap(self, blob: bytes, aad: bytes) -> bytes:
        body = {"ciphertext": blob.decode(), "context": base64.b64encode(aad).decode()}
        return base64.b64decode(
            self.client.post(f"transit/decrypt/{self.key_name}", body)["data"]["plaintext"]
        )


class EnvelopeCipher:
    def __init__(self, keks: list[Kek], active: str | None = None):
        if not keks:
            raise ValueError("need at least one KEK")
        self.keks = {k.kek_id: k for k in keks}
        self.active = active or keks[0].kek_id
        if self.active not in self.keks or any("." in k for k in self.keks):
            raise ValueError("active KEK missing, or a KEK id contains '.'")

    @classmethod
    def from_b64(cls, key_b64: str, kek_id: str = "local-1") -> EnvelopeCipher:
        return cls([LocalKek(kek_id, base64.b64decode(key_b64))])

    @classmethod
    def from_setting(cls, value: str) -> EnvelopeCipher:
        """DATA_ENCRYPTION_KEY: one base64 key (KEK id ``local-1``) or a keyring for rotation,
        ``{"active": "local-2", "keys": {"local-1": "<b64>", "local-2": "<b64>"}}``."""
        value = value.strip()
        if not value.startswith("{"):
            return cls.from_b64(value)
        ring = json.loads(value)
        keks = [LocalKek(kid, base64.b64decode(k)) for kid, k in ring["keys"].items()]
        return cls(keks, active=ring.get("active"))

    def encrypt(self, plaintext: str | bytes, aad: str) -> str:
        data = plaintext.encode() if isinstance(plaintext, str) else plaintext
        dek = AESGCM.generate_key(bit_length=256)
        kek = self.keks[self.active]
        wrapped = kek.wrap(dek, aad.encode())
        return ".".join(
            [VERSION, kek.kek_id, _b64e(wrapped), _b64e(_seal(dek, data, aad.encode()))]
        )

    def _parts(self, token: str) -> tuple[str, bytes, bytes]:
        try:
            version, kek_id, wrapped, ct = token.split(".")
        except ValueError as exc:
            raise DecryptionError("malformed token") from exc
        if version != VERSION or kek_id not in self.keks:
            raise DecryptionError(f"unknown version or KEK '{kek_id}'")
        return kek_id, _b64d(wrapped), _b64d(ct)

    def decrypt_bytes(self, token: str, aad: str) -> bytes:
        kek_id, wrapped, ct = self._parts(token)
        try:
            dek = self.keks[kek_id].unwrap(wrapped, aad.encode())
            return _open(dek, ct, aad.encode())
        except DecryptionError:
            raise
        except Exception as exc:  # InvalidTag: wrong key, wrong AAD or tampered data
            raise DecryptionError(
                "authentication failed (wrong key, context or tampered data)"
            ) from exc

    def decrypt(self, token: str, aad: str) -> str:
        return self.decrypt_bytes(token, aad).decode()

    def rewrap(self, token: str, aad: str) -> str:
        """Move a value to the active KEK: only the 32-byte DEK is re-encrypted."""
        kek_id, wrapped, ct = self._parts(token)
        if kek_id == self.active:
            return token
        dek = self.keks[kek_id].unwrap(wrapped, aad.encode())
        new = self.keks[self.active].wrap(dek, aad.encode())
        return ".".join([VERSION, self.active, _b64e(new), _b64e(ct)])
