"""Environment-driven settings shared by every Python service.

All values come from environment variables (12-factor); defaults target the
local docker-compose stack so `uvicorn src.ingestion.main:app` works out of the
box after `make up-core`.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="")

    # --- service identity -------------------------------------------------
    service_name: str = "pricing-system"
    environment: str = "local"
    region: str = "local"  # deployment region (us-east-1 ...), NOT the pricing region_id
    log_level: str = "INFO"
    log_json: bool = True

    # --- Kafka / Redpanda --------------------------------------------------
    kafka_bootstrap_servers: str = "localhost:19092,localhost:29092,localhost:39092"
    schema_registry_url: str = "http://localhost:18081"
    kafka_security_protocol: str = "PLAINTEXT"
    kafka_sasl_mechanism: str | None = None
    kafka_sasl_username: str | None = None
    kafka_sasl_password: str | None = None
    kafka_client_id: str = "pricing-system"

    # --- Redis -------------------------------------------------------------
    redis_url: str = "redis://localhost:6379/0"  # standalone cache (idempotency, rate limit)
    redis_cluster_nodes: str = "localhost:7001,localhost:7002,localhost:7003"  # feature store
    redis_cluster_enabled: bool = True
    redis_cluster_remap_localhost: bool = (
        True  # host-run clients: map announced container IPs -> 127.0.0.1:<port>
    )
    redis_password: str | None = None

    # --- databases ---------------------------------------------------------
    database_url: str = "postgresql+psycopg://pricing:pricing@localhost:6432/pricing"
    database_admin_url: str = "postgresql+psycopg://pricing:pricing@localhost:5432/pricing"
    clickhouse_host: str = "localhost"
    clickhouse_port: int = 8123
    clickhouse_user: str = "pricing"
    clickhouse_password: str = "pricing"
    clickhouse_database: str = "pricing"

    # --- object storage ----------------------------------------------------
    s3_endpoint_url: str | None = "http://localhost:9000"
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_region: str = "us-east-1"

    # --- telemetry ---------------------------------------------------------
    otel_enabled: bool = False
    otel_exporter_otlp_endpoint: str = "http://localhost:4317"
    metrics_enabled: bool = True

    # --- ingestion API -----------------------------------------------------
    ingestion_rate_limit_user_per_min: int = Field(default=1000, ge=1)
    ingestion_rate_limit_region_per_sec: int = Field(default=20000, ge=1)
    ingestion_idempotency_ttl_seconds: int = Field(default=86400, ge=1)
    ingestion_max_batch_size: int = Field(default=500, ge=1)
    ingestion_max_event_age_seconds: int = Field(default=3600, ge=1)
    ingestion_max_future_skew_seconds: int = Field(default=300, ge=0)
    ingestion_hot_region_subkeys: int = Field(default=8, ge=1)  # sub-key fan-out for hot regions
    ingestion_hot_regions: str = ""  # comma separated region_ids sustaining >5K ev/s
    ingestion_hash_salt: str = "dev-only-change-me"  # HMAC key for user_id hashing (PII)

    # --- ML inference service (issue #11) ------------------------------------
    model_registry_uri: str = "artifacts/models"  # local dir or s3://models/demand-forecaster
    model_cache_dir: str = "/tmp/models"
    model_max_loaded: int = Field(default=3, ge=1)
    initial_champion: str | None = None  # bootstrap the rollout state when it is empty
    rollout_store: str = "file"  # file | redis | memory
    rollout_state_file: str = "artifacts/models/rollout.json"
    rollout_min_stage_seconds: float = Field(default=600.0, gt=0)
    rollout_min_requests_per_stage: int = Field(default=200, ge=1)
    inference_grpc_port: int = 50051
    inference_metrics_port: int = 8004
    inference_grpc_target: str = "localhost:50051"
    inference_timeout_ms: float = Field(default=50.0, gt=0)
    inference_max_batch: int = Field(default=32, ge=1)
    inference_batch_wait_ms: float = Field(default=2.0, ge=0)
    inference_cache_ttl_seconds: float = Field(default=30.0, gt=0)
    inference_offload_thread: bool = False  # run ORT batches in a worker thread (big models)
    refresher_enabled: bool = True

    # --- model monitoring (issue #12) -----------------------------------------
    model_monitor_port: int = 8005
    model_monitor_interval_seconds: float = Field(default=20.0, gt=0)  # < 60s: never miss a minute
    retrain_webhook_url: str | None = None  # e.g. GitHub repository_dispatch / Airflow REST
    retrain_webhook_token: str | None = None
    retrain_cooldown_hours: float = Field(default=24.0, ge=0)

    # --- pricing engine & API (issues #13, #14, #16) ---------------------------
    pricing_engine_grpc_target: str | None = None  # None = in-process engine
    pricing_grpc_port: int = 50052
    pricing_default_horizon: int = 5
    pricing_quote_ttl_seconds: int = 120
    pricing_rules_refresh_seconds: float = 30.0
    pricing_l1_ttl_seconds: float = 30.0
    pricing_l1_max_entries: int = 10_000
    pricing_l2_ttl_seconds: float = 60.0
    pricing_audit_enabled: bool = True
    pricing_audit_buffer: int = 10_000
    pricing_decision_cache_seconds: int = 900  # explain() fast path before ClickHouse
    pricing_neighbor_parity: bool = True
    api_port: int = 8000
    api_batch_max: int = Field(default=100, ge=1)
    api_cors_origins: str = "http://localhost:3000,http://localhost:8080"
    api_rate_limit_user_per_min: int = Field(default=1000, ge=1)
    api_rate_limit_ip_per_min: int = Field(default=5000, ge=1)
    api_rate_limit_global_per_sec: int = Field(default=15000, ge=1)

    # --- authentication (issue #17) --------------------------------------------
    jwt_issuer: str = "pricing-system"
    jwt_audience: str = "pricing-api"
    jwt_algorithm: str = "HS256"
    jwt_access_ttl_seconds: int = Field(default=900, ge=60)
    jwt_refresh_ttl_seconds: int = Field(default=7 * 24 * 3600, ge=300)
    # JSON keyring {"active": kid, "keys": {kid: secret}}; in prod it comes from Vault
    jwt_keys: str = (
        '{"active": "dev-1", "keys": {"dev-1": "dev-only-jwt-secret-change-me-0123456789"}}'
    )
    auth_clients_file: str = "config/security/dev_clients.yaml"

    # --- secrets & encryption (issue #18) ----------------------------------------
    secrets_backend: str = "env"  # env | vault
    vault_addr: str | None = None
    vault_token: str | None = None
    vault_role_id: str | None = None
    vault_secret_id: str | None = None
    vault_kv_mount: str = "secret"
    vault_kv_path: str = "pricing-system"
    vault_db_role: str = "pricing-app"
    vault_transit_key: str = "pricing-data"
    vault_ca_file: str | None = None
    tls_ca_file: str | None = None  # CA bundle clients verify servers with
    tls_cert_file: str | None = None  # this service's own certificate (gRPC / uvicorn)
    tls_key_file: str | None = None
    data_encryption_key: str = "ZGV2LW9ubHktZGF0YS1rZXktY2hhbmdlLW1lLTAwMDA="  # b64 32B, dev KEK

    # --- privacy & compliance (issue #19) ----------------------------------------
    compliance_audit_hmac_key: str = "dev-only-audit-key-change-me"
    privacy_hot_retention_days: int = 7
    privacy_cold_retention_days: int = 730

    @model_validator(mode="after")
    def _no_dev_secrets_in_production(self) -> Settings:
        """Refuse to boot a production pod that still carries a development default.

        The hash salt matters most: with the public default, user ids hashed in production could be
        re-identified by anyone who has read this repo.
        """
        if self.environment.lower() in {"production", "prod", "staging"}:
            bad = [
                name
                for name, value, default in (
                    ("INGESTION_HASH_SALT", self.ingestion_hash_salt, "dev-only-change-me"),
                    ("CLICKHOUSE_PASSWORD", self.clickhouse_password, "pricing"),
                    ("S3_SECRET_KEY", self.s3_secret_key, "minioadmin"),
                    ("JWT_KEYS", self.jwt_keys, type(self).model_fields["jwt_keys"].default),
                    (
                        "DATA_ENCRYPTION_KEY",
                        self.data_encryption_key,
                        type(self).model_fields["data_encryption_key"].default,
                    ),
                    (
                        "COMPLIANCE_AUDIT_HMAC_KEY",
                        self.compliance_audit_hmac_key,
                        "dev-only-audit-key-change-me",
                    ),
                )
                if value == default
            ]
            if self.auth_clients_file.endswith("dev_clients.yaml"):
                bad.append("AUTH_CLIENTS_FILE (development client registry)")
            if "*" in self.api_cors_origins.split(","):
                bad.append("API_CORS_ORIGINS (wildcard)")
            if bad:
                raise ValueError(
                    f"development default(s) not allowed in {self.environment}: {', '.join(bad)}"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
