"""The trigger: the only role with the Docker client, and the only one that starts containers."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..catalog import catalog_path
from ..config import Config
from ..queue import serve
from ..roles import RoleError, prepare_workspace


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestra-trigger", description="run the container trigger")
    parser.add_argument("--queue", default="/queue")
    args = parser.parse_args(argv)
    config = Config.from_env()
    queue_dir = Path(args.queue)
    # The workspace volume starts empty and every service mounts a subdirectory of it: the
    # trigger is the one container that may write the root, so it creates them (#186).
    try:
        created = prepare_workspace(config.workspace)
    except RoleError as exc:
        print(f"trigger: {exc}", flush=True)
        return 2
    if created:
        print(f"trigger: prepared {len(created)} workspace director(ies)", flush=True)
    print(f"trigger watching {queue_dir}; workspace={config.workspace}", flush=True)
    serve(queue_dir, workspace=config.workspace, store=catalog_path(config.workspace))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
