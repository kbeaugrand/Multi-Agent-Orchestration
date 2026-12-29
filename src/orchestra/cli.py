"""Command line interface: ``python -m orchestra <command>``."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from pathlib import Path

from . import __version__
from .config import Config, ConfigError
from .demo import audit
from .sandbox import PathEscape, QuotaExceeded, Sandbox

DEMO_TASK = (
    "Audit the Python modules of data/sample_repo against the six static rules R001-R006 "
    "and produce, per module, one finding per defect with evidence, then one merged report "
    "ranked by severity."
)


def _cmd_run(args: argparse.Namespace) -> int:
    from .agents.lead import Lead

    config = Config.from_env()
    lead = Lead(config, args.task or DEMO_TASK)
    result = lead.execute()
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "accepted" else 1


def _cmd_report(args: argparse.Namespace) -> int:
    config = Config.from_env()
    path = config.workspace / "runs" / args.run_id / "report.md"
    if not path.is_file():
        print(f"no report for run {args.run_id}", file=sys.stderr)
        return 1
    print(path.read_text(encoding="utf-8"))
    return 0


def _cmd_skills(args: argparse.Namespace) -> int:
    from .skills.store import SkillStore

    config = Config.from_env()
    store = SkillStore(config.workspace / "skills")
    names = store.list()
    if not names:
        print("no skill yet: run the demo first")
        return 0
    for name in names:
        meta = store.validate_markdown((store.root / name / "SKILL.md").read_text(encoding="utf-8"))
        print(f"{name}\n  {meta.get('description', '')}")
    rejected = store.root / "_rejected"
    if rejected.is_dir():
        print("\nrejected:")
        for reason in sorted(rejected.glob("*.reason.txt")):
            print(f"  {reason.stem.replace('.reason', '')}: {reason.read_text(encoding='utf-8').strip()}")
    return 0


def _check(name: str, ok: bool, detail: str) -> bool:
    print(f"{'PASS' if ok else 'FAIL'}  {name}: {detail}")
    return ok


def _cmd_isolation(args: argparse.Namespace) -> int:
    """Prove, from inside the process, that the sandbox holds."""
    config = Config.from_env()
    sandbox = Sandbox(config.workspace, config.inputs, config.write_quota_mb * 1024 * 1024)
    ok = True

    for bad in ("../etc/passwd", "/etc/passwd", "runs/../../etc/passwd", "a/../../b"):
        try:
            sandbox.wpath(bad)
            ok = _check(f"reject {bad!r}", False, "path was accepted") and ok
        except PathEscape as exc:
            ok = _check(f"reject {bad!r}", True, str(exc)) and ok

    link = config.workspace / "runs" / ".escape"
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to("/etc")
    try:
        sandbox.wpath("runs/.escape/passwd")
        ok = _check("reject symlink escape", False, "symlink was followed") and ok
    except PathEscape as exc:
        ok = _check("reject symlink escape", True, str(exc)) and ok
    finally:
        link.unlink(missing_ok=True)

    tight = Sandbox(config.workspace, config.inputs, 8)
    try:
        tight.write_text("runs/.quota-test", "x" * 64)
        ok = _check("enforce write quota", False, "quota was not enforced") and ok
    except QuotaExceeded as exc:
        ok = _check("enforce write quota", True, str(exc)) and ok

    in_container = Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    if args.container and not in_container:
        ok = _check("container detected", False, "not running inside a container") and ok

    if in_container or args.container:
        try:
            Path("/orchestra-write-test").write_text("x")
            ok = _check("root filesystem read-only", False, "root filesystem is writable") and ok
        except OSError:
            ok = _check("root filesystem read-only", True, "write to / refused")
        try:
            with socket.create_connection(("1.1.1.1", 443), timeout=2):
                ok = _check("no network egress", False, "an outbound connection succeeded") and ok
        except OSError:
            ok = _check("no network egress", True, "outbound connection refused")
        ok = _check("non-root uid", os.geteuid() != 0, f"uid={os.geteuid()}") and ok
    else:
        print("SKIP  container-only checks (root filesystem, network, uid): not inside a container")

    rules = audit.RULES
    ok = _check("rules loaded", len(rules) == 6, f"{len(rules)} rules") and ok
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestra", description="Multi-agent orchestration demo")
    parser.add_argument("--version", action="version", version=f"orchestra {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="plan and execute the demo task")
    run.add_argument("--task", default=None, help="task description (defaults to the demo task)")
    run.set_defaults(func=_cmd_run)

    report = sub.add_parser("report", help="print the report of a finished run")
    report.add_argument("--run-id", required=True)
    report.set_defaults(func=_cmd_report)

    skills = sub.add_parser("skills", help="list generated skills and rejected candidates")
    skills.set_defaults(func=_cmd_skills)

    isolation = sub.add_parser("isolation-check", help="assert the sandbox and container guarantees")
    isolation.add_argument("--container", action="store_true", help="require container-only checks to pass")
    isolation.set_defaults(func=_cmd_isolation)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
