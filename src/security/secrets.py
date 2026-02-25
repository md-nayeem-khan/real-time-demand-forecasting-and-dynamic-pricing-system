"""Secrets loading (issue #18): environment variables (default) or HashiCorp Vault.

SECRETS_BACKEND=env    Settings as loaded from the environment (local development, CI).
SECRETS_BACKEND=vault  At start-up, read KV v2 ``<VAULT_KV_MOUNT>/data/<VAULT_KV_PATH>`` and
                       override matching settings; optionally swap the static database password
                       for short-lived dynamic credentials (``database/creds/<VAULT_DB_ROLE>``).

Authentication: VAULT_TOKEN (dev / CI) or AppRole (VAULT_ROLE_ID + VAULT_SECRET_ID; in
Kubernetes the Vault Agent injector or the kubernetes auth method replaces this). Plain HTTP
API via httpx: no hvac dependency. TLS is verified against VAULT_CA_FILE when given.
"""

from __future__ import annotations

from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from src.common.config import Settings
from src.common.logging import get_logger

log = get_logger(__name__)

# KV key -> Settings field. Only these keys are read: an unexpected key in Vault cannot silently
# reconfigure an unrelated setting.
KV_FIELDS = {
    "jwt_keys": "jwt_keys",
    "data_encryption_key": "data_encryption_key",
    "compliance_audit_hmac_key": "compliance_audit_hmac_key",
    "ingestion_hash_salt": "ingestion_hash_salt",
    "clickhouse_password": "clickhouse_password",
    "redis_password": "redis_password",
    "s3_access_key": "s3_access_key",
    "s3_secret_key": "s3_secret_key",
    "kafka_sasl_password": "kafka_sasl_password",
    "retrain_webhook_token": "retrain_webhook_token",
}


class SecretsError(RuntimeError):
    pass


class VaultClient:
    def __init__(
        self,
        addr: str,
        token: str | None = None,
        *,
        ca_file: str | None = None,
        timeout: float = 5.0,
        http=None,
    ):
        self.addr = addr.rstrip("/")
        self.token = token
        self.http = http or httpx.Client(timeout=timeout, verify=ca_file or True)

    def _req(self, method: str, path: str, json: dict | None = None) -> dict:
        headers = {"X-Vault-Token": self.token} if self.token else {}
        r = self.http.request(method, f"{self.addr}/v1/{path}", json=json, headers=headers)
        if r.status_code >= 400:
            # never include the response body: Vault errors can echo request data
            raise SecretsError(f"vault {method} {path.split('/')[0]}: HTTP {r.status_code}")
        return r.json() if r.content else {}

    def get(self, path: str) -> dict:
        return self._req("GET", path)

    def post(self, path: str, body: dict) -> dict:
        return self._req("POST", path, body)

    def login_approle(self, role_id: str, secret_id: str) -> None:
        auth = self._req(
            "POST", "auth/approle/login", {"role_id": role_id, "secret_id": secret_id}
        )["auth"]
        self.token = auth["client_token"]
        log.info("vault_login", method="approle", ttl=auth.get("lease_duration"))

    def kv_get(self, mount: str, path: str) -> dict:
        return self.get(f"{mount}/data/{path}")["data"]["data"]

    def db_creds(self, role: str) -> tuple[str, str, int]:
        d = self.get(f"database/creds/{role}")
        return d["data"]["username"], d["data"]["password"], int(d.get("lease_duration", 0))


def vault_client(s: Settings, http=None) -> VaultClient:
    if not s.vault_addr:
        raise SecretsError("SECRETS_BACKEND=vault needs VAULT_ADDR")
    client = VaultClient(s.vault_addr, s.vault_token, ca_file=s.vault_ca_file, http=http)
    if not s.vault_token:
        if not (s.vault_role_id and s.vault_secret_id):
            raise SecretsError("set VAULT_TOKEN or VAULT_ROLE_ID + VAULT_SECRET_ID")
        client.login_approle(s.vault_role_id, s.vault_secret_id)
    return client


def _with_credentials(url: str, user: str, password: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port:
        host += f":{parts.port}"
    return urlunsplit(
        parts._replace(netloc=f"{quote(user, safe='')}:{quote(password, safe='')}@{host}")
    )


def load_secrets(s: Settings, *, dynamic_db: bool = True, http=None) -> Settings:
    """Settings with secrets resolved from the configured backend (env -> unchanged)."""
    if s.secrets_backend == "env":
        return s
    if s.secrets_backend != "vault":
        raise SecretsError(f"unknown SECRETS_BACKEND '{s.secrets_backend}'")
    client = vault_client(s, http)
    kv = client.kv_get(s.vault_kv_mount, s.vault_kv_path)
    update = {field: kv[key] for key, field in KV_FIELDS.items() if key in kv}
    if dynamic_db:
        try:
            user, password, ttl = client.db_creds(s.vault_db_role)
            update["database_url"] = _with_credentials(s.database_url, user, password)
            log.info("vault_dynamic_db_credentials", role=s.vault_db_role, ttl=ttl)
        except SecretsError as exc:
            log.warning("vault_dynamic_db_unavailable", error=str(exc))
    log.info("secrets_loaded", backend="vault", keys=sorted(update))  # names only, never values
    merged = s.model_copy(update=update)
    # re-run the production guard against the merged values
    return Settings.model_validate(merged.model_dump())
