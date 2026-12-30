# Operations

## Commands

| Command | What it does |
| --- | --- |
| `make demo` | Run the demo locally, no Docker, no network, no key |
| `make test` | 46 unit and end-to-end tests |
| `make lint` / `make typecheck` | ruff and mypy |
| `make isolation` | Sandbox assertions on the host |
| `make docker-build` | Build the hardened image |
| `make docker-demo` | Run the demo in the container (`--profile demo`; `docker compose up` runs no task) |
| `make docker-check` | Prove the container isolation from inside |
| `make docker-llm` | Run against the model configured in `.env` (LM Studio profile) |
| `make docker-netcheck` | Show what the container can actually reach |
| `make netcheck` | Same probe, without Docker |
| `make catalog` | Sessions, agents, skills and the chain head |
| `make serve` | Read-only console on http://127.0.0.1:8080 |
| `make export` | The console as static HTML (`workspace/console/`) |
| `make docker-export` | Same, from inside the isolated container |
| `python -m orchestra report --run-id <id>` | Print a finished run's report |
| `python -m orchestra skills` | List generated skills and rejected candidates |

## Configuration

Everything comes from the environment. There is no config file to drift.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_WORKSPACE` | `/workspace` | The only writable root |
| `ORCH_INPUTS` | `/data` | Read-only corpus (`sample_repo/`, `evals/cases/`) |
| `ORCH_PROVIDER` | `mock` | `mock` (offline), `lmstudio` or `openai` |
| `ORCH_BASE_URL` | per provider | OpenAI-compatible endpoint; `http://host.docker.internal:1234/v1` for LM Studio |
| `ORCH_API_KEY` | none | Required for `openai`, not for `lmstudio`; never written to disk |
| `ORCH_MODEL_LEAD` | `mock-lead` | Model for planning (required for a real provider) |
| `ORCH_MODEL_WORKER` | `mock-worker` | Model for classification and review (falls back to the lead model) |
| `ORCH_LLM_TEMPERATURE` | `0` | Sampling temperature |
| `ORCH_LLM_MAX_TOKENS` | `4096` | Max tokens per call |
| `ORCH_HTTP_TIMEOUT_S` | `180` | Per-call HTTP timeout |
| `ORCH_ALLOWED_HOSTS` | host of `ORCH_BASE_URL` | The only host the client may call |
| `ORCH_MAX_WORKERS` | `4` | Units in parallel per wave |
| `ORCH_MAX_UNITS` | `24` | Hard cap on planned units |
| `ORCH_MAX_ATTEMPTS` | `2` | Attempts before a unit fails |
| `ORCH_TOKEN_BUDGET` | `200000` | Token cap for the whole run |
| `ORCH_WALLCLOCK_BUDGET_S` | `900` | Wall-clock cap |
| `ORCH_WRITE_QUOTA_MB` | `64` | Bytes a run may write |
| `ORCH_UNIT_TIMEOUT_S` | `180` | Kill a unit after this |
| `ORCH_RUN_ID` | random | Run identifier, `^[a-z0-9][a-z0-9-]{5,40}$` |
| `ORCH_DEMO_INJECT_FAULT` | `1` | Drop one real finding on the first attempt of `mod_04_runner.py` |
| `ORCH_GENERATE_SKILL` | `1` | Run the skill writer at the end |
| `ORCH_LOG_LEVEL` | `info` | `debug`, `info`, `warn`, `error` |
| `ORCH_UID` / `ORCH_GID` | `1000` | Requested host owner for run artifacts, not the orchestrator's uid/gid |

## What a run leaves behind

```
workspace/
  runs/<run-id>/
    plan.md              the contracts, rendered for a human
    report.md            the run report (status, units, verdicts, skill)
    metrics.json         tokens, wall clock, waves, attempts
    manifest.json        configuration snapshot of the run
    registry.sqlite      the shared task registry
    registry.json        the same, as a portable snapshot
    events.jsonl         every scheduling event, with timings
    contracts/           one JSON file per unit
    results/             worker output per attempt
    verdicts/            verifier output per attempt
    logs/                worker and verifier stdout, per unit
    artifacts/           the deliverables
  skills/<name>/         accepted skills
  skills/_rejected/      refused skills, with the reason
  state/catalog.sqlite   the append-only log every run appends to
  console/               static export of the console (make export)
```

Nothing above is in git: `workspace/runs/` and `workspace/skills/` are ignored, so a
clone starts clean.

## Running against a local model

Two services share the image and the hardening:

