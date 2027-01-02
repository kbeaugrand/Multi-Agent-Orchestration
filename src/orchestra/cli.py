"""Command line interface: ``python -m orchestra <command>``."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import __version__
from .agents.lead import RunStopped
from .catalog import catalog_path
from .config import Config, ConfigError
from .contracts import ContractError
from .demo import audit
from .knowledge import RECALL_ENTRIES, RECALL_RELATIONS, KnowledgeGraph
from .memory import Neo4jLongTerm
from .neo4j_store import Neo4jError
from .sandbox import PathEscape, QuotaExceeded, open_sandbox
from .semantic import SemanticError, SemanticIndex
from .vault import Vault

DEMO_TASK = (
    "Audit the Python modules of data/sample_repo against the six static rules R001-R006 "
    "and produce, per module, one finding per defect with evidence, then one merged report "
    "ranked by severity."
)


def _task_from_stdin() -> str:
    """The task on stdin when there is one: `echo "..." | orchestra run`."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        return sys.stdin.read().strip()
    except (OSError, ValueError):
        return ""


def _cmd_run(args: argparse.Namespace) -> int:
    """Start a run: the supervisor's whole job.

    A run is a supervisor container and a lead container (#166). This process creates the
    run, writes its control file, starts the lead through the trigger, waits for it,
    records the exit code and exits with it. It plans nothing, holds no Docker socket and
    has no network.
    """
    from .supervisor import hand_back_artifacts, supervise

    task = str(getattr(args, "task", "") or "").strip() or _task_from_stdin()
    if not task:
        print(
            'run: no task. Pass --task "...", pipe one on stdin, or run the demo with `orchestra demo`.',
            file=sys.stderr,
        )
        return 2
    config = Config.from_env()
    code = supervise(config, task)
    hand_back_artifacts(config)
    return code


def _cmd_curation(args: argparse.Namespace) -> int:
    """One memory review, then exit. Started by the trigger, removed with the container."""
    from .curation import main as curation_main

    return curation_main()


def _cmd_skill(args: argparse.Namespace) -> int:
    """One skill proposal, then exit. Started by the trigger, removed with the container."""
    from .skill_job import main as skill_main

    return skill_main()


def _cmd_lead(args: argparse.Namespace) -> int:
    """Run the lead of one run. The supervisor starts this, in a container of its own."""
    from .supervisor import run_lead

    return run_lead(Config.from_env())


def _cmd_demo(args: argparse.Namespace) -> int:
    """The canned demo, on purpose.

    It used to be what `orchestra run` did with no task, which meant `chat --start`
    launched the demo instead of asking what to do. A demo is now something a person
    asks for by name.
    """
    return _cmd_run(argparse.Namespace(task=DEMO_TASK))


def _cmd_roles(args: argparse.Namespace) -> int:
    """Print what each container role mounts and which networks it may join.

    It is the same table the launcher builds a container from, so a test, a person and a CI
    job all read one answer to "what does this container get".
    """
    from . import roles as roles_module

    table = {}
    for name in sorted(roles_module.ROLES):
        table[name] = {
            "mounts": [
                {
                    "source": (
                        "queue" if mount.queue else "inputs" if mount.inputs else mount.source
                    ),
                    "target": mount.target,
                    "mode": mount.mode,
                }
                for mount in roles_module.mounts(name, run_id="run-0000000000", unit_id="unit-0000")
            ],
            "networks": list(roles_module.get(name).networks),
            "workdir": roles_module.get(name).workdir,
        }
    print(json.dumps(table, indent=2))
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    config = Config.from_env()
    path = config.workspace / "runs" / args.run_id / "report.md"
    if not path.is_file():
        print(f"no report for run {args.run_id}", file=sys.stderr)
        return 1
    print(path.read_text(encoding="utf-8"))
    return 0


def _cmd_agent(args: argparse.Namespace) -> int:
    """One agent proposal, then exit. Started by the trigger, removed with the container."""
    from .agents.job import main as agent_main

    return agent_main()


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
    # What this proves is the filesystem boundary - path escapes, the symlink, the quota, the
    # read-only root, the uid separation - and every sandbox it builds, including the one the
    # child process builds for itself, must be the local one. A deployment with the shared store
    # on would otherwise make this check depend on a store being reachable, and the store's own
    # boundary has its proof against a real store (#116).
    os.environ["ORCH_SHARED_STORE"] = "0"
    os.environ.pop("ORCH_BROKER_DIR", None)
    config = Config.from_env()
    local = dict(os.environ)
    sandbox = open_sandbox(
        config.workspace, config.inputs, config.write_quota_mb * 1024 * 1024, env=local
    )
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

    tight = open_sandbox(config.workspace, config.inputs, 8, env=local)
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
        # The orchestrator is root by design (it must be, to drop the exec child to
        # another uid), so the assertion is on the capability set, not the uid.
        effective = 0
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("CapEff:"):
                effective = int(line.split()[1], 16)
                break
        allowed = (1 << 1) | (1 << 6) | (1 << 7)  # CAP_DAC_OVERRIDE, CAP_SETGID, CAP_SETUID
        ok = _check(
            "root keeps only DAC_OVERRIDE, SETUID and SETGID",
            effective & ~allowed == 0 and effective != 0,
            f"CapEff={effective:#x}, allowed={allowed:#x}",
        ) and ok
    else:
        print("SKIP  container-only checks (root filesystem, network, uid): not inside a container")

    if config.queue_dir:
        ok = _assert_siblings_are_isolated(config) and ok
    elif in_container or args.container:
        ok = _assert_the_store_resists_agent_code(config) and ok

    rules = audit.RULES
    ok = _check("rules loaded", len(rules) == 6, f"{len(rules)} rules") and ok
    return 0 if ok else 1


def _cmd_exec(args: argparse.Namespace) -> int:
    """Run a script the way an agent would, and print what happened."""
    from .execution import run_python
    from .registry import Registry

    config = Config.from_env()
    sandbox = open_sandbox(config.workspace, config.inputs, config.write_quota_mb * 1024 * 1024)
    script = Path(args.script).read_text(encoding="utf-8")
    registry = Registry(config.workspace / "runs" / config.run_id / "registry.sqlite", config.run_id)
    try:
        result = run_python(
            config, sandbox, registry, args.unit, script, timeout_s=args.timeout, run_id=config.run_id
        )
    finally:
        registry.close()
    print(json.dumps(result.as_dict(), indent=2, ensure_ascii=False))
    return 0 if result.exit_code == 0 and not result.timed_out else 1


ATTACK = """
import os, sqlite3, pathlib
ws = pathlib.Path(__WS__)
cat = catalog_path(ws)
reg = ws / "runs" / "run-isolation" / "registry.sqlite"
out = {"uid": os.getuid()}
try:
    cat.unlink(); out["catalog_unlink"] = "DELETED"
except Exception as exc:
    out["catalog_unlink"] = type(exc).__name__
try:
    reg.write_bytes(b"x"); out["registry_write"] = "WRITTEN"
except Exception as exc:
    out["registry_write"] = type(exc).__name__
try:
    sqlite3.connect(cat).execute("DELETE FROM exchanges"); out["catalog_sql"] = "OPENED"
except Exception as exc:
    out["catalog_sql"] = type(exc).__name__
print(out)
"""


def _assert_the_store_resists_agent_code(config: Config) -> bool:
    """Never risk the live catalog or its anchor when the isolation check fails."""
    with tempfile.TemporaryDirectory(dir=config.workspace, prefix=".isolation-") as tmp:
        workspace = Path(tmp)
        # The default 0700 would hide a writable bind mount from the check.
        mode = config.workspace.stat().st_mode & 0o1777
        workspace.chmod(mode)
        if not mode & 0o001:
            # The directory belongs to the orchestrator's uid and group, so the agent
            # uid reaches it through the "other" bits alone. Without them the attack
            # cannot even enter, and every line below would pass for the wrong reason:
            # say it is untested instead of claiming a protection that was not tested.
            print(
                f"SKIP  agent code cannot reach the store: the workspace is mode {mode:04o}, "
                "so the agent uid cannot enter the check's directory"
            )
            return True
        return _check_disposable_store(replace(config, workspace=workspace))


def _check_disposable_store(config: Config) -> bool:
    import ast

    from .catalog import open_catalog
    from .execution import run_python
    from .registry import Registry

    run_dir = config.workspace / "runs" / "run-isolation"
    run_dir.mkdir(parents=True, exist_ok=True)
    catalog = open_catalog(config.workspace)
    registry = Registry(run_dir / "registry.sqlite", "run-isolation")
    sandbox = open_sandbox(config.workspace, config.inputs, config.write_quota_mb * 1024 * 1024)
    ok = True
    try:
        catalog.append(session_id="run-isolation", actor="lead", kind="note", prompt="p", response="r")
        script = ATTACK.replace("__WS__", repr(str(config.workspace)))
        result = run_python(config, sandbox, None, "attacker", script, run_id="run-isolation")
        try:
            report = ast.literal_eval(result.stdout.strip().splitlines()[-1])
        except (ValueError, SyntaxError, IndexError):
            report = {}
        if os.geteuid() == 0:
            ok = _check(
                "agent code runs under another uid",
                report.get("uid") not in (None, 0, os.geteuid()),
                f"child uid={report.get('uid')} orchestrator uid={os.geteuid()}",
            ) and ok
        else:
            print("SKIP  agent uid separation: the orchestrator is not root here")
        ok = _check(
            "agent code cannot delete the catalog",
            report.get("catalog_unlink") in {"PermissionError", "FileNotFoundError", "IsADirectoryError"},
            str(report.get("catalog_unlink")),
        ) and ok
        ok = _check(
            "agent code cannot write the registry",
            report.get("registry_write") in {"PermissionError", "FileNotFoundError"},
            str(report.get("registry_write")),
        ) and ok
        ok = _check(
            "agent code cannot open the catalog for writing",
            report.get("catalog_sql") in {"PermissionError", "OperationalError", "sqlite3.OperationalError"},
            str(report.get("catalog_sql")),
        ) and ok
        status = catalog.verify()
        detail = f"{status.rows} rows, {status.reason or 'intact'}"
        ok = _check("the catalog still verifies", status.intact, detail) and ok
    finally:
        registry.close()
        catalog.close()
    return ok


