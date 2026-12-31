"""Create a bucket in the object store if it is not there yet.

S3 wants the bucket to exist before an object lands in it, and SeaweedFS creates one on
`PUT /<bucket>`. The registry's bucket is the one thing that has to exist before the first
approval publishes anything: without it the first publish fails with a store error that reads
like a broken deployment (#260).

One shot, no network beyond the store: it is an init container, not a service.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from ..publish import PublishError, S3Client, config_from_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="orchestra-bucket", description="create a bucket in the store if it is missing"
    )
    parser.add_argument("--bucket", default="", help="the bucket to create (default: ORCH_S3_BUCKET)")
    parser.add_argument(
        "--registry-state",
        action="store_true",
        help="also create the registry's own state object, which its storage plugin expects to find",
    )
    parser.add_argument(
        "--key-prefix",
        default=os.environ.get("ORCH_REGISTRY_KEY_PREFIX", "registry"),
        help="the registry's key prefix (default: ORCH_REGISTRY_KEY_PREFIX)",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=60.0,
        help="seconds to wait for the store to answer (default: 60; 0 fails on the first try)",
    )
    args = parser.parse_args(argv)
    bucket = (args.bucket or os.environ.get("ORCH_S3_BUCKET", "")).strip()
    if not bucket:
        print("bucket: name one with --bucket or ORCH_S3_BUCKET", file=sys.stderr)
        return 2
    env = dict(os.environ)
    env["ORCH_S3_BUCKET"] = bucket
    try:
        config = config_from_env(env)
    except PublishError as exc:
        print(f"bucket: {exc}", file=sys.stderr)
        return 2
    if config is None:
        print(
            "bucket: ORCH_S3_URL, ORCH_S3_ACCESS_KEY and ORCH_S3_SECRET_KEY are required",
            file=sys.stderr,
        )
        return 2
    client = S3Client(config)
    prefix = str(args.key_prefix or "").strip().strip("/")
    # The store is a container that has just started: `depends_on: service_started` means the
    # container exists, not that its S3 gateway answers yet. One attempt made this init fail on a
    # fresh start, which kept the registry from starting at all (#292). So it waits, and says so.
    deadline = time.monotonic() + max(0.0, float(args.wait))
    attempt = 0
    while True:
        attempt += 1
        try:
            client.ensure_bucket()
            if args.registry_state:
                _seed_registry_state(client, prefix=prefix)
            break
        except PublishError as exc:
            if time.monotonic() >= deadline:
                print(
                    f"bucket: the store at {config.endpoint} never answered after {attempt} "
                    f"attempt(s): {exc}\n"
                    f"bucket: start it and run this again - "
                    f"docker compose run --rm registry-bucket",
                    file=sys.stderr,
                )
                return 1
            if attempt == 1:
                print(f"bucket: waiting for the store at {config.endpoint}: {exc}", flush=True)
            time.sleep(1.0)
    print(f"bucket {bucket}: ready", flush=True)
    return 0


#: The registry's own small state: which packages exist and the secret it signs tokens with. Its
#: storage plugin reads this object at start and, when it is missing, tries to create it with a
#: `HeadObject` - which answers 404 for the very object it wanted to create, and the plugin throws
#: from a promise nobody awaits. Creating it here is the difference between a registry that starts
#: and one that dies before it answers (#260).
REGISTRY_STATE = {"name": "verdaccio", "list": [], "tokens": [], "secret": ""}


def _seed_registry_state(client: S3Client, *, prefix: str) -> None:
    key = f"{prefix}/verdaccio-s3-db.json" if prefix else "verdaccio-s3-db.json"
    try:
        client.get(key)
        print(f"registry state {key}: already there", flush=True)
        return
    except PublishError:
        pass
    client.put(key, json.dumps(REGISTRY_STATE).encode("utf-8"))
    print(f"registry state {key}: created", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
