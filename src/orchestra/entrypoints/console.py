"""The read-only console: the catalog, the runs and their pages, and nothing to plan with."""

from __future__ import annotations

import argparse

from ..config import Config
from ..web import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestra-console", description="serve the read-only console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args(argv)
    config = Config.from_env()
    server = serve(config.workspace, args.host, args.port)
    print(f"Orchestra on http://{args.host}:{server.server_port}  (Ctrl-C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopped")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
