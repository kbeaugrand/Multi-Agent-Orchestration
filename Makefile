SHELL := /bin/sh

RUN_ID ?= run-local
WORKSPACE ?= $(CURDIR)/workspace
INPUTS ?= $(CURDIR)/data

# On Windows make runs recipes through cmd.exe, which has no `VAR=value` prefix and
# usually no `python3`: the same reason DOCKER_ENV below is guarded. `set "VAR=value"`
# is the cmd form, and the trailing `&&` chains it with the command that follows.
ifeq ($(OS),Windows_NT)
PYTHON ?= python
ENV := set "ORCH_WORKSPACE=$(WORKSPACE)" && set "ORCH_INPUTS=$(INPUTS)" && set "ORCH_PROVIDER=mock" &&
RUN_ENV := set "ORCH_RUN_ID=$(RUN_ID)" &&
HOST_ENV := set "ORCH_HOST_WORKSPACE=$(WORKSPACE)" &&
else
PYTHON ?= python3
ENV := ORCH_WORKSPACE=$(WORKSPACE) ORCH_INPUTS=$(INPUTS) ORCH_PROVIDER=mock
RUN_ENV := ORCH_RUN_ID=$(RUN_ID)
HOST_ENV := ORCH_HOST_WORKSPACE=$(WORKSPACE)
endif

export PYTHONPATH := src

.PHONY: help demo test lint typecheck isolation netcheck serve export catalog clean docker-build docker-up docker-demo docker-check docker-llm docker-netcheck docker-export \
                docker-isolated docker-llm-isolated docker-isolated-down

help:
	@echo "make demo          run the demo locally (no Docker, no network)"
	@echo "make test          run the test suite"
	@echo "make lint          ruff"
	@echo "make typecheck     mypy"
	@echo "make isolation     assert the sandbox guarantees on the host"
	@echo "make catalog       summarise sessions, agents, skills and the chain"
	@echo "make serve         serve the read-only console on http://127.0.0.1:8080"
	@echo "make export        write the console as static HTML (works in the container)"
	@echo "make docker-build  build the hardened image"
	@echo "make docker-up     start the stack and the console on http://127.0.0.1:8080"
	@echo "make docker-demo   run the demo inside the container"
	@echo "make docker-check  prove the container isolation from inside"
	@echo "make docker-llm    run the demo against the model in .env (LM Studio)"
	@echo "make docker-netcheck  show what the container can actually reach"
	@echo "make docker-isolated      run with agent code in throwaway sibling containers"
	@echo "make docker-llm-isolated  the same, with the llm profile (real model)"
	@echo "make docker-isolated-down stop the trigger and the scheduler"
	@echo "make clean         remove run artifacts and caches"

# A run needs a container runtime (#166): there is no in-process mode left to fall back to, so
# `make demo` starts the demo in containers. One way to run, and it is the isolated one.
demo: docker-demo

test:
	$(PYTHON) -m unittest discover -s tests -t . -v

lint:
	ruff check src tests

typecheck:
	mypy src

isolation:
	$(ENV) $(PYTHON) -m orchestra isolation-check

netcheck:
	$(ENV) $(PYTHON) -m orchestra netcheck

catalog:
	$(ENV) $(PYTHON) -m orchestra catalog

serve:
	$(ENV) $(PYTHON) -m orchestra serve --port 8080

export:
	$(ENV) $(PYTHON) -m orchestra export --out $(WORKSPACE)/console

# The container runs as your uid so it can write to the bind-mounted workspace.
# On Windows make falls back to cmd.exe, which cannot parse VAR=value prefixes, and
# Docker Desktop bind mounts ignore Unix ownership, so compose.yaml's defaults apply.
ifeq ($(OS),Windows_NT)
DOCKER_ENV :=
else
DOCKER_ENV := ORCH_UID=$$(id -u) ORCH_GID=$$(id -g)
endif

docker-build:
	docker compose build

# The whole stack, including the supervision console, which serves the runs in
# ./workspace on http://127.0.0.1:8080. The port is bound to the loopback interface:
# nothing off this machine can reach it.
docker-up:
	$(DOCKER_ENV) docker compose up -d --build
	@echo "console: http://127.0.0.1:$${ORCH_CONSOLE_PORT:-8080}  (docker compose logs -f console)"

docker-demo:
	$(DOCKER_ENV) docker compose --profile demo run --rm orchestra demo

docker-check:
	$(DOCKER_ENV) docker compose --profile demo run --rm orchestra isolation-check --container

# Real model on the host (LM Studio). Reads .env; see .env.example.
docker-llm:
	$(DOCKER_ENV) docker compose --profile llm run --rm orchestra-llm demo

docker-netcheck:
	$(DOCKER_ENV) docker compose --profile llm run --rm orchestra-llm netcheck

# The sibling-container mode. `docker-demo` and `docker-llm` run the orchestrator as
# a one-off container: agent code then runs inside it, under the uid barrier and the
# sandbox, but not in a throwaway sibling - the queue volume is mounted and nobody
# drains it. Here the trigger (the only container holding the Docker socket) starts
# first, and the run is pointed at the queue it drains.
# ORCH_HOST_WORKSPACE is the HOST path of the workspace: the daemon resolves bind
# sources on the host, so a sibling gets an empty mount without it.
ISOLATED_ENV := ORCH_QUEUE_DIR=/queue ORCH_LAUNCHER_IMAGE=orchestra-demo:local

docker-isolated:
	$(DOCKER_ENV) $(HOST_ENV) docker compose up -d trigger
	$(DOCKER_ENV) docker compose --profile demo run --rm $(addprefix -e ,$(ISOLATED_ENV)) orchestra demo

docker-llm-isolated:
	$(DOCKER_ENV) $(HOST_ENV) docker compose --profile llm up -d trigger
	$(DOCKER_ENV) docker compose --profile llm run --rm $(addprefix -e ,$(ISOLATED_ENV)) orchestra-llm demo

docker-isolated-down:
	$(DOCKER_ENV) docker compose --profile llm down

# The console is served by the `console` service on http://127.0.0.1:8080 (loopback
# only). This target writes the same pages as files instead, for a machine where
# publishing a port is not wanted.
docker-export:
	$(DOCKER_ENV) docker compose --profile demo run --rm orchestra export --out /workspace/console

clean:
	rm -rf workspace/runs workspace/skills .ruff_cache .mypy_cache
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
