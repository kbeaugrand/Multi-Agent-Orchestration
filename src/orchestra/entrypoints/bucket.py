"""Create a bucket in the object store if it is not there yet.

S3 wants the bucket to exist before an object lands in it, and SeaweedFS creates one on
`PUT /<bucket>`. The registry's bucket is the one thing that has to exist before the first
approval publishes anything: without it the first publish fails with a store error that reads
like a broken deployment (#260).

One shot, no network beyond the store: it is an init container, not a service.
"""

from __future__ import annotations

import argparse
import os
import sys

from ..publish import PublishError, S3Client, config_from_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="orchestra-bucket", description="create a bucket in the store if it is missing"
    )
    parser.add_argument("--bucket", default="", help="the bucket to create (default: ORCH_S3_BUCKET)")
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
    S3Client(config).ensure_bucket()
    print(f"bucket {bucket}: ready", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
