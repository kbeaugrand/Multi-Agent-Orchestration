"""Post-run memory review. Jobs carry IDs only; the lead re-reads the live graph."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from .agents.lead import Lead
from .config import _RUN_ID_RE, Config
from .memory import ID
from .reconcile import RunLock


def enqueue(config: Config, entries: set[str], remaining_tokens: int) -> None:
    """Compose has a persistent consumer. Locally, start an independent one-shot lead."""
    shared = os.environ.get("ORCH_CURATION_DIR")
    directory = Path(shared) if shared else config.run_dir
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    job = directory / f"{config.run_id}.pending"
    temp = job.with_suffix(".pending.tmp")
    temp.write_text(json.dumps({"entries": sorted(entries), "tokens": remaining_tokens}), encoding="utf-8")
    temp.replace(job)
    if not shared:
        # In particular, inheriting the chat's pipe would keep its reader waiting for EOF.
        with (directory / "curation.log").open("ab") as log:
            subprocess.Popen(
                [sys.executable, "-m", "orchestra.curation"],
                env={**os.environ, "ORCH_RUN_ID": config.run_id},
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                close_fds=True, start_new_session=True,
            )


def process(config: Config, job: Path) -> None:
    """Use fresh connections, never a finished run's handles or a new planning cycle."""
    try:
        if not _RUN_ID_RE.fullmatch(job.stem):
            raise ValueError("invalid curation run id")
        config = replace(config, run_id=job.stem)
        payload = json.loads(job.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("entries"), list):
            raise ValueError("invalid curation job")
        entries = payload["entries"]
        if not entries or not all(isinstance(key, str) and ID.fullmatch(key) for key in entries):
            raise ValueError("invalid memory ids")
        tokens = payload.get("tokens")
        if type(tokens) is not int or not 0 < tokens <= config.token_budget:
            raise ValueError("invalid or exhausted curation budget")
        if not (config.run_dir / "registry.sqlite").is_file():
            raise ValueError("missing run registry")
        lead = Lead(config, "")
        try:
            lead.budget.token_limit = tokens
            lead.review_links(set(entries))
            lead.registry.export(config.run_dir / "registry.json")
        finally:
            lead.registry.close()
            lead.catalog.close()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        print(f"curation failed for {job.stem}: {exc}", file=sys.stderr, flush=True)
        job.replace(job.with_suffix(".failed"))
    else:
        job.unlink()


def main() -> None:
    config = Config.from_env()
    shared = os.environ.get("ORCH_CURATION_DIR")
    if shared:
        directory = Path(shared)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        while True:
            for job in sorted(directory.glob("*.pending"), key=lambda path: path.stat().st_mtime):
                process(config, job)
            time.sleep(0.5)
    else:
        lock = RunLock(config.workspace / "runs" / "curation.lock")
        deadline = time.monotonic() + config.wallclock_budget_s
        while True:
            try:
                lock.acquire()
                break
            except RuntimeError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        try:
            process(config, config.run_dir / f"{config.run_id}.pending")
        finally:
            lock.release()


if __name__ == "__main__":
    main()
