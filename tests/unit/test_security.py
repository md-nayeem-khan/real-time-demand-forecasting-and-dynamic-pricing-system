"""API auth (#17), secrets + encryption (#18), PII helpers (#19)."""

from __future__ import annotations

import base64
import json
import os
import time

import httpx
import jwt
import pytest

from src.common.config import Settings
from src.security import crypto
from src.security.auth import (
    AuthError,
    ClientRegistry,
    Forbidden,
    Keyring,
    TokenService,
    hash_secret,
    scopes_for,
    verify_secret,
)
from src.security.pii import hash_identifier, mask_email, mask_phone, scrub
from src.security.secrets import SecretsError, load_secrets

K1 = "k" * 40
K2 = "z" * 40


def svc(keys=None, active="k1", **kw) -> TokenService:
    return TokenService(
        Keyring(active, keys or {"k1": K1}), issuer="pricing-system", audience="pricing-api", **kw
    )


# ------------------------------------------------------------------------------------ JWT
def test_access_token_roundtrip_and_scopes():
    s = svc()
    p = s.verify(s.issue_access("rider-app", ("service",)))
    assert p.subject == "rider-app" and "pricing:read" in p.scopes and "rules:write" not in p.scopes
    with pytest.raises(Forbidden):
        p.require("rules:write")


def test_key_rotation_old_tokens_valid_until_key_removed():
    old = svc()
    token = old.issue_access("a", ("viewer",))
    rotated = svc({"k1": K1, "k2": K2}, active="k2")
    assert jwt.get_unverified_header(rotated.issue_access("a", ("viewer",)))["kid"] == "k2"
    assert rotated.verify(token).subject == "a"  # old key still in the ring
    with pytest.raises(AuthError, match="unknown signing key"):
        svc({"k2": K2}, active="k2").verify(token)  # old key retired


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: {**c, "aud": "someone-else"},
        lambda c: {**c, "iss": "evil"},
        lambda c: {**c, "exp": int(time.time()) - 3600},
        lambda c: {**c, "typ": "refresh"},
    ],
)
def test_rejects_wrong_claims(mutate):
    now = int(time.time())
    claims = {
        "iss": "pricing-system",
        "aud": "pricing-api",
        "sub": "x",
        "roles": ["viewer"],
        "iat": now,
        "nbf": now,
        "exp": now + 60,
        "jti": "j",
        "typ": "access",
    }
    token = jwt.encode(mutate(claims), K1, algorithm="HS256", headers={"kid": "k1"})
    with pytest.raises(AuthError):
        svc().verify(token)


def test_rejects_alg_none_and_forged_signature():
    now = int(time.time())
    claims = {
        "iss": "pricing-system",
        "aud": "pricing-api",
        "sub": "x",
        "roles": ["pricing_admin"],
        "iat": now,
        "exp": now + 60,
        "jti": "j",
        "typ": "access",
    }
    header = (
        base64.urlsafe_b64encode(json.dumps({"alg": "none", "kid": "k1"}).encode())
        .rstrip(b"=")
        .decode()
    )
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    with pytest.raises(AuthError):
        svc().verify(f"{header}.{body}.")
    forged = jwt.encode(claims, "w" * 40, algorithm="HS256", headers={"kid": "k1"})
    with pytest.raises(AuthError):
        svc().verify(forged)


def test_unknown_roles_grant_nothing():
    now = int(time.time())
    claims = {
        "iss": "pricing-system",
        "aud": "pricing-api",
        "sub": "x",
        "roles": ["superuser"],
        "iat": now,
        "exp": now + 60,
        "jti": "j",
        "typ": "access",
    }
    p = svc().verify(jwt.encode(claims, K1, algorithm="HS256", headers={"kid": "k1"}))
    assert p.scopes == frozenset()


def test_keyring_rejects_short_keys():
    with pytest.raises(ValueError):
        Keyring("k", {"k": "short"})


async def test_refresh_rotation_reuse_and_revoke():
    s = svc()
    pair = await s.issue_pair("c", ("analyst",))
    nxt = await s.refresh(pair.refresh_token)
    with pytest.raises(AuthError, match="reuse"):
        await s.refresh(pair.refresh_token)
    with pytest.raises(AuthError):
        await s.refresh(nxt.refresh_token)  # family revoked
    other = await s.issue_pair("c", ("analyst",))
    await s.revoke(other.refresh_token)
    with pytest.raises(AuthError):
        await s.refresh(other.refresh_token)
    with pytest.raises(AuthError):
        await s.refresh("garbage")


def test_client_secrets_are_hashed_and_verified():
    h = hash_secret("s3cret")
    assert h.startswith("scrypt$") and "s3cret" not in h
    assert verify_secret("s3cret", h) and not verify_secret("wrong", h)
    reg = ClientRegistry.from_file("config/security/dev_clients.yaml")
    assert reg.authenticate("oncall-ops", "oncall-ops-dev-secret").roles == ("ops",)
    with pytest.raises(AuthError):
        reg.authenticate("nobody", "x")
    assert "overrides:write" in scopes_for(("ops",)) and "rules:write" not in scopes_for(("ops",))


# ------------------------------------------------------------------------------------ crypto
def cipher(*ids, active=None):
    return crypto.EnvelopeCipher([crypto.LocalKek(i, os.urandom(32)) for i in ids], active)


