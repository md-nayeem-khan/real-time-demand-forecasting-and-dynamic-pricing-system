# Pricing API (v1)

REST API for pricing, forecasts, experiments, administration and privacy requests (issue #16).
Code: `src/api/`. The OpenAPI spec is generated from the code: Swagger UI at `/docs`, raw spec at
`/openapi.json`.

```bash
make up-core up-pricing            # API on http://localhost:8000, gRPC engine on :50052
make up-gateway                    # optional: NGINX TLS 1.3 front door on https://localhost:8443
uvicorn src.api.app:app --port 8000   # or run it on the host against the Compose dependencies
```

## Authentication

Every `/api/v1/*` endpoint except `/auth/token` needs a bearer token:

```bash
TOKEN=$(curl -s -X POST localhost:8000/api/v1/auth/token \
  -d grant_type=client_credentials -d client_id=rider-app-backend \
  -d client_secret=rider-app-backend-dev-secret | jq -r .access_token)
curl -s -X POST localhost:8000/api/v1/pricing/compute -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"region_id":"sg-central","product_type":"standard_ride","explain":true}'
```

Tokens, scopes and roles are covered in [security/api-security.md](security/api-security.md).

## Endpoints

| Method | Path | Scope | Purpose |
|---|---|---|---|
| POST | `/api/v1/pricing/compute` | `pricing:read` | Price a ride now (returns a quote valid 120 s) |
| POST | `/api/v1/pricing/batch` | `pricing:read` | Up to `API_BATCH_MAX` (100) prices, partial success per item; 413 above the limit |
| GET | `/api/v1/pricing/explain?request_id=` | `pricing:explain` | Why a price was charged: factors, constraints, fallback tier, SHAP top features |
| POST | `/api/v1/pricing/quotes/{id}/confirm` | `pricing:read` | FR-8 confirmation: `valid`, `honoured` (re-quote within +5 % → lower price), `reconfirm`, `unknown` |
| POST | `/api/v1/experiments/events` | `events:write` | Impression / click / conversion for an experiment-priced quote (deduplicated per quote) |
| GET | `/api/v1/forecast/demand` | `forecast:read` | Demand forecast for one horizon |
| GET | `/api/v1/forecast/multi-horizon` | `forecast:read` | Forecasts for 1, 5, 15, 30 and 60 min |
| POST | `/api/v1/auth/token` | none | OAuth2 token endpoint (`client_credentials`, `refresh_token`), form-encoded |
| POST | `/api/v1/auth/revoke` | none | Revoke a refresh token (logout) |
| GET/POST/PATCH/DELETE | `/api/v1/admin/rules[/{id}]` | `rules:read` / `rules:write` | Pricing rules; PATCH needs `expected_version` (409 when stale); DELETE is soft |
| GET | `/api/v1/admin/rules/{id}/history` | `rules:read` | Every version: who, when, why |
| GET/POST/DELETE | `/api/v1/admin/seasonal[/{id}]` | `rules:read` / `rules:write` | Seasonal base-price adjustments |
| GET/POST | `/api/v1/admin/overrides` | `rules:read` / `overrides:write` | Freeze or pin surge; `scope=global` + `freeze` is the kill switch and needs a second approver |
| POST | `/api/v1/admin/overrides/{id}/approve`, `/revoke` | `overrides:write` | Two-person approval; end an override now |
| GET/POST/PATCH | `/api/v1/admin/experiments[/{id}]` | `experiments:read` / `experiments:write` | A/B tests (PATCH only while draft) |
| POST | `/api/v1/admin/experiments/{id}/{start\|pause\|resume\|stop}` | `experiments:write` | Lifecycle; `stop` stores the final report |
| GET | `/api/v1/admin/experiments/{id}/report?format=json\|markdown` | `experiments:read` | Significance report ([experiments.md](experiments.md)) |
| GET | `/api/v1/admin/resilience` | `ops:read` | Circuit-breaker state per dependency |
| POST/GET | `/api/v1/privacy/requests` | `privacy:write` | GDPR access / erasure requests ([compliance.md](compliance.md)) |
| POST | `/api/v1/privacy/requests/{id}/process` | `privacy:write` | Execute export or erasure |
| GET | `/api/v1/privacy/audit/verify` | `audit:read` | Verify the tamper-evident compliance audit chain |
| GET | `/health`, `/ready`, `/metrics` | none | Liveness, readiness (`ready` / `degraded`, always 200), Prometheus. The gateway does not expose `/ready` or `/metrics` |

## Worked examples

All bodies below are real responses captured from the app (in-process, the unit-test wiring,
`sg-central` forecast seeded at 2x normal demand). Ids and timestamps will differ.

### 1. Get a token

```bash
curl -s -X POST localhost:8000/api/v1/auth/token \
  -d grant_type=client_credentials -d client_id=rider-app-backend \
  -d client_secret=rider-app-backend-dev-secret
```

```json
{"access_token": "<jwt>", "token_type": "Bearer", "expires_in": 900, "refresh_token": "<jwt>",
 "scope": "events:write forecast:read pricing:explain pricing:read"}
```

Access tokens live 15 minutes. Refresh with `grant_type=refresh_token&refresh_token=...`
(refresh tokens rotate: each one works once, and re-using an old one revokes the whole session) instead of re-sending the client secret.

### 2. Price a ride

```bash
curl -s -X POST localhost:8000/api/v1/pricing/compute -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"region_id":"sg-central","product_type":"standard_ride","explain":true}'
```

```json
{
  "request_id": "d395738b-6be9-437b-9b45-75d5391a056e",
  "quote_id": "adc740e2-7c85-4714-81ab-4cbad0264961",
  "region_id": "sg-central", "product_type": "standard_ride",
  "price": 10.5, "currency": "SGD", "base_price": 8.0, "surge_multiplier": 1.3,
  "demand_score": 2.0, "confidence": 0.8,
  "factors": {"demand": 0.9051, "supply": 0.25, "time": 0.0, "event": 0.0, "weather": 0.0},
  "constraints_applied": ["rate_limit_up"],
  "valid_until": "2026-12-31T03:28:47.575000Z",
  "degraded": false, "degraded_reasons": [], "fallback_tier": "fresh_forecast",
  "model_version": "v1", "rule_version": 1, "experiment_id": null, "variant": null,
  "cached": false,
  "explanation": "Price SGD 10.50 = base SGD 8.00 x 1.30 surge (rounded). Drivers: demand above normal (+0.72x); few drivers available for the expected demand (+0.12x). Expected demand is 2.00x normal for this time (forecast confidence 80%). The model suggested 1.85x. Adjustments: price rises are limited to +0.3x per minute. Based on the live demand forecast."
}
```

How to read it: the model wanted 1.85x, but `rate_limit_up` (at most +0.3x per minute) held the
first minute of a surge to 1.30x. Keep `quote_id`: the price is guaranteed until `valid_until`
(`/pricing/quotes/{quote_id}/confirm`). Keep `request_id`: support uses it with `/pricing/explain`.
Optional request fields: `user_id` (only used to bucket experiment variants, hashed, never
priced on), `horizon_minutes` (price for a future pickup: 1, 5, 15, 30 or 60).

### 3. Batch

`POST /api/v1/pricing/batch` with `{"requests": [ ...up to 100 compute bodies... ]}`. Items
succeed or fail independently; the HTTP status is 200 unless the batch itself is invalid:

```json
{"results": [
  {"index": 0, "ok": true,  "result": {"price": 10.5, "...": "..."}, "error": null},
  {"index": 1, "ok": false, "result": null,
   "error": {"code": "INVALID_REQUEST", "message": "unknown region 'nowhere'", "request_id": null, "details": null}}
]}
```

### 4. Forecast

```bash
curl -s "localhost:8000/api/v1/forecast/demand?region_id=sg-central&product_type=standard_ride&horizon_minutes=5" \
  -H "Authorization: Bearer $TOKEN"
```

```json
{"region_id": "sg-central", "product_type": "standard_ride", "horizon_minutes": 5,
 "demand": 300.0, "lower": 240.0, "upper": 360.0, "confidence": 0.8, "demand_score": 2.0,
 "model_version": "v1", "computed_at": "2026-12-31T03:26:47.259000Z", "age_seconds": 0.4,
 "source": "fresh"}
```

`source: last_known_good` means the refresher missed its last cycles; `age_seconds` says how
old the numbers are. `/forecast/multi-horizon` returns all five horizons plus `missing_horizons`.

### 5. Errors (real bodies)

```json
{"error": {"code": "UNAUTHORIZED", "message": "missing bearer token", "request_id": "20bddf90de564492a2fa37be31aa4f12"}}
{"error": {"code": "FORBIDDEN", "message": "missing scope 'rules:read'", "request_id": "54a3a4f4ca9b47be9b296eeab731d0a0"}}
{"error": {"code": "VALIDATION_ERROR", "message": "request validation failed", "request_id": "3242b90c49ab49138befe22bf4b7ddcf",
           "details": [{"loc": ["body", "colour"], "msg": "Extra inputs are not permitted", "type": "extra_forbidden"}]}}
```

## Responses

**A degraded price is not an error.** When a dependency is down, the engine falls back
(fresh forecast → last known good → historical average → static base price) and answers 200
with `"degraded": true`, `degraded_reasons` and `fallback_tier`. The only pricing 503 is
`PRICING_UNAVAILABLE`, returned when even the static tier fails.

Every response carries `X-Request-ID` and `X-API-Version: v1`. A client-supplied
`X-Request-ID` is echoed only when it is a well-formed id (alphanumeric and dashes, ≤ 64 chars);
otherwise the server generates one. The pricing decision id (`request_id` in the body, used by
`/explain`) is always generated by the server. Responses also set
`Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and
`Referrer-Policy: no-referrer`.

### Error model

Every non-2xx body has the same shape:

```json
{"error": {"code": "RATE_LIMITED", "message": "...", "request_id": "3f2a...", "details": null}}
```

| Status | `code` | When |
|---|---|---|
| 400 | `INVALID_REQUEST` | Semantically invalid input (unknown region, bad horizon combination) |
| 401 | `UNAUTHORIZED` | Missing, expired or invalid token (`WWW-Authenticate: Bearer`) |
| 403 | `FORBIDDEN` | Token lacks the scope, or a two-person rule was violated |
| 404 | `NOT_FOUND` | Unknown rule, experiment, override, decision or quote |
| 409 | `CONFLICT` | Stale `expected_version`, invalid state transition, overlapping experiment |
| 413 | `BATCH_TOO_LARGE` | Batch above `API_BATCH_MAX` |
| 422 | `VALIDATION_ERROR` | Schema validation failed; `details` lists the fields. Unknown fields are rejected |
| 429 | `RATE_LIMITED` | Global, per-IP or per-client limit hit; `Retry-After` set |
| 503 | `PRICING_UNAVAILABLE` / `EXPLAIN_UNAVAILABLE` / `SERVICE_UNAVAILABLE` | No tier could answer / decision archive down / privacy backend not configured; `Retry-After` set |
| 500 | `INTERNAL` | Bug; the message never contains internals, use `request_id` to find the log line |

## Versioning and deprecation

* The major version is part of the path (`/api/v1`).
* Additive changes stay in v1: new endpoints, new optional request fields, new response fields.
  Clients must ignore response fields they do not know.
* Breaking changes ship as `/api/v2` next to v1. From then on, v1 responses carry
  `Deprecation: true` and `Sunset: <date>` headers (RFC 8594), at least 6 months before v1 is
  removed. Usage per version is visible on the API dashboard (`http_requests_total` by path).
* Avro event schemas (`schemas/avro/`) follow the same rule: BACKWARD-compatible changes only.

## Rate limits

| Limit | Default | Setting |
|---|---|---|
| Global | 15 000 req/s | `API_RATE_LIMIT_GLOBAL_PER_SEC` |
| Per IP | 5 000 req/min | `API_RATE_LIMIT_IP_PER_MIN` |
| Per client (token `sub`) | 1 000 req/min | `API_RATE_LIMIT_USER_PER_MIN` |
| Gateway (NGINX, per IP) | 100 req/s burst 200 | `deployments/docker/nginx/nginx.conf` |

Buckets live in Redis so the limits hold across replicas. If Redis is down, each pod falls back to
in-memory buckets, so the limits become per pod.

## Client guide: retries, timeouts, idempotency

| Response | Retry? | How |
|---|---|---|
| 2xx with `degraded: true` | No | It is a valid price. Show it; log `degraded_reasons` if you track quality |
| 401 | Once | Refresh the token, retry the same request once |
| 429 | Yes | Wait `Retry-After` seconds (never less), then retry with jitter |
| 503 | Yes | Wait `Retry-After`; at most 3 attempts, exponential backoff with full jitter |
| 500, network error, timeout | Yes, for reads and `/pricing/compute` | Same backoff. Compute is side-effect free apart from issuing a new quote, so a retry is safe |
| 400, 403, 404, 409, 413, 422 | No | Fix the request. 409 on PATCH: re-read the resource, re-apply, send the new `expected_version` |

* **Timeouts.** The P99 target is 50 ms inside the cluster; set a client timeout of ~300 ms for
  `/pricing/compute` and treat a timeout like a 503. Do not set it below 100 ms: a cold pod or
  a GC pause would turn into a retry storm.
* **Budget your retries.** Never retry more than 10 % of your own traffic (a token bucket in
  the client): when the service is struggling, retries are what tip it over.
* **Idempotency.** Admin writes are protected by `expected_version` (optimistic locking), not
  by idempotency keys: replaying a PATCH with a stale version is a harmless 409. Experiment
  events are de-duplicated per `(quote_id, event)`, so re-sending one returns
  `{"recorded": false, "duplicate": true}`.
* **Correlate.** Send your own `X-Request-ID` (alphanumeric and dashes, at most 64 characters); it
  shows up in our logs and traces, so support can find your call.

## Tooling

* **OpenAPI.** `curl localhost:8000/openapi.json > openapi.json`, then generate a client with
  any OpenAPI generator. The spec is the contract: `tests/unit/test_pricing_api.py` checks that every endpoint is
  in it and that the error codes above are what the code returns.
* **Postman / Insomnia.** Import `/openapi.json` directly.
* **Ingestion API** (events into Kafka, a separate service on :8001) is documented in
  [ingestion.md](ingestion.md).