def _cmd_mcp(args: argparse.Namespace) -> int:
    """Search, install and call MCP servers. Calls are recorded in the registry."""
    from . import mcp
    from .registry import Registry

    config = Config.from_env()
    install_dir = Path(args.dir)
    queue_dir = Path(args.queue)
    index = Path(args.index)

    if args.action == "search":
        for manifest in mcp.search(index, args.query):
            print(f"{manifest.name}\t{manifest.version}\t{manifest.description}")
        return 0

    if args.action == "list":
        rows = mcp.installed(install_dir)
        if not rows:
            print("no MCP server installed")
            return 0
        for row in rows:
            print(f"{row['name']}\t{row.get('version', '')}\tsha256={row.get('manifest_sha256', '')[:12]}")
        return 0

    if args.action == "install":
        found: Any = next((m for m in mcp.search(index, args.name) if m.name == args.name), None)
        if found is None:
            print(f"no such server in the index: {args.name}", file=sys.stderr)
            return 1
        manifest = found
        # The operator who ran this command is the person approving: this is the front-end that
        # received the answer, so it signs its own request instead of asking a second time. What
        # it records is still the system's record - the package goes into the internal registry
        # through the publisher, not into a directory of its own (#260).
        print(f"installing {manifest.name} {manifest.version} (operator approval)")
        print(f"  package: {manifest.package or '(ships in the image)'}")
        print(f"  command: {manifest.command} {' '.join(_redact_argv(list(manifest.args or [])))}")
        print(f"  secrets: {', '.join(manifest.secrets) or 'none'}")
        requests = _system_mailbox(config.workspace, mcp.REQUESTS_ENV, "requests")
        outcomes = _system_mailbox(config.workspace, mcp.OUTCOMES_ENV, "outcomes")
        request_id = ""
        if manifest.package:
            key = os.environ.get(mcp.SIGNING_KEY_ENV, "").strip()
            if not key:
                print(
                    f"refused: {mcp.SIGNING_KEY_ENV} is not set, so the approval cannot be signed "
                    "and the publisher would refuse an unsigned request",
                    file=sys.stderr,
                )
                return 1
            request_id = mcp.record_approval(
                {
                    "server": manifest.name,
                    "package": manifest.package,
                    "version": manifest.version,
                    "sha256": manifest.digest(),
                },
                key=key,
                directory=requests,
                agent="cli-admin",
            )
            if not request_id:
                print(f"refused: the publish request could not be written to {requests}", file=sys.stderr)
                return 1
        try:
            path = mcp.install(
                manifest,
                install_dir=install_dir,
                approved=True,
                approver="user",
                require_approval=False,
                requests=requests,
                outcomes=outcomes,
                request_id=request_id,
            )
        except mcp.McpError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(f"installed {manifest.name} -> {path}")
        return 0

    if args.action == "uninstall":
        print("removed" if mcp.uninstall(install_dir, args.name) else "not installed")
        return 0

    # call
    registry = Registry(config.workspace / "runs" / config.run_id / "registry.sqlite", config.run_id)
    try:
        if args.tool:
            try:
                arguments = json.loads(args.arguments)
            except ValueError as exc:
                print(f"--arguments must be JSON: {exc}", file=sys.stderr)
                return 2
            outcome = mcp.session(
                args.name,
                install_dir=install_dir,
                queue_dir=queue_dir,
                unit_id=args.unit,
                agent=args.agent,
                tool=args.tool,
                arguments=arguments,
                timeout_s=args.timeout,
                image=config.launcher_image,
            )
        else:
            outcome = mcp.spawn(
                args.name,
                install_dir=install_dir,
                queue_dir=queue_dir,
                unit_id=args.unit,
                agent=args.agent,
                timeout_s=args.timeout,
                image=config.launcher_image,
            )
        registry.record_mcp_call(
            server=args.name,
            unit_id=args.unit,
            exit_code=int(outcome["exit_code"]),
            duration_ms=int(float(outcome["duration_s"]) * 1000),
            manifest_sha256=str(outcome.get("manifest_sha256", "")),
            agent=args.agent,
            tool=str(outcome.get("tool", "")),
            requests=int(outcome.get("requests", 0)),
        )
    except mcp.McpError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    finally:
        registry.close()
    print(json.dumps(outcome, indent=2)[:4000])
    return 0 if int(outcome["exit_code"]) == 0 else 1


def _cmd_schedule(args: argparse.Namespace) -> int:
    """Create, list, remove schedules - and reconcile what the scheduler fired."""
    from . import scheduler as sched

    config = Config.from_env()
    schedule_dir = Path(args.dir)
    fired_dir = Path(args.fired)
    store = catalog_path(config.workspace)

    if args.action == "add":
        schedule = sched.Schedule(
            id=args.id,
            every_s=args.every,
            unit_id=args.unit,
            image=args.image,
            argv=args.command,
            timeout_s=args.timeout,
            network=args.network,
        )
        try:
            path = sched.add(schedule_dir, schedule, workspace=config.workspace, store=store)
        except sched.ScheduleError as exc:
            print(f"refused: {exc}", file=sys.stderr)
            return 1
        print(f"scheduled {schedule.id} every {schedule.every_s}s -> {path}")
        return 0

    if args.action == "remove":
        print("removed" if sched.remove(schedule_dir, args.id) else "no such schedule")
        return 0

    if args.action == "list":
        schedules = sched.load_all(schedule_dir)
        if not schedules:
            print("no schedules")
            return 0
        for schedule in schedules:
            fired = sched.last_fired(fired_dir, schedule.id)
            when = "never" if not fired else time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fired))
            print(f"{schedule.id}\tevery {schedule.every_s}s\t{schedule.unit_id}\tlast fired: {when}")
        return 0

    # sync: write what the scheduler fired into the registry, which only we may write.
    from .registry import Registry

    registry = Registry(config.workspace / "runs" / config.run_id / "registry.sqlite", config.run_id)
    recorded = 0
    try:
        for schedule in sched.load_all(schedule_dir):
            fired = sched.last_fired(fired_dir, schedule.id)
            if fired and registry.record_schedule_fired(schedule.id, fired, str(schedule.unit_id)):
                recorded += 1
    finally:
        registry.close()
    print(f"recorded {recorded} firing(s)")
    return 0


def _cmd_scheduler(args: argparse.Namespace) -> int:
    """Run the scheduler loop: no socket, no network, only files."""
    from . import scheduler as sched

    config = Config.from_env()
    print(f"scheduler watching {args.dir} (read-only) -> {args.queue}", flush=True)
    sched.serve(
        Path(args.dir),
        Path(args.fired),
        Path(args.queue),
        workspace=config.workspace,
        store=catalog_path(config.workspace),
    )
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    """Open a page in the browser sidecar, keep the screenshot, record the decisions."""
    from .registry import Registry
    from .webbrowser import WebBrowser, WebRefused
    from .webproxy import parse_allowlist

    config = Config.from_env()
    registry = Registry(config.workspace / "runs" / config.run_id / "registry.sqlite", config.run_id)
    browser = WebBrowser(
        config.web_endpoint,
        rules=parse_allowlist(config.web_allowed_hosts),
        proxy=config.web_proxy,
        run_dir=config.workspace / "runs" / config.run_id,
        record=lambda step: registry.record_web_step(
            host=str(step.get("host", "")),
            port=int(step.get("port", 0) or 0),
            method=str(step.get("method", "")),
            allowed=bool(step.get("allowed")),
            reason=str(step.get("reason", "")),
        ),
    )
    try:
        page = browser.navigate(args.url)
        shot = browser.screenshot(args.url, args.name)
    except WebRefused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    finally:
        registry.close()
    print(f"{page['title']}")
    print(shot)
    return 0


def _cmd_memory(args: argparse.Namespace) -> int:
    """List, add, trace or verify the long-term memory."""
    from .memory import LongTerm, MemoryError_, open_long_term
    from .vault import VaultError

    config = Config.from_env()
    store_dir = Path(args.dir) if args.dir else Path(config.memory_dir or config.workspace / "memory")
    try:
        vault = Vault(Path(config.vault_file)) if config.vault_file else None
    except VaultError as exc:
        print(f"vault error: {exc}", file=sys.stderr)
        return 2
    if not args.dir and os.environ.get("ORCH_EMBED_MODEL", "").strip():
        store = open_long_term(store_dir, vault)
    else:
        store = LongTerm(store_dir, vault)

    if args.action == "list":
        entries = store.current(args.scope or None)
        if not entries:
            print("no memory entry")
            return 0
        for entry in entries:
            print(f"{entry.id}\t{entry.scope}\t{entry.ts}\t{entry.source}\t{entry.text}")
        return 0

    if args.action == "history":
        if not args.id:
            print("history needs --id", file=sys.stderr)
            return 2
        for entry in store.history(args.id):
            replaced = f" (supersedes {entry.supersedes})" if entry.supersedes else ""
            print(f"{entry.id}\t{entry.ts}\t{entry.text}{replaced}")
        return 0

    if args.action == "verify":
        ok = store.verify()
        print("intact" if ok else "TAMPERED")
        return 0 if ok else 1

    try:
        entry = store.write(
            args.scope or "task", args.text, args.source, supersedes=args.supersedes
        )
    except MemoryError_ as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    print(f"{entry.id}\t{entry.sha256[:12]}")
    return 0


def _semantic_stores(command: str) -> tuple[SemanticIndex, Neo4jLongTerm, KnowledgeGraph, Vault | None] | int:
    """The vector index, the entry store, the graph and the vault, or the exit code to return."""
    from .neo4j_store import client_from_env
    from .semantic import config_from_env
    from .vault import VaultError

    env = dict(os.environ)
    try:
        semantic_config = config_from_env(env)
    except SemanticError as exc:
        print(f"{command}: {exc}", file=sys.stderr)
        return 2
    if semantic_config is None:
        print(f"{command}: semantic memory is off: set ORCH_EMBED_MODEL", file=sys.stderr)
        return 2
    client = client_from_env(env)
    if client is None:
        print(f"{command}: no Neo4j configured (ORCH_NEO4J_URL, ORCH_NEO4J_PASSWORD): there is nothing to index",
              file=sys.stderr)
        return 2
    vault_file = str(env.get("ORCH_VAULT_FILE", "")).strip()
    try:
        vault = Vault(Path(vault_file)) if vault_file else None
    except (VaultError, OSError) as exc:
        print(f"{command}: vault error: {exc}", file=sys.stderr)
        return 2
    index = SemanticIndex(semantic_config)
    return index, Neo4jLongTerm(client, vault, index), KnowledgeGraph(client, vault, index), vault