def test_envelope_roundtrip_unique_ciphertexts_and_aad_binding():
    c = cipher("k1")
    t1, t2 = c.encrypt("alice@example.com", "privacy_requests.contact"), c.encrypt(
        "alice@example.com", "privacy_requests.contact"
    )
    assert t1 != t2 and "alice" not in t1 and t1.startswith("v1.k1.")
    assert c.decrypt(t1, "privacy_requests.contact") == "alice@example.com"
    with pytest.raises(crypto.DecryptionError):
        c.decrypt(t1, "users.email")  # moved to another column
    parts = t1.split(".")
    tampered = ".".join(
        parts[:3] + [parts[3][:-2] + ("A" if parts[3][-2] != "A" else "B") + parts[3][-1]]
    )
    with pytest.raises(crypto.DecryptionError):
        c.decrypt(tampered, "privacy_requests.contact")


def test_kek_rotation_and_rewrap():
    old = crypto.LocalKek("k1", os.urandom(32))
    new = crypto.LocalKek("k2", os.urandom(32))
    token = crypto.EnvelopeCipher([old]).encrypt("secret", "t.c")
    both = crypto.EnvelopeCipher([old, new], active="k2")
    assert both.decrypt(token, "t.c") == "secret"
    moved = both.rewrap(token, "t.c")
    assert (
        moved.split(".")[1] == "k2" and moved.split(".")[3] == token.split(".")[3]
    )  # data untouched
    assert crypto.EnvelopeCipher([new]).decrypt(moved, "t.c") == "secret"
    with pytest.raises(crypto.DecryptionError):
        crypto.EnvelopeCipher([new]).decrypt(token, "t.c")


def test_settings_default_dek_is_valid_aes256():
    crypto.EnvelopeCipher.from_b64(Settings(_env_file=None).data_encryption_key)


def test_data_encryption_key_setting_accepts_a_keyring():
    k1, k2 = (base64.b64encode(os.urandom(32)).decode() for _ in range(2))
    single = crypto.EnvelopeCipher.from_setting(k1)
    token = single.encrypt("secret", "t.c")
    assert token.split(".")[1] == "local-1"
    ring = crypto.EnvelopeCipher.from_setting(
        json.dumps({"active": "local-2", "keys": {"local-1": k1, "local-2": k2}})
    )
    assert ring.decrypt(token, "t.c") == "secret"  # old values still readable after rotation
    assert ring.encrypt("x", "t.c").split(".")[1] == "local-2"


# ------------------------------------------------------------------------------------ vault
def vault_mock(calls):
    def handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path, req.headers.get("x-vault-token")))
        if req.url.path == "/v1/auth/approle/login":
            return httpx.Response(
                200, json={"auth": {"client_token": "tok-from-approle", "lease_duration": 3600}}
            )
        if req.url.path == "/v1/secret/data/pricing-system":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "data": {
                            "jwt_keys": '{"active":"v","keys":{"v":"' + "v" * 40 + '"}}',
                            "clickhouse_password": "from-vault",
                            "unrelated": "ignored",
                        }
                    }
                },
            )
        if req.url.path == "/v1/database/creds/pricing-app":
            return httpx.Response(
                200,
                json={
                    "lease_duration": 3600,
                    "data": {"username": "v-app-x1", "password": "p@ss/word"},
                },
            )
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_vault_backend_loads_kv_and_dynamic_db_creds():
    calls = []
    s = Settings(
        _env_file=None,
        secrets_backend="vault",
        vault_addr="https://vault:8200",
        vault_role_id="r",
        vault_secret_id="s",
    )
    out = load_secrets(s, http=vault_mock(calls))
    assert out.clickhouse_password == "from-vault" and '"v"' in out.jwt_keys
    assert out.database_url.startswith(
        "postgresql+psycopg://v-app-x1:p%40ss%2Fword@localhost:6432/"
    )
    assert calls[0][1] == "/v1/auth/approle/login" and calls[1][2] == "tok-from-approle"
    assert not hasattr(out, "unrelated")


def test_vault_misconfiguration_fails_loudly():
    with pytest.raises(SecretsError):
        load_secrets(Settings(_env_file=None, secrets_backend="vault"))
    with pytest.raises(SecretsError):
        load_secrets(
            Settings(_env_file=None, secrets_backend="vault", vault_addr="https://v"),
            http=vault_mock([]),
        )
    assert load_secrets(Settings(_env_file=None)) is not None  # env backend: unchanged


# ------------------------------------------------------------------------------------ pii
def test_pseudonym_matches_ingestion_and_needs_the_key():
    from src.ingestion.service import IngestionService

    s = Settings(_env_file=None)
    ing = IngestionService.__new__(IngestionService)
    ing.s = s
    assert hash_identifier("user-42", s.ingestion_hash_salt) == ing._hash("user-42")
    assert hash_identifier("user-42", "other-key") != hash_identifier(
        "user-42", s.ingestion_hash_salt
    )


def test_masking_and_scrub():
    assert (
        mask_email("alice@example.com") == "a***@example.com"
        and mask_phone("+65 9123 4567") == "***67"
    )
    out = scrub(
        {
            "user_id": "u1",
            "nested": [{"email": "x@y.io"}],
            "note": "call +65 9123 4567 or bob@x.org",
            "region_id": "sg",
        }
    )
    assert out == {
        "user_id": "[redacted]",
        "nested": [{"email": "[redacted]"}],
        "note": "call [phone] or [email]",
        "region_id": "sg",
    }
