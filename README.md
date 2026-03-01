# Real-Time Demand Forecasting & Dynamic Pricing System

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)

## Overview

This project implements a **production-grade, distributed backend system** for **real-time demand forecasting and dynamic pricing**. The system processes millions of events daily, executes ML inference at scale, and serves pricing decisions with sub-50ms P99 latency.

Designed with **distributed systems best practices**, **event-driven architecture**, **stream processing**, and **ML operations at scale**, this system demonstrates expertise in building mission-critical infrastructure for marketplace platforms.

---

## Key Capabilities

### Real-Time Processing
- **Minute-granularity demand forecasting**, refreshed every 60 seconds by a background forecast loop
- **Event-driven architecture** processing 50K+ events/second at peak
- **Streaming feature computation** with effectively-once semantics (at-least-once delivery + idempotent sinks)
- **Low-latency ML inference** (P99 < 10ms, off the request path)

### Dynamic Pricing Engine
- **Rule-based pricing optimization** with configurable constraints
- **Multi-factor price computation** (demand, supply, seasonality, events) with anti-oscillation damping
- **Quote integrity** — every price carries a `quote_id` honored at checkout (120s validity)
- **Kill switch & manual overrides** propagating in < 5 seconds, independent of the ML pipeline
- **A/B testing framework** for pricing strategies
- **Explainable pricing decisions** with audit trails

### Enterprise-Grade Reliability
- **99.9% availability** with graceful degradation
- **Circuit breakers** and fallback mechanisms
- **Region-isolated deployments** with DNS-based failover (full active-active on the roadmap)
- **Comprehensive observability** (metrics, logs, traces)

### ML Operations
- **Online/offline feature stores** with consistency guarantees
- **Model versioning** and registry integration
- **Canary deployments** for model rollouts
- **Automated model monitoring** and drift detection

---

## Business Use Cases

| Industry | Use Case | Target Benefit (design goal) |
|----------|----------|------------------------------|
| **Ride-Hailing** | Surge pricing during peak hours | 15-25% revenue lift during peaks |
| **Hospitality** | Hotel room dynamic pricing | 10-15% occupancy improvement |
| **E-Commerce** | Flash sale & inventory pricing | 5-10% margin improvement |
| **Food Delivery** | Demand-based delivery fees | Balanced supply-demand |

---

## System Architecture

### High-Level Components

```
┌─────────────────┐     ┌──────────────────┐     ┌─────────────────┐
│  Event Sources  │───▶│  Stream Pipeline │────▶│ Feature Store   │
│ (Kafka/Kinesis) │     │  (Flink/Spark)   │     │ (Redis/Feast)   │
└─────────────────┘     └──────────────────┘     └─────────────────┘
                                                           │
                                                           ▼
┌─────────────────┐     ┌──────────────────┐     ┌─────────────────┐
│   Client APIs   │◀───│  Pricing Engine  │◀────│ ML Inference    │
│  (REST/gRPC)    │     │   (FastAPI)      │     │ (XGBoost/ONNX)  │
└─────────────────┘     └──────────────────┘     └─────────────────┘
```

### Technology Stack

**Backend & APIs**
- **Python 3.9+** with FastAPI for async request handling
- **gRPC** for inter-service communication
- **REST APIs** with OpenAPI documentation
- **Pydantic** for data validation and serialization

**Streaming & Messaging**
- **Apache Kafka** / Redpanda for event streaming
- **Apache Flink** for stream processing (alternative: Spark Streaming)
- **Kafka Connect** for data integration

**Data Storage**
- **Redis** - Hot cache for features, forecasts, prices, and quotes (in-memory)
- **PostgreSQL** - Metadata, configs, config/rule-change audit (OLTP; per-decision audit lives in ClickHouse)
- **ClickHouse** / BigQuery - Analytics, decision audit trail, historical data (OLAP)
- **S3** / MinIO - Model artifacts and backups

**ML & Forecasting**
- **XGBoost / LightGBM** - Primary forecasting models
- **Prophet** - Time series decomposition
- **ONNX Runtime** - Model inference optimization
- **MLflow** - Experiment tracking and model registry
- **Feast** - Feature store (online + offline)

**Infrastructure & DevOps**
- **Docker** & Docker Compose for containerization
- **Kubernetes** (K8s) with Helm charts
- **Horizontal Pod Autoscaler** (HPA) for auto-scaling
- **Prometheus + Grafana** for monitoring
- **Jaeger** / OpenTelemetry for distributed tracing
- **GitHub Actions** / GitLab CI for CI/CD

