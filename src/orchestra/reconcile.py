"""Close the sessions a killed process left `running`.

A run owns its row in the catalog: `session_started` writes `running`, and only
`session_finished` clears it. When the process dies without writing that last
exchange - SIGKILL, a container removed, a host reboot - the row stays `running`
for good, and the console shows a run nobody is running.

This module closes those rows. The hard part is the opposite case: it must never
close a live run, so it only acts on evidence, strongest first.

* **The run lock.** The process that owns a run holds an exclusive lock on
  `runs/<id>/run.lock`. The kernel drops that lock however the process dies, so
  taking the lock ourselves proves nobody owns the run, and failing to take it
  proves somebody does.
* **The console socket.** A socket that answers is a live run; a file nobody
  answers on is a leftover.
* **Age.** A run started before the lock existed has neither. It is closed only
  once its directory has been untouched for `age_s` seconds, because nothing else
  proves it is dead.

Anything left undecided is left alone: a wrong `failed` on a live run is worse
than a stale `running` row.
"""

from __future__ import annotations

import os
import socket
import time
from pathlib import Path
from typing import Any

LOCK_NAME = "run.lock"
DEFAULT_AGE_S = 900.0

LIVE = "live"
DEAD = "dead"
UNKNOWN = "unknown"

if os.name == "nt":  # pragma: no cover - exercised on the Windows job
    import msvcrt

    def _lock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]

else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class RunLock:
    """The lock the process that owns a run holds for as long as it lives."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    def acquire(self) -> None:
        """Take the lock, or say who has it rather than waiting for it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            _lock(fd)
        except OSError as error:
            os.close(fd)
            raise RuntimeError(f"run lock {self.path} is held by another process") from error
        os.lseek(fd, 0, os.SEEK_SET)
        os.truncate(fd, 0)
        os.write(fd, str(os.getpid()).encode("ascii"))
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            _unlock(self._fd)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> RunLock:
        self.acquire()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def _answers(path: Path) -> bool:
    """Whether something is listening on this console socket."""
    if not hasattr(socket, "AF_UNIX"):  # Windows: no console socket at all
        return False
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(0.5)
    try:
        client.connect(str(path))
    except OSError:
        return False
    finally:
        client.close()
    return True


def liveness(run_dir: Path, *, age_s: float = DEFAULT_AGE_S, now: float | None = None) -> str:
    """Whether the run in this directory is still owned by a live process."""
    run_dir = Path(run_dir)
    lock_path = run_dir / LOCK_NAME
    if lock_path.exists():
        try:
            fd = os.open(lock_path, os.O_RDWR)
        except OSError:
            return UNKNOWN
        try:
            try:
                _lock(fd)
            except OSError:
                return LIVE  # somebody holds it: the run is alive
            _unlock(fd)
            return DEAD  # we took it: nobody owns this run
        finally:
            os.close(fd)

    console_socket = run_dir / "console.sock"
    if console_socket.exists():
        return LIVE if _answers(console_socket) else DEAD

    try:
        touched = run_dir.stat().st_mtime
    except OSError:
        return UNKNOWN
    age = (now if now is not None else time.time()) - touched
    return DEAD if age >= age_s else UNKNOWN


def reconcile_runs(catalog: Any, runs_root: Path, *, age_s: float = DEFAULT_AGE_S,
                   now: float | None = None) -> list[str]:
    """Close every session the catalog says is running and no process owns."""
    closed: list[str] = []
    for row in catalog.sessions():
        if str(row.get("status", "")) != "running":
            continue
        run_id = str(row.get("id", ""))
        if not run_id:
            continue
        if liveness(Path(runs_root) / run_id, age_s=age_s, now=now) != DEAD:
            continue
        catalog.append(
            session_id=run_id,
            actor="orchestrator",
            kind="session_finished",
            data={
                "status": "failed",
                "reason": "reconciled: the process that owned this run is gone",
                "units_total": 0,
                "units_accepted": 0,
                "attempts": 0,
                "tokens": 0,
                "produced_skill": None,
            },
        )
        closed.append(run_id)
    return closed
