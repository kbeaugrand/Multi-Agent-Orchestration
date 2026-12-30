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

.PHONY: help demo test lint typecheck isolation netcheck serve export catalog clean docker-build docker-up docker-demo docker-check docker-llm docker-netcheck docker-export docker-fetch docker-workspace-backup docker-workspace-seed \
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
	@echo "make docker-isolated      kept for compatibility: same as docker-demo"
	@echo "make docker-llm-isolated  kept for compatibility: same as docker-llm"
	@echo "make docker-isolated-down stop the stack the profiles started"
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

docker-netcheck:
	$(DOCKER_ENV) docker compose --profile llm run --rm orchestra-llm-cli netcheck

# There is one way to run a run: the supervisor starts the lead container, the lead starts
# one container per unit, and the trigger - the only container holding the Docker socket -
# starts with the supervisor. These two targets are therefore the same as the two above; they
# are kept so a script written before #166 keeps working.
docker-isolated: docker-demo

docker-llm-isolated: docker-llm

docker-isolated-down:
	$(DOCKER_ENV) docker compose --profile llm down

# The console is served by the `console` service on http://127.0.0.1:8080 (loopback
# only). This target writes the same pages as files instead, for a machine where
# publishing a port is not wanted.
docker-export:
	$(DOCKER_ENV) docker compose --profile demo run --rm orchestra-cli export --out /workspace/console

# One run, out of the volume and onto the machine: the volume is the stack's, so a run is
# read with docker rather than by opening a folder. `make docker-fetch RUN=run-abc`.
RUN_ID_FETCH ?= $(RUN_ID)
DEST ?= $(CURDIR)/out
docker-fetch:
	@test -n "$(RUN_ID_FETCH)" || { echo "usage: make docker-fetch RUN=<run-id> [DEST=./out]"; exit 2; }
	mkdir -p "$(DEST)"
	$(DOCKER_ENV) docker compose --profile demo run --rm --no-TTY \
		-v "$(DEST)":/out --entrypoint sh orchestra-cli \
		-c 'cp -a /workspace/runs/$(RUN_ID_FETCH) /out/ && ls -la /out/$(RUN_ID_FETCH)'
	@echo "fetched to $(DEST)/$(RUN_ID_FETCH)"

# The whole workspace, archived: the backup a person needs before `docker compose down -v`.
BACKUP ?= $(CURDIR)/workspace-backup.tgz
docker-workspace-backup:
	$(DOCKER_ENV) docker compose --profile demo run --rm --no-TTY \
		-v "$(dir $(BACKUP))":/backup --entrypoint sh orchestra-cli \
		-c 'tar -czf /backup/$(notdir $(BACKUP)) -C /workspace .'
	@echo "archived to $(BACKUP)"

# One-time migration from a workspace directory that predates the volume (#184). Refuses to
# write into a volume that already holds something, unless FORCE=1.
SEED ?= $(CURDIR)/workspace
docker-workspace-seed:
	@test -d "$(SEED)" || { echo "nothing to seed: $(SEED) is not a directory"; exit 2; }
	$(DOCKER_ENV) docker compose --profile demo run --rm --no-TTY \
		-v "$(SEED)":/seed:ro --entrypoint sh orchestra-cli \
		-c 'set -e; if [ -n "$$(ls -A /workspace 2>/dev/null)" ] && [ "$(FORCE)" != "1" ]; then \
			echo "the workspace volume is not empty: pass FORCE=1 to merge into it"; exit 2; fi; \
			cp -a /seed/. /workspace/ && echo "seeded $(SEED) into the workspace volume"'

clean:
	rm -rf workspace/runs workspace/skills .ruff_cache .mypy_cache
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
