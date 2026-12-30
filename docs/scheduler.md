# Scheduled requests

A schedule is a request with a clock attached. The scheduler fires it; the
orchestrator, and only the orchestrator, decides it exists.

## Why it is built this way

Kevin's constraint: "seul l'orchestrateur peut demander l'ajout de tâches planifiées,
les modifier, les supprimer" - and it has to be the system that enforces it, not a
check in Python that someone can delete in a refactor.

So the barrier is a mount:

| Directory | Orchestrator | Scheduler | Trigger |
| --- | --- | --- | --- |
| `schedule/` | read-write | **read-only** | not mounted |
| `fired/` | read-only | read-write | not mounted |
| `queue/` | read-write | read-write | read-write |

A scheduler that tries to create, modify or delete a schedule gets `EROFS` from the
filesystem. There is no code path to disable and no flag to flip: the container was
started with that mount read-only.

The alternative - signing each schedule and verifying the signature in the scheduler
- was considered and dropped: it is weaker (the system verifies a signature instead
of refusing a write), it needs key management, and it is easier to get wrong.

## How a firing works

1. The scheduler reads `schedule/*.json` and compares `last_fired_at` (from `fired/`)
   with the interval.
2. When a schedule is due it writes the request into `queue/requests/`, exactly where
   the orchestrator would have written it, and records the firing in `fired/`.
3. The trigger validates that request like any other - the scheduler gets no
   privileged path. A schedule that no longer passes validation is recorded in
   `fired/<id>.json` with the reason, and nothing runs.
4. The orchestrator reconciles `fired/` into the registry (`schedule_fired` events),
   because the history is written by the trusted side.

## What the scheduler cannot do

- Create, change or delete a schedule (read-only mount).
- Start a container (no Docker socket).
- Reach anything over the network (`network_mode: none`).
- Write the registry, the catalog or the console (not mounted).

## Commands

```sh
docker compose --profile demo run --rm orchestra-cli schedule add --id nightly --every 300 \
    --unit audit --command python -I -S main.py
docker compose --profile demo run --rm orchestra-cli schedule list
docker compose --profile demo run --rm orchestra-cli schedule remove --id nightly
docker compose --profile demo run --rm orchestra-cli schedule sync     # fired/ -> registry
```

`schedule add` refuses at creation what the trigger would refuse at firing: an image
outside the allowlist, a crafted unit id, an interval below the floor. Refusing early
is not the same as trusting late - the trigger still validates.

## Known limits

- Intervals only, in seconds. No cron expressions, no time zones, no retries.
- A firing is at-most-once: if the trigger is down, the request waits in the queue
  rather than being dropped, but nothing retries it if the container itself fails.
- The scheduler's clock is the container's clock. Two schedulers on the same volume
  would double-fire; there is one, and the compose file does not scale it.
