"""The trigger: the only role with the Docker client, and the only one that starts containers."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..catalog import catalog_path
from ..config import Config
from ..queue import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestra-trigger", description="run the container trigger")
    parser.add_argument("--queue", default="/queue")
    args = parser.parse_args(argv)
    config = Config.from_env()
    queue_dir = Path(args.queue)
    print(f"trigger watching {queue_dir}; workspace={config.workspace}", flush=True)
    serve(queue_dir, workspace=config.workspace, store=catalog_path(config.workspace))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
