# API security

How the pricing API authenticates callers, authorises them and protects itself (issue #17).
Code: `src/security/auth.py`, `src/api/security.py`, `deployments/docker/nginx/nginx.conf`.

## Request path

```
client --TLS 1.3--> gateway (NGINX locally / Ingress + cert-manager in Kubernetes)
          HSTS, 100 r/s per IP, 256 KB body cap, X-Forwarded-For overwritten,
          /metrics and /ready not exposed
       --> pricing-api: global / IP / client rate limits -> JWT check -> scope check -> handler
```

## Tokens (OAuth2)

`POST /api/v1/auth/token`, form-encoded, two grants:

| Grant | Input | Output |
|---|---|---|
| `client_credentials` | `client_id`, `client_secret` | access token + refresh token |
| `refresh_token` | `refresh_token` | **new** access token + **new** refresh token (the old one is now used) |

* **Access token:** a JWT, 15 min (`JWT_ACCESS_TTL_SECONDS`). Claims: `iss`, `aud`, `sub`,
  `roles`, `iat`, `nbf`, `exp`, `jti`, `typ=access`, all required. The algorithm is pinned
  (`JWT_ALGORITHM`, HS256), so `alg=none` and algorithm-confusion tokens are rejected. Clock
  leeway is 30 s.
* **Refresh token:** an opaque random string, 7 days (`JWT_REFRESH_TTL_SECONDS`). Redis
  stores only its SHA-256 hash. Each token works once. Presenting an already-used token
  revokes its whole family (reuse detection, RFC 9700 §4.14.2): a stolen refresh token stops
  working as soon as either party uses it twice. A Lua script makes "check unused + mark used"
  atomic.
* **Logout:** `POST /api/v1/auth/revoke` revokes the refresh token's family. Access tokens
  are short-lived and are not tracked.
* **Client secrets** are stored scrypt-hashed in the client registry (`AUTH_CLIENTS_FILE`).
  Verification runs in a worker thread so it does not block the event loop. To hash a new
  secret: `python -m src.security.auth` (prompts, so the secret stays out of shell history).

### Signing-key rotation

`JWT_KEYS` is a keyring: `{"active": "k2", "keys": {"k1": "...", "k2": "..."}}`. Tokens carry a
`kid` header. To rotate:

1. Add the new key (≥ 32 bytes) and make it `active`. New tokens use it, and tokens signed
   with the old key still verify.
2. After one access-token TTL (15 min) plus leeway, remove the old key.

In production the keyring lives in Vault (`secret/pricing-system` → `jwt_keys`, see
[key-management.md](key-management.md)). Startup fails if the production keyring is still the
dev default.

## Roles and scopes (RBAC)

Tokens carry **roles**. Scopes are derived from roles on the server, so a token cannot grant
itself extra scopes, and unknown roles are dropped.

| Role | Scopes | Typical caller |
|---|---|---|
| `service` | pricing:read, pricing:explain, forecast:read, events:write | rider app backend |
| `viewer` | pricing:read, forecast:read | dashboards |
| `analyst` | + pricing:explain, rules:read, experiments:read, audit:read | pricing analysts |
| `pricing_admin` | + rules:write, overrides:write, experiments:write | pricing team |
| `ops` | pricing, forecast, rules:read, overrides:write, ops:read | on-call (kill switch, breaker status) |
| `privacy_officer` | privacy:write, audit:read | DPO / privacy team |

Some rules apply on top of scopes. A **global** override (the kill switch) starts `pending`
and needs a second `overrides:write` principal to approve it; the requester cannot approve
their own override. Every rule, override and experiment change is written to `config_audit`
with the actor (`sub`).

## Development clients

`config/security/dev_clients.yaml` ships one client per role. **For local use only:**
`src/common/config.py` refuses this file when `ENVIRONMENT=production`. The plaintext secret
of each client is `<client_id>-dev-secret`:

| client_id | role |
|---|---|
| `rider-app-backend` | service |
| `dashboard-viewer` | viewer |
| `pricing-analyst` | analyst |
| `pricing-admin`, `pricing-admin-2` | pricing_admin (two, for the approval flow) |
| `oncall-ops` | ops |
| `privacy-officer` | privacy_officer |

## Abuse protection

* **Rate limits:** Redis token buckets for global (15K/s), per IP (5K/min) and per client
  (1K/min). Exceeding one returns 429 `RATE_LIMITED` with `Retry-After`. If Redis is down,
  limits fall back to in-memory buckets per pod (fail-open, but still bounded). The gateway
  adds 100 r/s per IP in front.
* **Input validation:** Pydantic models with `extra="forbid"`. Ids are slugs
  (`^[a-z0-9][a-z0-9_-]{1,39}$`), batches are capped, bodies are capped at 256 KB at the gateway.
* **SQL:** all queries are parameterised. The few f-string SQL fragments only join fixed
  column names and carry a `# nosec B608` note.
* **Headers:** `Cache-Control: no-store`, `nosniff`, `X-Frame-Options: DENY`,
  `Referrer-Policy: no-referrer`; HSTS at the gateway. CORS allows only `API_CORS_ORIGINS`,
  and `*` is refused in production.
* **Errors** never echo internals. Unexpected exceptions return `INTERNAL` with a
  `request_id` for log correlation.
* **Privacy:** `user_id` in a price request is used only for experiment bucketing, after
  keyed hashing. It is never logged or stored in clear.

## Security scanning (CI)

| Tool | What | Gate |
|---|---|---|
| Bandit | Python SAST over `src/` and `scripts/` (medium+; B108 skipped, see `pyproject.toml`) | blocks |
| pip-audit | Known CVEs in `requirements*.txt` | advisory until the open orjson advisories have a fix |
| Snyk | Dependency scan, severity ≥ high | runs only when the `SNYK_TOKEN` secret is set |
| Trivy | Container images, CRITICAL with a fix available | blocks on push |

## Local TLS

`make certs` (`python -m scripts.gen_certs`) creates a local ECDSA CA and leaf certificates in
`deployments/docker/certs/` (git-ignored). `make up-gateway` serves the API on
`https://localhost:8443` with TLS 1.3 only:

```bash
curl --cacert deployments/docker/certs/ca.crt https://localhost:8443/health
```

In Kubernetes, cert-manager issues the Ingress certificate (Helm `values.yaml`, `pricing-api.ingress`).
