"""The agent proposal runs in its own container, like the skill proposal (#198).

A model call that writes a charter is slow, and the run that just answered a person must not
wait for it. The job is a file the run leaves behind; the trigger starts one container; the
container writes the agent folder, the catalogue row and `agent.status.json` next to the run.

The shape is deliberately the skill job's (#195): two files, one status record, and a state a
person can read - `queued` means the proposal is owed, not lost.
"""

from __future__ import annotations

import json
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from .. import roles
from ..config import Config

JOB_FILE = "agent.json"
STATUS_FILE = "agent.status.json"
ROLE = "agent-writer"

_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{5,40}$")


class AgentJobError(RuntimeError):
    """Raised when a proposal cannot be queued, with the reason a person needs."""


def enqueue(config: Config, evidence: dict[str, Any]) -> str:
    """Ask the trigger for an agent container. Returns the request id."""
    from ..launcher import ContainerRequest, max_timeout_s
    from ..queue import submit

    if not config.queue_dir:
        raise AgentJobError(
            "no container runtime is configured: an agent proposal runs in its own container, "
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
        # The offline demo has no model network: the proposal is a mock call and needs no route.
        networks = ["none"]
    return submit(
        Path(config.queue_dir),
        ContainerRequest(
            unit_id=config.run_id,
            image=config.launcher_image,
            argv=["python", "-m", "orchestra", "agent"],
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
    """What the run's agent proposal did, as a person reads it."""
    status = run_dir / STATUS_FILE
    if status.is_file():
        try:
            data = json.loads(status.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"status": "unknown", "reason": "the proposal's outcome is unreadable", "agent": ""}
        if not isinstance(data, dict):
            return {"status": "unknown", "reason": "the proposal's outcome is unreadable", "agent": ""}
        return {
            "status": str(data.get("status", "unknown")),
            "reason": str(data.get("reason", "")),
            "agent": str(data.get("agent", "")),
            "version": str(data.get("version", "")),
        }
    if (run_dir / JOB_FILE).is_file():
        return {"status": "queued", "reason": "", "agent": "", "version": ""}
    return {"status": "none", "reason": "", "agent": "", "version": ""}


def process(config: Config, job: Path) -> tuple[bool, str, str, int]:
    """Propose one agent for one run. Returns whether it worked, why, its name and version."""
    from ..catalog import open_catalog
    from . import store, writer

    name = ""
    version = 0
    try:
        payload = json.loads(job.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("invalid agent job")
        run_id = str(payload.get("run_id", "")).strip()
        if not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError("invalid agent run id")
        evidence = payload.get("evidence")
        if not isinstance(evidence, dict) or not evidence.get("task"):
            raise ValueError("invalid agent evidence")
        config = replace(config, run_id=run_id)
        if not (config.run_dir / "registry.sqlite").is_file():
            raise ValueError("missing run registry")
        root = store.agents_root(config.workspace)
        record = writer.propose(root=root, evidence=evidence, provider=None)
        if record["status"] != "produced":
            return True, str(record.get("reason", "")), "", 0
        name = str(record["name"])
        catalogue = open_catalog(config.workspace)
        try:
            version = catalogue.next_agent_version(name, str(record["digest"]))
            pinned = store.write_version(
                root,
                name=name,
                version=version,
                description=str(record["description"]),
                charter=str(record["charter"]),
                method=str(record["method"]),
            )
            known = [
                row
                for row in catalogue.agents()
                if row.get("role") == name and int(row.get("version", 0)) == version
            ]
            if not known:
                catalogue.append(
                    session_id=config.run_id,
                    actor="agent-writer",
                    kind="agent_registered",
                    data={
                        "role": name,
                        "version": version,
                        "prompt_path": f"{pinned.path}/{store.AGENT_FILE}",
                        "prompt_sha": record["digest"],
                        "model": config.model_worker,
                        "tools": [],
                        "evidence": record.get("evidence", {}),
                    },
                )
            else:
                version = int(known[0]["version"])
        finally:
            catalogue.close()
        if record.get("exchange"):
            _record_exchange(config, record["exchange"])
    except (OSError, ValueError, RuntimeError) as exc:
        return False, str(exc), "", 0
    return True, "", name, version


def _record_exchange(config: Config, exchange: dict[str, Any]) -> None:
    """Keep the model call in the run's catalogue: a proposal nobody can read is a rumour."""
    from ..catalog import open_catalog

    catalogue = open_catalog(config.workspace)
    try:
        catalogue.append(
            session_id=config.run_id,
            actor=str(exchange.get("actor", "agent-writer")),
            kind="agent_proposed",
            model=str(exchange.get("model", "")),
            prompt=str(exchange.get("prompt", "")),
            response=str(exchange.get("response", "")),
            tokens_in=int(exchange.get("tokens_in", 0)),
            tokens_out=int(exchange.get("tokens_out", 0)),
        )
    finally:
        catalogue.close()


def write_status(config: Config, ok: bool, reason: str, name: str, version: int, *, started: float) -> Path:
    """The record a person reads: the proposal ran, and what it produced or refused."""
    path = config.run_dir / STATUS_FILE
    path.write_text(
        json.dumps(
            {
                "status": "done" if ok else "failed",
                "reason": reason,
                "agent": name,
                "version": version,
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
        print(f"agent: no job at {job}", file=sys.stderr, flush=True)
        return 1
    ok, reason, name, version = process(config, job)
    try:
        write_status(config, ok, reason, name, version, started=started)
    except OSError as exc:
        print(f"agent: the outcome cannot be recorded: {exc}", file=sys.stderr, flush=True)
    if not ok:
        print(f"agent proposal failed for {config.run_id}: {reason}", file=sys.stderr, flush=True)
        return 1
    job.unlink(missing_ok=True)
    print(f"agent done for {config.run_id}: {name or reason or 'nothing produced'}", flush=True)
    return 0
