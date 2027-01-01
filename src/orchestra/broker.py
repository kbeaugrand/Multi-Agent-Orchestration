"""The supervisor mints what the lead asks for: a credential broker (#159, #162).

The lead runs the units, so it is the process that knows when one starts and ends - but it is
also the container that runs model-driven agents, and the deployment's admin key has no
business there. Kevin's decision: the lead asks, the supervisor signs.

The two already share a directory - the queue the lead writes container requests into - so the
broker is one more small protocol on it:

* the lead writes ``broker/requests/<id>.json`` naming the unit and its grant, and waits;
* the supervisor, which is already waiting for the lead's own result, answers every pending
  request in between: it mints with the admin key, records the credential in the run's ledger
  before answering, and writes ``broker/results/<id>.json``;
* a revocation goes the same way, so a unit's key is taken back at the end of the unit instead
  of waiting for the run to end.

Nothing secret is written where the lead could read it for another unit: an answer names one
credential, for one unit, and the supervisor writes it with owner-only permissions. A lead that
asked for a hundred units would get a hundred credentials - which is what running a hundred
units means - but it can never ask for a credential outside its own run, because the supervisor
builds the grant itself from the run id and the unit id it is given.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: How often the broker looks for a request, and the lead for an answer.
POLL_INTERVAL_S = 0.1
#: How long a lead waits for one credential. A supervisor that is not serving is a bug, not a
#: slow store, so this is short: the unit fails by name instead of hanging.
DEFAULT_TIMEOUT_S = 60.0


class BrokerError(RuntimeError):
    """Raised when a credential cannot be obtained or given back."""


@dataclass(frozen=True)
class Request:
    """One ask: mint a credential for a unit, or take one back."""

    action: str
    run_id: str
    unit_id: str
    inputs: tuple[str, ...] = ()

    def as_json(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "run_id": self.run_id,
            "unit_id": self.unit_id,
            "inputs": list(self.inputs),
        }


def _dirs(queue_dir: Path) -> tuple[Path, Path]:
    root = Path(queue_dir) / "broker"
    requests = root / "requests"
    results = root / "results"
    for path in (requests, results):
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # The same failure the queue explains (#334), in the other half of the same
            # mechanism: the lead and the supervisor share this directory and do not share a
            # uid, so a path neither can write is the failure a person actually meets (#342).
            raise BrokerError(
                f"the broker directory {path} cannot be created: {exc}. The broker is the "
                "directory the lead and the supervisor share (ORCH_QUEUE_DIR): it has to exist, "
                "or be creatable, by both, and a path whose parent is a file is not a directory."
            ) from exc
    return requests, results


def _write(path: Path, payload: dict[str, Any], *, secret: bool = False) -> None:
    temp = path.with_suffix(".json.tmp")
    try:
        temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError as exc:
        raise BrokerError(f"{path.name} cannot be written to {path.parent}: {exc}") from exc
    if secret:
        # A credential is written where only its owner can read it; a filesystem without modes
        # is not a reason to refuse the answer.
        with contextlib.suppress(OSError):
            temp.chmod(0o600)
    temp.replace(path)


def ask(
    queue_dir: Path,
    request: Request,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """The lead's side: leave the request, wait for the answer, fail by name if none comes."""
    requests, results = _dirs(queue_dir)
    request_id = f"{int(time.time() * 1000)}-{secrets.token_hex(4)}"
    _write(requests / f"{request_id}.json", request.as_json())
    deadline = time.monotonic() + timeout_s
    target = results / f"{request_id}.json"
    while time.monotonic() < deadline:
        if target.is_file():
            try:
                answer = json.loads(target.read_text(encoding="utf-8"))
            except ValueError as exc:  # pragma: no cover - the supervisor writes atomically
                raise BrokerError(f"unreadable answer for {request_id}: {exc}") from exc
            target.unlink(missing_ok=True)
            if not isinstance(answer, dict):
                raise BrokerError(f"unreadable answer for {request_id}")
            return answer
        sleep(POLL_INTERVAL_S)
    raise BrokerError(
        f"no answer from the supervisor after {timeout_s:.0f}s for {request.action} of "
        f"{request.unit_id}: a run needs its supervisor to be serving the broker"
    )


def serve_one(queue_dir: Path, mint: Callable[[Request], dict[str, Any]]) -> bool:
    """Answer one pending request. Returns whether there was one.

    `mint` does the work - it is the supervisor's own function, so this module never sees the
    admin key - and returns the answer to write, or raises BrokerError to refuse with a reason.
    """
    requests, results = _dirs(queue_dir)
    for path in sorted(requests.glob("*.json")):
        claimed = path.with_suffix(".json.claimed")
        try:
            path.rename(claimed)
        except OSError:  # pragma: no cover - another supervisor took it
            continue
        request_id = claimed.name.removesuffix(".json.claimed")
        try:
            payload = json.loads(claimed.read_text(encoding="utf-8"))
            request = Request(
                action=str(payload.get("action", "")),
                run_id=str(payload.get("run_id", "")),
                unit_id=str(payload.get("unit_id", "")),
                inputs=tuple(str(item) for item in payload.get("inputs") or ()),
            )
            answer = {"ok": True, **mint(request)}
        except (OSError, ValueError, BrokerError, RuntimeError) as exc:
            answer = {"ok": False, "refused": str(exc)}
        _write(results / f"{request_id}.json", answer, secret=True)
        claimed.unlink(missing_ok=True)
        return True
    return False


def serve_until(
    queue_dir: Path,
    mint: Callable[[Request], dict[str, Any]],
    *,
    done: Callable[[], bool],
    timeout_s: float,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Answer requests until `done()` is true or the deadline passes. Returns how many.

    The supervisor calls this while it waits for the lead: the two waits are the same wait, so
    a unit never has to sit idle because its supervisor is blocked on something else.
    """
    served = 0
    deadline = time.monotonic() + timeout_s
    while not done() and time.monotonic() < deadline:
        if serve_one(queue_dir, mint):
            served += 1
            continue
        sleep(POLL_INTERVAL_S)
    return served
