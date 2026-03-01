# Runbook: deploying a release

**Who:** the engineer who merged the change, with the platform on-call aware. **When:** business
hours, Monday to Thursday. No deploys on Friday afternoon, during a freeze
([sla-breach.md](sla-breach.md): error budget below 25 %) or while an incident is open.

The pipeline does the work ([docs/deployment.md](../deployment.md)): CI on `main` builds and scans
the images (tag `sha-<commit>`), then `cd.yml` deploys staging automatically and each production
region one at a time behind a required reviewer. `helm --atomic` rolls a region back by itself if
its pods never become ready.

## 1. Before you approve production

| Check | Where |
|---|---|
| CI green on the commit (unit, 80 % coverage, integration, security scan, config validation) | GitHub Actions |
| Staging smoke test passed and staging P99 / 5xx normal for 15 min | Grafana *API: latency, errors, throughput*, `service="pricing-api"` |
| No open critical incident, error budget > 25 % | PagerDuty, Grafana *SLA* row |
| Database migration? Must be backward compatible with the running version (expand, then contract in a later release) | PR description |
| New config / secret keys present in the region's Secret | `kubectl -n pricing get secret pricing-system-secrets -o jsonpath='{.data}' \| jq 'keys'` |

## 2. Approve one region at a time

Approve `production-us-east-1` in the workflow run. While it rolls out:

```bash
kubectl -n pricing rollout status deploy/pricing-system-pricing-api --timeout=10m
kubectl -n pricing get pods -l app.kubernetes.io/component=pricing-api -o wide
```

Watch for 15 minutes before approving the next region:

* `service:http_request_duration_seconds:p99_5m{service="pricing-api"}` stays < 50 ms
* `service:http_errors:ratio_rate5m` stays < 0.1 %
* `pricing_decisions_total` by `tier`: `fresh_forecast` still dominates (a new build that cannot
  read forecasts shows up here first, as fallback tiers)
* No new alerts in the region

## 3. Migrations

Alembic runs before the new pods start (`scripts/migrate.py`, idempotent). Rules for every migration:

1. **Expand only** in the release that needs it: add nullable columns / new tables; never rename
   or drop in the same release as the code change.
2. Long index builds: `CREATE INDEX CONCURRENTLY` in its own migration.
3. ClickHouse `ALTER ... ADD COLUMN` is metadata-only and safe; `MODIFY ... TTL` triggers merges:
   run it off-peak.

## 4. Model releases

Models are not deployed with the code. A new model version goes through the canary rollout
(`src/inference/rollout.py`): shadow, then 5 % → 25 % → 100 % with automatic rollback on error or
accuracy regression ([model-degradation.md](model-degradation.md)).

## 5. If something looks wrong

Stop approving further regions and follow [rollback.md](rollback.md). A rollback is always cheaper
than debugging in production.
