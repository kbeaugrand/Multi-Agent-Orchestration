"""A credential a run needs, asked for from the person and never from the model (#229).

A run that reaches a login wall cannot guess, and must not be handed a secret to type: the
whole point of the vault is that the value goes from the person to the vault without passing
through the model. So the run asks for a *request* instead:

* it writes a request file - an unguessable id, the site, the fields it wants, why, who asked,
  and when the request expires;
* it shows the person a link to the one page that writes the vault;
* it waits, bounded, for the fulfilment marker;
* then it reads the secret by name, in memory, at the moment of use.

What the model sees is the id, the site, the field *names* and the link. Never a value.

The queue is a directory for the same reason the container queue is one: the run and the
service that serves the page do not share a uid, and a directory both can reach is simpler
than a socket or a network call between two containers that were kept apart on purpose.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

#: How long a request waits for the person before it is refused. Long enough to find the
#: link in a console page, short enough that a forgotten request is not a standing door.
DEFAULT_TTL_S = 900.0
#: 32 random bytes: the id is the only thing that names the request, so it is not guessable.
ID_BYTES = 32
#: How often the run looks for the fulfilment marker.
POLL_S = 0.2
#: Both directories are written by one uid and read by another, like the container queue.
DIR_MODE = 0o777
FILE_MODE = 0o644


class RequestError(RuntimeError):
    """Raised when a request cannot be made, read or fulfilled."""


class UnknownRequest(RequestError):
    """No request holds that id. Says nothing about whether it ever existed."""


class ExpiredRequest(RequestError):
    """The request existed and its time is up."""


class AlreadyFulfilled(RequestError):
    """The request was already answered; a second answer would overwrite a secret."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


@dataclass(frozen=True)
class CredentialRequest:
    """One ask, from one run, for one site's fields."""

    id: str
    site: str
    fields: tuple[str, ...]
    run_id: str
    unit: str
    reason: str
    created_at: str
    expires_at: str

    def expired(self, now: datetime | None = None) -> bool:
        moment = now or _now()
        try:
            return moment >= datetime.fromisoformat(self.expires_at)
        except ValueError:  # a hand-edited file is expired, not an exception to the caller
            return True

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "site": self.site,
            "fields": list(self.fields),
            "run_id": self.run_id,
            "unit": self.unit,
            "reason": self.reason,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> CredentialRequest:
        fields = raw.get("fields") or []
        if not isinstance(fields, list) or not fields:
            raise RequestError("a request must name at least one field")
        return cls(
            id=str(raw["id"]),
            site=str(raw.get("site", "")),
            fields=tuple(str(name) for name in fields),
            run_id=str(raw.get("run_id", "")),
            unit=str(raw.get("unit", "")),
            reason=str(raw.get("reason", "")),
            created_at=str(raw.get("created_at", "")),
            expires_at=str(raw.get("expires_at", "")),
        )

    def link(self, base_url: str) -> str:
        """Where the person fills it in. Built from the deployment's own public address."""
        return f"{base_url.rstrip('/')}/r/{self.id}"