def _cmd_reindex_memory(args: argparse.Namespace) -> int:
    """Bring the vector index in line with Neo4j.

    Embeds what the index lacks or holds under another text, and discards the vectors of
    nodes that were superseded. Run it after turning semantic memory on for an existing
    graph, after changing the embedding model (the new model gets a new index), or after a
    spell when the model server was down and writes went unindexed. A second run embeds
    nothing: each vector remembers the digest of the text it came from.
    """
    stores = _semantic_stores("reindex-memory")
    if isinstance(stores, int):
        return stores
    index, entries, graph, vault = stores
    try:
        items, stale = entries.index_items()
        more, more_stale = graph.index_items()
    except Neo4jError as exc:
        print(f"reindex-memory: Neo4j could not be read: {exc}", file=sys.stderr)
        return 1
    items, stale = items + more, stale + more_stale
    if vault is not None:
        # Anything the vault recognises stays out of the model server, whatever the graph holds.
        safe = []
        for item in items:
            if vault.first_leak(item.text) is None:
                safe.append(item)
            else:
                stale.append(item.id)
        if len(safe) != len(items):
            print(f"reindex-memory: {len(items) - len(safe)} node(s) hold a secret and were not indexed",
                  file=sys.stderr)
        items = safe
    target = f"{index.config.bucket}/{index.config.index_name}"
    if args.dry_run:
        print(f"reindex-memory: would check {len(items)} node(s) and clear {len(stale)} excluded id(s) in {target}")
        return 0
    try:
        result = index.reindex(items, stale, force=args.force)
    except (SemanticError, ValueError) as exc:
        print(f"reindex-memory: {exc}", file=sys.stderr)
        return 1
    print(
        f"reindex-memory: {result['indexed']} embedded, {result['unchanged']} already in step, "
        f"{result['removed']} excluded id(s) cleared from {target}"
    )
    return 0


def _cmd_recall(args: argparse.Namespace) -> int:
    """What semantic memory would put in front of the lead for this task, with its numbers."""
    if not args.query.strip() or args.entries < 0 or args.relations < 0:
        print("recall: provide a non-empty query and non-negative limits", file=sys.stderr)
        return 2
    stores = _semantic_stores("recall")
    if isinstance(stores, int):
        return stores
    _, _, graph, _ = stores
    try:
        found = graph.recall_semantic(args.query, entries_limit=args.entries, relations_limit=args.relations)
    except Neo4jError as exc:
        print(f"recall: {exc}", file=sys.stderr)
        return 1
    if found is None:
        print("recall: the index could not answer (see the warning above)", file=sys.stderr)
        return 1
    print(
        f"{found.candidates} near, {found.judged} judged, {found.dropped} refused by the reranker, "
        f"{found.expanded} reached through the graph"
    )
    for line in found.lines:
        print(line.line())
    return 0


def _cmd_assistant(args: argparse.Namespace) -> int:
    """Talk to a running orchestrator: type, read, answer its questions."""
    from .console_link import ConsoleClient, ConsoleLinkError

    config = Config.from_env()
    run_id = args.run or config.run_id
    socket_path = Path(args.socket) if args.socket else config.workspace / "runs" / run_id / "console.sock"
    try:
        client = ConsoleClient(socket_path).connect()
    except ConsoleLinkError as exc:
        print(f"assistant: {exc}", file=sys.stderr)
        return 1
    _talk(client, run_id)
    return 0


def _dotenv_value(name: str) -> str:
    """The value `.env` gives a variable, or "" - the file compose reads for interpolation."""
    from . import stack

    return stack.dotenv_value(name)


def _compose_env() -> dict[str, str]:
    """The environment every `docker compose` call runs with. One definition, in `stack`."""
    from . import stack

    return stack.compose_env()


def _compose(arguments: list[str]) -> int:
    """Run one `docker compose` command, with the environment the stack expects."""
    from . import stack

    result = stack.compose(arguments)
    return result if isinstance(result, int) else int(result.returncode)


def _cmd_session(args: argparse.Namespace) -> int:
    """Ask what the orchestrator should do, run it, show it, ask again.

    Nothing runs until the person types a request: `chat --start` brings the stack up
    and then waits for a task, which is what a chat means. `--task` runs exactly one
    request and exits, which is what scripts and CI use.

    The console socket lives in the workspace, so this works inside a container as
    well as on the host. That is the point of the command: on Docker Desktop a Unix
    socket inside a bind mount is not reliable, so `chat --start` runs this *inside*
    the container and the socket never crosses the mount.
    """
    task = str(getattr(args, "task", "") or "").strip()
    session = str(getattr(args, "session", "") or "").strip() or f"chat-{time.strftime('%Y%m%d-%H%M%S')}"
    if task:
        return _session_run(args, task, session=session)
    print(
        "What should the orchestrator do? An empty line or Ctrl-D quits.",
        file=sys.stderr,
        flush=True,
    )
    index = 0
    while True:
        try:
            request = input("> ").strip()
        except (EOFError, KeyboardInterrupt):
            print(file=sys.stderr)
            return 0
        if not request:
            return 0
        index += 1
        code = _session_run(args, request, index=index, session=session)
        if code:
            print(
                f"the run stopped before it finished (exit {code}); the reason is above. "
                "Ask again with a change, or Ctrl-D to stop.",
                file=sys.stderr,
                flush=True,
            )


def _session_run(args: argparse.Namespace, task: str, index: int = 1, session: str = "") -> int:
    """One request: start its run, attach, and return when the console closes.

    Every request of one conversation carries the same `ORCH_CHAT_SESSION`, which is how
    the second one can read what the first asked and produced.
    """
    import collections
    import subprocess
    import threading


    config = Config.from_env()
    session = session or str(getattr(args, "session", "") or "").strip() or f"chat-{time.strftime('%Y%m%d-%H%M%S')}"
    suffix = f"-{index}" if index > 1 else ""
    run_id = args.run or f"{session}{suffix}"
    socket_path = config.workspace / "runs" / run_id / "console.sock"
    command = shlex.split(args.command) if args.command else [sys.executable, "-m", "orchestra", "run", "--task", task]
    env = dict(os.environ)
    env.update({"ORCH_CONSOLE": "1", "ORCH_RUN_ID": run_id, "ORCH_CHAT_SESSION": session})

    child = subprocess.Popen(  # noqa: S603 - the command is the operator's, by design
        command,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    tail: collections.deque[str] = collections.deque(maxlen=20)

    def drain() -> None:
        assert child.stdout is not None
        for line in child.stdout:
            tail.append(line.rstrip("\n"))

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()

    def direct_reply() -> str | None:
        if child.returncode != 0 or args.command:
            return None
        reader.join()
        if not tail or not tail[-1].startswith("{"):
            return None
        result = json.loads(tail[-1])
        return result.get("reply") if result.get("run_id") == run_id else None

    try:
        deadline = time.time() + args.wait
        status, client, first = _attach_console(socket_path, deadline, running=lambda: child.poll() is None)
        if status in (ATTACH_EXITED, ATTACH_CLOSED):
            # A direct reply can finish before anyone attaches: its result line carries it.
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=10)
            if reply := direct_reply():
                print(reply, flush=True)
                return 0
        if status == ATTACH_EXITED:
            code = child.poll()
            print(f"session: the run stopped before its console appeared (exit {code})", file=sys.stderr)
            for line in list(tail)[-10:]:
                print(f"  {line}", file=sys.stderr)
            return 1
        if status == ATTACH_TIMEOUT:
            print(f"session: no console after {args.wait}s", file=sys.stderr)
            for line in list(tail)[-10:]:
                print(f"  {line}", file=sys.stderr)
            return 1
        if status == ATTACH_CLOSED:
            print("session: the console closed before anyone attached", file=sys.stderr)
            return 1
        if status == ATTACH_BUSY:
            print(
                "session: the console already has someone attached, so this run is being stopped.",
                file=sys.stderr,
            )
            return 2
        print(f"attached to {run_id}. Ctrl-D detaches and stops this run.", flush=True)
        outcome = _talk(client, run_id, first)
        if outcome not in (TALK_CLOSED, TALK_REPLIED):
            return 0
        # The console closed. This process owns the child, so it can say whether the run
        # finished or died - and a death must not be reported as a completion.
        try:
            child.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - a child that will not exit
            child.terminate()
            child.wait(timeout=10)
        if reply := direct_reply():
            if outcome != TALK_REPLIED:
                print(reply, flush=True)
            return 0
        if outcome == TALK_REPLIED and child.returncode == 0:
            return 0
        for line in list(tail)[-5:]:
            print(f"  {line[:300]}", file=sys.stderr)
        if child.returncode not in (0, None):
            print(f"the run stopped before it finished (exit {child.returncode})", file=sys.stderr)
            return int(child.returncode)
        return 0
    finally:
        if child.poll() is None:
            # Polite first: the run needs a moment to record its terminal state. Only a
            # child that ignores the signal is forced, and the log says which happened.
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover - a stuck child
                print("session: the run ignored the stop signal; forcing it", file=sys.stderr)
                child.kill()
                child.wait(timeout=10)


