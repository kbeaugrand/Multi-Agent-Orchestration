"""Bounded code execution for agents.

An agent that cannot run anything can only assert. This module gives it one way
to run code, and exactly one: a script executed by the interpreter in a throwaway
directory under the run, with a timeout, rlimits, a minimal environment and no
inherited secrets.

What it does not do is sandbox the process beyond the container. The confinement
below is what keeps a script inside its directory and inside its budget; the
container (read-only root, one writable volume, no network, non-root) is what
keeps it inside the machine. On a host without the container, the directory
confinement is advisory and the docs say so.
"""

from __future__ import annotations

import hashlib
import os
import re
import resource
import shlex
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .registry import Registry
from .sandbox import Sandbox

#: Set only by the test harness (tests/support/local_runtime.py). Not reachable from
#: configuration: no environment variable, no compose setting, no CLI flag.
_HARNESS = False

MAX_STDOUT = 64_000
MAX_STDERR = 16_000
MAX_SCRIPT_BYTES = 200_000
UNIT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class ExecutionError(RuntimeError):
    """Raised when a script cannot be executed at all."""


@dataclass
class ExecResult:
    unit_id: str
    command: list[str]
    cwd: str
    exit_code: int
    duration_s: float
    timed_out: bool
    stdout: str
    stderr: str
    stdout_sha256: str
    files: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "unit_id": self.unit_id,
            "command": self.command,
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "duration_s": round(self.duration_s, 3),
            "timed_out": self.timed_out,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "stdout_sha256": self.stdout_sha256,
            "files": self.files,
        }


def _limits(timeout_s: int, agent_uid: int | None, agent_gid: int | None) -> Callable[[], None]:
    """Return a preexec hook that bounds the child and drops its privileges.

    Dropping to another uid is the barrier that matters: with our own uid the
    child could write the catalog and the registry, whatever the triggers say.
    It only works when we are root and hold CAP_SETUID/CAP_SETGID; otherwise the
    child keeps our uid and the container is the only barrier left, which the
    isolation gate reports instead of hiding.
    """

    def apply() -> None:  # pragma: no cover - runs in the child
        resource.setrlimit(resource.RLIMIT_CPU, (timeout_s + 1, timeout_s + 2))
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024, 768 * 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
        resource.setrlimit(resource.RLIMIT_NPROC, (64, 64))
        if agent_uid and os.geteuid() == 0:
            os.setgroups([])
            os.setgid(agent_gid or agent_uid)
            os.setuid(agent_uid)

    return apply


def _hand_over(path: Path, agent_uid: int | None, agent_gid: int | None) -> None:
    """Give the exec directory to the agent uid, and only that directory."""
    if not agent_uid or os.geteuid() != 0:
        return
    for target in (path, *path.rglob("*")):
        try:
            os.chown(target, agent_uid, agent_gid or agent_uid)
        except OSError:
            continue


def _env(exec_dir: Path) -> dict[str, str]:
    """The smallest environment a Python process needs, and nothing else."""
    src = str(Path(__file__).resolve().parent.parent)
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "PYTHONPATH": src,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "PYTHONNOUSERSITE": "1",
        "LANG": "C.UTF-8",
        "HOME": str(exec_dir),
        "TMPDIR": str(exec_dir / ".tmp"),
        # The unit records the call it is waiting on here (#177). The console reads the
        # workspace, and this directory is inside it.
        "ORCH_UNIT_DIR": str(exec_dir),
    }


