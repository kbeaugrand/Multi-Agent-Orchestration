# Operations

## Commands

| Command | What it does |
| --- | --- |
| `make demo` | Run the demo locally, no Docker, no network, no key |
| `make test` | 46 unit and end-to-end tests |
| `make lint` / `make typecheck` | ruff and mypy |
| `make isolation` | Sandbox assertions on the host |
| `make docker-build` | Build the hardened image |
| `make docker-demo` | Run the demo in the container |
| `make docker-check` | Prove the container isolation from inside |
| `python -m orchestra report --run-id <id>` | Print a finished run's report |
| `python -m orchestra skills` | List generated skills and rejected candidates |

## Configuration

Everything comes from the environment. There is no config file to drift.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ORCH_WORKSPACE` | `/workspace` | The only writable root |
| `ORCH_INPUTS` | `/data` | Read-only corpus (`sample_repo/`, `evals/cases/`) |
| `ORCH_PROVIDER` | `mock` | `mock` (offline) or `openai` (OpenAI-compatible endpoint) |
| `ORCH_BASE_URL` | `https://api.openai.com/v1` | Endpoint for the `openai` provider |
| `ORCH_API_KEY` | none | Required by the `openai` provider; never written to disk |
| `ORCH_MODEL_LEAD` | `mock-lead` | Model for planning |
| `ORCH_MODEL_WORKER` | `mock-worker` | Model for classification |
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
| `ORCH_UID` / `ORCH_GID` | `10001` | uid/gid the container runs as; set them to `$(id -u)`/`$(id -g)` so the bind-mounted workspace is writable |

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
```

Nothing above is in git: `workspace/runs/` and `workspace/skills/` are ignored, so a
clone starts clean.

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
- **`Permission denied` on `/workspace`** - the container runs as uid 10001 by
  default and the bind mount belongs to you. Run it with `ORCH_UID=$(id -u)
  ORCH_GID=$(id -g)`, which is what `make docker-demo` does.

## Cost with a real provider

The demo makes one planning call, one classification call per audit unit, one
verification call per unit and one skill call. On the six-module corpus that is
around a dozen calls. Set `ORCH_TOKEN_BUDGET` before pointing it at a paid endpoint:
the budget is checked on every charge and stops the run instead of overspending.

## Upgrading the demo task

The task is intentionally one plug-in: `src/orchestra/demo/audit.py` holds the rules
and their verifier. A different task needs a planner that emits its contracts, a
worker handler for its `kind`, and a deterministic check in the verifier. Nothing in
the scheduler, the registry, the sandbox or the skill gate has to change.