class RequestStore:
    """The directory the run writes a request into and the page service answers in."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    # -- directories --------------------------------------------------------
    def _ensure(self) -> tuple[Path, Path]:
        done = self.root / "done"
        for directory in (self.root, done):
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                # The same failure the queue and the broker explain (#334, #342), one layer
                # further in: the run is mid-plan, and a traceback here kills it instead of
                # reaching the sentence the lead already knows how to say (#344).
                raise RequestError(
                    f"the credential request directory {directory} cannot be created: {exc}. "
                    "It lives under ORCH_QUEUE_DIR, the directory the run and the page service "
                    "share: it has to exist, or be creatable, by both."
                ) from exc
            with contextlib.suppress(OSError):
                directory.chmod(DIR_MODE)
        return self.root, done

    def _path(self, request_id: str) -> Path:
        # The id is a filename, so it must be one and nothing else: no separators, no
        # traversal, and a length a generated id can have and a hand-written one cannot.
        if not request_id or len(request_id) > 128 or not request_id.isalnum():
            raise UnknownRequest("no request holds that id")
        return self.root / f"{request_id}.json"

    # -- the run's side -----------------------------------------------------
    def create(self, *, site: str, fields: tuple[str, ...], run_id: str, unit: str,
               reason: str, ttl_s: float = DEFAULT_TTL_S, now: datetime | None = None
               ) -> CredentialRequest:
        if not fields:
            raise RequestError("a request must name at least one field")
        self._ensure()
        moment = now or _now()
        request = CredentialRequest(
            id=secrets.token_urlsafe(ID_BYTES).replace("-", "").replace("_", ""),
            site=site,
            fields=tuple(fields),
            run_id=run_id,
            unit=unit,
            reason=reason,
            created_at=_iso(moment),
            expires_at=_iso(moment + timedelta(seconds=ttl_s)),
        )
        path = self._path(request.id)
        try:
            path.write_text(json.dumps(request.to_json(), indent=2), encoding="utf-8")
        except OSError as exc:
            raise RequestError(f"the request {request.id} cannot be written to {path.parent}: {exc}") from exc
        path.chmod(FILE_MODE)
        return request

    def read(self, request_id: str) -> CredentialRequest:
        path = self._path(request_id)
        if not path.is_file():
            raise UnknownRequest("no request holds that id")
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise UnknownRequest("no request holds that id") from None
        if not isinstance(raw, dict):
            raise UnknownRequest("no request holds that id")
        return CredentialRequest.from_json(raw)

    def fulfil(self, request_id: str, now: datetime | None = None) -> CredentialRequest:
        """Mark a request answered. Refuses an unknown, expired or already-answered one."""
        request = self.read(request_id)
        if request.expired(now):
            raise ExpiredRequest("this request has expired")
        _, done = self._ensure()
        marker = done / f"{request.id}.json"
        # `O_EXCL`: two answers racing means one of them overwrote a secret, so the loser
        # must lose here rather than in the vault.
        try:
            with marker.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps({"id": request.id, "at": _iso(now or _now())}))
        except FileExistsError:
            raise AlreadyFulfilled("this request has already been answered") from None
        except OSError:
            raise RequestError(f"could not record the answer in {marker}") from None
        marker.chmod(FILE_MODE)
        return request

    def unfulfil(self, request_id: str) -> None:
        """Take back an answer that could not be kept.

        The marker is written before the vault, so a second submit loses the race instead of
        overwriting a secret. A vault that then refuses must not leave the marker behind: the
        run would read a name that holds nothing, and the person would be told a lie. The
        request itself stays, so the page still works and the person can try again.
        """
        with contextlib.suppress(OSError):
            (self.root / "done" / f"{request_id}.json").unlink()

    def fulfilled(self, request_id: str) -> bool:
        return (self.root / "done" / f"{request_id}.json").is_file()

    def cancel(self, request_id: str) -> None:
        """Withdraw a request the run no longer needs: the page then refuses it."""
        with contextlib.suppress(OSError):
            self._path(request_id).unlink()

    def pending(self, now: datetime | None = None) -> list[CredentialRequest]:
        """Every request still waiting for a person, oldest first."""
        moment = now or _now()
        found: list[CredentialRequest] = []
        if not self.root.is_dir():
            return found
        for path in sorted(self.root.glob("*.json")):
            try:
                request = self.read(path.stem)
            except RequestError:
                continue
            if request.expired(moment) or self.fulfilled(request.id):
                continue
            found.append(request)
        return found

    def wait(self, request_id: str, *, timeout_s: float = DEFAULT_TTL_S,
             poll_s: float = POLL_S) -> bool:
        """Wait for the person. True when answered, False when the time ran out."""
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.fulfilled(request_id):
                return True
            time.sleep(poll_s)
        return self.fulfilled(request_id)

    def answered(self, request_id: str) -> CredentialRequest:
        """The request behind a fulfilment, for the run that waited for it."""
        request = self.read(request_id)
        if not self.fulfilled(request_id):
            raise RequestError("this request has not been answered")
        return replace(request)
