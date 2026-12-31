"""The one process allowed to put a package in the internal registry (#260).

A lead that could read npm and publish into the registry could install a server without anyone
approving it: the approval would be a step it can skip. So the lead asks, and this acts.

Files, because that is the only thing the two share:

* ``<requests>/<id>.json`` - written by the approval path: package, version, manifest hash, run,
  who approved. No credential, because a credential in a request is a credential a lead holds.
* the file is renamed to ``<id>.running`` while it is being handled, so a restart does not publish
  the same request twice and a person can see what is in flight;
* ``<outcomes>/<id>.json`` - the answer: published with the integrity and the registry, or refused
  with the reason. The lead waits for it and treats silence as a refusal.

This process holds the publish credential. Nothing else in the stack does, and the lead's access to
the registry stays anonymous read - which is what installing from it needs and no more.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import mcp as mcpmod

#: How often the loop looks for a request. The lead waits on the outcome, so this is the
#: difference between "the install continues" and "the install timed out for no reason".
POLL_S = 1.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _requests() -> Path:
    return mcpmod.requests_dir()


def _outcomes() -> Path:
    return mcpmod.outcomes_dir()


def _signing_key() -> str:
    return os.environ.get(mcpmod.SIGNING_KEY_ENV, "").strip()


#: Where the registry-token init container stored the publisher's token.
TOKEN_FILE_ENV = "ORCH_REGISTRY_TOKEN_FILE"  # noqa: S105 - the name of a path, not a token
DEFAULT_TOKEN_FILE = "/registry/publish-token"  # noqa: S105 - a path, not a secret

#: The token this process publishes with, read once per process.
_TOKEN = ""


def credential() -> str:
    """The registry token this process publishes with, read from where it was stored.

    Verdaccio 7 cannot log in: the account is registered once, after the registry is up, and the
    token it answered with is written to a file both containers can see (`registry_token.py`).
    The deployment's secret is that account's password, not a token, and a bare bearer string is
    answered with a 401 - so a publisher without the file refuses rather than trying (#260).
    """
    global _TOKEN
    if not _TOKEN:
        where = Path(os.environ.get(TOKEN_FILE_ENV, "").strip() or DEFAULT_TOKEN_FILE)
        try:
            stored = where.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise mcpmod.McpError(
                f"no registry token at {where} ({exc}): the publisher's account is registered by "
                "the registry-token init container, and nothing can be published without it"
            ) from exc
        if not stored:
            raise mcpmod.McpError(f"the registry token file {where} is empty")
        _TOKEN = stored
    return _TOKEN


def _server_name(request: dict[str, Any]) -> str:
    """The server's name, from the request, or a slug of the package when it is missing."""
    named = str(request.get("server") or "").strip()
    if named:
        return named
    package = str(request.get("package") or "")
    slug = package.rsplit("/", 1)[-1].lower()
    return "".join(char if char.isalnum() or char == "-" else "-" for char in slug).strip("-")


def take(
    directory: Path | None = None, outcomes: Path | None = None
) -> tuple[Path, dict[str, Any]] | None:
    """Claim the oldest request, or `None`. The rename is the claim."""
    folder = Path(directory) if directory is not None else _requests()
    if not folder.is_dir():
        return None
    for path in sorted(folder.glob("*.json")):
        claimed = path.with_suffix(".running")
        try:
            path.replace(claimed)
        except OSError:
            continue  # another loop took it first
        try:
            payload = json.loads(claimed.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            _refuse(claimed.stem, f"this request is not valid JSON: {exc}", directory=outcomes)
            claimed.unlink(missing_ok=True)
            continue
        if not isinstance(payload, dict) or not payload.get("package"):
            _refuse(claimed.stem, "this request names no package", directory=outcomes)
            claimed.unlink(missing_ok=True)
            continue
        key = _signing_key()
        if key and not mcpmod.verify_request(payload, key):
            # The request did not come from the component that saw the person approve it. A hash
            # inside it proves what the artifact is and nothing about who wrote the request, so it
            # is refused rather than trusted (#260).
            _refuse(
                claimed.stem,
                "this request is not signed by the approval path, so it is not an approval",
                directory=outcomes,
            )
            claimed.unlink(missing_ok=True)
            continue
        return claimed, payload
    return None


def _refuse(request_id: str, detail: str, directory: Path | None = None) -> None:
    mcpmod.record_publish_outcome(request_id, published=False, detail=detail, directory=directory)


def publish_one(
    *,
    requests: Path | None = None,
    outcomes: Path | None = None,
    registry: str | None = None,
    token: str | None = None,
    run: Any = None,
    get_json: Any = None,
) -> str | None:
    """Handle one request. Returns the request id, or `None` when there was nothing to do."""
    taken = take(requests, outcomes)
    if taken is None:
        return None
    claimed, request = taken
    request_id = str(request.get("request_id") or claimed.stem)
    manifest = mcpmod.Manifest(
        name=_server_name(request),
        version=str(request.get("version") or ""),
        description="",
        transport="stdio",
        command="true",
        package=str(request.get("package") or ""),
    )
    try:
        published = mcpmod.publish_into_registry(
            manifest, registry=registry, token=token or credential(), run=run, get_json=get_json,
        )
    except mcpmod.McpError as exc:
        # A refusal is the answer: the lead reads it and carries on without the server.
        _refuse(request_id, str(exc), directory=outcomes)
        claimed.unlink(missing_ok=True)
        print(f"mcp publisher: refused {request_id}: {exc}", flush=True)
        return request_id
    except Exception as exc:  # noqa: BLE001 - one broken request must not stop the loop
        _refuse(request_id, f"{type(exc).__name__}: {exc}", directory=outcomes)
        claimed.unlink(missing_ok=True)
        print(f"mcp publisher: {request_id} failed: {type(exc).__name__}: {exc}", flush=True)
        return request_id
    mcpmod.record_publish_outcome(
        request_id, published=True, registry=str(published.get("registry") or ""),
        integrity=str(published.get("integrity") or ""), directory=outcomes,
    )
    claimed.unlink(missing_ok=True)
    print(f"mcp publisher: published {request['package']}@{request.get('version')}", flush=True)
    return request_id


def serve(*, requests: Path | None = None, outcomes: Path | None = None, once: bool = False,
          poll_s: float = POLL_S) -> int:
    """The loop. `once` handles at most one request and returns, which is what a test needs."""
    folder = Path(requests) if requests is not None else _requests()
    folder.mkdir(parents=True, exist_ok=True)
    (Path(outcomes) if outcomes is not None else _outcomes()).mkdir(parents=True, exist_ok=True)
    while True:
        publish_one(requests=folder, outcomes=outcomes)
        if once:
            return 0
        time.sleep(poll_s)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="orchestra-mcp-publisher",
        description="publish approved MCP packages into the internal registry",
    )
    parser.add_argument("--once", action="store_true", help="handle at most one request, then exit")
    parser.add_argument("--poll", type=float, default=POLL_S, help="seconds between two looks")
    args = parser.parse_args(argv)
    if not os.environ.get(mcpmod.TOKEN_ENV, "").strip():
        # Without the token every publish would fail with a 401 that reads like a bug. Say what
        # is missing instead, once, at start.
        print(f"mcp publisher: {mcpmod.TOKEN_ENV} is not set; nothing can be published", flush=True)
        return 2
    # Read the token once, here, so a deployment that never registered the account says so at
    # start rather than turning the first approval into a refusal nobody expected.
    try:
        credential()
        print(f"mcp publisher: publishing into {mcpmod.registry_url()} as {mcpmod.REGISTRY_USER}",
              flush=True)
    except mcpmod.McpError as exc:
        print(f"mcp publisher: {exc}", flush=True)
    print(f"mcp publisher: watching {_requests()}, publishing into {mcpmod.registry_url()}",
          flush=True)
    return serve(once=args.once, poll_s=args.poll)


if __name__ == "__main__":
    raise SystemExit(main())
