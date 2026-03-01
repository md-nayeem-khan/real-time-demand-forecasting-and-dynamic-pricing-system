# Architecture (C4 model)

Four zoom levels, following the [C4 model](https://c4model.com): **context** (who uses the
system), **containers** (what runs), **components** (inside the pricing API), and
**deployment** (where it runs, and how the network is laid out). Diagrams are Mermaid, so they
render on GitHub and live next to the code they describe. Update them in the same PR as the
change.

Related views: [high-level.md](high-level.md) (principles, storage tiers, capacity),
[data-flow.md](data-flow.md) (pipelines and freshness budget),
[sequence-diagrams.md](sequence-diagrams.md) (request flows, failure paths),
[multi-region.md](multi-region.md) (active-active design).

Colour key used in every diagram: blue = our services, grey = data stores, green = people,
orange = external systems.

## Level 1: System context

```mermaid
flowchart TB
    rider([Rider<br/>books rides in the app]):::person
    ops([Pricing ops / on-call<br/>rules, overrides, incidents]):::person
    analyst([Analyst / data scientist<br/>experiments, models, reports]):::person

    subgraph boundary [Real-time Demand Forecasting & Dynamic Pricing System]
        sys[Forecasts demand per region and minute,<br/>prices every ride in < 50 ms P99,<br/>explains every price]:::system
    end

    app[Rider & driver apps / booking backend]:::ext
    weather[Weather & events feeds]:::ext
    pd[PagerDuty]:::ext
    chat[Slack / Teams]:::ext
    cdn[Cloudflare or AWS WAF + Shield<br/>edge, DDoS, bot management]:::ext

    rider --> app
    app -- "HTTPS: price, quote confirm,<br/>booking / search events" --> cdn --> sys
    weather -- "events (Kafka)" --> sys
    ops -- "admin API, Grafana" --> sys
    analyst -- "experiments, MLflow, reports" --> sys
    sys -- "pages (Alertmanager)" --> pd
    sys -- "daily / weekly / monthly reports" --> chat

    classDef person fill:#2e7d32,color:#fff,stroke:#1b5e20
    classDef system fill:#1565c0,color:#fff,stroke:#0d47a1
    classDef ext fill:#ef6c00,color:#fff,stroke:#e65100
```

## Level 2: Containers

```mermaid
flowchart LR
    client[Booking backend]:::ext

    subgraph edge [Edge]
        waf[WAF / DDoS<br/>Cloudflare or AWS WAF]:::ext
        gw[Ingress NGINX<br/>TLS 1.3, edge rate limit]:::svc
    end

    subgraph serve [Serving - namespace pricing]
        api[Pricing API<br/>FastAPI :8000]:::svc
        eng[Pricing engine<br/>gRPC :50052]:::svc
        ing[Ingestion API<br/>FastAPI :8001]:::svc
        inf[ML inference<br/>gRPC :50051, ONNX]:::svc
        ref[Forecast refresher]:::svc
        mon[Model monitor :8005]:::svc
        fqm[Feature quality monitor :8002]:::svc
        jobs[CronJobs<br/>SLA / BI / cost reports]:::svc
    end

    subgraph stream [Streaming - namespace streaming]
        kafka[(Redpanda / Kafka<br/>3 brokers, RF 3)]:::db
        flink[Flink feature job]:::svc
        connect[Kafka Connect]:::svc
    end

    subgraph data [Data - namespace data]
        rcache[(Redis<br/>cache, forecasts, quotes,<br/>rate limits)]:::db
        rfeat[(Redis Cluster<br/>online features)]:::db
        pg[(PostgreSQL + PgBouncer<br/>rules, experiments, audit)]:::db
        ch[(ClickHouse<br/>events, decisions, KPIs)]:::db
        s3[(S3 / MinIO<br/>models, backups, WAL)]:::db
    end

    subgraph obs [Observability - namespace observability]
        prom[Prometheus + Alertmanager]:::svc
        graf[Grafana]:::svc
        otel[OTel collector → Jaeger]:::svc
        elk[ELK]:::svc
    end

    client --> waf --> gw
    gw --> api
    gw --> ing
    api -- "rules (cached in-pod)" --> pg
    api -- "forecasts, L2 cache, quotes" --> rcache
    api -- "supply features" --> rfeat
    api -- "decision audit (async)" --> kafka
    api -. "explain archive" .-> ch
    eng --- api
    ing -- "Avro, acks=all" --> kafka
    kafka --> flink -- "windowed features" --> rfeat
    kafka --> connect --> ch
    ref -- "read features" --> rfeat
    ref -- "Predict (gRPC)" --> inf
    ref -- "write forecasts, TTL 180 s" --> rcache
    inf -- "model versions" --> s3
    mon --> rfeat
    mon --> rcache
    fqm --> rfeat
    jobs --> prom
    jobs --> ch
    prom --> graf
    serve -. "metrics, traces, logs" .-> obs

    classDef svc fill:#1565c0,color:#fff,stroke:#0d47a1
    classDef db fill:#616161,color:#fff,stroke:#424242
    classDef ext fill:#ef6c00,color:#fff,stroke:#e65100
```

