"""The run supervisor a person starts from Orchestra (#243).

The console cannot start a container, and it should not learn how: a request that names an image
and a command line is more power than "start a session" needs. So the console writes a task, and
this process turns it into a run.

It is the demo's supervisor with a loop instead of a command line: same image, same mounts, same
credentials, same `supervise()` call. One task, one run, one at a time - a demo that ran two leads
at once would be a different, larger thing, and the page can say "one at a time" honestly.

Files, because that is the only thing the console and this process share:

* ``<queue>/tasks/<id>.json`` - written by the console: ``{"task": "...", "created_at": "..."}``;
* the file is renamed to ``<id>.running`` while the run is going, so a restart does not run the
  same task twice and a person can see what is in flight;
* ``<queue>/tasks/done/<id>.json`` - the outcome: the run id and the exit code, or the reason the
  task was refused.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Config
from ..supervisor import supervise

#: How often the loop looks for a task. The console writes a file and redirects; a couple of
#: seconds is the difference between "I started a run" and "nothing happened".
POLL_S = 2.0


def tasks_dir(queue_dir: Path) -> Path:
    """Where the console writes the tasks. One name for both sides: `ORCH_CONSOLE_TASKS`."""
    configured = os.environ.get("ORCH_CONSOLE_TASKS", "").strip()
    return Path(configured) if configured else Path(queue_dir) / "tasks"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _record(done: Path, stem: str, payload: dict[str, Any]) -> None:
    done.mkdir(parents=True, exist_ok=True)
    target = done / f"{stem}.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(target)


def take(queue_dir: Path) -> tuple[Path, str, list[dict]] | None:
    """Claim the oldest task, or `None`. The rename is the claim: two loops cannot take one."""
    folder = tasks_dir(queue_dir)
    if not folder.is_dir():
        return None
    for path in sorted(folder.glob("*.json")):
        claimed = path.with_suffix(".running")
        try:
            path.replace(claimed)
        except OSError:
            continue  # another loop got it first
        try:
            payload = json.loads(claimed.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _record(folder / "done", path.stem,
                    {"task": "", "error": f"this task is not valid JSON: {exc}", "finished_at": _now()})
            claimed.unlink(missing_ok=True)
            continue
        task = str(payload.get("task") or "").strip()
        if not task:
            _record(folder / "done", path.stem,
                    {"task": "", "error": "this task names nothing to do", "finished_at": _now()})
            claimed.unlink(missing_ok=True)
            continue
        files = payload.get("attachments")
        return claimed, task, [item for item in files if isinstance(item, dict)] if isinstance(
            files, list
        ) else []
    return None


def run_one(config: Config, queue_dir: Path) -> str | None:
    """Take one task and run it. Returns the run id, or `None` when there was nothing to do."""
    taken = take(queue_dir)
    if taken is None:
        return None
    claimed, task, attachments = taken
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    print(f"console run: {task!r} as {run_id}", flush=True)
    # The run id is recorded the moment it exists, not when the run ends (#346). A page that
    # followed a task could otherwise only learn its run id after the run was over, which is
    # exactly when the conversation is no longer worth opening. The outcome below overwrites this
    # record with the exit code, so a finished task still reads as one record.
    _record(tasks_dir(queue_dir) / "done", claimed.stem,
            {"task": task, "run_id": run_id, "started_at": _now()})
    code = 1
    error = ""
    try:
        code = supervise(replace(config, run_id=run_id), task, attachments=attachments)
    except Exception as exc:  # noqa: BLE001 - one broken task must not stop the loop
        error = f"{type(exc).__name__}: {exc}"
        print(f"console run {run_id} failed: {error}", flush=True)
    _record(tasks_dir(queue_dir) / "done", claimed.stem,
            {"task": task, "run_id": run_id, "exit_code": code, "error": error,
             "finished_at": _now()})
    claimed.unlink(missing_ok=True)
    return run_id


def serve(config: Config, *, queue_dir: Path | None = None, once: bool = False,
          poll_s: float = POLL_S) -> int:
    """The loop. `once` runs at most one task and returns, which is what a test needs."""
    directory = Path(queue_dir or config.queue_dir or "")
    if not str(directory) or str(directory) == ".":
        print("console runs: no queue is configured (ORCH_QUEUE_DIR), so no task can arrive",
              flush=True)
        return 2
    tasks_dir(directory).mkdir(parents=True, exist_ok=True)
    while True:
        run_one(config, directory)
        if once:
            return 0
        time.sleep(poll_s)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="orchestra-console-runs",
                                     description="run the tasks Orchestra asks for")
    parser.add_argument("--once", action="store_true", help="run at most one task, then exit")
    parser.add_argument("--poll", type=float, default=POLL_S, help="seconds between two looks")
    args = parser.parse_args(argv)
    config = Config.from_env()
    print(f"console runs: watching {config.queue_dir or '(no queue)'}", flush=True)
    return serve(config, once=args.once, poll_s=args.poll)


if __name__ == "__main__":
    raise SystemExit(main())