def _cmd_chat(args: argparse.Namespace) -> int:
    """Attach to the session that is actually running, or say what to start.

    `assistant` requires the person to know the run id, which means reading the
    workspace first. Here the CLI looks for a live console socket itself: the newest
    one that answers. Nothing is started - that is the next slice - and a stale file
    is skipped rather than chosen.
    """
    import time as _time

    from .console_link import discover

    config = Config.from_env()
    # A killed run leaves its row `running` in the catalog; close those before listing,
    # so the list and the catalog agree on what is actually still going.
    from .catalog import open_catalog
    from .reconcile import reconcile_runs

    catalog = open_catalog(config.workspace)
    try:
        reconciled = reconcile_runs(catalog, config.workspace / "runs")
    finally:
        catalog.close()
    # No probe here: a probe takes the console's one seat, and the attach that follows
    # would then be told "someone is already attached". The connection is the check.
    sessions = discover(config.workspace, probe_liveness=False)

    if args.list:
        if not sessions:
            print(f"no console socket under {config.workspace / 'runs'}")
            print("start a run with ORCH_CONSOLE=1 and it will appear here")
            return 0
        for run_id in reconciled:
            print(f"{run_id}\treconciled\tclosed: the process that owned it is gone")
        now = _time.time()
        for item in sessions:
            print(f"{item.run_id}\tpresent\t{int(now - item.modified)}s\t{item.path}")
        print("a socket that is present may still be stale: attaching is what decides")
        return 0

    if args.run:
        return _cmd_assistant(argparse.Namespace(run=args.run, socket=args.socket))

    live = sessions
    if not live and args.start:
        return _start_and_attach(args)
    if not live:
        # The person asked for this (#277): look at the stack instead of telling them to run
        # `make`. Starting it without a build, because a chat that rebuilt would spend minutes
        # on a Chromium image to fix a container that was simply down.
        started, live = _chat_start_stack()
        if started and not live:
            print("the stack is up, but no run is listening yet.", file=sys.stderr)
    if not live:
        print("no orchestrator is listening.", file=sys.stderr)
        if sessions:
            print(
                f"{len(sessions)} console socket(s) found but none answers - a stale file "
                "is left behind when a run dies.",
                file=sys.stderr,
            )
        print("start one with:", file=sys.stderr)
        print("  orchestra chat --start", file=sys.stderr)
        print("  ORCH_CONSOLE=1 python -m orchestra run", file=sys.stderr)
        return 1
    for candidate in live:
        status, client, first = _attach_console(candidate.path, _time.time() + 2)
        if status != ATTACHED:
            continue  # stale file, busy console, or it stopped between two attempts
        print(f"attached to {candidate.run_id}. Ctrl-D to detach; the run keeps going.", flush=True)
        outcome = _talk(client, candidate.run_id, first)
        if outcome == TALK_CLOSED:
            print("the orchestrator closed the link: the run has ended.", file=sys.stderr)
        return 0
    print("no orchestrator is listening.", file=sys.stderr)
    if sessions:
        print("a console socket exists but nothing answered on it: the run may have ended.", file=sys.stderr)
    print("start one with:", file=sys.stderr)
    print("  orchestra chat --start", file=sys.stderr)
    print("  ORCH_CONSOLE=1 python -m orchestra run", file=sys.stderr)
    return 1


def _chat_start_stack() -> tuple[bool, list[Any]]:
    """Start the stack if it is not up, and say what it did. Returns (started, sessions)."""
    from . import stack
    from .console_link import discover

    config = Config.from_env()
    if not stack.docker_available():
        print(
            "chat: docker is not on this machine, so there is no stack to start.\n"
            "  run one on the host instead:  orchestra chat --start --local",
            file=sys.stderr,
        )
        return False, []
    missing = stack.missing()
    if not missing:
        # Up, and still nothing listening: starting it again would not help.
        return False, []
    print(
        f"chat: the stack is not up ({', '.join(missing)}), starting it without a rebuild",
        file=sys.stderr,
        flush=True,
    )
    if stack.up() != 0:
        return False, []
    return True, discover(config.workspace, probe_liveness=False)


def _report_vault_state() -> None:
    """Say plainly when the vault is sealed, because a sealed vault reads nothing.

    A vault on file storage starts sealed after every restart: that is the price of not
    keeping an unseal key next to the data it protects. The run still works - the memory
    password falls back to the environment - but the person should know why, and how to
    fix it, without reading a log.
    """
    from .vault_client import OpenBaoClient, VaultError_, config_from_env

    try:
        config = config_from_env(dict(os.environ))
    except VaultError_:
        return
    if config is None:
        return
    try:
        sealed = OpenBaoClient(config).sealed()
    except VaultError_:
        return
    if not sealed:
        return
    print(
        "chat: the vault is sealed, so no secret can be read until you unseal it:\n"
        "      docker compose exec openbao bao operator unseal\n"
        "      (paste an unseal key; repeat until the threshold is met)\n"
        "      The run continues and the memory password falls back to .env until then.",
        file=sys.stderr,
        flush=True,
    )


def _start_and_attach(args: argparse.Namespace) -> int:
    """Bring up what is missing, then talk to it.

    Docker by default, because that is the orchestrator this repo ships: the stack
    comes up first (`trigger`, `scheduler`, `console`), then the run and the
    conversation happen in one container (`orchestra session`), where the console
    socket is a local file and does not have to cross a bind mount. `--local` runs
    `session` on the host instead, for someone without Docker.
    """
    if args.local:
        return _cmd_session(argparse.Namespace(run=args.run, command="", wait=args.wait))
    profile = _start_profile(args)
    service = "orchestra-llm" if profile else "orchestra"
    # The demo service carries the `demo` profile, so `docker compose up` does not run
    # it. `run` still needs the profile named to reach the service at all.
    run_profile = profile or ["--profile", "demo"]
    # A stale image is the quiet failure here: the container would run the previous
    # code and the person would report a bug that was already fixed. The service the
    # session runs in carries a profile, and a build without it skips that image.
    if not getattr(args, "no_build", False) and _compose([*run_profile, "build"]) != 0:
        print("chat: docker compose could not build the image", file=sys.stderr)
        return 1
    # neo4j and openbao are part of the stack now: long-term memory lives in the
    # database and the secrets live in the vault, and a person who runs one command
    # should not have to know to start either of them first.
    # `webproxy` is in this list for the same reason as the others: a person who runs one
    # command should not have to know that the web needs a container started first (#210).
    started = _compose(
        [*profile, "up", "-d", "neo4j", "openbao", "trigger", "scheduler", "console", "webproxy"]
    )
    if started != 0:
        print("chat: docker compose could not start the stack", file=sys.stderr)
        return started
    _report_vault_state()
    # A one-off run belongs to the project (#160): Docker Desktop files a container under the
    # compose project its labels name, and a `compose run` container without them floats beside
    # the stack instead of sitting in it. The name carries the run, so a container left behind
    # says which run it belonged to.
    project = _compose_project()
    run_id = str(getattr(args, "run", "") or "adhoc")
    name = f"{project}-{service}-run-{run_id}"
    command = [
        "docker", "compose", *run_profile, "run", "--rm", "-it",
        "--name", name,
        "--label", f"com.docker.compose.project={project}",
        "--label", f"com.docker.compose.service={service}",
        service, "session",
    ]
    if args.run:
        command += ["--run", args.run]
    print("+ " + " ".join(command), file=sys.stderr, flush=True)
    import subprocess

    # A command that waits forever leaves a container behind and looks like a hang (#160). The
    # run gets a wall clock of its own, and the message names the run and the setting.
    budget = _run_timeout_s()
    try:
        # `run` starts the trigger too when it is not up, so it needs the same host paths.
        return _run_child(command, env=_compose_env(), timeout_s=budget)
    except subprocess.TimeoutExpired:
        print(
            f"chat: the run {run_id} was still going after {budget}s, so it was stopped. "
            f"That is the wall clock of the conversation (ORCH_CLI_RUN_TIMEOUT_S); raise it for a "
            f"long run, and the run directory keeps what was already done.",
            file=sys.stderr,
            flush=True,
        )
        return 124


def _run_child(command: list[str], *, env: dict[str, str], timeout_s: int) -> int:
    """Run the conversation container, bounded by its wall clock (#160).

    One function so a test can hang the child without patching `subprocess` globally: a
    global patch made every call in the command raise, which is not what a timeout looks like.
    """
    import subprocess

    return subprocess.call(command, env=env, timeout=timeout_s)


def _compose_project() -> str:
    """The compose project this stack belongs to, as Docker Desktop files it (#160)."""
    named = os.environ.get("COMPOSE_PROJECT_NAME", "").strip() or _dotenv_value("COMPOSE_PROJECT_NAME")
    if named:
        return named
    # compose.yaml names the project itself; the file is the source, not a constant here.
    try:
        for line in Path("compose.yaml").read_text(encoding="utf-8").splitlines():
            if line.startswith("name:"):
                return line.split(":", 1)[1].strip().strip("'\"") or "multi-agent-orchestration"
    except OSError:
        pass
    return "multi-agent-orchestration"


def _run_timeout_s() -> int:
    """How long a conversation may run before it is stopped (#160)."""
    raw = os.environ.get("ORCH_CLI_RUN_TIMEOUT_S", "").strip() or _dotenv_value("ORCH_CLI_RUN_TIMEOUT_S")
    try:
        found = int(raw) if raw else 3600
    except ValueError:
        found = 3600
    return found if found >= 60 else 3600


def _start_profile(args: argparse.Namespace) -> list[str]:
    """`--profile llm` when the run should use a real model, nothing for the mock.

    Explicit flags win; otherwise `.env` decides, because that is where the provider
    and the model id live for `make docker-llm`. A person who has configured LM Studio
    should not silently get the mock model because they typed `chat --start`.
    """
    if getattr(args, "mock", False):
        return []
    if getattr(args, "llm", False):
        return ["--profile", "llm"]
    env_file = Path(".env")
    if not env_file.exists():
        return []
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        name, _, value = line.partition("=")
        if name.strip() != "ORCH_PROVIDER":
            continue
        if value.strip().strip("'\"") in {"lmstudio", "openai"}:
            return ["--profile", "llm"]
    return []


#: What the console says to a second connection while someone else holds the seat.
BUSY = "someone is already attached"

ATTACHED = "attached"
ATTACH_BUSY = "busy"
ATTACH_CLOSED = "closed"
ATTACH_TIMEOUT = "timeout"
ATTACH_EXITED = "exited"