**Testing**
- **pytest** with async support
- **locust** for load testing
- **testcontainers** for integration tests

---

## Non-Functional Requirements

| Metric | Target | Rationale |
|--------|--------|-----------|
| **API Latency (P99)** | < 50ms | Real-time pricing SLO |
| **Throughput** | 10K requests/sec | Peak load handling |
| **Availability** | 99.9% | Mission-critical service |
| **Feature Freshness** | < 1 minute | Accurate demand signals |
| **Price Propagation** | < 3 min worst case | Demand spike → served price, end-to-end |
| **Model Inference** | < 10ms | Low-latency ML pipeline |
| **Event Processing** | Effectively-once | Idempotent sinks over at-least-once delivery |

---

## Quick Start

### Prerequisites

- Python 3.11+
- Docker with Compose v2 (6 GB+ memory for the core profiles)
- `make` (Git Bash or WSL on Windows; every target is a plain `docker compose` / `python` command)

### Local Development Setup

```bash
# Clone the repository
git clone https://github.com/md-nayeem-khan/real-time-demand-forecasting-and-dynamic-pricing-system.git
cd real-time-demand-forecasting-and-dynamic-pricing-system

# Create virtual environment
python -m venv .venv
source .venv/bin/activate  # On Windows: .venv\Scripts\activate

# Install dependencies (services + ML + test tooling)
pip install -r requirements-dev.txt

# Start the core data stores and the pricing API (Compose profiles)
make up-core up-pricing

# Database migrations + reference data
make migrate seed

# Pricing API: http://localhost:8000/docs
# Add streaming, features, Flink, ML and observability one profile at a time:
# docs/getting-started.md
```

### Running Tests

```bash
make test-parallel        # unit tests on every core (~2 min)
make coverage             # + coverage report, fails under 80 %
pytest tests/integration/test_containers.py -m integration   # self-provisioned (Docker only)
make test-integration     # against the Compose stack
make loadtest-up load-smoke                                  # Locust, 2 minutes
```

Strategy and CI layout: [docs/testing.md](docs/testing.md).

---

## Key Design Decisions

### 1. **Stream-First Architecture**
- Event-driven design for real-time responsiveness
- Decoupled services via message queues
- Enables horizontal scaling and fault isolation

### 2. **Hybrid Feature Store**
- Online store (Redis) for low-latency serving
- Offline store (S3 + Parquet) for model training
- Feast for online/offline feature consistency

### 3. **Lightweight ML Models**
- Tree-based models (XGBoost) over deep learning
- Predictable latency and explainability
- ONNX format for cross-platform inference

### 4. **Graceful Degradation**
- Circuit breakers for external dependencies
- Fallback pricing strategies
- Stale data tolerance with TTL policies

### 5. **Multi-Layer Caching**
- L1: Application memory cache (LRU, per pod)
- L2: Redis distributed cache (shared)
- On full miss: recompute from the pre-computed forecast store + in-pod rule cache (request-coalesced)

---

## API Examples

```bash
# Compute a dynamic price
curl -X POST http://localhost:8000/api/v1/pricing/compute \
  -H "Content-Type: application/json" \
  -d '{"region_id": "sg-central", "product_type": "standard_ride"}'

# Get a demand forecast
curl "http://localhost:8000/api/v1/forecast/demand?region_id=sg-central&horizon=60"

# Explain a past pricing decision
curl "http://localhost:8000/api/v1/pricing/explain?request_id=abc123"
```

---

## Performance Targets

Design-phase latency budgets, to be validated with locust load tests (see Testing Strategy):

| Operation | P50 | P95 | P99 | Throughput |
|-----------|-----|-----|-----|------------|
| Price Compute (cache miss) | 12ms | 25ms | 45ms | 10K req/s |
| Forecast Fetch (from store) | 3ms | 6ms | 10ms | 10K req/s |
| Feature Retrieval | 1ms | 3ms | 5ms | 150K ops/s (provisioned) |

*Targets assume c6i.2xlarge-class instances; numbers are budgets, not measurements.*

---

## Observability

### Metrics
- Request latency histograms
- Error rates and status codes
- Model inference latency
- Cache hit rates
- Kafka consumer lag

### Dashboards
- Grafana dashboards for real-time monitoring
- Business metrics (revenue, conversion)
- System health and resource utilization

