"""The store's identities file: the two credentials the stack itself holds, and nothing else."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..shared_store import Identity, bucket_grants, identities_document


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestra-store-identities", description="write the store identities file")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    bucket = str(os.environ.get("ORCH_S3_BUCKET", "")).strip() or "pages"
    wanted = [
        ("orchestra", "ORCH_S3_ACCESS_KEY", "ORCH_S3_SECRET_KEY", bucket_grants()[0]),
        ("console", "ORCH_S3_CONSOLE_ACCESS_KEY", "ORCH_S3_CONSOLE_SECRET_KEY", bucket_grants()[1]),
    ]
    identities: list[Identity] = []
    missing: list[str] = []
    for name, access_var, secret_var, grant in wanted:
        access = str(os.environ.get(access_var, "")).strip()
        secret = str(os.environ.get(secret_var, "")).strip()
        if not access or not secret:
            missing.append(access_var if not access else secret_var)
            continue
        identities.append(Identity(name, access, secret, grant))
    if missing:
        print("store-identities: missing " + ", ".join(missing), file=sys.stderr)
        return 2
    if identities[0].access_key == identities[1].access_key:
        # One credential in both slots would make the read-only console a claim with nothing
        # behind it, and the store would authorise writes with it.
        print(
            "store-identities: the console key is the orchestrator's key: the console would "
            "be able to write. Give it its own pair.",
            file=sys.stderr,
        )
        return 2
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(identities_document(identities, bucket), indent=1), encoding="utf-8")
    out.chmod(0o600)
    print(f"store-identities: wrote {len(identities)} identities for bucket {bucket} to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
