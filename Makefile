# Developer entrypoints. On Windows without `make`, run the underlying commands (they are
# plain `docker compose` / `python` invocations) or use WSL / Git Bash with make installed.
COMPOSE ?= docker compose
PY      ?= python

.PHONY: help up-core up-streaming up-features up-apps up-connect up-flink up-ml up-inference up-observability up-logging connectors pitr-drill \
        up-pricing up-gateway up-security certs chaos-up chaos-drill loadtest-up load-smoke load-burst \
        load-sustained profile-pricing test-parallel coverage \
        up-all down clean topics migrate seed test test-unit test-slow test-integration lint fmt helm-lint config

help:            ## list targets
	@grep -E '^[a-zA-Z_-]+:.*##' $(MAKEFILE_LIST) | awk 'BEGIN{FS=":.*##"}{printf "  %-18s %s\n",$$1,$$2}'

up-core:         ## redis, postgres(+replica,pgbouncer,backups), clickhouse, minio
	$(COMPOSE) --profile core up -d --build
up-streaming:    ## 3-node Redpanda + topics
	$(COMPOSE) --profile streaming up -d --build
up-features:     ## 6-node Redis Cluster (feature store)
	$(COMPOSE) --profile features up -d
up-apps:         ## ingestion API + feature quality monitor
	$(COMPOSE) --profile apps up -d --build
up-connect:      ## Kafka Connect -> ClickHouse
	$(COMPOSE) --profile connect up -d --build

connectors:      ## register/update Kafka Connect sinks (idempotent)
	$(PY) scripts/register_connectors.py
up-flink:        ## Flink cluster + feature job
	$(COMPOSE) --profile flink up -d --build
up-ml:           ## MLflow
	$(COMPOSE) --profile ml up -d --build
up-inference:    ## gRPC inference server + refresher, model monitor (needs a published model)
	@test -f artifacts/models/v1/manifest.json || $(PY) -m src.inference.publish --version v1
	$(COMPOSE) --profile inference up -d --build
up-pricing:      ## pricing REST API (:8000) + pricing gRPC engine (needs up-core; degraded without features/inference)
	$(COMPOSE) --profile pricing up -d --build
certs:           ## local CA + leaf certs for the gateway / gRPC mTLS (deployments/docker/certs, git-ignored)
	$(PY) -m scripts.gen_certs
up-gateway:      ## NGINX TLS 1.3 gateway in front of the pricing API (:8443)
	@test -f deployments/docker/certs/ca.crt || $(PY) -m scripts.gen_certs
	$(COMPOSE) --profile pricing --profile gateway up -d --build
up-security:     ## dev-mode Vault (:8200) + bootstrap (KV secrets, transit key, AppRole)
	$(COMPOSE) --profile security up -d
up-observability: ## prometheus, alertmanager, grafana, otel, jaeger
	$(COMPOSE) --profile observability up -d
up-logging:      ## ELK
	$(COMPOSE) --profile logging up -d
up-all:          ## everything (needs ~10 GB Docker memory)
	$(COMPOSE) --profile "*" up -d --build
down:            ## stop everything, keep data
	$(COMPOSE) --profile "*" down
clean:           ## stop everything AND delete volumes
	$(COMPOSE) --profile "*" down -v

pitr-drill:      ## prove point-in-time recovery works on the running stack (~2 min)
	sh scripts/pitr_drill.sh
topics:          ## create/reconcile Kafka topics from config/kafka/topics.yaml
	$(PY) -m scripts.create_topics
migrate:         ## postgres (alembic) + clickhouse migrations
	$(PY) scripts/migrate.py
seed:            ## local reference data (regions, products, pricing rules)
	$(PY) -m scripts.seed_dev_data

# ------------------------------------------------------------------ chaos (issue #21)
CHAOS_ENV := PRICING_REDIS_URL=redis://toxiproxy:16379/0 \
             PRICING_DATABASE_URL=postgresql+psycopg://pricing:pricing@toxiproxy:16432/pricing
chaos-up:        ## core + pricing API wired through Toxiproxy (+ streaming/apps for the broker drill)
	$(CHAOS_ENV) $(COMPOSE) --profile core --profile pricing --profile chaos up -d --build
chaos-drill:     ## run every experiment in config/chaos/experiments.yaml (report in reports/chaos)
	$(PY) -m src.chaos.runner

# ------------------------------------------------------------------ load (issue #23)
LOAD_ENV := API_RATE_LIMIT_USER_PER_MIN=100000000 API_RATE_LIMIT_IP_PER_MIN=100000000 \
            API_RATE_LIMIT_GLOBAL_PER_SEC=1000000 PRICING_AUDIT_ENABLED=false PRICING_OTEL_ENABLED=false
LOCUST := $(PY) -m locust -f tests/load/locustfile.py --headless --host http://127.0.0.1:8000 --only-summary
loadtest-up:     ## pricing API with rate limits lifted (never in production)
	$(LOAD_ENV) $(COMPOSE) --profile core --profile pricing up -d --build
load-smoke:      ## 2 min, laptop scale
	LOAD_PROFILE=smoke LOAD_SCALE=2.5 LOAD_DURATION=120 LOAD_SEED=1 $(LOCUST)
load-burst:      ## burst profile at LOAD_SCALE (default 0.005 = 100 req/s burst)
	LOAD_PROFILE=burst LOAD_SCALE=$${LOAD_SCALE:-0.005} LOAD_SEED=1 $(LOCUST) --processes 2
load-sustained:  ## sustained profile; full size needs a distributed run (docs/performance.md)
	LOAD_PROFILE=sustained LOAD_SCALE=$${LOAD_SCALE:-0.005} LOAD_DURATION=$${LOAD_DURATION:-600} LOAD_SEED=1 $(LOCUST) --processes 2
profile-pricing: ## cProfile of the request path, in-process (reports/profile/pricing.prof)
	$(PY) -m tests.load.profile_pricing --mode miss --out reports/profile/pricing.prof

test: test-unit  ## alias
test-unit:
	$(PY) -m pytest tests/unit -q
test-parallel:   ## unit tests on every core
	$(PY) -m pytest tests/unit -q -n auto --dist loadfile
coverage:        ## unit tests + coverage report, fails under 80 % (the CI gate)
	$(PY) -m pytest tests/unit -q -n auto --dist loadfile --cov=src --cov-report=term --cov-report=html --cov-fail-under=80
test-slow:       ## trains real models (minutes)
	$(PY) -m pytest tests/unit -q -m slow
test-integration: ## Compose-stack tests need `make up-core up-streaming up-features`; testcontainers tests start their own
	$(PY) -m pytest tests/integration -q -m integration
lint:
	$(PY) -m ruff check src scripts tests && $(PY) -m black --check src scripts tests
fmt:
	$(PY) -m ruff check --fix src scripts tests && $(PY) -m black src scripts tests
config:          ## validate the compose file with every profile enabled
	$(COMPOSE) --profile "*" config -q

REGIONS := us-east-1 eu-west-1 ap-southeast-1
helm-lint:       ## lint every regional overlay (falls back to a helm container if helm is not installed)
	@if command -v helm >/dev/null 2>&1; then \
	  cd deployments/kubernetes/helm && for r in $(REGIONS); do \
	    helm lint pricing-system -f pricing-system/values-prod.yaml -f pricing-system/values-$$r.yaml || exit 1; done; \
	else \
	  for r in $(REGIONS); do \
	    sh scripts/helm_docker.sh lint pricing-system -f pricing-system/values-prod.yaml -f pricing-system/values-$$r.yaml || exit 1; done; \
	fi
