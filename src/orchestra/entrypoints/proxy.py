"""The allowlist proxy: the only way off the browser network, one decision per line."""

from __future__ import annotations

import argparse
import json
import os
import threading

from ..protocols import tunnel_rule
from ..webproxy import Proxy, parse_allowlist


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestra-webproxy", description="run the allowlist proxy")
    parser.add_argument("--listen", default="0.0.0.0:3128")
    args = parser.parse_args(argv)
    rules = parse_allowlist(os.environ.get("ORCH_WEB_ALLOWED_HOSTS", ""))
    host, _, port = args.listen.rpartition(":")
    proxy = Proxy(
        rules,
        lambda step: print(json.dumps(step, sort_keys=True), flush=True),
        host=host or "0.0.0.0",  # noqa: S104 - inside its own container, not published
        port=int(port or 3128),
        tunnels=tunnel_rule(),
    )
    if not rules:
        print("webproxy: empty ORCH_WEB_ALLOWED_HOSTS, every host is refused", flush=True)
    print(f"webproxy listening on {proxy.address[0]}:{proxy.address[1]}", flush=True)
    proxy.start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        proxy.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
