"""Scheduled requests: a separate container that fires work, never plans it.

Kevin's constraint: only the orchestrator may create, modify or delete a scheduled
task, and that must be enforced by the system rather than by a check in Python.

So the schedule directory is mounted **read-write into the orchestrator only** and
**read-only into the scheduler**. A write attempt from the scheduler fails with
EROFS at the filesystem, not with a validation message. The scheduler owns a second
directory, ``fired/``, where it records what it fired; the orchestrator reconciles
those markers into the registry, so the history is written by the trusted side.

The scheduler has no Docker socket and no network: it reads files, decides what is
due, and writes a request into the queue the trigger already watches.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .launcher import ContainerRequest, LaunchRefused, validate
from .queue import submit

#: The scheduler's voice (#160). It fires work and says nothing about it, which on a machine
#: where a person watches Docker Desktop reads as "the scheduler is dead". One line per fire,
#: one line per empty tick: silence then means the process is not running.
log = logging.getLogger("orchestra.scheduler")

SCHEDULE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MIN_INTERVAL_S = 5


class ScheduleError(RuntimeError):
    """Raised when a schedule is malformed or cannot be written."""


@dataclass
class Schedule:
    id: str
    every_s: int
    unit_id: str
    image: str
    argv: list[str]
    timeout_s: int = 30
    network: str = "none"
    created_at: float = field(default_factory=time.time)
    enabled: bool = True

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def as_request(self) -> ContainerRequest:
        return ContainerRequest(
            unit_id=self.unit_id,
            image=self.image,
            argv=list(self.argv),
            timeout_s=self.timeout_s,
            network=self.network,
            unit_path=f"runs/{self.id}/exec/{self.unit_id}",
        )


def _schedule_path(schedule_dir: Path, schedule_id: str) -> Path:
    if not SCHEDULE_ID.match(schedule_id):
        raise ScheduleError(f"invalid schedule id: {schedule_id!r}")
    return schedule_dir / f"{schedule_id}.json"


def add(schedule_dir: Path, schedule: Schedule, *, workspace: Path, store: Path) -> Path:
    """Write a schedule. Refuses anything the trigger would refuse later."""
    if schedule.every_s < MIN_INTERVAL_S:
        raise ScheduleError(f"interval must be at least {MIN_INTERVAL_S}s")
    try:
        validate(schedule.as_request(), workspace=workspace, store=store)
    except LaunchRefused as exc:
        raise ScheduleError(f"the schedule would never fire: {exc}") from exc
    schedule_dir.mkdir(parents=True, exist_ok=True)
    target = _schedule_path(schedule_dir, schedule.id)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(schedule.as_dict(), sort_keys=True), encoding="utf-8")
    tmp.replace(target)
    return target


def remove(schedule_dir: Path, schedule_id: str) -> bool:
    path = _schedule_path(schedule_dir, schedule_id)
    if path.is_file():
        path.unlink()
        return True
    return False


def unreadable(schedule_dir: Path) -> list[str]:
    """The files in the schedule directory that `load_all` had to skip, by name (#340).

    The scheduler and the console read the same directory for different reasons: the scheduler
    fires what it can, the console reports what is there. A file the parser cannot read is
    still a schedule somebody wrote, so the page says it exists rather than showing a smaller
    number than the truth.
    """
    if not schedule_dir.is_dir():
        return []
    skipped: list[str] = []
    for path in sorted(schedule_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            Schedule(
                id=str(payload["id"]),
                every_s=int(payload["every_s"]),
                unit_id=str(payload["unit_id"]),
                image=str(payload["image"]),
                argv=[str(part) for part in payload["argv"]],
                timeout_s=int(payload.get("timeout_s", 30)),
                network=str(payload.get("network", "none")),
                created_at=float(payload.get("created_at", 0)),
                enabled=bool(payload.get("enabled", True)),
            )
        except (OSError, ValueError, KeyError, TypeError):
            skipped.append(path.name)
    return skipped


def load_all(schedule_dir: Path) -> list[Schedule]:
    if not schedule_dir.is_dir():
        return []
    schedules: list[Schedule] = []
    for path in sorted(schedule_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            schedules.append(
                Schedule(
                    id=str(payload["id"]),
                    every_s=int(payload["every_s"]),
                    unit_id=str(payload["unit_id"]),
                    image=str(payload["image"]),
                    argv=[str(part) for part in payload["argv"]],
                    timeout_s=int(payload.get("timeout_s", 30)),
                    network=str(payload.get("network", "none")),
                    created_at=float(payload.get("created_at", 0)),
                    enabled=bool(payload.get("enabled", True)),
                )
            )
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return schedules


def last_fired(fired_dir: Path, schedule_id: str) -> float:
    path = fired_dir / f"{schedule_id}.json"
    if not path.is_file():
        return 0.0
    try:
        return float(json.loads(path.read_text(encoding="utf-8")).get("last_fired_at", 0))
    except (OSError, ValueError, TypeError):
        return 0.0


def due(schedule: Schedule, now: float, fired_at: float) -> bool:
    return schedule.enabled and now - fired_at >= schedule.every_s


def fire(
    schedule: Schedule, *, queue_dir: Path, fired_dir: Path, workspace: Path, store: Path, now: float
) -> str | None:
    """Submit the request and record the firing. Returns the request id."""
    request = schedule.as_request()
    try:
        validate(request, workspace=workspace, store=store)
    except LaunchRefused as exc:
        _record(fired_dir, schedule.id, now, fired=False, error=str(exc))
        log.warning("schedule %s not fired: %s", schedule.id, exc)
        return None
    request_id = submit(queue_dir, request)
    _record(fired_dir, schedule.id, now, fired=True, request_id=request_id)
    log.info(
        "fired %s at %.0f -> request %s (unit %s, image %s)",
        schedule.id,
        now,
        request_id,
        schedule.unit_id,
        schedule.image,
    )
    return request_id


def _record(
    fired_dir: Path, schedule_id: str, now: float, *, fired: bool, request_id: str = "", error: str = ""
) -> None:
    fired_dir.mkdir(parents=True, exist_ok=True)
    payload = {"last_fired_at": now if fired else last_fired(fired_dir, schedule_id), "last_request_id": request_id}
    if fired:
        payload["last_error"] = ""
    elif error:
        payload["last_error"] = error
    target = fired_dir / f"{schedule_id}.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    tmp.replace(target)


def tick(
    schedule_dir: Path,
    fired_dir: Path,
    queue_dir: Path,
    *,
    workspace: Path,
    store: Path,
    now: float | None = None,
) -> list[str]:
    """One pass: fire everything that is due. Returns the schedule ids fired."""
    moment = time.time() if now is None else now
    fired: list[str] = []
    schedules = load_all(schedule_dir)
    for schedule in schedules:
        if due(schedule, moment, last_fired(fired_dir, schedule.id)):
            request_id = fire(
                schedule,
                queue_dir=queue_dir,
                fired_dir=fired_dir,
                workspace=workspace,
                store=store,
                now=moment,
            )
            if request_id:
                fired.append(schedule.id)
    if fired:
        log.info("tick: fired %d of %d schedule(s): %s", len(fired), len(schedules), ", ".join(fired))
    else:
        # Once per tick, not once per schedule: silence has to mean "not running", and a line
        # per idle schedule would bury the one that matters (#160).
        log.debug("tick: nothing due (%d schedule(s))", len(schedules))
    return fired


def serve(
    schedule_dir: Path,
    fired_dir: Path,
    queue_dir: Path,
    *,
    workspace: Path,
    store: Path,
    interval_s: float = 1.0,
) -> None:
    """The scheduler loop: no socket, no network, only files."""
    while True:
        tick(schedule_dir, fired_dir, queue_dir, workspace=workspace, store=store)
        time.sleep(interval_s)
