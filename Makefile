SHELL := /bin/sh
PYTHON ?= python3
export PYTHONPATH := src

RUN_ID ?= run-local
WORKSPACE ?= $(CURDIR)/workspace
INPUTS ?= $(CURDIR)/data

ENV := ORCH_WORKSPACE=$(WORKSPACE) ORCH_INPUTS=$(INPUTS) ORCH_PROVIDER=mock

.PHONY: help demo test lint typecheck isolation clean docker-build docker-demo docker-check

help:
	@echo "make demo          run the demo locally (no Docker, no network)"
	@echo "make test          run the test suite"
	@echo "make lint          ruff"
	@echo "make typecheck     mypy"
	@echo "make isolation     assert the sandbox guarantees on the host"
	@echo "make docker-build  build the hardened image"
	@echo "make docker-demo   run the demo inside the container"
	@echo "make docker-check  prove the container isolation from inside"
	@echo "make clean         remove run artifacts and caches"

demo:
	$(ENV) ORCH_RUN_ID=$(RUN_ID) $(PYTHON) -m orchestra run

test:
	$(PYTHON) -m unittest discover -s tests -t . -v

lint:
	ruff check src tests

typecheck:
	mypy src

isolation:
	$(ENV) $(PYTHON) -m orchestra isolation-check

# The container runs as your uid so it can write to the bind-mounted workspace.
DOCKER_ENV := ORCH_UID=$$(id -u) ORCH_GID=$$(id -g)

docker-build:
	docker compose build

docker-demo:
	$(DOCKER_ENV) docker compose run --rm orchestra run

docker-check:
	$(DOCKER_ENV) docker compose run --rm orchestra isolation-check --container

clean:
	rm -rf workspace/runs workspace/skills .ruff_cache .mypy_cache
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
