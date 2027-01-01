"""The store's identities file: the credentials the stack itself holds, and nothing else.

This is the entrypoint of the `identities` image, which writes the file the store authorises
from before the store starts. The document is built by :func:`orchestra.shared_store.
identities_from_env`, the same builder `orchestra store-identities` uses: one credential
policy, two callers. Two copies of it drift - this file once knew two identities while the
command knew three, and a stack built from the image had no vector credential at all.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..shared_store import identities_document, identities_from_env


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestra-store-identities", description="write the store identities file")
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    bucket = str(os.environ.get("ORCH_S3_BUCKET", "")).strip() or "pages"
    identities, missing, refusal = identities_from_env(dict(os.environ))
    if missing:
        print("store-identities: missing " + ", ".join(missing), file=sys.stderr)
        return 2
    if refusal:
        print(f"store-identities: {refusal}", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(identities_document(identities, bucket), indent=1), encoding="utf-8")
    out.chmod(0o600)
    print(f"store-identities: wrote {len(identities)} identities for bucket {bucket} to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