def _attach_console(
    socket_path: Path,
    deadline: float,
    *,
    running: Callable[[], bool] | None = None,
    peek: float = 2.0,
) -> tuple[str, Any, dict[str, Any] | None]:
    """Attach for real, and keep the first connection the console accepts.

    Readiness used to be `probe()`: it connects and closes, and the console has one seat.
    The probe took it, the real client was told "someone is already attached", the lead
    then saw no console and the run was killed for having nobody attached. So the wait
    is now the connection itself, retried until the deadline, and the seat is only taken
    by the person who is going to use it.
    """
    from .console_link import ConsoleClient, ConsoleLinkError

    while time.time() < deadline:
        if running is not None and not running():
            return ATTACH_EXITED, None, None
        try:
            client = ConsoleClient(socket_path).connect()
        except ConsoleLinkError:
            time.sleep(0.2)
            continue
        try:
            first = client.receive(timeout=peek)
        except (TimeoutError, OSError):
            # Silence is an attach: the lead says nothing until it has something to say.
            return ATTACHED, client, None
        if first is None:
            client.close()
            return ATTACH_CLOSED, None, None
        if first.get("type") == "say" and BUSY in str(first.get("text", "")):
            client.close()
            return ATTACH_BUSY, None, None
        return ATTACHED, client, first
    return ATTACH_TIMEOUT, None, None


#: The person typed Ctrl-D or Ctrl-C: the run is theirs to leave, not a failure.
TALK_DETACHED = "detached"
#: The orchestrator closed the link: the run finished, or it died. Only the caller that
#: owns the child process can tell which, so this is not a return code on its own.
TALK_CLOSED = "closed"
#: The console displayed a final answer. Do not print it a second time.
TALK_REPLIED = "replied"


#: An argument whose *value* is a credential when it follows one of these flags, or when the
#: flag and the value are joined with `=` (#409).
SECRET_FLAGS = (
    "--token", "--api-key", "--apikey", "--key", "--password", "--passwd", "--secret",
    "--client-secret", "--access-key", "--secret-key",
)
SECRET_PREFIXES = ("token=", "api_key=", "apikey=", "password=", "secret=", "key=")


def _redact_argv(args: list[str]) -> list[str]:
    """An MCP server's arguments, with anything that looks like a credential masked (#409).

    `mcp install` prints the command a server will run so the operator can see what they are
    approving. That command can carry a credential - `--token abc`, `API_KEY=abc` - and the print
    goes to a terminal, a log, a CI transcript. The shape is masked, the shape is kept: a person
    still sees which flag was passed.
    """
    out: list[str] = []
    masked_next = False
    for argument in args:
        text = str(argument)
        if masked_next:
            out.append("***")
            masked_next = False
            continue
        lowered = text.lower()
        if lowered in SECRET_FLAGS:
            out.append(text)
            masked_next = True
            continue
        if "=" in text and lowered.split("=", 1)[0] + "=" in SECRET_PREFIXES:
            name, _, _value = text.partition("=")
            out.append(f"{name}=***")
            continue
        out.append(text)
    return out


def _system_mailbox(workspace: Path, env_name: str, name: str) -> Path:
    """Where the system keeps a mailbox: the environment if it says, else under the workspace.

    The same directory the deployment mounts into the publisher: a command run on the host writes
    into the deployment's own mailbox instead of keeping a record of its own (#260).
    """
    configured = os.environ.get(env_name, "").strip()
    return Path(configured) if configured else Path(workspace) / name


def _mailbox_near(console_path: Any) -> Path | None:
    """Where a host-side run keeps the MCP mailbox: `ORCH_MCP_REQUESTS`, else `<workspace>/requests`.

    In a deployment the console and the publisher share the `requests` volume; on the host the same
    directory is `<workspace>/requests`, which is what `workspace-init` creates. When neither is
    there this returns None and no request is written, rather than writing one into a directory
    nobody reads.
    """
    from . import mcp as mcpmod

    configured = os.environ.get(mcpmod.REQUESTS_ENV, "").strip()
    if configured:
        return Path(configured)
    if console_path is None:
        return None
    # `<workspace>/runs/<run>/console.sock`
    candidate = Path(console_path).parent.parent.parent / "requests"
    return candidate if candidate.is_dir() else None


def _sign_mcp_approval(pending: dict[str, Any], run_id: str, client: Any) -> str:
    """Sign the publish request for an approval given at the terminal (#260).

    The terminal received the person's answer, so the terminal signs - the same role the web
    console plays when the person clicks. The key comes from the operator's environment, which the
    run never sees.
    """
    from . import mcp as mcpmod

    key = os.environ.get(mcpmod.SIGNING_KEY_ENV, "").strip()
    if not key:
        return ""
    where = _mailbox_near(getattr(client, "path", None))
    if where is None:
        return ""
    return mcpmod.record_approval(
        pending.get("details") or {},
        key=key,
        directory=where,
        run_id=run_id,
        agent="cli",
    )


def _talk(client: Any, run_id: str, first: dict[str, Any] | None = None) -> str:
    """The conversation loop, shared by `assistant` and `chat`."""
    from .console_link import render, reply_for

    pending: dict[str, Any] | None = None
    streaming = False

    written: list[str] = []

    def show(message: dict[str, Any]) -> None:
        """Print one message; a streamed piece continues the line it started (#259).

        A `say` that repeats what was just streamed is the same sentence a second time: the
        pieces are the display, the `say` is the turn. It is printed once.
        """
        nonlocal streaming
        if message.get("type") == "token":
            print(str(message.get("text", "")), end="", flush=True)
            written.append(str(message.get("text", "")))
            streaming = True
            return
        if streaming:
            print(flush=True)
            streaming = False
        said = "".join(written).strip()
        written.clear()
        if message.get("type") == "say" and said and said == str(message.get("text", "")).strip():
            return
        print(render(message), flush=True)

    if first is not None:
        show(first)
        if first.get("type") == "say" and first.get("final"):
            return TALK_REPLIED
        pending = first if first.get("type") in {"ask", "validate"} else None
    try:
        while True:
            if pending is None:
                try:
                    message = client.receive(timeout=None)
                except (ConnectionResetError, ConnectionAbortedError):
                    return TALK_CLOSED
                if message is None:
                    return TALK_CLOSED
                show(message)
                if message.get("type") == "say" and message.get("final"):
                    return TALK_REPLIED
                pending = message if message.get("type") in {"ask", "validate"} else None
                continue
            try:
                answer = input("> ")
            except EOFError:
                return TALK_DETACHED
            reply = reply_for(pending, answer)
            if reply is None:
                print("expected an answer, or y/n for a validation", file=sys.stderr)
                continue
            if reply.get("type") == "approve":
                # Before the answer goes out: the lead acts on it immediately, and the publisher
                # has to find the request there when it does.
                _sign_mcp_approval(pending, run_id, client)
            client.send(reply)
            pending = None
    except (KeyboardInterrupt, EOFError):
        print(file=sys.stderr)
        return TALK_DETACHED
    finally:
        client.close()


