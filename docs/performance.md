# Performance: load testing and benchmarking

How we measure the pricing system's latency and throughput, the baseline we hold it to, the
bottlenecks profiling found, and what to do about them (issue #23).

## Targets

| Scenario (Locust name) | What it exercises | P50 | P95 | P99 | Errors |
|---|---|---|---|---|---|
| `price_compute` | `POST /api/v1/pricing/compute`: auth, 3 rate limits, cache, engine, quote | 12 ms | 25 ms | 45 ms | ≤ 0.1 % |
| `forecast_fetch` | `GET /api/v1/forecast/demand`: one Redis read | 3 ms | 6 ms | 10 ms | ≤ 0.1 % |
| `feature_retrieval` | Online feature vector from Redis Cluster (what the engine does per miss) | 1 ms | 3 ms | 5 ms | ≤ 0.1 % |

The budgets live in code ([tests/load/profiles.py](../tests/load/profiles.py) `BUDGETS_MS`), so
the Locust report and the CI verdict use the same numbers. The end-to-end SLO is P99 < 50 ms and
99.9 % availability ([runbooks/sla-breach.md](runbooks/sla-breach.md)).

| Profile | Shape | Size |
|---|---|---|
| `sustained` | 10K req/s flat for 1 h | `LOAD_SCALE=1.0` |
| `burst` | 10K for 2 min → **20K for 5 min** → 10K for 3 min (does latency recover?) | `LOAD_SCALE=1.0` |
| `smoke` | 2 % of sustained for 1–2 min | CI |

Every simulated user sends at a fixed rate (`constant_throughput`), so a slow server does **not**
get a gentler load: the request rate follows the profile no matter how fast the server answers.

## Running

```bash
# 1. a stack with the rate limits lifted (never in production)
docker compose -f deployments/docker/docker-compose.yml -f deployments/docker/docker-compose.loadtest.yml \
  --profile core --profile pricing up -d --build --wait          # or: make loadtest-up
make migrate seed

# 2. laptop scale
make load-smoke                                   # 2 min, ~50 req/s
LOAD_SCALE=0.005 make load-burst                  # 50 → 100 → 50 req/s
LOAD_SCALE=0.005 LOAD_DURATION=600 make load-sustained

# 3. full size (staging): one master + N workers, ~1.5K req/s per worker process
locust -f tests/load/locustfile.py --master --headless --expect-workers 16 \
  --host https://pricing.staging.example.com            # LOAD_PROFILE=burst LOAD_SCALE=1.0
locust -f tests/load/locustfile.py --worker --master-host <master>   # x16, on separate hosts
```

Reports land in `reports/load/load-<profile>-<timestamp>.json` (and `.md`) with P50/P95/P99, the failure ratio,
throughput and a pass/fail per budget. `LOAD_ENFORCE=all` makes the run exit 1 when a budget is
missed (release gate); `LOAD_ENFORCE=failures` checks errors only (CI smoke, because shared runners
are too noisy for latency gates).

**Full size needs real capacity.** 20K req/s against a 1-CPU laptop container measures the
laptop. Size the target like production (pricing API HPA 3–60 pods at 1 CPU each, Redis on its
own nodes), and run the load generators **outside** that cluster, so they don't compete with it
for CPU.

## Profiling

| Tool | Answers | How |
|---|---|---|
| cProfile harness | Which Python functions cost CPU per request, with network I/O taken out | `make profile-pricing` → `reports/profile/pricing.prof`, view with `snakeviz` |
| py-spy | Where a **running** pod spends wall time, including waits, with no restart and no code change | below |
| Locust + Grafana | How latency degrades with load; which dependency's breaker or latency moves first | *Pricing API* dashboard during a run |

```bash
# py-spy against the running container (needs SYS_PTRACE; on Kubernetes use an ephemeral debug container)
docker compose exec --privileged pricing-api py-spy top --pid 1
docker compose exec --privileged pricing-api py-spy record --pid 1 --duration 60 --rate 200 \
  --format speedscope -o /tmp/pricing.speedscope.json          # open in https://www.speedscope.app
docker compose exec --privileged pricing-api py-spy dump --pid 1   # stuck? one stack per thread
kubectl -n pricing debug -it <pod> --image=python:3.11-slim --target=pricing-api --profile=sysadmin \
  -- sh -c "pip install py-spy && py-spy record --pid 1 --duration 60 -o /tmp/p.svg"
```

Profile **during** a load run: an idle profile shows the event loop waiting and nothing else.

## Baseline (2026-12-31)

### In-process request path

`python -m tests.load.profile_pricing --requests 3000`: the real FastAPI app, engine, JWT auth
and rate limiter on in-memory wiring (fakeredis). Laptop: 4 cores (Intel family 6 model 61),
Python 3.14, Windows. **The cProfile profiler is on**, which roughly doubles the cost of Python
code. Use these numbers to compare changes on the same machine, not as production latency.

| Mode | P50 | P95 | P99 |
|---|---|---|---|
| `hit` (L1/L2 price cache hit) | 19.2 ms | 24.7 ms | 29.4 ms |
| `miss` (every request recomputes) | 24.4 ms | 30.4 ms | 38.3 ms |

### Redis round trips per request

This metric doesn't depend on the environment, so it is the one to watch in review. Counted by
wrapping the Redis client while 300 requests run through the in-process app:

| Path | Rate-limit scripts (EVALSHA) | GET | SET | **Round trips** |
|---|---|---|---|---|
| Cache hit | 3 (sequential) | 0 | 2 (quote, decision) | **5** |
| Cache miss | 3 (sequential) | 4 (concurrent) | 4 | **11** |

The engine fetches its inputs concurrently (`asyncio.gather`: forecasts, supply, neighbours,
SHAP), so 4 GETs cost about one round trip of latency. The three rate-limit checks run **one
after another** (global → IP → client), so they cost three.

### Live stack

Not measured yet. Docker was not available on the machine that produced this baseline, and the
`load-smoke` CI job is the first place it runs. Record the first staging run of `burst` and
`sustained` here (date, commit, replica count, P50/P95/P99 per scenario, peak req/s, error
ratio), and update the row whenever a release changes the request path.

| Date | Commit | Profile | Pods | Peak req/s | price_compute P50 / P99 | forecast_fetch P99 | feature_retrieval P99 | Errors |
|---|---|---|---|---|---|---|---|---|
| | | | | | | | | |

## Bottlenecks found

Ranked by expected impact at the 20K req/s burst target.

1. **The global rate-limit bucket is a single hot Redis key.** Every request from every pod runs a
   Lua script on `rl:global`. Redis executes scripts on one thread per shard, so at 20K req/s
   that one key is ~20K script executions per second on one core, and its latency becomes the
   API's latency floor. *Fix:* shard the global bucket (N sub-keys, each holding capacity / N,
   picked at random per request), or make the global limit pod-local (global / replicas). The
   edge WAF already caps floods ([security/waf-ddos.md](security/waf-ddos.md)).
