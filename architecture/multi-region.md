# Multi-region active-active design

Issue #31 · Status: **design, proposed** · Owners: platform + pricing

## Summary

Every deployment region serves live traffic. Each **pricing market** (city / `region_id`) has
exactly one **home** deployment region that owns its writes and computes its prices, plus a
**partner** region in the same jurisdiction that holds a warm replica of its state. Requests are
served in the home region. On failure, the market moves to its partner in minutes **with live
prices, not static base prices** (today's failure mode, [failure-scenarios.md](../docs/failure-scenarios.md) #6).

The design avoids the hardest problem in active-active (concurrent writes to the same data in
two places) for almost all data, because pricing is local by nature: a price in Singapore
depends only on Singapore's riders, drivers and rules. Real multi-writer data is limited to a
few counters and sets, and those use CRDTs. Everything else is single-writer per market.

## Goals and non-goals

| Goals | Non-goals |
|---|---|
| A region loss costs **< 5 min** of degraded pricing per market and **0** acknowledged events (RPO 0 for events, ≤ 5 s for state) | Serving one market from two regions at once (split pricing) |
| Request path stays in one region: P99 < 50 ms holds everywhere | A single global database |
| Data residency: personal data stays in its jurisdiction, including during failover | Moving all of a market's history across jurisdictions |
| Config changes (rules, overrides, kill switch) reach every region in **< 5 s** (FR-9) | Synchronous cross-region writes on the request path |
| Cost increase that is explicit and bounded | Active-active for the ML training stack (batch, stays single-region per jurisdiction) |

## Topology

```mermaid
flowchart TB
    gl[Global load balancing<br/>Route 53 latency + health, or Cloudflare LB]
    subgraph AMER [Jurisdiction: Americas]
        use1[us-east-1<br/>home: us-* markets]
        usw2[us-west-2<br/>partner]
    end
    subgraph EU [Jurisdiction: EU / EEA - GDPR]
        euw1[eu-west-1<br/>home: eu-* markets]
        euc1[eu-central-1<br/>partner]
    end
    subgraph APAC [Jurisdiction: APAC]
        apse1[ap-southeast-1<br/>home: sg, kl, jkt, bkk, dhk]
        apse3[ap-southeast-3<br/>partner]
    end
    ctl[(Global control plane<br/>config log: rules, overrides,<br/>experiments, market placement)]
    gl --> use1 & euw1 & apse1
    use1 <-. "replicate state" .-> usw2
    euw1 <-. "replicate state" .-> euc1
    apse1 <-. "replicate state" .-> apse3
    ctl -. "config, < 5 s" .-> use1 & usw2 & euw1 & euc1 & apse1 & apse3
    use1 & euw1 & apse1 -. "non-personal aggregates" .-> agg[(Global analytics:<br/>demand_hourly, KPIs, model metrics)]
```

* **Home regions** run the full stack (today's three production regions).
* **Partner regions** run the same Helm chart at a floor of replicas (HPA min 2) with replicated
  state. They also serve as the home region of markets that are closer to them, so partners are
  not idle: in steady state every region is both a home and a partner.
* **Market placement** (`market → home, partner`) is a small replicated table in the control
  plane. Moving a market (failover, or rebalancing) means changing its row.

## Global load balancing

| Layer | Choice | Behaviour |
|---|---|---|
| DNS | Route 53 latency-based records per jurisdiction endpoint (`api.example.com`) with health checks on `/health` of each region's ALB; or Cloudflare Load Balancing with the same pools | Clients reach their nearest healthy region |
| Market routing | The ingress (NGINX / Envoy) reads `region_id` from the request (path, or body for `/pricing/compute`) and, when the market's home is elsewhere, forwards **internally** to the home region over the private inter-region network | A booking backend never needs to know which region owns a city |
| Failover control | AWS Route 53 Application Recovery Controller **routing controls** (or Cloudflare pool overrides), flipped by the runbook or automatically on a health-check quorum | Avoids split-brain: a market's writes move only after the old home is fenced |

Most traffic is local: booking backends are deployed in the same cloud region as the cities they
serve. Cross-region forwarding (+60–200 ms) applies only to misrouted calls and during failover.
The client timeout guidance in [docs/api.md](../docs/api.md) (300 ms) tolerates it.

## Data: what lives where, and how conflicts are resolved

| Data | Writers | Replication | Conflict resolution |
|---|---|---|---|
| Raw events (`user-events`, `supply-events`) | Home region of the market | Kafka **MirrorMaker 2** (or Redpanda / Confluent cluster linking) to the partner, same jurisdiction only; topics prefixed with the source (`ap-southeast-1.user-events`) | None needed: events are immutable and keyed by `event_id`; consumers de-duplicate (they already do, for at-least-once) |
| Online features, forecasts (Redis) | Home region (Flink, refresher) | Not replicated. The partner **recomputes** from mirrored events: Flink on the partner consumes the prefixed topics continuously (shadow mode), so its features are warm | None: derived data, recomputed |
| Pricing rules, seasonal adjustments | Admin API, **routed to the market's home** | PostgreSQL logical replication to the partner (CNPG replica cluster) + config log to all regions | Single writer per market; existing optimistic locking (`expected_version`) stays correct because there is only one writer |
| Overrides / kill switch | Admin API in **any** region | Config log (Kafka global topic, replicated to every region) | Overrides are **add-wins sets** of immutable, time-bounded records (OR-Set CRDT keyed by `override_id`); revocation is a tombstone. Two people freezing at once both win; nothing is lost; approval state is per record |
| Experiments | Admin API, routed to the **control-plane** home | Config log | Single writer (low write rate; minutes of unavailability for experiment *edits* during a control-plane failover are acceptable) |
| Global rate limit, abuse counters | Every region | Async gossip of per-region counts every 1 s | **PN-Counter CRDT** per (key, window): each region increments its own slot, the total is the sum. Limits become eventually consistent within ~1 s, which is fine for a coarse global cap (per-IP and per-client limits stay regional) |
| Experiment exposure / conversion counters | Every region | Kafka → ClickHouse (global analytics) | **G-Counter** semantics: sums of per-region counts; the significance report reads the sum |
| Quotes (FR-8, 120 s) | Home region | Not replicated | A quote that cannot be found after failover returns `unknown`, and the client re-quotes (already in the API contract) |
| Pricing decisions (audit) | Home region | Kafka mirror to the partner (jurisdiction) | Immutable, keyed by `request_id` |
| Personal data (pseudonymous user hashes, privacy requests) | Home jurisdiction | Never leaves the jurisdiction | GDPR erasure runs in each region of the jurisdiction; the erasure request itself is replicated through the config log |
| Non-personal aggregates (`demand_hourly`, KPIs, model metrics) | All | Global analytics cluster | Append-only, keyed by (hour, market) |
| Models | Training (per jurisdiction) | S3 cross-region replication of the immutable registry | Immutable versions; rollout state per region |

### Why not CRDTs everywhere

CRDTs make concurrent writes *converge*. They do not make them *correct*. Two administrators
editing the same pricing rule in two regions would merge into a rule neither of them wrote, or
silently lose one edit (last-writer-wins). Pricing rules are versioned, audited and
approved, so the right model is **one writer per market**, which the market placement table
provides. CRDTs are used only where merging is the intended meaning: counters (sum the
regions) and override sets (any freeze is a freeze).

### Clocks

Override TTLs and the config log use **hybrid logical clocks** (HLC) stamped by the writer, so
ordering survives clock skew between regions. Nothing depends on wall-clock agreement better
than ±1 s (cloud NTP is far better than that).

## Failover

| Event | Detection | Action | Customer impact |
|---|---|---|---|
| AZ loss | Kubernetes / load balancer | Nothing cross-region: 3 AZs per region (today) | None |
| Home region degraded (SLO burn, not down) | Error-budget fast-burn alert | Human decision: move the worst markets (placement change) | Seconds of 503 on forwarded calls |
| Home region lost | Health-check quorum (3 of 3 probes from 3 other regions) for 60 s | ARC routing control flips the market's traffic to the partner, **fences** the old home (its ingress rejects writes for the market), promotes the partner's PostgreSQL replica for those markets | ~1–3 min: prices served by the partner's warm Flink features and forecasts: **live** prices, not base prices |
| Network partition between regions | Replication lag + control-plane heartbeat | **Do not fail over automatically** if the home is still serving its local clients: a partition must not create two homes. The CRDT counters keep converging after the heal | None for local clients |
| Control-plane region lost | Same | Config log is replicated; admin writes for rules continue in each market's home; experiment edits pause until the control plane is promoted | Admin only |

Failback follows [runbooks/disaster-recovery.md](../docs/runbooks/disaster-recovery.md) §5:
re-seed the old home as the partner, let Flink catch up, and move markets back gradually.

## Latency

* **Request path**: unchanged and region-local (Redis, in-pod rules, pre-computed forecasts),
  P99 < 50 ms.
* **Config propagation**: write in the home region → config log → mirrored → each region's
  rule cache bump. Typical inter-region latency 70–250 ms plus MM2 batching (`linger` 100 ms),
  so **< 1 s** end to end, inside FR-9's 5 s.
* **Event replication lag** (MM2): target < 2 s, alert at 30 s. It bounds how stale the
  partner's features are at the moment of failover.
* **Feature freshness after failover**: the partner's Flink job has been consuming the mirrored
  topics all along, so it is at most the replication lag behind. There is no cold start, which
  is the main improvement over today's standby.

## Costs

Relative to today's per-region stack (≈ USD 30K/month total, [high-level.md](high-level.md)).
Estimates with stated assumptions. Validate them with the FinOps cost model
([config/finops/cost_model.yaml](../config/finops/cost_model.yaml)) before committing.

| Item | Assumption | Monthly |
|---|---|---|
| Partner capacity | Partners also host markets, so the main cost is the **headroom**: each region must absorb its partner's markets. Compute at ~1.5× steady state instead of ~1.2× | +USD 3–5K |
| Shadow Flink + Redis on partners | One more Flink job and Redis cluster per region, sized for the partner's markets | +USD 4–6K |
| Kafka mirroring | 1.9 B events/day × ~0.3 KB ≈ 570 GB/day → ~17 TB/month inter-region at USD 0.02/GB | +USD 0.4K |
| PostgreSQL replica clusters | One CNPG replica cluster per partner | +USD 1–2K |
| Control plane + ARC | Config-log topic, ARC cluster (≈ USD 2.5/h) | +USD 2K |
| Global analytics | Aggregates only (non-personal) | +USD 1K |
| **Total** | | **+USD 11–16K (+37–55 %)** |

The alternative, keeping today's DNS standby with static base prices, costs nothing more. It
accepts up to 15 minutes of unsurged pricing per region loss, and more if the standby is short of
capacity. That loses the surge premium (and the supply it attracts) for those minutes, and
risks unfulfilled bookings at peak. Active-active costs about USD 130–190K a year. It pays off
when *(expected region-loss minutes per year) × (surge premium + lost completed trips per
minute)* exceeds that. The answer depends on how often a full region actually fails and
whether it happens at peak, so it is a business decision. Bring this table and one year of
incident history to it.

## Roadmap

| Phase | Scope | Exit criteria |
|---|---|---|
| 0. Prerequisites (2 weeks) | Market placement table; `region_id`-aware ingress forwarding; HLC-stamped config log topic | Forwarding works in staging with two regions |
| 1. Warm partners (6 weeks) | MM2 per jurisdiction pair; shadow Flink + refresher on partners; CNPG replica clusters | Partner's forecasts within 2 % of home's (same model, same features); replication lag < 2 s at peak |
| 2. Controlled failover (4 weeks) | ARC routing controls + fencing; runbook; quarterly game day ([chaos-engineering.md](../docs/chaos-engineering.md)) | Staging region kill: every market priced live by its partner in < 5 min, 0 acknowledged events lost |
| 3. Active-active config (3 weeks) | Override OR-Set in any region; PN-Counter global rate limit | Simultaneous freezes in two regions both applied; global limit converges in < 2 s |
| 4. Automatic failover (after 2 clean game days) | Health-quorum automation | — |

## Trade-offs

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Write model | Single writer per market | Multi-master everywhere | Pricing rules need versioning and audit, and CRDT merges of rules are wrong |
| Partner scope | Same jurisdiction | Any region | GDPR / data residency: personal data never leaves the jurisdiction, even in failover |
| Feature recovery | Recompute from mirrored events (shadow Flink) | Replicate Redis | Features are derived and short-lived; replicating them costs more and can carry corruption across |
| Failover trigger | Quorum + fencing, human first | DNS health check alone | A partition must not create two homes |
| Replication | MirrorMaker 2 | Stretch cluster across regions | A stretch cluster puts cross-region latency on every produce (`acks=all`) |
