# Secrets and key management

Where secrets live, how services get them, and how keys are rotated (issue #18).
Code: `src/security/secrets.py`, `src/security/crypto.py`, `scripts/vault_bootstrap.py`.

## Secrets inventory

| Secret | Setting | Used for | Rotation |
|---|---|---|---|
| JWT signing keyring | `JWT_KEYS` | Access tokens ([api-security.md](api-security.md)) | Add key + make active; drop old after 15 min |
| Data-encryption KEK(s) | `DATA_ENCRYPTION_KEY` | Envelope encryption of sensitive fields | Keyring + `rewrap` (below) |
| Audit HMAC key | `COMPLIANCE_AUDIT_HMAC_KEY` | Tamper-evident compliance audit chain | **Do not rotate in place**: start a new chain segment (below) |
| Pseudonymisation salt | `INGESTION_HASH_SALT` | `hash_identifier(user_id)` everywhere | **Do not rotate**: all historic pseudonyms would stop matching, breaking GDPR lookups |
| API client registry | `AUTH_CLIENTS_FILE` | scrypt-hashed client secrets | Add a new client secret, migrate the caller, remove the old one |
| Database credentials | `DATABASE_URL` | PostgreSQL | Vault dynamic credentials (1 h lease) or a static password |
| ClickHouse / Redis / S3 / Kafka passwords | `CLICKHOUSE_PASSWORD`, `REDIS_PASSWORD`, `S3_*`, `KAFKA_SASL_PASSWORD` | Data stores | Per store; services restart to pick them up |
| MinIO SSE key | `MINIO_KMS_SECRET_KEY` | Server-side encryption of every bucket (SSE-S3) | KES / cloud KMS in production |

With `ENVIRONMENT=production` (or `staging`), the service refuses to start if any of the first
four still has its development default, or if the dev client registry is configured.

## How services get secrets

`SECRETS_BACKEND` selects the source:

* **`env` (default):** environment variables or `.env`. Used for local development and CI.
* **`vault`:** at startup the service reads KV v2 `<VAULT_KV_MOUNT>/data/<VAULT_KV_PATH>`
  (default `secret/pricing-system`) and overrides only the whitelisted keys in `KV_FIELDS`.
  It then swaps the database password for dynamic credentials from
  `database/creds/<VAULT_DB_ROLE>`. Authentication uses `VAULT_TOKEN` or AppRole
  (`VAULT_ROLE_ID` + `VAULT_SECRET_ID`), and TLS is verified against `VAULT_CA_FILE`.

**Kubernetes (Helm `values.yaml`, `pricing-api`):** the Vault Agent injector authenticates the
pod with the Kubernetes auth method, so no static token is stored anywhere. It renders the client
registry to `/vault/secrets/api_clients.yaml`. Secrets never go through Kubernetes `Secret`
objects (etcd). External Secrets Operator is the documented alternative.

### Local Vault (dev mode)

```bash
make up-security                      # vault (:8200, root token dev-root-token) + vault-init
docker compose logs vault-init        # prints VAULT_ROLE_ID / VAULT_SECRET_ID
SECRETS_BACKEND=vault VAULT_ROLE_ID=... VAULT_SECRET_ID=... make up-pricing
```

`vault-init` runs `python -m scripts.vault_bootstrap`, which is idempotent. It:

* writes freshly generated random secrets to `secret/pricing-system` (existing values are never
  overwritten)
* enables Transit and creates key `pricing-data`
* creates policy `pricing-app` (read its KV path, encrypt/decrypt with its transit key, read DB
  credentials)
* creates AppRole `pricing-app`
* configures the database engine when PostgreSQL is reachable

**Dev mode is in-memory, unsealed, with a root token: a local stand-in only.** Production uses
HA Vault (Raft storage, 3+ nodes), auto-unseal through the cloud KMS, TLS, audit devices
enabled, Kubernetes auth, and no root token in day-to-day use.

## Envelope encryption

Sensitive fields are encrypted in the application before they reach a database (today: the
contact detail of a GDPR request). Each value gets a fresh 256-bit data key (DEK) and
AES-256-GCM. The DEK is wrapped with a key-encryption key (KEK):

```
v1.<kek_id>.<wrapped DEK>.<ciphertext>          (base64url parts, each with its own nonce)
```

Associated data binds a value to its column (e.g. `privacy_requests.contact`), so a ciphertext
copied to another column fails to decrypt. The PostgreSQL schema also rejects plaintext: a CHECK
constraint requires the `v1.` prefix.

**KEK sources:**

* **`LocalKek`:** `DATA_ENCRYPTION_KEY`, either one base64 32-byte key (id `local-1`) or a
  keyring `{"active": "local-2", "keys": {"local-1": "<b64>", "local-2": "<b64>"}}`.
* **`VaultTransitKek`:** wraps and unwraps DEKs through Vault Transit (`pricing-data`), so the
  KEK never leaves Vault. Vault-side rotation is `vault write -f transit/keys/pricing-data/rotate`;
  old versions keep decrypting.

**Rotating a local KEK:**

1. Generate a key: `python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`.
2. Set `DATA_ENCRYPTION_KEY` to a keyring holding the old key (same id) and the new key as `active`.
   New values use the new key, and old values still decrypt because the token names its KEK.
3. Optionally re-wrap stored values with `EnvelopeCipher.rewrap(token, aad)`. Only the 32-byte DEK
   is re-encrypted; the data is untouched.
4. Remove the old key only after every stored value has been re-wrapped or has expired. GDPR
   contact fields are erased on completion, so after 30 days none are left under the old key.

## Audit HMAC key

The compliance audit log is an HMAC chain: changing the key in place makes `verify` report the
whole history as broken. To rotate:

1. Export and archive the current chain together with a `verify` result.
2. Write a final `key_rotation` entry.
3. Switch the key, so the next entry starts a new segment.

Keep the old key in Vault (versioned KV) for as long as the archived segment must stay
verifiable (2 years).

## Encryption at rest and in transit

| Layer | Local (Compose) | Production |
|---|---|---|
| Object storage | MinIO SSE-S3 on every bucket (`minio/init.sh`), key from `MINIO_KMS_SECRET_KEY` | S3 SSE-KMS / GCS CMEK |
| PostgreSQL / ClickHouse disks | none (developer laptop) | Encrypted volumes (cloud KMS) |
| Sensitive columns | Envelope encryption (above) | Same, KEK in Vault Transit |
| API ingress | NGINX TLS 1.3 (`make up-gateway`, local CA from `make certs`) | Ingress + cert-manager, TLS 1.3 |
| Service-to-service | Plaintext on the Compose network; gRPC TLS/mTLS optional (`TLS_CERT_FILE`/`TLS_KEY_FILE`) | mTLS (service mesh or cert-manager / Vault PKI certs) |
