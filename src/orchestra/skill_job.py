"""The skill proposal, in a container of its own.

The owner's requirement (#195): a run must not wait for its own skill proposal. A model call
that writes a procedure is slow, and the run that just answered a person must not hang on it
- so the proposal is a queued job, exactly like the memory review (#171):

* the lead writes the job - the task, the accepted units, their deliverables, their kinds -
  into its own run directory and asks the trigger for a skill container;
* the trigger builds that container from the role table and starts it;
* the container proposes, registers or rejects, records the outcome next to the run, and
  exits. It is removed with it, and the lead has long since answered.

The job carries identifiers and short text only: the skill writer reads the run it needs.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import roles
from .config import _RUN_ID_RE, Config

#: The job, written by the lead in the run directory it owns.
JOB_FILE = "skill.json"
#: What the proposal did, written next to the job. The report and the console read it.
STATUS_FILE = "skill.status.json"
#: The role the trigger builds for it.
ROLE = "skill"


class SkillJobError(RuntimeError):
    """Raised when a proposal cannot be queued, with the reason to record."""


def enqueue(config: Config, evidence: dict[str, Any]) -> str:
    """Ask the trigger for a skill container. Returns the request id."""
    from .launcher import ContainerRequest, max_timeout_s
    from .queue import submit

    if not config.queue_dir:
        raise SkillJobError(
            "no container runtime is configured: a skill proposal runs in its own container, "
            "so ORCH_QUEUE_DIR must be set (the trigger starts it)"
        )
    payload = {"run_id": config.run_id, "evidence": evidence}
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
    plain.pop("ORCH_QUEUE_DIR", None)
    plain["ORCH_CONSOLE"] = "0"
    role = roles.get(ROLE)
    networks = [name for name in config.lead_networks if name in role.networks]
    if not networks:
        # The offline demo has no model network: the proposal is a mock call and needs no
        # route. Joining nothing is the honest request, and the role allows it.
        networks = ["none"]
    return submit(
        Path(config.queue_dir),
        ContainerRequest(
            unit_id=config.run_id,
            image=config.launcher_image,
            argv=["python", "-m", "orchestra", "skill"],
            role=ROLE,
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
    """What the run's skill proposal did, as a person reads it.

    ``queued`` means the job is written and the trigger has not answered yet: the proposal is
    owed, not lost. A run that ends before its proposal does says so, instead of going quiet.
    """
    status = run_dir / STATUS_FILE
    if status.is_file():
        try:
            data = json.loads(status.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "unknown", "reason": "the proposal's outcome is unreadable"}
        if not isinstance(data, dict):
            return {"status": "unknown", "reason": "the proposal's outcome is unreadable"}
        return {
            "status": str(data.get("status", "unknown")),
            "reason": str(data.get("reason", "")),
            "skill": str(data.get("skill", "")),
        }
    if (run_dir / JOB_FILE).is_file():
        return {"status": "queued", "reason": "", "skill": ""}
    return {"status": "none", "reason": "", "skill": ""}


def process(config: Config, job: Path) -> tuple[bool, str, str]:
    """Propose one skill for one run. Returns whether it worked, why not, and its name."""
    from .agents import skill_writer
    from .agents.lead import Lead

    name = ""
    try:
        payload = json.loads(job.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("invalid skill job")
        run_id = str(payload.get("run_id", "")).strip()
        if not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError("invalid skill run id")
        evidence = payload.get("evidence")
        if not isinstance(evidence, dict) or not evidence.get("task"):
            raise ValueError("invalid skill evidence")
        config = replace(config, run_id=run_id)
        if not (config.run_dir / "registry.sqlite").is_file():
            raise ValueError("missing run registry")
        lead = Lead(config, str(evidence.get("task", "")))
        try:
            skill = skill_writer.propose(
                store=lead.skill_store,
                kind=str(evidence.get("task_kind", "generic")),
                evidence=evidence,
                provider=lead.provider,
            )
            lead.budget.charge_tokens(skill.get("tokens_in", 0), skill.get("tokens_out", 0))
            if skill.get("exchange"):
                lead._record_exchanges([skill["exchange"]])
            lead._record_skill(skill)
            name = str(skill.get("name", "")) if skill.get("gate") == "passed" else ""
            lead.registry.export(config.run_dir / "registry.json")
            reason = str(skill.get("reason", "")) if not name else ""
            status = str(skill.get("status", "none"))
            if not name and status == "none":
                reason = reason or "nothing proved a procedure"
        finally:
            lead.registry.close()
            lead.catalog.close()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        return False, str(exc), ""
    return True, reason, name


def write_status(config: Config, ok: bool, reason: str, name: str, *, started: float) -> Path:
    """The record a person reads: the proposal ran, and what it produced or refused."""
    path = config.run_dir / STATUS_FILE
    path.write_text(
        json.dumps(
            {
                "status": "done" if ok else "failed",
                "reason": reason,
                "skill": name,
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
        print(f"skill: no job at {job}", file=sys.stderr, flush=True)
        return 1
    ok, reason, name = process(config, job)
    try:
        write_status(config, ok, reason, name, started=started)
    except OSError as exc:
        print(f"skill: the outcome cannot be recorded: {exc}", file=sys.stderr, flush=True)
    if not ok:
        print(f"skill failed for {config.run_id}: {reason}", file=sys.stderr, flush=True)
        return 1
    job.unlink(missing_ok=True)
    print(f"skill done for {config.run_id}: {name or reason or 'nothing produced'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
