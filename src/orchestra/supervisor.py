"""The supervisor: what a person starts, and the lead container it starts.

Kevin's scope change (#166): the lead is an ephemeral container too. A run is therefore
no longer one process. What a person starts - ``docker compose --profile demo run --rm
orchestra demo`` - is a supervisor container with one job: create the run, write its
control file, start the lead container through the trigger, wait for it, record what
happened, and exit with the run's code. It never plans anything itself, holds no Docker
socket, and needs no network at all.

This module holds both ends of that contract:

* :func:`supervise` runs in the supervisor container and starts the lead;
* :func:`run_lead` runs in the lead container, reads the task from the run directory it
  owns, and writes the result back.

They share the control file and the result file, and nothing else. The supervisor is
deliberately unable to do the lead's work, and the lead never sees the queue volume's
request files except the ones it writes itself.

Exit codes are the run's, and a person reads them from ``docker compose run``:

* ``0`` the run finished and the verifier accepted;
* ``2`` the lead refused the run: a contract it cannot satisfy, or a configuration it
  cannot work with, and it said why;
* ``3`` the lead was stopped (a person pressed Ctrl-C, or the console closed);
* anything else is a failure, and the reason is in the report.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import roles
from .config import Config
from .launcher import ContainerRequest, max_timeout_s

CONTROL_FILE = "control.json"
RESULT_FILE = "lead/result.json"
SUPERVISOR_FILE = "supervisor.json"

#: How long the supervisor waits for the trigger to take its request off the queue. A
#: trigger that is not running is the one failure the queue channel cannot report by itself:
#: nobody writes the answer, so a run would otherwise wait for its whole wallclock budget
#: before saying anything.
CLAIM_TIMEOUT_S = 60

EXIT_ACCEPTED = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_STOPPED = 3

#: Set only by the test harness (tests/support/local_runtime.py), exactly like the one in
#: ``execution``: the suite cannot start containers, so the lead runs as a subprocess with
#: the same argv, the same environment and the same exit code. Nothing in the configuration
#: reaches this flag, and a test asserts that a run without a queue fails instead.
_HARNESS = False


@dataclass(frozen=True)
class LeadOutcome:
    """What the lead container did, in the same terms for both paths."""

    exit_code: int
    stdout: str
    stderr: str
    container: str
    duration_s: float
    timed_out: bool = False


class SupervisorError(RuntimeError):
    """Raised when the run cannot be started at all, with the reason to show a person."""


def write_control(config: Config, task: str, attachments: Any = ()) -> Path:
    """The one thing the lead reads: what to do, and which conversation it belongs to.

    A file attached to the first message (#415) is named here rather than copied: the lead
    fetches it into `runs/<run>/inputs/` when it starts, so the bytes reach the run the same way
    a file shared during a run does.
    """
    run_dir = config.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / CONTROL_FILE
    path.write_text(
        json.dumps(
            {
                "task": task,
                "run_id": config.run_id,
                "chat_session": config.chat_session,
                "attachments": list(attachments or ()),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def read_control(config: Config) -> dict[str, Any]:
    path = config.run_dir / CONTROL_FILE
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SupervisorError(f"this run has no control file ({path}): {exc}") from None
    except ValueError as exc:
        raise SupervisorError(f"the run's control file is not valid JSON: {exc}") from None
    if not isinstance(payload, dict) or not str(payload.get("task", "")).strip():
        raise SupervisorError("the run's control file names no task")
    return payload


def lead_request(config: Config, *, image: str = "") -> ContainerRequest:
    """The request that starts the lead, built from the role rather than by hand.

    The store is the one thing minted here: a lead that inherited the deployment's admin
    key could grant itself any prefix, so a run-wide credential is minted instead and the
    admin pair never reaches the container.
    """
    plain, secret = config.lead_env()
    plain.update(_store_env(config))
    networks = [name for name in config.lead_networks if name != "none"]
    if not networks:
        raise SupervisorError("the lead has no network to join: set ORCH_LEAD_NETWORKS")
    return ContainerRequest(
        unit_id=config.run_id,
        image=image or config.launcher_image,
        argv=["python", "-m", "orchestra", "lead"],
        role="lead",
        run_id=config.run_id,
        inputs=str(config.inputs),
        # The launcher refuses a timeout above its own maximum, and the lead's wallclock
        # budget plus its epilogue can exceed it: the container is then bounded by the
        # launcher's ceiling, and the run reports the timeout it hit.
        timeout_s=min(max(config.wallclock_budget_s + 120, 60), max_timeout_s()),
        network=networks[0],
        extra_networks=tuple(networks[1:]),
        env=plain,
        secret_env=secret,
    )


def _store_env(config: Config) -> dict[str, str]:
    """A run-wide store credential for the lead, when the deployment asked for a store."""
    from .publish import config_from_env
    from .sandbox import _truthy
    from .shared_store import CredentialError, IamAdmin, lead_grant

    if not _truthy(os.environ.get("ORCH_SHARED_STORE")):
        return {}
    store = config_from_env(dict(os.environ))
    if store is None:
        return {}
    try:
        # The store may be up but not yet serving: `depends_on` waits for a container, not for
        # an API, and a run that died on the first connection would look like a broken run
        # rather than a slow store. Bounded, and the last reason is what a person reads.
        credential = _mint_with_patience(
            IamAdmin(store), f"lead-{config.run_id}", lead_grant(config.run_id), store.bucket
        )
    except CredentialError as exc:
        raise SupervisorError(
            f"the store refused to mint a credential for this run's lead: {exc}"
        ) from None
    return {
        "ORCH_S3_URL": store.endpoint,
        "ORCH_S3_BUCKET": store.bucket,
        "ORCH_S3_ACCESS_KEY": credential.access_key,
        "ORCH_S3_SECRET_KEY": credential.secret_key,
        "ORCH_SHARED_STORE": "1",
    }


def supervise(config: Config, task: str, attachments: Any = ()) -> int:
    """Create the run, start its lead, wait, record, and exit with the run's code."""
    from .queue import submit

    if _HARNESS:
        # The suite cannot start containers: the same argv, environment and exit code, run
        # as a subprocess. Nothing in the configuration reaches this branch.
        local = supervise_locally(config, task)
        return _record(config, roles.mounts("supervisor", run_id=config.run_id), local)

    if not config.queue_dir:
        print(
            "run: no container runtime is configured. A run is a supervisor and a lead "
            "container, so set ORCH_QUEUE_DIR (the trigger starts the lead) - there is no "
            "in-process mode left to fall back to.",
            file=sys.stderr,
        )
        return 2

    try:
        prepared = roles.prepare(
            "supervisor",
            workspace=config.workspace,
            run_id=config.run_id,
            uid=config.agent_uid if os.geteuid() == 0 else None,
            gid=config.agent_gid if os.geteuid() == 0 else None,
        )
    except OSError as exc:
        # A run directory it cannot create is a configuration error, and a traceback from
        # mkdir tells a person nothing about which path or why.
        print(
            f"run: the run directory cannot be created under {config.workspace}: {exc}",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    write_control(config, task, attachments)
    # Say the number before it matters: a person who is about to lose a run at minute 15
    # should have read it at minute 0 (#187).
    print(
        f"run: wall-clock budget {config.wallclock_budget_s}s for the lead "
        f"(ORCH_WALLCLOCK_BUDGET_S; this deployment allows containers up to {max_timeout_s()}s)",
        flush=True,
    )
    # The directories the lead will mount are the trigger's to prepare (#186): it is the one
    # container that writes the workspace root, and it opens them by mode before the launch.
    # The run directory is not scaffolding - it belongs to this run, and the supervisor owns
    # it, because it hands it to the agent uid below.
    try:
        config.run_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"run: the run directory cannot be created at {config.run_dir}: {exc}",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    # The lead writes the run directory as its own uid, so the directory and everything the
    # supervisor created for it are handed over before it starts.
    if os.geteuid() == 0:
        # The deployment drops CAP_CHOWN, so a chown here fails silently and the lead then
        # cannot open its registry ("unable to open database file"). The mode is the lever
        # that works everywhere - the same one the trigger uses for the scaffolding (#183).
        with contextlib.suppress(OSError):
            config.run_dir.chmod(0o777)
        roles.hand_over(config.run_dir, config.agent_uid, config.agent_gid)
        # The catalog is one SQLite file at the workspace root, and WAL creates its sidecar
        # files next to it: the directory itself has to be writable by the uid that opens it,
        # or the lead dies on "unable to open database file". Only the directory's mode
        # changes - the sandbox, not this permission, is what keeps agent code inside its
        # own unit directory.
        with contextlib.suppress(OSError):
            config.workspace.chmod(0o777)

    try:
        request = lead_request(config)
    except SupervisorError as exc:
        print(f"run: {exc}", file=sys.stderr)
        return EXIT_FAILED

    queue_dir = Path(config.queue_dir)
    print(f"run: {config.run_id} - asking the trigger for the lead container", flush=True)
    request_id = submit(queue_dir, request)
    if not _taken(queue_dir, request_id):
        print(
            f"run: the trigger did not take the request within {CLAIM_TIMEOUT_S}s, so nothing "
            "will start the lead. Is the trigger container running? It is the only process "
            "that may start a container, and there is no in-process mode to fall back to.",
            file=sys.stderr,
        )
        return EXIT_FAILED
    networks = len(request.extra_networks) + 1
    print(f"run: the lead container is running ({networks} networks)", flush=True)
    # The lead asks here for its units' store credentials (#162): the admin key is the
    # supervisor's, and the two waits are the same wait, so answering costs the run nothing.
    answer = _await_lead(queue_dir, request_id, timeout=request.timeout_s + 120, config=config)
    if not answer.get("ok"):
        print(
            f"run: the trigger refused the lead container: "
            f"{answer.get('refused') or answer.get('error')}",
            file=sys.stderr,
        )
        return EXIT_FAILED
    outcome = answer["outcome"]
    lead = LeadOutcome(
        exit_code=int(outcome["exit_code"]),
        stdout=str(outcome["stdout"]),
        stderr=str(outcome["stderr"]),
        container=str(outcome["container"]),
        duration_s=float(outcome["duration_s"]),
        timed_out=bool(outcome["timed_out"]),
    )
    # Whatever the lead managed to revoke itself, the run does not end with a live credential
    # (#159): the supervisor holds the admin key, so it sweeps the run's ledger - including
    # units whose lead was killed before it could clean up.
    revoked = sweep_run_credentials(config)
    return _record(config, prepared, lead, request, revoked=revoked)


def sweep_run_credentials(config: Config) -> dict[str, Any]:
    """Revoke every credential this run still has live, and say what happened (#159).

    Idempotent: a credential already gone is not an error, and a sweep that meets one broken
    entry still cleans up the rest. Never raises - a run that failed must not also fail on
    the way out - but what it could not revoke is reported, because a live credential nobody
    mentions is the exact thing this issue is about.
    """
    from .publish import config_from_env
    from .shared_store import CredentialError, IamAdmin, credentials_for, sweep

    live = credentials_for(config.workspace, config.run_id)
    if not live:
        return {"revoked": {}, "refused": {}}
    store = config_from_env(dict(os.environ))
    if store is None:
        return {"revoked": {}, "refused": {entry["name"]: "no store configured" for entry in live}}
    try:
        outcome = sweep(IamAdmin(store), config.workspace, config.run_id)
    except CredentialError as exc:  # pragma: no cover - sweep() already reports per entry
        return {"revoked": {}, "refused": {"*": str(exc)}}
    if outcome.get("refused"):
        print(f"run: credentials still live: {', '.join(sorted(outcome['refused']))}", file=sys.stderr)
    return outcome


def _await_lead(queue_dir: Path, request_id: str, *, timeout: float, config: Config) -> dict[str, Any]:
    """Wait for the lead's result, answering credential requests in between (#162).

    The supervisor is the only process with the deployment's admin key, and the lead is the
    only one that knows when a unit starts and ends. Waiting for one while serving the other is
    what keeps the key out of the container that runs model-driven agents.
    """
    from . import broker as broker_mod

    # The socket the trigger asks on (#416): a credential reaches a container in memory instead
    # of through a file the supervisor wrote. It is served while this run waits, and it is gone
    # when the run is.
    stop = threading.Event()
    socket_thread = threading.Thread(
        target=broker_mod.serve_socket,
        args=(queue_dir, lambda request: _mint_for_unit(config, request)),
        kwargs={"stop": stop},
        daemon=True,
    )
    socket_thread.start()
    try:
        return _await_lead_loop(queue_dir, request_id, timeout=timeout, config=config)
    finally:
        stop.set()
        socket_thread.join(timeout=5)


def _await_lead_loop(queue_dir: Path, request_id: str, *, timeout: float, config: Config) -> dict[str, Any]:
    """Wait for the lead's result, answering the directory broker in between."""
    from . import broker as broker_mod
    from .queue import QueueError

    target = queue_dir / "results" / f"{request_id}.json"
    deadline = time.monotonic() + timeout
    served = 0
    while time.monotonic() < deadline:
        if target.is_file():
            try:
                answer = json.loads(target.read_text(encoding="utf-8"))
            except ValueError as exc:  # pragma: no cover - the trigger writes atomically
                raise QueueError(f"unreadable result for {request_id}: {exc}") from exc
            if served:
                print(f"run: the supervisor answered {served} credential request(s)", flush=True)
            return answer
        if broker_mod.serve_one(queue_dir, lambda request: _mint_for_unit(config, request)):
            served += 1
            continue
        time.sleep(broker_mod.POLL_INTERVAL_S)
    raise QueueError(f"no answer from the lead after {timeout}s for request {request_id}")


def _mint_for_unit(config: Config, request: Any) -> dict[str, Any]:
    """One credential request, decided here: mint for this run's units, revoke, or refuse.

    The grant is built from the run and unit the request names, never taken from the request:
    a lead that asked for a prefix of its choosing would be a lead that widens its own grant.
    A request for another run is refused outright - the broker serves one run at a time, and
    that is the whole reason it exists.
    """
    from .broker import BrokerError
    from .publish import config_from_env
    from .shared_store import (
        CredentialError,
        IamAdmin,
        forget_credential,
        record_credential,
        unit_grant,
    )

    if str(request.run_id) != config.run_id:
        raise BrokerError(f"this supervisor serves run {config.run_id}, not {request.run_id}")
    if not str(request.unit_id).strip():
        raise BrokerError("a credential request must name its unit")
    store = config_from_env(dict(os.environ))
    if store is None:
        raise BrokerError("no store is configured for this deployment")
    name = f"unit-{config.run_id}-{request.unit_id}"
    try:
        if request.action == "revoke":
            IamAdmin(store).revoke(name)
            forget_credential(config.workspace, config.run_id, name)
            return {}
        if request.action != "mint":
            raise BrokerError(f"unknown credential action {request.action!r}")
        credential = IamAdmin(store).mint(
            name, unit_grant(config.run_id, request.unit_id, list(request.inputs)), store.bucket
        )
    except CredentialError as exc:
        raise BrokerError(str(exc)) from None
    # Written down before it is handed over: the sweep at the end of the run reads this ledger
    # and nothing else (#159).
    record_credential(
        config.workspace,
        config.run_id,
        name=name,
        unit_id=request.unit_id,
        access_key=credential.access_key,
    )
    return {"access_key": credential.access_key, "secret_key": credential.secret_key}


def _mint_with_patience(
    admin: Any, name: str, grant: Any, bucket: str, *, attempts: int = 30
) -> Any:
    """Mint a credential, waiting out a store that is still coming up.

    A compose `depends_on` guarantees a container was created, not that its API answers. A run
    that failed in the seconds between the store's container starting and its gateway listening
    reported it as a refused credential, which sends the reader to the wrong place (#162).
    """
    from .shared_store import CredentialError

    last: Exception | None = None
    for attempt in range(attempts):
        try:
            return admin.mint(name, grant, bucket)
        except CredentialError as exc:
            last = exc
            if "403" in str(exc):
                raise  # a refusal is a refusal: waiting will not change it
            if attempt + 1 < attempts:
                time.sleep(1)
    raise CredentialError(f"the store did not answer in time: {last}")


def _taken(queue_dir: Path, request_id: str) -> bool:
    """True once the trigger has claimed the request, or answered it."""
    requests = queue_dir / "requests"
    results = queue_dir / "results"
    deadline = time.monotonic() + CLAIM_TIMEOUT_S
    while time.monotonic() < deadline:
        if (requests / f"{request_id}.json.claimed").exists():
            return True
        if not (requests / f"{request_id}.json").exists() and (results / f"{request_id}.json").exists():
            return True
        time.sleep(0.2)
    return False


def supervise_locally(config: Config, task: str) -> LeadOutcome:
    """The harness's stand-in for the lead container: same argv, same environment.

    Only ``tests/support/local_runtime.py`` sets the flag that reaches this function.
    """
    # No container, so no mounts to create: the run directory is made by the lead, exactly
    # as it is when the run has a container runtime.
    write_control(config, task)
    plain, secret = config.lead_env()
    env = {**os.environ, **plain, **secret}
    started = time.monotonic()
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-m", "orchestra", "lead"],
            env=env,
            capture_output=True,
            text=True,
            timeout=max(config.wallclock_budget_s + 120, 60),
            check=False,
        )
        code, out, err, timed_out = completed.returncode, completed.stdout or "", completed.stderr or "", False
    except subprocess.TimeoutExpired as exc:
        code = 124
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = "timeout"
        timed_out = True
    return LeadOutcome(
        exit_code=code,
        stdout=out,
        stderr=err,
        container=f"local-lead-{config.run_id}",
        duration_s=round(time.monotonic() - started, 3),
        timed_out=timed_out,
    )


def _record(
    config: Config,
    prepared: tuple[roles.Mount, ...],
    lead: LeadOutcome,
    request: ContainerRequest | None = None,
    revoked: dict[str, Any] | None = None,
) -> int:
    """Write what the supervisor saw, say it, and turn it into the run's exit code.

    The mount and network lists are written from the same table the launcher built the
    container from, so a person reading this file is reading what the container actually
    got, not what the compose file says it should have got.
    """
    lead_mounts = roles.mounts("lead", run_id=config.run_id)
    supervisor = {
        "run_id": config.run_id,
        # What the run minted and what it took back (#159): a reader can see that no
        # credential outlived the run, or which one did and why.
        "credentials": revoked or {"revoked": {}, "refused": {}},
        "containers": [{"role": "lead", "name": lead.container, "exit_code": lead.exit_code}],
        "mounts": {
            "supervisor": [_mount_row(mount) for mount in prepared],
            "lead": [_mount_row(mount) for mount in lead_mounts],
        },
        "networks": {
            "lead": [request.network, *request.extra_networks] if request else [],
        },
        "duration_s": lead.duration_s,
        "timed_out": lead.timed_out,
    }
    run_dir = config.run_dir
    with contextlib.suppress(OSError, ValueError):
        (run_dir / SUPERVISOR_FILE).write_text(json.dumps(supervisor, indent=2), encoding="utf-8")
    if lead.stderr.strip():
        print(lead.stderr.rstrip("\n"), file=sys.stderr)
    if lead.stdout:
        sys.stdout.write(lead.stdout if lead.stdout.endswith("\n") else lead.stdout + "\n")
    if lead.timed_out:
        print(
            f"run: the lead container hit its wallclock limit and was removed "
            f"({lead.container})",
            file=sys.stderr,
        )
        return EXIT_FAILED
    _name_containers_in_report(config, lead)
    if lead.exit_code in {EXIT_ACCEPTED, EXIT_REFUSED, EXIT_STOPPED}:
        return lead.exit_code
    return EXIT_FAILED


def _mount_row(mount: roles.Mount) -> dict[str, str]:
    """One row of the recorded mount list. A volume and the inputs have no path of their own."""
    if mount.queue:
        source = "queue"
    elif mount.inputs:
        source = "inputs"
    else:
        source = mount.source
    return {"source": source, "target": mount.target, "mode": mount.mode}


def _name_containers_in_report(config: Config, lead: LeadOutcome) -> None:
    """A person reading the report and a person watching Docker Desktop see the same thing."""
    report = config.run_dir / "report.md"
    with contextlib.suppress(OSError, ValueError):
        if not report.is_file():
            return
        text = report.read_text(encoding="utf-8")
        marker = "## Containers\n"
        if marker in text:
            return
        block = (
            f"\n{marker}\n"
            "| Role | Container | Exit code |\n"
            "| --- | --- | --- |\n"
            f"| lead | `{lead.container}` | {lead.exit_code} |\n"
        )
        report.write_text(text.rstrip("\n") + "\n" + block, encoding="utf-8")


def run_lead(config: Config) -> int:
    """Run the lead of one run, inside its own container. This is the whole of it."""
    from .agents.lead import Lead, RunStopped

    try:
        control = read_control(config)
    except SupervisorError as exc:
        print(f"lead: {exc}", file=sys.stderr)
        return EXIT_FAILED
    task = str(control["task"])
    lead = Lead(config, task, attachments=control.get("attachments") or ())
    try:
        result = lead.execute()
    except RunStopped as exc:
        print(f"lead: the run was stopped: {exc}", file=sys.stderr)
        return EXIT_STOPPED
    finally:
        lead.registry.close()
        lead.catalog.close()
    record_chat_request(config, task, result)
    with contextlib.suppress(OSError, ValueError):
        result_path = config.run_dir / RESULT_FILE
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    # Keep a direct answer on one line so a session can recover it even if the child
    # finished before the console connected.
    print(json.dumps(result, indent=None if "reply" in result else 2))
    return EXIT_ACCEPTED if result["status"] == "accepted" else EXIT_FAILED


def record_chat_request(config: Config, task: str, result: dict[str, Any]) -> None:
    """Add this request to its chat session, so the next one can build on it."""
    path = config.chat_history_path
    if path is None:
        return
    from .session_history import Entry, SessionHistory

    with contextlib.suppress(OSError, ValueError):
        SessionHistory(path).append(
            Entry(
                at=time.time(),
                run_id=str(result.get("run_id") or config.run_id),
                task=task,
                status=str(result.get("status") or "unknown"),
                report=str(result.get("report") or ""),
            )
        )


def hand_back_artifacts(config: Config) -> None:
    """Give the run directory back to the host user when we ran as root.

    The supervisor writes as root because it must hold CAP_SETUID; without this the
    artifacts would land root-owned in the user's checkout.
    """
    owner = os.environ.get("ORCH_UID", "").strip()
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not owner.isdigit():
        return
    uid = int(owner)
    gid = int(os.environ.get("ORCH_GID", owner) or uid)
    with contextlib.suppress(OSError):
        os.chown(config.workspace, uid, gid)
    root = config.run_dir
    for path in [root, *root.rglob("*")]:
        try:
            os.chown(path, uid, gid)
        except OSError:
            continue
