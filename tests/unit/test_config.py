import pytest
from pydantic import ValidationError

from src.common.config import Settings

SECRETS = {
    "ingestion_hash_salt": "x" * 32,
    "clickhouse_password": "s3cret",
    "s3_secret_key": "k3y",
    "jwt_keys": '{"active": "k1", "keys": {"k1": "' + "j" * 40 + '"}}',
    "data_encryption_key": "cHJvZC1rZXktMzItYnl0ZXMtbG9uZy0wMDAwMDAwMDA=",
    "compliance_audit_hmac_key": "a" * 32,
    "auth_clients_file": "/vault/secrets/api_clients.yaml",
}


def test_local_defaults_are_allowed():
    assert Settings(_env_file=None, environment="local").ingestion_hash_salt == "dev-only-change-me"


@pytest.mark.parametrize("env", ["production", "prod", "Production", "staging"])
def test_dev_defaults_rejected_outside_local(env):
    with pytest.raises(ValidationError, match="INGESTION_HASH_SALT"):
        Settings(_env_file=None, environment=env)


def test_production_boots_with_real_secrets():
    assert Settings(_env_file=None, environment="production", **SECRETS).environment == "production"


def test_error_lists_every_offending_default():
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, environment="production")
    msg = str(exc.value)
    assert all(
        k in msg
        for k in (
            "INGESTION_HASH_SALT",
            "CLICKHOUSE_PASSWORD",
            "S3_SECRET_KEY",
            "JWT_KEYS",
            "DATA_ENCRYPTION_KEY",
            "COMPLIANCE_AUDIT_HMAC_KEY",
        )
    )


def test_wildcard_cors_rejected_in_production():
    with pytest.raises(ValidationError, match="API_CORS_ORIGINS"):
        Settings(_env_file=None, environment="production", api_cors_origins="*", **SECRETS)


def test_dev_client_registry_rejected_in_production():
    with pytest.raises(ValidationError, match="AUTH_CLIENTS_FILE"):
        Settings(
            _env_file=None,
            environment="production",
            **{**SECRETS, "auth_clients_file": "config/security/dev_clients.yaml"},
        )