### Alerting
- PagerDuty integration for critical alerts
- SLO breach notifications
- Anomaly detection on key metrics

---

## Testing Strategy

### Unit Tests (80% coverage gate in CI; 83% today)
- Business logic validation
- Model inference correctness
- Feature computation accuracy

### Integration Tests
- End-to-end API workflows
- Database interactions
- Kafka producer/consumer pipelines

### Load Tests
- Sustained load: 10K req/s for 1 hour
- Burst traffic: 20K req/s for 5 minutes
- Baseline, profiling and bottlenecks: [docs/performance.md](docs/performance.md)

### Chaos Engineering
- Monthly drills: pod kills, network latency, dependency failures, resource exhaustion
- Hypotheses: <1% errors while degraded, recovery < 10 min, zero acknowledged-event loss
- [docs/chaos-engineering.md](docs/chaos-engineering.md)

---

## Deployment

### Docker Deployment

```bash
docker-compose -f deployments/docker/docker-compose.yml up -d
```

### Kubernetes Deployment

```bash
# Deploy with Helm
helm upgrade --install pricing-system deployments/kubernetes/helm/pricing-system \
  --namespace pricing --create-namespace \
  --values deployments/kubernetes/helm/pricing-system/values-prod.yaml \
  --values deployments/kubernetes/helm/pricing-system/values-us-east-1.yaml

# Check deployment status
kubectl get pods -n pricing
```

---

## Security Considerations

- **API Authentication**: JWT-based with OAuth2
- **Rate Limiting**: Token bucket algorithm (1000 req/min per user)
- **Data Encryption**: TLS 1.3 for transport, AES-256 at rest
- **PII Handling**: Anonymization and data retention policies
- **Secret Management**: HashiCorp Vault integration

---

## Documentation

- [Problem Statement](docs/problem-statement.md) - Business context and requirements
- [System Assumptions](docs/assumptions.md) - Design constraints and assumptions
- [Trade-offs Analysis](docs/trade-offs.md) - Key engineering decisions
- [Failure Scenarios](docs/failure-scenarios.md) - Fault tolerance strategies
- [Future Improvements](docs/future-improvements.md) - Enhancement roadmap
- [Architecture Overview](architecture/high-level.md) - System design
- [C4 Model](architecture/c4-model.md) - Context, containers, components, deployment, network topology
- [Sequence Diagrams](architecture/sequence-diagrams.md) - Interaction flows
- [Data Flow](architecture/data-flow.md) - Data pipeline architecture
- [Multi-Region Active-Active](architecture/multi-region.md) - Design proposal (issue #31)
- [Personalized Pricing](architecture/personalized-pricing.md) - Design proposal (issue #32)

**Using and building it**
- [Getting Started](docs/getting-started.md) / [Developer Onboarding](docs/onboarding.md) / [Contributing](CONTRIBUTING.md)
- [API Reference](docs/api.md) - Endpoints, examples, auth, errors, rate limits
- [ML Pipeline](docs/ml-pipeline.md) - Features, training, validation, deployment, monitoring, retraining
- [Testing](docs/testing.md) / [Performance](docs/performance.md) / [Chaos Engineering](docs/chaos-engineering.md)

**Running it**
- [Runbooks](docs/runbooks/README.md) / [Troubleshooting](docs/troubleshooting.md)
- [Observability](docs/observability.md) / [BI & FinOps](docs/finops.md)
- [Security: API](docs/security/api-security.md) / [WAF & DDoS](docs/security/waf-ddos.md) / [Compliance](docs/compliance.md)

**Research**
- [Deep Learning for Long-Horizon Forecasting](docs/research/deep-learning-forecasting.md) (issue #29)
- [Reinforcement Learning Pricing](docs/research/rl-pricing.md) (issue #30)

---

## Contributing

This is a portfolio project. For questions or collaboration:
- Open an issue for bug reports
- Submit PRs for enhancements: see [CONTRIBUTING.md](CONTRIBUTING.md) and [docs/onboarding.md](docs/onboarding.md)
- Follow conventional commits

---

## License

MIT License - see LICENSE file for details

---

## Author

**Md. Nayeem Khan**  
Senior Software Engineer

- LinkedIn: [linkedin.com/in/mdnayeemkhan/](https://linkedin.com/in/mdnayeemkhan/)
- Email: nayeem1505@gmail.com
- Portfolio: [nayeemkhan.dev](https://www.nayeemkhan.dev/)

---
