# Developer entrypoints. On Windows without `make`, run the underlying commands (they are
# plain `docker compose` / `python` invocations) or use WSL / Git Bash with make installed.
COMPOSE ?= docker compose
PY      ?= python

.PHONY: help up-core up-streaming up-features up-apps up-connect up-flink up-ml up-inference up-observability up-logging connectors pitr-drill \
        up-pricing up-gateway up-security certs \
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

test: test-unit  ## alias
test-unit:
	$(PY) -m pytest tests/unit -q
test-slow:       ## trains real models (minutes)
	$(PY) -m pytest tests/unit -q -m slow
test-integration: ## needs `make up-core up-streaming up-features`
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