def _cmd_webproxy(args: argparse.Namespace) -> int:
    """Run the allowlist proxy. Every decision is one JSON line on stdout."""
    import json as _json

    from .protocols import tunnel_rule
    from .webproxy import Proxy, parse_allowlist

    rules = parse_allowlist(os.environ.get("ORCH_WEB_ALLOWED_HOSTS", ""))
    host, _, port = args.listen.rpartition(":")
    proxy = Proxy(
        rules,
        lambda step: print(_json.dumps(step, sort_keys=True), flush=True),
        # Inside its own container the proxy must be reachable from the internal
        # network; it is not published, so this is not an exposure.
        host=host or "0.0.0.0",  # noqa: S104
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


def _cmd_model_relay(args: argparse.Namespace) -> int:
    """Relay the internal model network to the one host and port in ORCH_BASE_URL."""
    import json as _json

    from .modelrelay import Relay, target_from_base_url

    base_url = os.environ.get("ORCH_BASE_URL", "")
    try:
        target = target_from_base_url(base_url)
    except ValueError as exc:
        print(f"model-relay: {exc}", file=sys.stderr)
        return 2
    relay = Relay(
        target,
        lambda step: print(_json.dumps(step, sort_keys=True), flush=True),
        # Reachable from the internal model network only; the port is not published.
        listen=("0.0.0.0", target[1]),  # noqa: S104
    )
    print(f"model-relay listening on {relay.address[0]}:{relay.address[1]} -> {relay.target_text}", flush=True)
    relay.start()
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        relay.stop()
    return 0


def _cmd_trigger(args: argparse.Namespace) -> int:
    """Run the trigger: the only process that holds the Docker socket."""
    from .queue import serve

    config = Config.from_env()
    queue_dir = Path(args.queue)
    print(f"trigger watching {queue_dir}; workspace={config.workspace}", flush=True)
    # The store is the two files, not the whole workspace: the unit directory lives
    # inside the workspace, and refusing every request would be a quiet way of
    # doing nothing.
    serve(queue_dir, workspace=config.workspace, store=catalog_path(config.workspace))
    return 0


def _cmd_launcher(args: argparse.Namespace) -> int:
    """Run the launcher: the only process that holds the Docker socket."""
    from .launcher import serve

    config = Config.from_env()
    socket_path = Path(args.socket)
    print(f"launcher listening on {socket_path}; workspace={config.workspace}")
    serve(socket_path, workspace=config.workspace, store=catalog_path(config.workspace))
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    """Render one run's page and put it in the store, then say where it is."""
    from .publish import PublishError, S3Client, config_from_env, publish_run

    config = Config.from_env()
    try:
        store = config_from_env(dict(os.environ))
    except PublishError as exc:
        print(f"publish: {exc}", file=sys.stderr)
        return 2
    if store is None:
        print("publish: no store configured: set ORCH_S3_URL, ORCH_S3_ACCESS_KEY and ORCH_S3_SECRET_KEY",
              file=sys.stderr)
        return 2
    from .vault import Vault, VaultError

    try:
        vault = Vault(Path(config.vault_file)) if config.vault_file else None
    except VaultError as exc:
        print(f"publish: {exc}", file=sys.stderr)
        return 2
    try:
        key = publish_run(config.workspace, args.run_id, S3Client(store), vault=vault)
    except PublishError as exc:
        print(f"publish: {exc}", file=sys.stderr)
        return 1
    print(f"published {key}")
    return 0


def _cmd_store_identities(args: argparse.Namespace) -> int:
    """Write the store's ``-s3.config`` file: the page credentials, the attachments pair, memory.

    The store authorises from that file or from a single pair in the environment, never
    both, so this file is the only way to give the console a credential that cannot write a
    page and one that can write an attachment. It is produced here, by the module that also
    mints a unit's credential, so the document cannot drift from the code that reasons about
    it - and the container entrypoint calls the same builder, so the two cannot disagree.

    Secrets go into the file and nowhere else: this prints a count, never a key.
    """
    from .shared_store import identities_document, identities_from_env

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


def _vault_service() -> Any:
    """The vault service the environment configures, or None when none is."""
    from .vault_client import config_from_env

    return config_from_env(dict(os.environ))


def _cmd_vault_put(args: argparse.Namespace) -> int:
    """Put one secret in the vault, reading the value from stdin and never from argv.

    A value on the command line lands in the shell history and in `ps` for anyone on the
    machine to read, which is the one thing a vault exists to prevent.
    """
    from .vault_client import OpenBaoClient, VaultError_

    if not args.name:
        print("vault: put needs a name", file=sys.stderr)
        return 2
    if args.value is not None:
        # Refused here, by name, and never echoed: argparse would print the value back
        # in its own error message, which is the leak this command exists to avoid.
        print("vault: pass the value on stdin, never as an argument", file=sys.stderr)
        return 2
    try:
        config = _vault_service()
    except VaultError_ as exc:
        print(f"vault: {exc}", file=sys.stderr)
        return 2
    if config is None:
        print("vault: no vault configured: set ORCH_VAULT_URL and ORCH_VAULT_TOKEN", file=sys.stderr)
        return 2
    if args.from_env:
        # The cross-platform form: no pipe, no shell syntax, no CRLF from a Windows pipe.
        value = os.environ.get(args.name, "").strip()
        if not value:
            print(f"vault: {args.name} is not set in the environment", file=sys.stderr)
            return 2
    else:
        if sys.stdin.isatty():
            print(f"value for {args.name} (read from stdin, not echoed):", file=sys.stderr, flush=True)
        # A Windows pipe ends the line with \r\n, and a trailing \r in a password fails to
        # authenticate in a way nobody can see in a listing.
        value = sys.stdin.readline().rstrip("\r\n")
    if not value.strip():
        print("vault: refusing to store an empty value", file=sys.stderr)
        return 2
    try:
        OpenBaoClient(config).put(args.name, value)
    except VaultError_ as exc:
        print(f"vault: {exc}", file=sys.stderr)
        return 1
    # The name only: the value never comes back out of this command.
    print(f"stored {args.name}")
    return 0


def _cmd_vault_setup() -> int:
    """Register the stack's own token with its policy, using the root token once.

    The vault container does this itself on start (docker/openbao-entrypoint.sh), so this is
    the fallback for a vault started some other way - not a step in the normal path.

    The value of the token is the one already in `.env`: setup registers it instead of
    printing a new one for someone to copy. The root token is read from
    `ORCH_VAULT_ROOT_TOKEN`, used for these two calls, and never stored.
    """
    from .vault_client import OpenBaoClient, VaultError_, config_from_env

    try:
        config = config_from_env(dict(os.environ))
    except VaultError_ as exc:
        print(f"vault: {exc}", file=sys.stderr)
        return 2
    if config is None:
        print("vault: no vault configured: set ORCH_VAULT_URL and ORCH_VAULT_TOKEN", file=sys.stderr)
        return 2
    root = str(os.environ.get("ORCH_VAULT_ROOT_TOKEN", "")).strip()
    if not root:
        print(
            "vault: setup needs the root token from `bao operator init`, in ORCH_VAULT_ROOT_TOKEN",
            file=sys.stderr,
        )
        return 2
    policy_path = Path(os.environ.get("ORCH_VAULT_POLICY", "/openbao/config/openbao-policy.hcl"))
    if not policy_path.is_file():
        print(f"vault: no policy file at {policy_path}", file=sys.stderr)
        return 2
    client = OpenBaoClient(config)
    try:
        client.write_policy("orchestra", policy_path.read_text(encoding="utf-8"), token=root)
        client.create_token(config.token, ["orchestra"], token=root)
    except VaultError_ as exc:
        print(f"vault: {exc}", file=sys.stderr)
        return 1
    # The token value itself is never printed: it is already in .env, and printing it would
    # put a credential in a terminal and in a CI log.
    print("vault: policy 'orchestra' written and the token from .env registered with it")
    return 0


def _cmd_vault_ls() -> int:
    """List the names the vault holds. Never the values."""
    from .vault_client import OpenBaoClient, VaultError_

    try:
        config = _vault_service()
    except VaultError_ as exc:
        print(f"vault: {exc}", file=sys.stderr)
        return 2
    if config is None:
        print("vault: no vault configured: set ORCH_VAULT_URL and ORCH_VAULT_TOKEN", file=sys.stderr)
        return 2
    try:
        names = OpenBaoClient(config).names()
    except VaultError_ as exc:
        print(f"vault: {exc}", file=sys.stderr)
        return 1
    for name in names:
        print(name)
    return 0


def _cmd_vault(args: argparse.Namespace) -> int:
    """List secret names, or prove that no value leaked into the workspace."""
    from .vault import Vault, VaultError

    if args.action == "put":
        return _cmd_vault_put(args)
    if args.action == "setup":
        return _cmd_vault_setup()
    if args.action == "ls":
        return _cmd_vault_ls()

    try:
        vault = Vault(Path(args.vault) if args.vault else None)
    except VaultError as exc:
        print(f"vault error: {exc}", file=sys.stderr)
        return 2
    if args.action == "list":
        names = vault.names()
        if not names:
            print("no vault configured: set ORCH_VAULT_FILE, or pass --vault")
            return 0
        for secret in names:
            print(f"{secret.name}\t{secret.description}")
        return 0
    root = Path(args.path)
    findings = vault.leaked(root)
    for path, name in findings:
        print(f"LEAK  {path}: value of secret://{name}")
    if findings:
        print(f"{len(findings)} leaked value(s) under {root}", file=sys.stderr)
        return 1
    print(f"no secret value found under {root} ({len(vault.names())} secret(s) checked)")
    return 0


SIBLING_PROBE = """
import json, os, pathlib
report = {
    "uid": os.getuid(),
    "unit_mounted": pathlib.Path("/unit").is_dir(),
    "catalog_visible": pathlib.Path("/workspace/catalog.sqlite").exists(),
    "queue_visible": pathlib.Path("/queue").exists(),
    "socket_visible": pathlib.Path("/var/run/docker.sock").exists(),
    "store_visible": pathlib.Path("/workspace/store").exists(),
    "schedule_visible": pathlib.Path("/schedule").exists(),
    "cwd": os.getcwd(),
}
print(json.dumps(report))
"""


def _assert_siblings_are_isolated(config: Config) -> bool:
    """Prove from inside a sibling container what it cannot see.

    The orchestrator asks the trigger for a container through the queue; the answer
    is only worth something if the container it gets is blind to the store, the queue
    and the socket.
    """
    import json as _json

    from .execution import run_python

    sandbox = open_sandbox(config.workspace, config.inputs, config.write_quota_mb * 1024 * 1024)
    result = run_python(config, sandbox, None, "sibling-probe", SIBLING_PROBE)
    ok = True
    try:
        report = _json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        detail = f"stdout={result.stdout[:200]!r} stderr={result.stderr[:200]!r}"
        return _check("the sibling answered", False, detail)
    checks = (
        ("the unit directory is mounted", report.get("unit_mounted") is True, "/unit"),
        ("the catalog is not visible", report.get("catalog_visible") is False, "catalog"),
        ("the queue is not visible", report.get("queue_visible") is False, "queue"),
        ("the Docker socket is not visible", report.get("socket_visible") is False, "socket"),
        ("the store is not visible", report.get("store_visible") is False, "store"),
        ("the schedule directory is not visible", report.get("schedule_visible") is False, "schedule"),
        ("the sibling runs as its own uid", report.get("uid") == 10001, f"uid={report.get('uid')}"),
    )
    for name, passed, detail in checks:
        ok = _check(name, passed, str(detail)) and ok
    return ok


def _cmd_catalog(args: argparse.Namespace) -> int:
    """Print the catalog summary: sessions, agents, skills and the chain head."""
    from .catalog import export_json, open_catalog

    config = Config.from_env()
    path = catalog_path(config.workspace)
    if not path.is_file():
        print("no catalog yet: run the demo first")
        return 0
    catalog = open_catalog(config.workspace, readonly=True)
    try:
        chain = catalog.verify()
        payload: dict[str, Any] = {
            "counts": catalog.counts(),
            "chain": chain.as_dict(),
            "sessions": catalog.sessions(),
            "agents": catalog.agents(),
            "skills": catalog.skills(),
        }
        if args.export:
            export_json(catalog, Path(args.export))
    finally:
        catalog.close()

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if chain.intact else 1

    counts: dict[str, int] = dict(payload["counts"])
    print(
        f"sessions {counts['sessions']}  agents {counts['agents']}  "
        f"skills {counts['skills']}  exchanges {counts['exchanges']}"
    )
    print(f"chain {'intact' if chain.intact else 'BROKEN'} ({chain.rows} rows, head {chain.head[:16]})")
    for session in payload["sessions"]:
        print(
            f"  {session['id']:<22} {session['status']:<10} "
            f"{session['units_accepted']}/{session['units_total']} units  "
            f"{session['tokens']} tokens"
        )
    if args.export:
        print(f"exported to {args.export}")
    return 0 if chain.intact else 1


def _open_in_browser(url: str) -> bool:
    """Hand the URL to whatever browser this machine has, and say whether it worked.

    A missing browser is not a reason to stop serving: the person still has the URL in the
    terminal, and a container with no browser is the normal case, not a failure.
    """
    from webbrowser import open_new_tab

    try:
        return bool(open_new_tab(url))
    except Exception:  # noqa: BLE001 - a browser that cannot start must not stop the server
        return False


def _serve_notes(workspace: Path, *, chosen: bool) -> list[str]:
    """What this console is showing, and where the runs are when it is showing nothing (#275).

    `orchestra serve` reads a workspace directory, and its default is the path the containers use
    (`/workspace`). On a host that is usually not where the runs are: the stack keeps its own
    workspace in a docker volume and serves its own console. A page of zeroes with no explanation
    reads as "it does not work", so the command names the directory it reads and, when that
    directory holds nothing, says where the runs actually are.
    """
    from .catalog import catalog_path

    notes = [f"showing {workspace}"]
    if not workspace.is_dir():
        notes.append(
            "that directory does not exist yet: it appears with the first run, or point the "
            "console somewhere else with --workspace (or ORCH_WORKSPACE)"
        )
        return notes
    if not catalog_path(workspace).is_file():
        notes.append("no catalogue there yet: the pages fill in with the first run")
        if not chosen:
            notes.append(
                "the stack keeps its own workspace in a docker volume and serves its own "
                "console: `make docker-up` - http://127.0.0.1:8080 by default, the same port as "
                "this one, so stop this first or pass --port"
            )
    return notes


#: How many ports past the one asked for `serve` tries before giving up. Windows reserves ranges
#: that a bind fails on with WinError 10013 - "access denied", which has nothing to do with a
#: permission the person can grant - and Docker Desktop, WSL and Hyper-V all take some of them.
SERVE_PORT_ATTEMPTS = 20


def _port_unavailable(exc: OSError) -> bool:
    """Whether a bind failure means "that port is not usable" rather than "something is broken"."""
    import errno

    if getattr(exc, "winerror", None) == 10013:
        return True
    return getattr(exc, "errno", None) in {errno.EADDRINUSE, errno.EACCES}


def _port_reason(exc: OSError) -> str:
    import errno

    if getattr(exc, "winerror", None) == 10013 or getattr(exc, "errno", None) == errno.EACCES:
        return (
            "Windows refused the bind (WinError 10013). That is usually a reserved range - Docker "
            "Desktop, WSL and Hyper-V take some - and not a permission you can grant"
        )
    return "another process is already listening on it"


def _port_help(host: str, port: int) -> str:
    last = port + SERVE_PORT_ATTEMPTS - 1
    return (
        f"no usable port between {port} and {last} on {host}.\n"
        f"  pass another one:  orchestra serve --port {last + 1}\n"
        "  on Windows, see what is reserved:  "
        "netsh int ipv4 show excludedportrange protocol=tcp"
    )


def _cmd_serve(args: argparse.Namespace) -> int:
    """Bring the stack up and leave it running, or serve a workspace on this machine.

    The person asked for the first: `serve` should start what `chat` starts, then detach and
    leave the services up (#277). The stack serves its own console, so starting it *is* serving
    the interface - the command prints where and returns, and the containers keep running.

    `--local` (or `--workspace`) is the other console: the pages over a directory on this
    machine, in the foreground, for someone without Docker or with a workspace the stack does
    not hold. A port that cannot be bound is not a traceback: the server tries the next few and
    says which one it took, and when none works it names what to check (#260).
    """
    if getattr(args, "local", False) or str(getattr(args, "workspace", "") or "").strip():
        return _serve_local(args)
    return _serve_stack(args)


def _serve_stack(args: argparse.Namespace) -> int:
    """Start the stack, say where the console is, and return with the services still up."""
    from . import stack

    if not stack.docker_available():
        print(
            "serve: docker is not on this machine, so the stack cannot be started.\n"
            "  show a workspace instead:  orchestra serve --local [--workspace PATH]",
            file=sys.stderr,
        )
        return 1
    build = not getattr(args, "no_build", False)
    started = stack.up(build=build)
    if started != 0:
        return started
    url = stack.console_url()
    print(f"Orchestra on {url}", flush=True)
    print("the stack is up and this command is done: the services keep running", flush=True)
    print("stop it with: docker compose down", flush=True)
    if getattr(args, "open", False):
        if _open_in_browser(url):
            print(f"opened {url} in the browser", flush=True)
        else:
            print("no browser could be opened here; the URL above works", flush=True)
    return 0


def _serve_local(args: argparse.Namespace) -> int:
    """Serve the pages over a workspace directory on this machine, in the foreground."""
    from .web import serve

    config = Config.from_env()
    asked = str(getattr(args, "workspace", "") or "").strip()
    chosen = bool(asked or os.environ.get("ORCH_WORKSPACE", "").strip())
    workspace = Path(asked).expanduser().resolve() if asked else config.workspace
    server = None
    for candidate in range(args.port, args.port + SERVE_PORT_ATTEMPTS):
        try:
            server = serve(workspace, args.host, candidate)
        except OSError as exc:
            if not _port_unavailable(exc):
                raise
            if candidate == args.port:
                print(f"port {candidate}: {_port_reason(exc)}", file=sys.stderr, flush=True)
            continue
        if candidate != args.port:
            print(f"using port {candidate} instead of {args.port}", flush=True)
        break
    if server is None:
        print(_port_help(args.host, args.port), file=sys.stderr)
        return 1
    url = f"http://{args.host}:{server.server_port}"
    print(f"Orchestra on {url}  (Ctrl-C to stop)", flush=True)
    for note in _serve_notes(workspace, chosen=chosen):
        print(note, flush=True)
    if args.open:
        if _open_in_browser(url):
            print(f"opened {url} in the browser", flush=True)
        else:
            print("no browser could be opened here; the URL above works", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopped")
    finally:
        server.server_close()
    return 0


def _cmd_stack(args: argparse.Namespace) -> int:
    """What is up, and the one command that rebuilds everything and starts it (#277).

    `rebuild` builds every image - the demo, llm and web ones are behind profiles, and a plain
    `docker compose build` leaves them stale - then starts the stack. `status` answers the
    question the other commands raise: is it actually up.
    """
    from . import stack

    if not stack.docker_available():
        print("stack: docker is not on this machine", file=sys.stderr)
        return 1
    command = str(getattr(args, "stack_command", "") or "")
    if command == "rebuild":
        print("stack: rebuilding every image, then starting it", file=sys.stderr, flush=True)
        code = stack.rebuild(no_cache=bool(getattr(args, "no_cache", False)))
        if code == 0:
            print(f"Orchestra on {stack.console_url()}", flush=True)
        return code
    up = stack.running()
    for name in stack.REQUIRED:
        print(f"{name}\t{'up' if name in up else 'down'}")
    absent = [name for name in stack.REQUIRED if name not in up]
    if absent:
        print(
            f"{len(absent)} service(s) not running: {', '.join(absent)}.\n"
            "  start it:      orchestra stack up   (or: orchestra serve)\n"
            "  rebuild it:    orchestra stack rebuild",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_stack_up(args: argparse.Namespace) -> int:
    """Start the stack without rebuilding it."""
    from . import stack

    if not stack.docker_available():
        print("stack: docker is not on this machine", file=sys.stderr)
        return 1
    code = stack.up(build=bool(getattr(args, "build", False)))
    if code == 0:
        print(f"Orchestra on {stack.console_url()}", flush=True)
    return code


def _cmd_export(args: argparse.Namespace) -> int:
    """Write the console as static HTML, for a container with no open port."""
    from .web import Console

    config = Config.from_env()
    out = Path(args.out) if args.out else config.workspace / "console"
    written = Console(config.workspace).export(out)
    for path in written:
        print(path)
    return 0


def _probe(host: str, port: int, timeout: float = 3.0) -> bool:
    """True when a TCP connection to host:port succeeds."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _cmd_netcheck(args: argparse.Namespace) -> int:
    """Show what the container can actually reach.

    Two questions, in this order: is the model endpoint reachable, and is anything
    else? Run it inside the container after changing the network configuration.
    """
    from urllib.parse import urlparse

    config = Config.from_env()
    ok = True

    if config.offline:
        print("SKIP  model endpoint: provider is 'mock', no network is needed")
    else:
        parsed = urlparse(config.base_url)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        reachable = _probe(host, port)
        ok = _check(f"model endpoint {host}:{port} reachable", reachable, config.base_url) and ok

    for label, host, port in (
        ("1.1.1.1:443", "1.1.1.1", 443),
        ("api.github.com:443", "api.github.com", 443),
        ("8.8.8.8:53", "8.8.8.8", 53),
    ):
        reachable = _probe(host, port)
        ok = (
            _check(
                f"no egress to {label}",
                not reachable,
                "connection refused" if not reachable else "connection succeeded",
            )
            and ok
        )

    in_container = Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    if not in_container:
        print(
            "\nnote: not inside a container, so egress is expected here. This check is "
            "meaningful from inside the runtime: `make docker-netcheck`."
        )
    else:
        print(
            "\nA model endpoint that is reachable while the three others are not means the "
            "container can talk to your model and to nothing else."
        )
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestra", description="Multi-agent orchestration demo")
    parser.add_argument("--version", action="version", version=f"orchestra {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="plan and execute the demo task")
    run.add_argument("--task", default=None, help='the task to run; omit to read it from stdin')
    run.set_defaults(func=_cmd_run)

    lead = sub.add_parser("lead", help="run the lead of an existing run, in its own container")
    lead.set_defaults(func=_cmd_lead)

    skill_parser = sub.add_parser(
        "skill", help="propose a skill for one run, in the container the trigger started"
    )
    skill_parser.set_defaults(func=_cmd_skill)

    agent_parser = sub.add_parser(
        "agent", help="propose an agent for one run, in the container the trigger started"
    )
    agent_parser.set_defaults(func=_cmd_agent)

    curation_parser = sub.add_parser(
        "curation", help="review the memory links of one run, in the container the trigger started"
    )
    curation_parser.set_defaults(func=_cmd_curation)

    roles_parser = sub.add_parser("roles", help="print what each container role mounts and may join")
    roles_parser.set_defaults(func=_cmd_roles)

    report = sub.add_parser("report", help="print the report of a finished run")
    report.add_argument("--run-id", required=True)
    report.set_defaults(func=_cmd_report)

    skills = sub.add_parser("skills", help="list generated skills and rejected candidates")
    skills.set_defaults(func=_cmd_skills)

    catalog = sub.add_parser("catalog", help="summarise the agent/skill/session catalog")
    catalog.add_argument("--json", action="store_true", help="print the full catalog as JSON")
    catalog.add_argument("--export", default="", help="also write the whole catalog to this JSON file")
    catalog.set_defaults(func=_cmd_catalog)

    serve = sub.add_parser("serve", help="serve Orchestra (the pages, not a chat session)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument(
        "--workspace", default="",
        help="serve this directory on this machine instead of starting the stack",
    )
    serve.add_argument(
        "--local", action="store_true",
        help="serve a workspace on this machine in the foreground, instead of starting the stack",
    )
    serve.add_argument(
        "--no-build", action="store_true",
        help="start the stack without building the images first",
    )
    serve.add_argument(
        "--open", action="store_true",
        help="also open the URL in the browser; without one, the URL is printed",
    )
    serve.set_defaults(func=_cmd_serve)

    stack_parser = sub.add_parser("stack", help="the docker stack: is it up, rebuild it")
    stack_sub = stack_parser.add_subparsers(dest="stack_command")
    stack_up = stack_sub.add_parser("up", help="start the stack without rebuilding it")
    stack_up.add_argument("--build", action="store_true", help="build the images first")
    stack_up.set_defaults(func=_cmd_stack_up)
    stack_rebuild = stack_sub.add_parser(
        "rebuild", help="rebuild every image (all profiles), then start the stack"
    )
    stack_rebuild.add_argument(
        "--no-cache", action="store_true", help="do not reuse the build cache"
    )
    stack_rebuild.set_defaults(func=_cmd_stack)
    stack_status = stack_sub.add_parser("status", help="which stack services are running")
    stack_status.set_defaults(func=_cmd_stack)
    stack_parser.set_defaults(func=_cmd_stack)

    export = sub.add_parser("export", help="write the console as static HTML")
    export.add_argument("--out", default="", help="output directory (default: <workspace>/console)")
    export.set_defaults(func=_cmd_export)

    netcheck = sub.add_parser("netcheck", help="probe what the container can reach (model endpoint, egress)")
    netcheck.set_defaults(func=_cmd_netcheck)

    isolation = sub.add_parser("isolation-check", help="assert the sandbox and container guarantees")
    isolation.add_argument("--container", action="store_true", help="require container-only checks to pass")
    isolation.set_defaults(func=_cmd_isolation)

    exec_parser = sub.add_parser("exec", help="run a script the way an agent would")
    exec_parser.add_argument("--script", required=True, help="path to the Python file to run")
    exec_parser.add_argument("--unit", default="manual", help="unit id this execution belongs to")
    exec_parser.add_argument("--timeout", type=int, default=None, help="seconds before the run is killed")
    exec_parser.set_defaults(func=_cmd_exec)

    mcp_parser = sub.add_parser("mcp", help="search, install and call MCP servers")
    mcp_parser.add_argument("action", choices=["search", "list", "install", "uninstall", "call"])
    mcp_parser.add_argument("--name", default="")
    mcp_parser.add_argument("--query", default="")
    mcp_parser.add_argument("--unit", default="mcp")
    mcp_parser.add_argument("--agent", default="user", help="who is calling; recorded in the registry")
    mcp_parser.add_argument("--tool", default="", help="call this tool in a session instead of just spawning")
    mcp_parser.add_argument("--arguments", default="{}", help="JSON arguments for --tool")
    mcp_parser.add_argument("--timeout", type=int, default=60)
    mcp_parser.add_argument("--dir", default="/workspace/mcp")
    mcp_parser.add_argument("--queue", default="/queue")
    mcp_parser.add_argument("--index", default="data/mcp/index.json")
    mcp_parser.set_defaults(func=_cmd_mcp)

    schedule_parser = sub.add_parser("schedule", help="manage scheduled requests")
    schedule_parser.add_argument("action", choices=["add", "list", "remove", "sync"])
    schedule_parser.add_argument("--dir", default="/schedule")
    schedule_parser.add_argument("--fired", default="/fired")
    schedule_parser.add_argument("--id", default="")
    schedule_parser.add_argument("--every", type=int, default=0)
    schedule_parser.add_argument("--unit", default="")
    schedule_parser.add_argument("--image", default="orchestra-demo:local")
    schedule_parser.add_argument("--command", nargs="+", default=["python", "-I", "-S", "main.py"])
    schedule_parser.add_argument("--timeout", type=int, default=30)
    schedule_parser.add_argument("--network", default="none")
    schedule_parser.set_defaults(func=_cmd_schedule)

    scheduler_parser = sub.add_parser("scheduler", help="run the scheduler loop")
    scheduler_parser.add_argument("--dir", default="/schedule")
    scheduler_parser.add_argument("--fired", default="/fired")
    scheduler_parser.add_argument("--queue", default="/queue")
    scheduler_parser.set_defaults(func=_cmd_scheduler)

    memory_parser = sub.add_parser("memory", help="list, add, trace or verify long-term memory")
    memory_parser.add_argument("action", choices=["list", "add", "history", "verify"])
    memory_parser.add_argument("--scope", default="")
    memory_parser.add_argument("--text", default="")
    memory_parser.add_argument("--source", default="")
    memory_parser.add_argument("--supersedes", default="")
    memory_parser.add_argument("--id", default="")
    memory_parser.add_argument("--dir", default="")
    memory_parser.set_defaults(func=_cmd_memory)

    reindex_parser = sub.add_parser(
        "reindex-memory", help="embed what the vector index lacks and discard what it should not hold"
    )
    reindex_parser.add_argument("--force", action="store_true", help="embed every node again")
    reindex_parser.add_argument("--dry-run", action="store_true", help="count nodes in Neo4j without indexing")
    reindex_parser.set_defaults(func=_cmd_reindex_memory)

    recall_parser = sub.add_parser("recall", help="what semantic memory finds for a task")
    recall_parser.add_argument("query", help="the task, as the lead would receive it")
    recall_parser.add_argument("--entries", type=int, default=RECALL_ENTRIES, help="entry cap (default %(default)s)")
    recall_parser.add_argument(
        "--relations", type=int, default=RECALL_RELATIONS, help="relation cap (default %(default)s)"
    )
    recall_parser.set_defaults(func=_cmd_recall)

    assistant_parser = sub.add_parser("assistant", help="talk to a running orchestrator")
    assistant_parser.add_argument("--run", default="", help="run id to attach to")
    assistant_parser.add_argument("--socket", default="", help="explicit console socket path")
    assistant_parser.set_defaults(func=_cmd_assistant)

    chat_parser = sub.add_parser("chat", help="attach to the session that is running")
    chat_parser.add_argument("--run", default="", help="run id to attach to (default: the live one)")
    chat_parser.add_argument("--socket", default="", help="explicit console socket path")
    chat_parser.add_argument("--list", action="store_true", help="show the sessions found, then exit")
    chat_parser.add_argument("--start", action="store_true", help="start the stack and a run if nothing listens")
    chat_parser.add_argument("--local", action="store_true", help="with --start: run on the host, no Docker")
    chat_parser.add_argument("--llm", action="store_true", help="with --start: use the llm profile")
    chat_parser.add_argument("--mock", action="store_true", help="with --start: force the mock model")
    chat_parser.add_argument("--no-build", action="store_true", help="with --start: skip docker compose build")
    chat_parser.add_argument("--wait", type=float, default=60.0, help="seconds to wait for the console")
    chat_parser.set_defaults(func=_cmd_chat)

    session_parser = sub.add_parser("session", help="start a run and talk to it, in this process")
    session_parser.add_argument("--run", default="", help="run id (default: chat-<timestamp>)")
    session_parser.add_argument("--command", default="", help="the run command (default: this interpreter)")
    session_parser.add_argument("--task", default="", help="one request to run, then exit (default: ask)")
    session_parser.add_argument(
        "--session",
        default="",
        help="chat session id (default: chat-<timestamp>); its earlier requests are shown to the lead",
    )
    session_parser.add_argument("--wait", type=float, default=60.0, help="seconds to wait for the console")
    session_parser.set_defaults(func=_cmd_session)

    demo_parser = sub.add_parser("demo", help="run the canned demo task")
    demo_parser.set_defaults(func=_cmd_demo)

    web_parser = sub.add_parser("web", help="open a page in the browser sidecar")
    web_parser.add_argument("action", choices=["open"])
    web_parser.add_argument("url")
    web_parser.add_argument("--name", default="page")
    web_parser.set_defaults(func=_cmd_web)

    webproxy_parser = sub.add_parser("webproxy", help="run the allowlist proxy")
    webproxy_parser.add_argument("--listen", default="0.0.0.0:3128")
    webproxy_parser.set_defaults(func=_cmd_webproxy)

    relay_parser = sub.add_parser("model-relay", help="relay the internal model network to ORCH_BASE_URL")
    relay_parser.set_defaults(func=_cmd_model_relay)

    trigger_parser = sub.add_parser("trigger", help="run the container trigger")
    trigger_parser.add_argument("--queue", default="/queue")
    trigger_parser.set_defaults(func=_cmd_trigger)

    launcher_parser = sub.add_parser("launcher", help="serve the container launcher")
    launcher_parser.add_argument("--socket", default="/run/launcher/launcher.sock")
    launcher_parser.set_defaults(func=_cmd_launcher)

    publish_parser = sub.add_parser("publish", help="render a run's page and put it in the S3 store")
    publish_parser.add_argument("run_id", help="the run whose page to publish")
    publish_parser.set_defaults(func=_cmd_publish)

    identities_parser = sub.add_parser(
        "store-identities",
        help="write the store's identities file from .env (the console's key is read-only)",
    )
    identities_parser.add_argument("--out", default="/keys/s3-identities.json",
                                   help="where to write the file")
    identities_parser.set_defaults(func=_cmd_store_identities)

    vault_parser = sub.add_parser("vault", help="list secret names, or check for leaks")
    vault_parser.add_argument("action", choices=["list", "check", "put", "ls", "setup"])
    vault_parser.add_argument("name", nargs="?", default="", help="with put: the secret name")
    # Accepted only so it can be refused without echoing: a value in argv is in the shell
    # history and in `ps`, and argparse's own error message would print it.
    vault_parser.add_argument("--value", default=None, help=argparse.SUPPRESS)
    vault_parser.add_argument(
        "--from-env",
        action="store_true",
        help="with put: read the value from the environment variable named like the secret "
             "(works the same in PowerShell, cmd and bash)",
    )
    vault_parser.add_argument("--vault", default=None, help="vault file (default: ORCH_VAULT_FILE)")
    vault_parser.add_argument("--path", default="workspace", help="tree to scan for leaked values")
    vault_parser.set_defaults(func=_cmd_vault)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Neo4jError as exc:
        print(f"Neo4j: {exc}", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except ContractError as exc:
        print(f"run refused: {exc}", file=sys.stderr)
        return 2
    except RunStopped as exc:
        # The lead has already recorded the failure, released the tasks and closed the
        # console; the process only has to say so and leave a non-zero status.
        print(f"run stopped: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
