# Runbook: disaster recovery

Failure domains and their objectives (from [architecture/high-level.md](../../architecture/high-level.md)):

| Domain | Recovery | RTO | RPO |
|---|---|---|---|
| Pod / node / AZ | Automatic: replicas spread across zones, PDBs, readiness probes | < 30 s | 0 |
| PostgreSQL primary | Promote the replica (CloudNativePG / managed failover) | 1-2 min | seconds (async replica) |
| Bad data / bad migration | Point-in-time restore ([postgres-pitr.md](postgres-pitr.md)) | minutes | ~1 min (WAL archive) |
| Redis (cache, features) | None needed: rebuilt from Kafka replay + forecast refresher | ~5 min | n/a (derived data) |
| Kafka broker | RF=3, min ISR 2: automatic leader election | < 30 s | 0 for acknowledged events |
| **Whole region** | DNS failover to the standby region (below) | 15 min | 1 min events, 5 min DB |

Chaos drills verify the automatic rows monthly ([chaos-engineering.md](../chaos-engineering.md)).
The region failover is rehearsed in a quarterly game day.

## 1. Declare

A region-wide outage is SEV1 ([incident-response.md](incident-response.md)). Confirm it is the
region and not us: cloud status page, synthetic checks from outside the region, several services
failing at once.

## 2. Decide: wait or fail over

Fail over when the outage is expected to last longer than 15 minutes or is unknown. Failing over
costs something: the standby serves **base prices (no surge)** until its forecasts and features
warm up (~5 min), and pricing state (quotes, damping) starts fresh.

## 3. Fail over

```bash
# 1. stop sending traffic to the failed region (Route 53 health check override, or Cloudflare LB pool)
aws route53 change-resource-record-sets --hosted-zone-id $ZONE --change-batch file://failover-to-eu-west-1.json
# 2. scale the standby region for the extra traffic (floor = the failed region's current replicas)
kubectl --context eu-west-1 -n pricing patch hpa pricing-system-pricing-api -p '{"spec":{"minReplicas":20}}'
# 3. promote the standby database if the primary lived in the failed region
kubectl --context eu-west-1 -n data cnpg promote pricing-pg pricing-pg-2
# 4. smoke test from outside
python -m scripts.smoke_test --url https://api.example.com --client-secret "$SMOKE_SECRET"   # every region prices
```

Data-residency rule: regions whose data must stay in their jurisdiction (EU) fail over only to
another region inside it ([architecture/multi-region.md](../../architecture/multi-region.md)).

## 4. While failed over

* Watch the standby's error budget and capacity ([scaling.md](scaling.md)).
* Events produced to the failed region's Kafka before the outage are replayed when it returns
  (7-day retention); nothing acknowledged is lost (RF=3 across zones).

## 5. Fail back

Only after the failed region has been healthy for 1 hour: restore its database as a replica of
the current primary, let Flink catch up (consumer lag 0), confirm forecasts are fresh, then shift
traffic back gradually (weighted records 10 % → 50 % → 100 %).

## 6. Backups to verify regularly

| What | How it is checked |
|---|---|
| PostgreSQL base backups + WAL | `make pitr-drill` (restores and checks a marker row) |
| Model artifacts (S3, versioned, object lock) | Inference pods load the champion from S3 at every start |
| ClickHouse | Replicated tables; daily `BACKUP ... TO S3` (restore tested quarterly) |
| Kafka topics | Not backed up: 7-day retention + RF=3; ClickHouse holds the 90-day / 2-year history |
