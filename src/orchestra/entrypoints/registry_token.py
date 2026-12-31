"""Register the publisher's one account and keep the token it answers with (#260).

Verdaccio 7 has no login: `PUT /-/user/org.couchdb.user:<name>` registers the account the first
time and answers `409 username is already registered` afterwards - the fix for that only landed in
9.x, and Basic auth is gone in 7.x. So the token is obtained **once**, when the account does not
exist yet, and stored for the publisher to read. That is also why the account is registered here,
after the registry is up, rather than seeded into the htpasswd file: a seeded account cannot be
logged into at all.

Only the account named `publisher` may publish (`packages.*.publish: publisher`), so a token that
some other caller obtained would still not be a publish identity. If the account exists and no
token was stored - a registry that was up before this ran, or a lost volume - this refuses with the
one recovery step, instead of publishing with a credential it does not have.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

USER = "publisher"


def _register(registry: str, secret: str, timeout_s: int = 10) -> str:
    url = f"{registry.rstrip('/')}/-/user/org.couchdb.user:{USER}"
    payload = json.dumps({"name": USER, "password": secret}).encode("utf-8")
    request = urllib.request.Request(  # noqa: S310 - the address comes from the deployment
        url,
        data=payload,
        method="PUT",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=timeout_s) as answer:  # noqa: S310
        body = json.loads(answer.read().decode("utf-8"))
    token = str(body.get("token") or "") if isinstance(body, dict) else ""
    if not token:
        raise RuntimeError(f"{url} answered no token")
    return token


def _wait_for(registry: str, attempts: int = 60, pause_s: float = 1.0) -> None:
    url = f"{registry.rstrip('/')}/-/ping"
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=5) as answer:  # noqa: S310
                if answer.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(pause_s)
    raise RuntimeError(f"the registry never answered at {url}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="orchestra-registry-token",
        description="register the publisher's registry account and store its token",
    )
    parser.add_argument("--registry", default=os.environ.get("ORCH_MCP_REGISTRY", ""))
    parser.add_argument("--out", default=os.environ.get("ORCH_REGISTRY_TOKEN_FILE", "/verdaccio/storage/publish-token"))
    args = parser.parse_args(argv)
    registry = (args.registry or "http://registry:4873").strip()
    out = Path(args.out)
    if out.is_file() and out.read_text(encoding="utf-8").strip():
        print(f"registry-token: a token is already stored at {out}", flush=True)
        return 0
    secret = os.environ.get("VERDACCIO_PUBLISH_TOKEN", "").strip() or os.environ.get(
        "ORCH_REGISTRY_TOKEN", ""
    ).strip()
    if not secret:
        # Not a failure: a stack without the token is a stack where nobody can publish, which is the
        # safe default and the registry itself starts fine. Refusing here would keep the registry
        # from starting at all - and a container that never appears is a worse answer than a
        # publisher that refuses each request with this reason (#260).
        print(
            "registry-token: ORCH_REGISTRY_TOKEN is empty, so the publisher has no account and "
            "nothing can be published; set it in .env and restart this service",
            file=sys.stderr,
        )
        return 0
    try:
        _wait_for(registry)
        token = _register(registry, secret)
    except urllib.error.HTTPError as exc:
        reason = ""
        with_error = exc.read().decode("utf-8", "replace")[:300]
        reason = with_error
        print(
            f"registry-token: {registry} answered {exc.code}: {reason}\n"
            f"registry-token: the account exists and no token was stored. Remove the "
            f"'{USER}:' line from the registry's htpasswd file and run this again.",
            file=sys.stderr,
        )
        return 1
    except (RuntimeError, urllib.error.URLError, OSError, ValueError) as exc:
        print(f"registry-token: {exc}", file=sys.stderr)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(token, encoding="utf-8")
    out.chmod(0o640)
    print(f"registry-token: {USER} is registered and its token is at {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