def run_python(
    config: Config,
    sandbox: Sandbox,
    registry: Registry | None,
    unit_id: str,
    script: str,
    *,
    timeout_s: int | None = None,
    run_id: str | None = None,
) -> ExecResult:
    """Run ``script`` in its own directory and return what happened."""
    if not script.strip():
        raise ExecutionError("empty script")
    if not UNIT_ID.match(unit_id):
        # The unit id becomes a path segment: a crafted one would place the run
        # directory outside its own tree, still inside the workspace, which is
        # exactly the kind of quiet escape the sandbox is meant to prevent.
        raise ExecutionError(f"invalid unit id: {unit_id!r}")
    payload = script.encode("utf-8")
    if len(payload) > MAX_SCRIPT_BYTES:
        raise ExecutionError(f"script larger than {MAX_SCRIPT_BYTES} bytes")

    run = run_id or config.run_id
    rel_dir = f"runs/{run}/exec/{unit_id}"
    sandbox.write_text(f"{rel_dir}/main.py", script)
    sandbox.write_text(f"{rel_dir}/.tmp/.keep", "")
    exec_dir = sandbox.wpath(rel_dir, write=True)
    agent_uid = config.agent_uid if os.geteuid() == 0 else None
    agent_gid = config.agent_gid if agent_uid else None
    _hand_over(exec_dir, agent_uid, agent_gid)

    if config.queue_dir:
        return _through_queue(config, unit_id, rel_dir, registry, run)
    if config.launcher_socket:
        return _through_launcher(config, unit_id, rel_dir, registry, run)
    if not _HARNESS:
        # A unit never runs inside the orchestrator's own process. There used to be a third
        # path that did exactly that, and it was the reason a person watching Docker Desktop
        # saw no worker and no verifier: the run worked, in one container. A deployment either
        # starts containers or it does not run.
        raise ExecutionError(
            "no container runtime is configured: set ORCH_QUEUE_DIR (the trigger starts the "
            "containers) or ORCH_LAUNCHER_SOCKET (the launcher does). A unit never runs inside "
            "the orchestrator's own process."
        )

    # The test harness's stand-in for a container runtime (tests/support/local_runtime.py).
    # Nothing in the configuration reaches this line: no environment variable sets it, and a
    # test asserts that a run with neither a queue nor a launcher socket fails instead.
    command = [sys.executable, "-I", "-S", "main.py"]
    budget = timeout_s or config.exec_timeout_s
    started = time.monotonic()
    timed_out = False
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            command,
            cwd=str(exec_dir),
            env=_env(exec_dir),
            capture_output=True,
            timeout=budget,
            check=False,
            preexec_fn=_limits(budget, agent_uid, agent_gid),
        )
        exit_code = completed.returncode
        out = completed.stdout.decode("utf-8", errors="replace")
        err = completed.stderr.decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        out = (exc.stdout or b"").decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else ""
        err = f"timeout after {budget}s"
    duration = time.monotonic() - started

    stdout = out[:MAX_STDOUT]
    stderr = err[:MAX_STDERR]
    digest = hashlib.sha256(stdout.encode("utf-8")).hexdigest()
    files = sorted(
        str(p.relative_to(exec_dir))
        for p in exec_dir.rglob("*")
        if p.is_file() and p.name != "main.py"
    )

    result = ExecResult(
        unit_id=unit_id,
        command=command,
        cwd=rel_dir,
        exit_code=exit_code,
        duration_s=duration,
        timed_out=timed_out,
        stdout=stdout,
        stderr=stderr,
        stdout_sha256=digest,
        files=files,
    )
    sandbox.write_text(f"{rel_dir}/result.json", _json(result.as_dict()))
    if registry is not None:
        registry.record_exec(
            run_id=run,
            unit_id=unit_id,
            command=shlex.join(command),
            exit_code=exit_code,
            duration_ms=int(duration * 1000),
            stdout_sha256=digest,
            stdout_truncated=len(out) > MAX_STDOUT,
        )
    return result


