"""Bootstrap the DEV-mode Vault in docker compose (issue #18, profile ``security``).

    python -m scripts.vault_bootstrap            # VAULT_ADDR / VAULT_TOKEN from the environment

Idempotent. Configures exactly what the services expect (src/security/secrets.py):

* KV v2 ``secret/pricing-system``: JWT keyring, data-encryption KEK, audit HMAC key, hash salt
  -- freshly generated random values unless already present (never overwritten)
* Transit engine + ``pricing-data`` key (KEK that never leaves Vault: VaultTransitKek)
* policy ``pricing-app`` (read its KV path, use its transit key, get DB credentials)
* AppRole ``pricing-app`` -> prints role_id + a secret_id for VAULT_ROLE_ID / VAULT_SECRET_ID
* database secrets engine + role ``pricing-app`` issuing 1 h PostgreSQL users (dynamic creds),
  when POSTGRES_ADMIN_URL-style settings are reachable

Dev mode keeps everything in memory and is unsealed with a root token: it is a local stand-in
only. Production: HA Vault (Raft), auto-unseal via cloud KMS, Kubernetes auth (docs/security/key-management.md).
"""

from __future__ import annotations

import base64
import json
import os
import secrets

import httpx

POLICY = """
path "secret/data/pricing-system" { capabilities = ["read"] }
path "transit/encrypt/pricing-data" { capabilities = ["update"] }
path "transit/decrypt/pricing-data" { capabilities = ["update"] }
path "database/creds/pricing-app" { capabilities = ["read"] }
"""


class Vault:
    def __init__(self, addr: str, token: str):
        self.http = httpx.Client(
            base_url=f"{addr.rstrip('/')}/v1/", headers={"X-Vault-Token": token}, timeout=10
        )

    def req(self, method: str, path: str, body: dict | None = None, ok=(200, 204)) -> dict:
        r = self.http.request(method, path, json=body)
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path}: HTTP {r.status_code}")
        return r.json() if r.content else {}

    def mounted(self, path: str) -> bool:
        mounts = self.req("GET", "sys/mounts")
        return f"{path}/" in mounts.get("data", mounts)

    def enable(self, path: str, kind: str, options: dict | None = None) -> None:
        if not self.mounted(path):
            self.req("POST", f"sys/mounts/{path}", {"type": kind, "options": options or {}})


def _jwt_keyring() -> str:
    kid = "vault-1"
    return json.dumps({"active": kid, "keys": {kid: secrets.token_urlsafe(48)}})


def bootstrap(v: Vault, pg_dsn: str | None = None) -> dict:
    v.enable("secret", "kv", {"version": "2"})
    existing = v.req("GET", "secret/data/pricing-system", ok=(200, 404)).get("data", {}) or {}
    current = existing.get("data", {}) or {}
    wanted = {
        "jwt_keys": _jwt_keyring(),
        "data_encryption_key": base64.b64encode(os.urandom(32)).decode(),
        "compliance_audit_hmac_key": secrets.token_urlsafe(32),
        "ingestion_hash_salt": secrets.token_urlsafe(32),
    }
    merged = {**wanted, **current}  # never rotate an existing secret by accident
    if merged != current:
        v.req("POST", "secret/data/pricing-system", {"data": merged})

    v.enable("transit", "transit")
    v.req(
        "POST",
        "transit/keys/pricing-data",
        {"type": "aes256-gcm96", "derived": True},
        ok=(200, 204, 400),
    )

    v.req("PUT", "sys/policies/acl/pricing-app", {"policy": POLICY})
    auths = v.req("GET", "sys/auth")
    if "approle/" not in auths.get("data", auths):
        v.req("POST", "sys/auth/approle", {"type": "approle"})
    v.req(
        "POST",
        "auth/approle/role/pricing-app",
        {
            "token_policies": ["pricing-app"],
            "token_ttl": "1h",
            "token_max_ttl": "4h",
            "secret_id_ttl": "24h",
        },
    )
    role_id = v.req("GET", "auth/approle/role/pricing-app/role-id")["data"]["role_id"]
    secret_id = v.req("POST", "auth/approle/role/pricing-app/secret-id")["data"]["secret_id"]

    db = "skipped"
    if pg_dsn:
        v.enable("database", "database")
        v.req("POST", "database/config/pricing", {
            "plugin_name": "postgresql-database-plugin", "allowed_roles": ["pricing-app"],
            "connection_url": pg_dsn, "username": os.environ.get("POSTGRES_USER", "pricing"),
            "password": os.environ.get("POSTGRES_PASSWORD", "pricing"),
        })  # fmt: skip
        v.req("POST", "database/roles/pricing-app", {
            "db_name": "pricing", "default_ttl": "1h", "max_ttl": "24h",
            "creation_statements": [
                "CREATE ROLE \"{{name}}\" WITH LOGIN PASSWORD '{{password}}' VALID UNTIL '{{expiration}}' IN ROLE pricing_app;",
            ],
        })  # fmt: skip
        db = "configured"
    return {"role_id": role_id, "secret_id": secret_id, "kv_keys": sorted(merged), "database": db}


def main() -> None:
    addr = os.environ.get("VAULT_ADDR", "http://127.0.0.1:8200")
    token = os.environ.get("VAULT_TOKEN", "dev-root-token")
    pg = os.environ.get(
        "VAULT_PG_CONNECTION_URL"
    )  # e.g. postgresql://{{username}}:{{password}}@postgres-primary:5432/pricing
    out = bootstrap(Vault(addr, token), pg)
    print(f"VAULT_ROLE_ID={out['role_id']}")
    print(f"VAULT_SECRET_ID={out['secret_id']}")  # short-lived (24 h); dev only
    print(f"kv keys: {', '.join(out['kv_keys'])}; database engine: {out['database']}")


if __name__ == "__main__":
    main()
