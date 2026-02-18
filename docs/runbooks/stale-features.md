# Runbook: FeatureStale / FeatureStaleRegionOutage / FeaturesMissing / FeatureQualityMonitorDown

Each feature group is compared with **its own** `max_staleness_seconds` (`config/features/feature_groups.yaml`): 60 s for `supply_realtime`, 120 s for `demand_1m`, and so on. A stale group means Flink has not refreshed it in time; with the TTL derived from the same cadence the keys will soon *expire*, and pricing falls back down its degradation ladder (stale → cached → default multiplier).

## Triage, in order
1. **Is the monitor itself alive?** `FeatureQualityMonitorDown` or *Monitor last ran* > 2 min on the *Feature store* dashboard means the numbers are frozen. Restart `feature-quality-monitor`.
2. **Which scope?**
   - *One group, one region*: sparse traffic in that region. Check the event rate; an idle region is legitimately quiet, and watermark idleness (10 s source idle timeout) is already handled.
   - *All groups, all regions*: the pipeline is down: continue below.
   - *Several groups in one region* (`FeatureStaleRegionOutage`): partition-level problem, check the topic's partitions for that `region_id` key.
3. **Flink job** (http://localhost:8081): `RUNNING`? Last checkpoint age? If it restarted it resumes from the last checkpoint: lag clears by itself. If absent: `docker compose --profile flink up flink-job`.
4. **Kafka lag** → [kafka-lag.md](kafka-lag.md).
5. **Redis**: `redis-cli -c -p 7001 cluster info` (`cluster_state:ok`)? Any node down? A failed master is replaced by its replica within ~15 s; stale alerts during that window are expected.
6. Read a key by hand: `redis-cli -c -p 7001 hgetall 'features:{sg-central}:standard_ride:supply_realtime'` and check `_updated_at` (epoch ms; staleness = now − this).

## FeaturesMissing
No row at all: the keys expired (pipeline down > TTL) or the region has never produced events. Same triage; if the region is new, confirm it is in `config/regions.yaml`.
