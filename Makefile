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
HOST_ENV := set "ORCH_HOST_INPUTS=$(INPUTS)" &&
else
PYTHON ?= python3
ENV := ORCH_WORKSPACE=$(WORKSPACE) ORCH_INPUTS=$(INPUTS) ORCH_PROVIDER=mock
RUN_ENV := ORCH_RUN_ID=$(RUN_ID)
HOST_ENV := ORCH_HOST_INPUTS=$(INPUTS)
endif

export PYTHONPATH := src

.PHONY: help demo test lint typecheck clean docker-build docker-up docker-demo \
        docker-check docker-llm docker-fetch

help:
	@echo "make demo          run the demo in the container (the only way a run happens)"
	@echo "make test          the full suite, offline"
	@echo "make lint          ruff"
	@echo "make typecheck     mypy"
	@echo "make docker-build  build the hardened images"
	@echo "make docker-up     start the stack and the console on http://127.0.0.1:8080"
	@echo "make docker-check  prove the container isolation from inside"
	@echo "make docker-llm    the demo against the model in .env (LM Studio)"
	@echo "make docker-fetch  copy one run out of the workspace volume (RUN=<id> DEST=./out)"
	@echo "make clean         remove caches"
	@echo ""
	@echo "Everything else is a command, not a target:"
	@echo "  docker compose --profile demo run --rm orchestra-cli catalog|skills|vault|report|export"
	@echo "  docker compose --profile llm run --rm orchestra-llm-cli netcheck"
	@echo "  python3 -m orchestra isolation-check   (on the host, no Docker)"

# A run needs a container runtime (#166): there is no in-process mode left to fall back to, so
# `make demo` starts the demo in containers. One way to run, and it is the isolated one.
demo: docker-demo

test:
	$(PYTHON) -m unittest discover -s tests -t . -v

lint:
	ruff check src tests

typecheck:
	mypy src

# The container runs as your uid so it can write to the volumes.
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

# A run is a supervisor container that starts a lead container, which starts one container
# per unit. The workspace is a named volume the trigger mounts by name (#184), so nothing
# here passes a host path for it; ORCH_HOST_INPUTS is still the HOST path of ./data, because
# the inputs are the person's own directory and the daemon resolves that bind source there.
docker-demo:
	$(DOCKER_ENV) $(HOST_ENV) docker compose --profile demo run --rm orchestra demo

docker-check:
	$(DOCKER_ENV) $(HOST_ENV) docker compose --profile demo run --rm orchestra-cli isolation-check --container

# Real model on the host (LM Studio). Reads .env; see .env.example.
docker-llm:
	$(DOCKER_ENV) $(HOST_ENV) docker compose --profile llm run --rm orchestra-llm demo

# One run, out of the volume and onto the machine: the volume is the stack's, so a run is
# read with docker rather than by opening a folder. `make docker-fetch RUN=run-abc`.
RUN_ID_FETCH ?= $(RUN_ID)
DEST ?= $(CURDIR)/out
docker-fetch:
	@test -n "$(RUN_ID_FETCH)" || { echo "usage: make docker-fetch RUN=<run-id> [DEST=./out]"; exit 2; }
	mkdir -p "$(DEST)"
	$(DOCKER_ENV) docker compose --profile demo run --rm --no-TTY \
		-v "$(DEST)":/out --entrypoint sh orchestra-cli \
		-c 'cp -r --no-preserve=ownership /workspace/runs/$(RUN_ID_FETCH) /out/ && ls -la /out/$(RUN_ID_FETCH)'
	@echo "fetched to $(DEST)/$(RUN_ID_FETCH)"

clean:
	rm -rf .ruff_cache .mypy_cache
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