def store_access(run_id: str, unit_id: str, inputs: list[str],
                 env: dict[str, str] | None = None,
                 workspace: Path | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """The store environment one unit is given, or nothing when the run did not ask for one.

    The switch is ``ORCH_SHARED_STORE``, the same one the sandbox reads: a deployment may well
    have a store configured for pages and still run its units without the shared area, and
    minting a credential for every unit in that case would both fail where the store refuses to
    mint and hand out credentials nobody asked for. The isolation check found exactly that.

    The credential is minted here, by the orchestrator, which is the only process holding the
    deployment's admin key: a credential that could mint could grant itself any prefix. A store
    that is asked for and refuses to mint fails the unit by name - running it without the shared
    area would write artefacts where nobody else can see them.
    """
    from .publish import config_from_env
    from .sandbox import _truthy
    from .shared_store import CredentialError, IamAdmin, record_credential, unit_env, unit_grant

    environment = dict(os.environ if env is None else env)
    if not _truthy(environment.get("ORCH_SHARED_STORE")):
        return {}, {}
    config = config_from_env(environment)
    if config is None:
        return {}, {}
    name = f"unit-{run_id}-{unit_id}"
    broker_dir = str(environment.get("ORCH_BROKER_DIR", "")).strip()
    if broker_dir:
        # The lead does not hold the admin key (Kevin's decision, #159): it asks the supervisor,
        # which mints, records the credential in the run's ledger and answers (#162).
        from .broker import BrokerError, Request, ask
        from .shared_store import Credential

        try:
            answer = ask(
                Path(broker_dir), Request("mint", run_id, unit_id, tuple(str(item) for item in inputs))
            )
        except BrokerError as exc:
            raise ExecutionError(f"{unit_id}: no credential from the supervisor: {exc}") from None
        if not answer.get("ok"):
            raise ExecutionError(
                f"{unit_id}: the store refused to mint a credential for this unit: "
                f"{answer.get('refused', 'no reason given')}"
            )
        credential = Credential(name, str(answer["access_key"]), str(answer["secret_key"]))
    else:
        try:
            credential = IamAdmin(config).mint(name, unit_grant(run_id, unit_id, inputs), config.bucket)
        except CredentialError as exc:
            raise ExecutionError(
                f"{unit_id}: the store refused to mint a credential for this unit: {exc}"
            ) from None
    # Written down before it is handed over (#159): a credential nobody recorded is one
    # nothing can revoke, and the ledger is what the run-end sweep reads.
    if workspace is not None and not broker_dir:
        # A credential the supervisor minted is already in the run's ledger: it wrote it before
        # it answered, which is the point of minting there.
        record_credential(workspace, run_id, name=name, unit_id=unit_id, access_key=credential.access_key)
    plain, secret = unit_env(run_id, unit_id, credential, config)
    plain["ORCH_SHARED_STORE"] = "1"
    plain["ORCH_RUN_ID"] = run_id
    return plain, secret


def _revoke_unit_credential(config: Config, run_id: str, unit_id: str) -> None:
    """Take the unit's credential back as soon as the unit is done, however it ended (#159).

    A refusal here never fails the unit: the unit has already run, and the run-end sweep will
    try again with the supervisor's own key. What it must not do is stay quiet - the record
    says which credential survived and why.
    """
    from .publish import config_from_env
    from .shared_store import CredentialError, IamAdmin, forget_credential

    name = f"unit-{run_id}-{unit_id}"
    broker_dir = str(os.environ.get("ORCH_BROKER_DIR", "")).strip()
    if broker_dir:
        from .broker import BrokerError, Request, ask

        try:
            answer = ask(Path(broker_dir), Request("revoke", run_id, unit_id), timeout_s=30.0)
        except BrokerError as exc:
            print(f"store: the credential of {unit_id} was not revoked: {exc}", file=sys.stderr)
            return
        if not answer.get("ok"):
            print(
                f"store: the credential of {unit_id} was not revoked: {answer.get('refused', '')}",
                file=sys.stderr,
            )
        return
    store = config_from_env(dict(os.environ))
    if store is None:
        return
    try:
        IamAdmin(store).revoke(name)
    except CredentialError as exc:
        print(f"store: the credential of {unit_id} was not revoked: {exc}", file=sys.stderr)
        return
    forget_credential(config.workspace, run_id, name)


def _through_queue(
    config: Config, unit_id: str, rel_dir: str, registry: Registry | None, run: str
) -> ExecResult:
    """Run the script in a sibling container, through the request queue.

    The orchestrator has no Docker socket and no network to the trigger: it writes
    one request file and reads one answer file. The trigger validates every field
    and builds the container itself.
    """
    from .launcher import ContainerRequest
    from .queue import await_result, submit

    # The unit's credential, minted here and handed over: the container joins the store
    # network only when there is a store to reach, and reaches nothing else. The run's
    # workspace is where the ledger lives, so the credential can be revoked later (#159).
    store_env, store_secret = store_access(run, unit_id, [], workspace=config.workspace)
    # The unit directory is the mount at /unit, so that is where its call file goes (#177).
    # The network decision is the credential's, not the environment's: a unit with no store
    # still gets this one variable and must still reach nothing.
    network = "store" if store_env else "none"
    store_env = {**store_env, "ORCH_UNIT_DIR": "/unit"}
    queue_dir = Path(config.queue_dir)
    request_id = submit(
        queue_dir,
        ContainerRequest(
            unit_id=unit_id,
            image=config.launcher_image,
            argv=["python", "-I", "-S", "main.py"],
            unit_path=rel_dir,
            timeout_s=config.exec_timeout_s,
            network=network,
            env=store_env,
            secret_env=store_secret,
        ),
    )
    try:
        answer = await_result(queue_dir, request_id, timeout=config.exec_timeout_s + 60)
    finally:
        _revoke_unit_credential(config, run, unit_id)
    if not answer.get("ok"):
        raise ExecutionError(
            f"trigger refused the request: {answer.get('refused') or answer.get('error')}"
        )
    outcome = answer["outcome"]
    result = ExecResult(
        unit_id=unit_id,
        command=["trigger", config.launcher_image, "python", "-I", "-S", "main.py"],
        cwd=rel_dir,
        exit_code=int(outcome["exit_code"]),
        duration_s=float(outcome["duration_s"]),
        timed_out=bool(outcome["timed_out"]),
        stdout=str(outcome["stdout"]),
        stderr=str(outcome["stderr"]),
        stdout_sha256=hashlib.sha256(str(outcome["stdout"]).encode("utf-8")).hexdigest(),
        files=[],
    )
    if registry is not None:
        registry.record_exec(
            run_id=run,
            unit_id=unit_id,
            command=" ".join(result.command),
            exit_code=result.exit_code,
            duration_ms=int(result.duration_s * 1000),
            stdout_sha256=result.stdout_sha256,
            stdout_truncated=len(result.stdout) >= MAX_STDOUT,
        )
    return result


def _through_launcher(
    config: Config, unit_id: str, rel_dir: str, registry: Registry | None, run: str
) -> ExecResult:
    """Run the script in a sibling container: no shared mount, no shared uid.

    The orchestrator does not hold the Docker socket; it asks the launcher, which
    validates the request and builds the container itself.
    """
    from .launcher import ContainerRequest, call

    store_env, store_secret = store_access(run, unit_id, [])
    # Same reasons as the queue path: the mount at /unit (#177), and the network decision
    # stays the credential's.
    network = "store" if store_env else "none"
    store_env = {**store_env, "ORCH_UNIT_DIR": "/unit"}
    response = call(
        Path(config.launcher_socket),
        ContainerRequest(
            unit_id=unit_id,
            image=config.launcher_image,
            argv=["python", "-I", "-S", "main.py"],
            unit_path=rel_dir,
            timeout_s=config.exec_timeout_s,
            network=network,
            env=store_env,
            secret_env=store_secret,
        ),
    )
    if not response.get("ok"):
        raise ExecutionError(f"launcher refused the request: {response.get('refused') or response.get('error')}")
    outcome = response["outcome"]
    result = ExecResult(
        unit_id=unit_id,
        command=["launcher", config.launcher_image, "python", "-I", "-S", "main.py"],
        cwd=rel_dir,
        exit_code=int(outcome["exit_code"]),
        duration_s=float(outcome["duration_s"]),
        timed_out=bool(outcome["timed_out"]),
        stdout=str(outcome["stdout"]),
        stderr=str(outcome["stderr"]),
        stdout_sha256=hashlib.sha256(str(outcome["stdout"]).encode("utf-8")).hexdigest(),
        files=[],
    )
    if registry is not None:
        registry.record_exec(
            run_id=run,
            unit_id=unit_id,
            command=" ".join(result.command),
            exit_code=result.exit_code,
            duration_ms=int(result.duration_s * 1000),
            stdout_sha256=result.stdout_sha256,
            stdout_truncated=len(result.stdout) >= MAX_STDOUT,
        )
    return result


def _json(payload: object) -> str:
    import json

    return json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
