"""The scheduler: it reads a directory and writes requests, with no socket and no network."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from .. import scheduler as sched
from ..catalog import catalog_path
from ..config import Config


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchestra-scheduler", description="run the scheduler loop")
    parser.add_argument("--dir", default="/schedule")
    parser.add_argument("--fired", default="/fired")
    parser.add_argument("--queue", default="/queue")
    args = parser.parse_args(argv)
    config = Config.from_env()
    # The scheduler's lines are the only trace a person has on a machine where they watch
    # Docker Desktop, so they go to stderr at INFO by default (#160).
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    print(f"scheduler watching {args.dir} (read-only) -> {args.queue}", flush=True)
    sched.serve(
        Path(args.dir),
        Path(args.fired),
        Path(args.queue),
        workspace=config.workspace,
        store=catalog_path(config.workspace),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
