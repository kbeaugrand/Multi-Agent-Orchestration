"""The request queue between the orchestrator and the trigger.

Kevin's constraint shaped this: the whole stack must start with ``docker compose``,
the trigger must be its own container, the orchestrator must be unreachable from
the agent containers, and only the trigger may hold the Docker socket.

So the two never share a network. They share a directory:

* the orchestrator writes one JSON file per request into ``requests/``;
* the trigger - the only process with the socket - polls that directory, validates
  every field, runs the container, and writes the answer into ``results/``.

The queue is *closed* in the sense that matters: a request is data that must match
a schema, never a command. The trigger builds the container itself from the
allowlist, so a malformed or hostile request is refused with a reason instead of
being executed.
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .launcher import ContainerRequest, LaunchOutcome, LaunchRefused, execute

POLL_INTERVAL_S = 0.1
DEFAULT_TIMEOUT_S = 900.0
#: How many requests the trigger runs at once. One is not enough now that the lead is a
#: container: the lead's own request occupies the trigger for the whole run, and the units
#: the lead asks for arrive while it is still running. Handled one at a time, the lead waits
#: for a trigger that is waiting for the lead - a deadlock that looks like a slow demo.
TRIGGER_WORKERS = 8


class QueueError(RuntimeError):
    """Raised when the queue cannot be read, written or answered."""


def _dirs(queue_dir: Path) -> tuple[Path, Path]:
    """The two directories both sides of the queue write into.

    They are shared between processes that do not share a uid: the supervisor asks for the
    lead as root, the lead asks for its units as the agent uid. A directory created 0755 by
    the first of them is one the other cannot write into, and the failure reads as "the unit
    never started". So both are world-writable, and the files keep their own modes: a
    request is 0600 to its writer, a result is readable because its reader is another uid.
    """
    requests = queue_dir / "requests"
    results = queue_dir / "results"
    for directory in (requests, results):
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # The queue is the one thing the two containers share, so the failure a person
            # meets most often is a path neither uid can write (#334). A traceback names an
            # errno and a frame; this names the directory they configured.
            raise QueueError(
                f"the queue directory {directory} cannot be created: {exc}. The queue is the "
                "directory the orchestrator and the trigger share (ORCH_QUEUE_DIR): it has to "
                "exist, or be creatable, by both, and a path whose parent is a file is not a "
                "directory."
            ) from exc
        with contextlib.suppress(OSError):
            directory.chmod(0o777)
    return requests, results


#: A directory more than one uid writes to: `requests/` and `results/` are made `0777`, and the
#: credentials directory cannot be, because a readable directory is a listable one. Write and
#: execute without read lets any uid create its own file and none list or read another's; the
#: sticky bit keeps a uid from removing a file it does not own, which the launcher's cleanup
#: relies on (#211).
SECRETS_DIR_MODE = 0o1733


def _secrets_dir(queue_dir: Path) -> Path:
    """The credentials directory, shared between the uids that write to the queue.

    `mkdir(mode=...)` is masked by the process umask, so the mode is set again afterwards; only
    the owner can, and a directory another uid owns is left as it is and fails loudly on write.
    """
    secrets_dir = Path(queue_dir) / "secrets"
    secrets_dir.mkdir(mode=SECRETS_DIR_MODE, parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        secrets_dir.chmod(SECRETS_DIR_MODE)
    return secrets_dir


def submit(queue_dir: Path, request: ContainerRequest) -> str:
    """Write one request. Returns its id; the answer lands in results/<id>.json."""
    requests, _ = _dirs(queue_dir)
    request_id = f"{int(time.time() * 1000)}-{secrets.token_hex(4)}"
    payload = asdict(request)
    payload["mount_refs"] = list(request.mount_refs)
    # A credential never goes into the request file: it would be one more copy of it on disk,
    # in a directory the trigger reads. Each value is written to its own file, readable by its
    # owner only, and the launcher deletes it once the container is gone.
    secret_env = payload.pop("secret_env", {}) or {}
    if secret_env:
        secrets_dir = _secrets_dir(queue_dir)
        files = {}
        for name, value in secret_env.items():
            path = secrets_dir / f"{request_id}-{name}"
            try:
                # Created with its final mode, never chmod-ed afterwards (#407): `write_text`
                # creates the file with the umask, so a credential sat world-readable for the
                # instant between the write and the `chmod`. One open() with 0600 has no window.
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(str(value))
            except PermissionError as exc:
                raise QueueError(
                    f"the credential for {name} cannot be written to {secrets_dir}: the directory "
                    f"belongs to another user ({exc}). The queue volume is shared between the "
                    "orchestrator and the trigger, so that directory is created writable by both; "
                    "one left over from an older version has to be removed."
                ) from exc
            os.chmod(path, 0o600)  # a pre-existing file may have been wider
            files[name] = str(path)
        payload["secret_env_files"] = files
    target = requests / f"{request_id}.json"
    tmp = target.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        tmp.replace(target)  # atomic: the trigger never reads half a request
    except OSError as exc:
        raise QueueError(f"request {request_id} cannot be written to {requests}: {exc}") from exc
    return request_id


def await_result(queue_dir: Path, request_id: str, timeout: float = DEFAULT_TIMEOUT_S) -> dict[str, Any]:
    """Block until the trigger answers, or fail with a reason."""
    _, results = _dirs(queue_dir)
    deadline = time.monotonic() + timeout
    target = results / f"{request_id}.json"
    while time.monotonic() < deadline:
        if target.is_file():
            try:
                return json.loads(target.read_text(encoding="utf-8"))
            except ValueError as exc:  # pragma: no cover - the trigger writes atomically
                raise QueueError(f"unreadable result for {request_id}: {exc}") from exc
        time.sleep(POLL_INTERVAL_S)
    raise QueueError(f"no answer from the trigger after {timeout}s for request {request_id}")


def claim(requests: Path) -> Path | None:
    """Take the oldest request, atomically, so two workers never run the same one."""
    for path in sorted(requests.glob("*.json")):
        claimed = path.with_suffix(".json.claimed")
        try:
            path.rename(claimed)
        except OSError:  # another worker claimed it first
            continue
        return claimed
    return None


def handle_one(queue_dir: Path, *, workspace: Path, store: Path, runner: Any = None) -> str | None:
    """Process the oldest request. Returns the request id, or None when idle."""
    requests, results = _dirs(queue_dir)
    claimed = claim(requests)
    if claimed is None:
        return None
    path = claimed
    request_id = claimed.name[: -len(".json.claimed")]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        request = ContainerRequest(
            unit_id=str(payload["unit_id"]),
            image=str(payload["image"]),
            argv=[str(part) for part in payload["argv"]],
            unit_path=str(payload.get("unit_path", "")),
            role=str(payload.get("role", "unit")),
            run_id=str(payload.get("run_id", "")),
            inputs=str(payload.get("inputs", "")),
            extra_networks=tuple(str(name) for name in payload.get("extra_networks", ())),
            stdin_linger_s=float(payload.get("stdin_linger_s", 0.0)),
            stdin_expect_lines=int(payload.get("stdin_expect_lines", 0)),
            shm_size=str(payload.get("shm_size", "")),
            timeout_s=int(payload.get("timeout_s", 30)),
            network=str(payload.get("network", "none")),
            # `secrets` is what the field was called before #338: a queue volume outlives
            # a rebuild, so a request written by the previous version still parses.
            mount_refs=tuple(
                str(ref) for ref in (payload.get("mount_refs") or payload.get("secrets") or ())
            ),
            env={str(k): str(v) for k, v in dict(payload.get("env", {})).items()},
            secret_env_files={
                str(k): str(v) for k, v in dict(payload.get("secret_env_files", {})).items()
            },
            stdin=str(payload.get("stdin", "")),
        )
        kwargs: dict[str, Any] = {"workspace": workspace, "store": store}
        if runner is not None:
            kwargs["runner"] = runner
        outcome: LaunchOutcome = execute(request, **kwargs)
        answer: dict[str, Any] = {"ok": True, "outcome": outcome.as_dict()}
    except (KeyError, TypeError, ValueError) as exc:
        answer = {"ok": False, "error": f"bad request: {exc}"}
    except LaunchRefused as exc:
        answer = {"ok": False, "refused": str(exc)}
    except OSError as exc:
        # A request that cannot be run must still be answered: a caller that gets no answer
        # waits for its whole timeout and reports nothing a person can act on. This comes
        # after LaunchRefused, which is an OSError too and must stay a refusal.
        answer = {"ok": False, "error": str(exc)}
    except QueueError as exc:  # pragma: no cover - defensive
        answer = {"ok": False, "error": str(exc)}
    target = results / f"{request_id}.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(answer, sort_keys=True), encoding="utf-8")
    tmp.replace(target)
    path.unlink(missing_ok=True)
    return request_id


def serve(
    queue_dir: Path,
    *,
    workspace: Path,
    store: Path,
    runner: Any = None,
    workers: int = TRIGGER_WORKERS,
    stop: Any = None,
) -> None:
    """The trigger loop. The only process that holds the Docker socket.

    Several requests run at once, and the pool is bounded: a trigger that ran one request
    at a time would be held by the lead's own container for the whole run, and the units
    that lead asks for would never start.
    """
    from concurrent.futures import ThreadPoolExecutor

    def run_one() -> str | None:
        try:
            return handle_one(queue_dir, workspace=workspace, store=store, runner=runner)
        except Exception as exc:  # noqa: BLE001 - one request must not stop the trigger
            print(f"trigger: a request failed: {exc}", file=sys.stderr, flush=True)
            return ""

    with ThreadPoolExecutor(max_workers=workers) as pool:
        running: set[Any] = set()
        while stop is None or not stop.is_set():
            finished = {future for future in running if future.done()}
            running -= finished
            if any(future.result() is None for future in finished):
                time.sleep(POLL_INTERVAL_S)  # nothing to do right now
            while len(running) < workers:
                running.add(pool.submit(run_one))