- `orchestra` (default): `network_mode: none`, mock provider, no key, no cost.
- `orchestra-llm` (profile `llm`): same container, one Docker network declared
  `internal: true`. On that network `host.docker.internal` is the `modelrelay`
  container, which forwards to the host and port in `ORCH_BASE_URL` and nowhere
  else. `docker compose run` starts it; `docker compose --profile llm down` stops it.

```sh
cp .env.example .env     # set the model id LM Studio shows
make docker-llm
make docker-netcheck     # model endpoint reachable, external endpoints refused
```

`ORCH_ALLOWED_HOSTS` defaults to the host of `ORCH_BASE_URL`; the client refuses any
other host, so a wrong `.env` fails at start-up instead of at the first call.

Local models are slower and chattier than hosted ones. Two settings matter:
`ORCH_HTTP_TIMEOUT_S` (a 35B model can take a minute per call) and
`ORCH_UNIT_TIMEOUT_S` (the whole unit, including retries). The plan parser is
tolerant of prose and fences around the JSON, but a model that never emits a valid
plan will fail the run at the planning step - which is the correct outcome, and the
repair round gives it one second chance.

## The catalog and the console

Every run appends to `workspace/state/catalog.sqlite`: prompts, responses, session
boundaries, agent prompt versions and skill versions, chained by hash. `make catalog`
prints the summary and the chain head; `make serve` opens the console; `make export`
writes it as static files, which needs no port at all. What the chain
guarantees, and what it does not, is spelled out in [registry.md](registry.md).

## Reading a failure

- **`status: incomplete`** - at least one unit failed. Open `report.md`, look at the
  units table, then the verdict for that unit in `verdicts/`.
- **`status: blocked`** - a dependency failed, so a later wave could not start. The
  registry marks those units `blocked` with the reason.
- **A unit that always revises** - read its verdict: the deterministic checks list
  what was missing, with rule id and line. That is the verifier doing its job, not a
  bug.
- **`timeout after Ns`** - the unit was killed at `ORCH_UNIT_TIMEOUT_S`; its partial
  log is in `logs/worker-<unit>.log`.
- **`Operation not permitted` on `/workspace/state/catalog.sqlite`** - the orchestrator
  runs as root but cannot `chmod` another uid's file. Stop writers and back up
  `workspace/catalog*` first. Older isolation checks could replace the live
  catalog on a writable mount. If the regular file belongs to the agent (uid
  10001), repair just its ownership once, then check the history:

  ```sh
  docker compose --profile demo run --rm --no-deps --cap-add CHOWN --entrypoint chown orchestra --no-dereference --from=10001 0:0 /workspace/state/catalog.sqlite
  docker compose --profile demo run --rm --no-deps orchestra catalog
  ```

  Opening the catalog sets mode `0600`. If the chain is **BROKEN**, restore a
  matching catalog and anchor from backup before appending more history. Changing
  ownership cannot recover deleted rows. The agent must not have write permission
  on the workspace directory itself, or it can replace files regardless of mode.
- **`connection refused` to the model** - LM Studio's server is not started, or it
  is bound to `127.0.0.1` only. Start it in the Developer tab and allow local
  network access, then run `make docker-netcheck`.
- **`Network is unreachable` to the model** - the container is on the internal
  network without the relay in front of it (an old `compose.yaml`, or `run
  --no-deps`). `docker compose --profile llm logs modelrelay` shows each relayed
  connection.
- **`HTTP 401` / `invalid_api_key`** - LM Studio has authentication enabled. Put
  its API token in `ORCH_API_KEY` in `.env`.
- **`no JSON object found`** - the model answered in prose. Lower the temperature,
  raise `ORCH_LLM_MAX_TOKENS`, or pick a model with better instruction following;
  the unit fails rather than inventing a plan.

## Cost with a real provider

The demo makes one planning call, one classification call per audit unit, one
verification call per unit and one skill call. On the six-module corpus that is
around a dozen calls. Set `ORCH_TOKEN_BUDGET` before pointing it at a paid endpoint:
the budget is checked on every charge and stops the run instead of overspending.

## Upgrading the demo task

The task is intentionally one plug-in: `src/orchestra/demo/audit.py` holds the rules
and their verifier. Most requests need no plug-in at all: the lead plans `generic`
units, which a model works with the granted tools. A task that needs deterministic
ground truth, as the audit does, adds a worker handler for its `kind` and a
deterministic check in the verifier. Nothing in the scheduler, the registry, the
sandbox or the skill gate has to change.