2. **The three rate-limit checks are three sequential round trips.** *Fix:* one script that
   checks and debits the global, IP and client buckets atomically. That saves 2 round trips
   (~0.3–0.6 ms in-cluster, much more when Redis is busy) on every request, hit or miss.
3. **About 1 ms of CPU per request goes to JWT signature verification** (`auth.py:verify`: 2.76 s
   cumulative over 3000 requests with the profiler on). Each backend client sends the same access
   token for its 15-minute lifetime. *Fix:* an in-pod LRU of verified tokens keyed by token hash,
   with an expiry no later than the token's `exp` (and revocation still checked).
4. **Starlette `BaseHTTPMiddleware` layers** account for a visible share of the hit path
   (`middleware/base.py`: ~8 s cumulative over 3000 requests). *Fix:* rewrite the request-id,
   security-headers and metrics middlewares as pure ASGI middleware, the documented remedy for
   `BaseHTTPMiddleware` overhead.
5. **Each priced request writes a quote and a decision** (2 SETs, concurrent). This is needed
   (FR-8 quotes, explainability), but pipelining both into one round trip is a small and safe change.

None of these is implemented yet. Each should land as its own PR with a before/after run of
`make profile-pricing` and the round-trip count above, then a staging `burst` run, recorded in
the table.

### Harness caveats

* fakeredis runs Redis (including the Lua rate-limit script) in Python, which inflates the share
  of time spent "in Redis" in the in-process profile. Read it for **counts and call structure**,
  and use py-spy on a live pod for **time**.
* In `--mode miss` the harness clears the price cache with `SCAN` between requests. That happens
  outside the timed section, so it does not affect the latencies above, but it does appear in
  the `.prof` file. Filter the view to `src/` when reading it.

## Long-horizon model benchmarks

Inference latency of candidate long-horizon forecasters (XGBoost vs LSTM vs Transformer, CPU) is in
[research/deep-learning-forecasting.md](research/deep-learning-forecasting.md). The production
5-horizon model's ONNX latency sweep is part of `python -m src.ml.optimization.run`
([ml-pipeline.md](ml-pipeline.md)).