| Container | Technology | Responsibility | Scales on |
|---|---|---|---|
| Pricing API | Python 3.11, FastAPI, uvicorn | Auth, rate limits, price / quote / explain / forecast reads, admin | CPU (HPA), stateless |
| Pricing engine | gRPC | Same engine for internal gRPC callers | CPU |
| Ingestion API | FastAPI, confluent-kafka | Validate, de-duplicate and publish events (Avro, idempotent producer) | CPU, Kafka produce latency |
| ML inference | gRPC, ONNX Runtime, TreeSHAP | Versioned model serving, canary routing | CPU |
| Forecast refresher | asyncio | Every 60 / 300 s: features → model → Redis; keeps ML off the request path | regions × products |
| Flink feature job | PyFlink | 1 / 5 / 15-minute windows → Redis features, `demand-signals` topic | Kafka partitions |
| Model / feature monitors | Python | Online accuracy, drift, data quality, retrain trigger | 1 replica (state in Redis) |
| Redis (cache) | Redis 7 | Forecasts (TTL 180 s), L2 price cache, quotes, rate-limit buckets | memory |
| Redis Cluster (features) | Redis 7, 3 masters + 3 replicas | Online feature store | memory, slots |
| PostgreSQL | PostgreSQL 17 (CloudNativePG), PgBouncer | Rules, overrides, experiments, config audit, privacy requests | vertical + read replica |
| ClickHouse | ClickHouse 24 | Raw events, pricing decisions, hourly business KPIs | shards |
| Kafka | Redpanda 24 | Event backbone, audit log, DLQs | partitions |

## Level 3: Components of the pricing API

```mermaid
flowchart TB
    req[HTTPS request] --> mw

    subgraph api [Pricing API process]
        mw[Middleware<br/>request id, security headers,<br/>body limit, metrics, tracing]
        auth[Auth<br/>JWT verify, scopes<br/>src/security/auth.py]
        rl[Rate limiter<br/>global / IP / client<br/>Redis, pod-local fallback]
        routes[Routes<br/>public: pricing, forecast, quotes, events<br/>admin: rules, overrides, experiments<br/>privacy]
        engine[Pricing engine<br/>src/pricing/engine.py]
        algo[Surge algorithm<br/>pure functions<br/>src/pricing/algorithm.py]
        rules[Rule cache<br/>in-pod snapshot,<br/>background refresh + bump]
        fb[Fallback chains<br/>fresh → LKG → historical → static]
        guards[Guards<br/>timeout, breaker, retry<br/>config/resilience.yaml]
        exp[Experiment assignment<br/>hash(user, salt) → arm]
        audit[Audit producer<br/>bounded buffer → Kafka]
        explain[Explainer<br/>factors, constraints, SHAP]
    end

    mw --> auth --> rl --> routes
    routes --> engine
    engine --> exp
    engine --> rules
    engine --> fb --> guards
    engine --> algo
    engine --> audit
    routes --> explain
    guards --> stores[(Redis, Redis Cluster,<br/>PostgreSQL, ClickHouse)]
```

The engine collects inputs through guarded calls, and every one of them can fail into a
fallback. The algorithm then decides, with no I/O: factors → composite → damping → constraints →
rounding. Because the algorithm is pure, it is tested exhaustively and every decision can be
replayed from the audit record.

## Level 4: Deployment

