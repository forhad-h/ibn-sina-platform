# Common tasks. `make help` lists them.
VENV ?= .venv
PY := $(VENV)/bin/python
API := services/api

.PHONY: help up down logs demo reindex dev install lint test test-pg eval eval-briefings eval-entities \
	eval-entities-holdout eval-agent eval-anomalies eval-workflows tracks anomalies brief entities-rebuild graph-export sync-shared-spec

help:
	@grep -E '^[a-z-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-10s %s\n", $$1, $$2}'

up: ## Start Postgres + API (http://localhost:8000)
	docker compose up --build -d

down: ## Stop the stack
	docker compose down

logs: ## Follow API logs
	docker compose logs -f api

demo: ## Load the sample documents and sample AIS tracks into the running stack
	docker compose exec api ibn-sina ingest samples
	docker compose exec api ibn-sina positions import --file samples/tracks

reindex: ## Re-embed all chunks after changing the embedding model
	docker compose exec api ibn-sina reindex

install: ## Create a local virtualenv with the API and dev tools
	python3 -m venv $(VENV)
	$(PY) -m pip install -e "$(API)[dev]"

dev: ## Run the API locally with an in-memory store (no database needed)
	IBN_SINA_STORE=memory $(VENV)/bin/ibn-sina serve --reload

lint: ## Ruff
	cd $(API) && ../../$(VENV)/bin/ruff check src tests

test: ## Unit and API tests (Postgres tests skip unless IBN_SINA_TEST_DATABASE_URL is set)
	cd $(API) && ../../$(PY) -m pytest -q

test-pg: ## Include Postgres integration tests against the compose database
	cd $(API) && IBN_SINA_TEST_DATABASE_URL=postgresql://ibnsina:ibnsina@localhost:5432/ibnsina ../../$(PY) -m pytest -q

eval: ## Score the pipeline on eval/datasets/msma-qa.jsonl
	$(VENV)/bin/ibn-sina eval --output eval/report.json

eval-briefings: ## Score briefing generation on eval/datasets/msma-briefings.jsonl
	$(VENV)/bin/ibn-sina eval-briefings --output eval/briefing-report.json

brief: ## Generate a briefing from the running stack, e.g. make brief Q="Brief me on dark vessels"
	docker compose exec api ibn-sina brief "$(Q)" --output /tmp/briefing.pdf && \
	docker compose cp api:/tmp/briefing.pdf ./briefing.pdf && echo "wrote briefing.pdf"

eval-entities: ## Score entity extraction, resolution and relations on eval/datasets/msma-entities.jsonl
	$(VENV)/bin/ibn-sina eval-entities --output eval/entity-report.json

eval-entities-holdout: ## The same on documents the rules were not written against (eval/holdout)
	$(VENV)/bin/ibn-sina eval-entities --corpus eval/holdout --dataset eval/datasets/holdout-entities.jsonl

eval-agent: ## Score the research assistant on eval/datasets/msma-agent.jsonl (and the rephrased set)
	$(VENV)/bin/ibn-sina eval-agent --output eval/agent-report.json
	$(VENV)/bin/ibn-sina eval-agent --dataset eval/datasets/msma-agent-rephrased.jsonl

eval-anomalies: ## Backtest the anomaly detectors on the sample tracks and the held-out tracks
	$(VENV)/bin/ibn-sina eval-anomalies --output eval/anomaly-report.json
	$(VENV)/bin/ibn-sina eval-anomalies --tracks eval/holdout/tracks --dataset eval/datasets/holdout-anomalies.jsonl

eval-workflows: ## Score the course-of-action workflow on eval/datasets/msma-workflows.jsonl
	$(VENV)/bin/ibn-sina eval-workflows --output eval/workflow-report.json

anomalies: ## List anomalies detected in the running stack's position data
	docker compose exec api ibn-sina anomalies

tracks: ## Regenerate the fictional sample and held-out tracks
	python3 scripts/make_sample_tracks.py
	python3 scripts/make_holdout_tracks.py

entities-rebuild: ## Re-extract entities from every document in the running stack
	docker compose exec api ibn-sina entities rebuild

graph-export: ## Write the entity graph as Cypher (load into Neo4j with cypher-shell)
	docker compose exec -T api ibn-sina graph export --format cypher > graph.cypher && echo "wrote graph.cypher"

sync-shared-spec: ## Copy the shared contracts from bayt-al-hikma at the pinned tag (see ibn_sina/spec)
	$(PY) scripts/check_shared_spec.py --update
