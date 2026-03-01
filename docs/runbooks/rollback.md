# Runbook: rolling back

**Rule:** if a release is the likely cause of a customer-visible problem, roll back first and
investigate afterwards. A rollback takes about 3 minutes per region; debugging takes longer.

## Application (Helm)

```bash
helm -n pricing history pricing-system                    # find the last good REVISION
helm -n pricing rollback pricing-system <REVISION> --wait --timeout 10m
kubectl -n pricing rollout status deploy/pricing-system-pricing-api
```

Or re-run `cd.yml` with `workflow_dispatch` and `image_tag=sha-<last-good-commit>`: same result,
but recorded in GitHub and gated like a normal deploy.

Roll back every region that received the release, worst first. Verify with the same signals as a
deploy ([deployment.md](deployment.md) §2): P99, 5xx ratio, `pricing_decisions_total` by tier.

## Database migration

Migrations are expand-only ([deployment.md](deployment.md) §3), so the previous code runs against
the new schema: **do not downgrade the database** to roll back the application. Only if the
migration itself damaged data, restore with [postgres-pitr.md](postgres-pitr.md).

## Pricing rules or overrides (no deploy involved)

Rules are versioned. Every change is in `GET /api/v1/admin/rules/{id}/history`:

```bash
curl -s -H "Authorization: Bearer $ADMIN" localhost:8000/api/v1/admin/rules/42/history | jq '.[0:3]'
# re-apply the previous version's values with PATCH (expected_version = current version)
```

If the damage is ongoing and the cause is unclear, freeze surge with the kill switch first
([pricing-degraded.md](pricing-degraded.md) §2).

## Model version

```bash
python -m src.inference.admin status                                   # champion / canary / A/B state
python -m src.inference.admin rollback --reason "INC-123 bad canary"   # canary -> 0 %, champion keeps 100 %
python -m src.inference.admin rollback-champion --reason "INC-123"     # champion itself is bad: previous champion back
python -m src.inference.admin set-champion v7 --reason "INC-123"       # or pin a known-good version explicitly
```

The refresher picks it up on its next cycle (≤ 60 s); forecasts written by the bad model expire
within 180 s.

## Feature flags / experiments

Stop a misbehaving experiment: `POST /api/v1/admin/experiments/{id}/stop` (traffic returns to
control immediately; the final report is stored).

## After a rollback

* Mark the release as bad in the PR and open an incident ticket even if customers saw nothing.
* Add a test that would have caught it before re-releasing.