```mermaid
flowchart TB
    dns[Route 53 / Cloudflare<br/>latency + health-based routing]:::ext

    subgraph region [Each production region: us-east-1, eu-west-1, ap-southeast-1]
        subgraph vpc [VPC 10.x.0.0/16]
            subgraph pub [Public subnets, 3 AZs]
                alb[ALB / NLB<br/>+ AWS WAF]:::ext
            end
            subgraph priv [Private app subnets, 3 AZs - EKS]
                ingns[ns ingress-nginx]:::svc
                pricingns[ns pricing<br/>API ×3-60, ingestion ×6-60,<br/>inference, refresher, monitors]:::svc
                streamns[ns streaming<br/>Redpanda ×3 across AZs, Flink]:::svc
                obsns[ns observability<br/>Prometheus, Grafana, OTel]:::svc
            end
            subgraph dbsub [Private data subnets, 3 AZs]
                datans[ns data<br/>Redis, Redis Cluster,<br/>CNPG PostgreSQL primary + 2 replicas,<br/>ClickHouse]:::db
            end
            nat[NAT gateways]:::ext
        end
        s3r[(S3: models, backups, WAL<br/>cross-region replication)]:::db
    end

    dns --> alb --> ingns --> pricingns
    pricingns --> datans
    pricingns --> streamns
    streamns --> datans
    priv --> nat
    datans --> s3r

    classDef svc fill:#1565c0,color:#fff,stroke:#0d47a1
    classDef db fill:#616161,color:#fff,stroke:#424242
    classDef ext fill:#ef6c00,color:#fff,stroke:#e65100
```

* **One Helm chart, layered values**: [values.yaml](../deployments/kubernetes/helm/pricing-system/values.yaml)
  → `values-prod.yaml` → `values-<region>.yaml`. CD deploys region by region
  ([runbooks/deployment.md](../docs/runbooks/deployment.md)).
* **AZ resilience**: topology spread across zones and nodes (`maxSkew: 1`), PDBs on every
  service, Redpanda brokers pinned one per AZ, CNPG replicas in other AZs.
* **Staging**: one cluster, one region, the same chart with `global.environment=staging`.
* **Local**: Docker Compose profiles ([getting-started.md](../docs/getting-started.md)).

## Network topology

```mermaid
flowchart LR
    internet((Internet)) -- 443 --> waf[WAF + DDoS edge]
    waf -- 443 --> lb[Load balancer<br/>public subnet]
    lb -- 443 TLS --> nginx[ingress-nginx]
    nginx -- 8000 --> api[pricing-api]
    nginx -- 8001 --> ing[ingestion-api]
    api -- 6379 --> redis[(redis-cache)]
    api -- 6379 --> rc[(redis-features)]
    api -- 6432 --> pgb[(pgbouncer → postgres 5432)]
    api -- "9092 SASL_SSL" --> kafka[(redpanda)]
    api -- 8123 --> ch[(clickhouse)]
    ing -- "9092 SASL_SSL" --> kafka
    ref[refresher] -- "50051 gRPC (TLS)" --> inf[ml-inference]
    prom[prometheus] -- "scrape /metrics" --> api
    prom -- scrape --> ing
```

| Control | Where | Rule |
|---|---|---|
| Edge filtering | WAF ([security/waf-ddos.md](../docs/security/waf-ddos.md)) | OWASP managed rules, rate-based rules, geo, bot control, before traffic reaches the VPC |
| Public exposure | Load balancer only | No node or pod has a public IP; `/metrics`, `/ready` and admin docs are not routed by the ingress |
| Namespace isolation | [NetworkPolicy](../deployments/kubernetes/helm/pricing-system/templates/networkpolicy.yaml) | Default-deny ingress to our pods; allowed from `ingress-nginx`, `observability` and pods of the same release |
| Data subnets | Security groups | Data stores accept only the EKS node security group, on their own port |
| Service-to-service | TLS → mTLS | gRPC TLS today (`TLS_CERT_FILE` / CA file); production target is mTLS via cert-manager or Vault PKI ([security/key-management.md](../docs/security/key-management.md)). Kafka: SASL_SSL with SCRAM-SHA-512 |
| Egress | NAT gateways | Outbound only (registries, webhooks, PagerDuty); VPC endpoints for S3 and ECR keep that traffic off the internet |

Local ports (Compose) are listed in [getting-started.md](../docs/getting-started.md) and
[troubleshooting.md](../docs/troubleshooting.md#port-map).
