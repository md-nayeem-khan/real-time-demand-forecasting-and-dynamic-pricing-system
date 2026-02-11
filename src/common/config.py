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
                )
                if value == default
            ]
            if bad:
                raise ValueError(
                    f"development default(s) not allowed in {self.environment}: {', '.join(bad)}"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
