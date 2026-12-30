"""Post-run memory review, in a container of its own.

Kevin's decision (#171): the curator is an ephemeral, triggered container. So it is not a
service that waits for work, and it is not a process inside the run's container either -
that one is removed the moment the run ends, and a queued review would go with it.

The flow is the same one a unit uses:

* the lead writes the job - ids and a token budget, nothing else - into its own run
  directory and asks the trigger for a curator container;
* the trigger builds the container from the role table and starts it;
* the curator reads the job, re-reads the live graph, reviews the links, records its
  outcome in the run directory, and exits. The container is removed with it.

The job carries identifiers only: the graph is re-read here, never shipped.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from dataclasses import replace
from pathlib import Path

from . import roles
from .agents.lead import Lead
from .config import _RUN_ID_RE, Config
from .memory import ID

#: The job, written by the lead in the run directory it owns.
JOB_FILE = "curation.json"
#: What the curator did, written next to the job. The run's report and the console read it,
#: so a review nobody consumed is visible instead of silent.
STATUS_FILE = "curation.status.json"


class CurationError(RuntimeError):
    """Raised when a review cannot be queued, with the reason to record."""


def enqueue(config: Config, entries: set[str], remaining_tokens: int) -> str:
    """Ask the trigger for a curator container. Returns the request id.

    A run that cannot ask - no queue, so no container runtime - raises, and the lead records
    why. Spawning a process here is what used to happen, and it could not outlive the
    container the run itself lives in.
    """
    from .launcher import ContainerRequest, max_timeout_s
    from .queue import submit

    if not config.queue_dir:
        raise CurationError(
            "no container runtime is configured: a review runs in its own container, so "
            "ORCH_QUEUE_DIR must be set (the trigger starts it)"
        )
    payload = {
        "run_id": config.run_id,
        "entries": sorted(entries),
        "tokens": remaining_tokens,
    }
    job = config.run_dir / JOB_FILE
    job.parent.mkdir(parents=True, exist_ok=True)
    temp = job.with_suffix(".json.tmp")
    temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    temp.replace(job)

    plain, secret = config.lead_env()
    # A job container reads the run directory; it starts no unit and needs no credential of its
    # own, so it is told the store is off. Inheriting `ORCH_SHARED_STORE=1` without a credential
    # made the container fail on its first sandbox call (#162): the run's shared area is the
    # units' business, and this container's business is the run directory.
    plain["ORCH_SHARED_STORE"] = "0"
    plain.pop("ORCH_BROKER_DIR", None)
    # The curator reads the graph and writes the run directory; it asks for no container of
    # its own, and the queue is not one of its mounts, so the variable would point nowhere.
    # It does not talk to a person either: the console socket belongs to the lead's run.
    plain.pop("ORCH_QUEUE_DIR", None)
    plain["ORCH_CONSOLE"] = "0"
    # Only the networks the curator's own role allows: the lead may be allowed more, and a
    # request the launcher refuses is a review nobody gets.
    networks = [name for name in config.lead_networks if name in roles.get("curator").networks]
    if not networks:
        raise CurationError(
            "the curator has no network to join: set ORCH_LEAD_NETWORKS to at least one of "
            + ", ".join(roles.get("curator").networks)
        )
    return submit(
        Path(config.queue_dir),
        ContainerRequest(
            unit_id=config.run_id,
            image=config.launcher_image,
            argv=["python", "-m", "orchestra", "curation"],
            role="curator",
            run_id=config.run_id,
            inputs=str(config.inputs),
            timeout_s=min(config.wallclock_budget_s, max_timeout_s()),
            network=networks[0],
            extra_networks=tuple(networks[1:]),
            env=plain,
            secret_env=secret,
        ),
    )


def state(run_dir: Path) -> dict[str, str]:
    """What the run's memory review did, as a person reads it.

    ``queued`` means the job is there and the trigger has not answered yet: the review is
    owed, not lost. A job left ``queued`` for ever is exactly the failure #171 is about, so
    the console shows the difference instead of a run that says nothing.
    """
    status = run_dir / STATUS_FILE
    if status.is_file():
        try:
            data = json.loads(status.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "unknown", "reason": "the review's outcome is unreadable"}
        if not isinstance(data, dict):
            return {"status": "unknown", "reason": "the review's outcome is unreadable"}
        return {"status": str(data.get("status", "unknown")), "reason": str(data.get("reason", ""))}
    if (run_dir / JOB_FILE).is_file():
        return {"status": "queued", "reason": ""}
    return {"status": "none", "reason": ""}


def process(config: Config, job: Path) -> tuple[bool, str]:
    """Review the links of one job. Returns whether it worked, and why not."""
    try:
        payload = json.loads(job.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("invalid curation job")
        run_id = str(payload.get("run_id", "")).strip()
        if not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError("invalid curation run id")
        config = replace(config, run_id=run_id)
        entries = payload.get("entries")
        if not isinstance(entries, list):
            raise ValueError("invalid curation job")
        if not all(isinstance(key, str) and ID.fullmatch(key) for key in entries):
            raise ValueError("invalid memory ids")
        tokens = payload.get("tokens")
        if type(tokens) is not int or not 0 < tokens <= config.token_budget:
            raise ValueError("invalid or exhausted curation budget")
        if not (config.run_dir / "registry.sqlite").is_file():
            raise ValueError("missing run registry")
        lead = Lead(config, "")
        try:
            lead.budget.token_limit = tokens
            if entries:
                lead.review_links(set(entries))
            # The same container reviews the skills (#194): the catalogue can list them, but
            # only a judgement can say two of them are the same procedure written twice.
            lead.review_skills()
            # And the agents (#198): the same container, the same rule - a judgement the
            # catalogue cannot make, recorded with its reason, and nothing erased.
            lead.review_agents()
            lead.registry.export(config.run_dir / "registry.json")
        finally:
            lead.registry.close()
            lead.catalog.close()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        return False, str(exc)
    return True, ""


def write_status(config: Config, ok: bool, reason: str, *, started: float) -> Path:
    """The record a person reads: the review ran, or it did not and this is why."""
    path = config.run_dir / STATUS_FILE
    path.write_text(
        json.dumps(
            {
                "status": "done" if ok else "failed",
                "reason": reason,
                "at": time.time(),
                "duration_s": round(time.monotonic() - started, 3),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def main() -> int:
    """One job, one container, one exit code. Started by the trigger, removed with it."""
    config = Config.from_env()
    job = config.run_dir / JOB_FILE
    started = time.monotonic()
    if not job.is_file():
        print(f"curation: no job at {job}", file=sys.stderr, flush=True)
        return 1
    ok, reason = process(config, job)
    try:
        write_status(config, ok, reason, started=started)
    except OSError as exc:  # the run directory is the one place this writes to
        print(f"curation: the outcome cannot be recorded: {exc}", file=sys.stderr, flush=True)
    if not ok:
        print(f"curation failed for {config.run_id}: {reason}", file=sys.stderr, flush=True)
        return 1
    job.unlink(missing_ok=True)
    print(f"curation done for {config.run_id}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
