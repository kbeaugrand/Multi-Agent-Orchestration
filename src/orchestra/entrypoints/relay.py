"""The model relay: one target from ORCH_BASE_URL, reachable from the model network only."""

from __future__ import annotations

import json
import os
import sys
import threading

from ..modelrelay import Relay, target_from_base_url


def main(argv: list[str] | None = None) -> int:
    base_url = os.environ.get("ORCH_BASE_URL", "")
    try:
        target = target_from_base_url(base_url)
    except ValueError as exc:
        print(f"model-relay: {exc}", file=sys.stderr)
        return 2
    relay = Relay(
        target,
        lambda step: print(json.dumps(step, sort_keys=True), flush=True),
        listen=("0.0.0.0", target[1]),  # noqa: S104 - reachable from the internal model network only
    )
    print(f"model-relay listening on {relay.address[0]}:{relay.address[1]} -> {relay.target_text}", flush=True)
    relay.start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        relay.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
