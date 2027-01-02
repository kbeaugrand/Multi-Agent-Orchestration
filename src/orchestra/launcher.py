"""The launcher: the one place allowed to talk to the Docker daemon.

Agents, code and (later) MCP servers run in throwaway sibling containers. The
orchestrator never mounts the Docker socket - an agent that could reach it would
own the host. Instead every request goes through this module, which accepts a
narrow schema and builds the container itself: the image comes from an allowlist,
the mounts are derived from a unit id, and the flags that would undo the isolation
(privileged, host network, the socket, a device) are refused rather than passed
through.

This module builds and validates. Executing the request is the next step of #15,
and the reason it is separated is that the validation is the part worth testing
without a daemon.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets as _secrets
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import roles
from .roles import Mount, RoleError

IMAGE_ALLOWLIST = frozenset(
    {
        "orchestra-demo:local",
        "python:3.12-slim",
        # The Playwright MCP server (#200). A manifest names its own image, and the trigger
        # refuses anything not on this list, so the browser server has to be here - it is
        # still the trigger that decides, and the role still decides the network.
        "orchestra-mcp-playwright:local",
    }
)

UNIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
#: The most a container may be asked to run, unless the deployment raises it. A safety rail,
#: not a policy: the lead of a real-model run takes longer than fifteen minutes, and a cap
#: nobody can raise silently ends those runs (#187).
MAX_TIMEOUT_ENV = "ORCH_MAX_CONTAINER_TIMEOUT_S"
DEFAULT_MAX_TIMEOUT_S = 7200


def max_timeout_s(environment: dict[str, str] | None = None) -> int:
    """The ceiling for one container, from the deployment, with a sane default."""
    env = os.environ if environment is None else environment
    raw = str(env.get(MAX_TIMEOUT_ENV, "")).strip()
    if not raw:
        return DEFAULT_MAX_TIMEOUT_S
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_TIMEOUT_S
    return value if value >= 60 else DEFAULT_MAX_TIMEOUT_S


#: Kept for the callers that import it, and equal to the default the deployment can raise.
MAX_TIMEOUT_S = DEFAULT_MAX_TIMEOUT_S
#: Creating a container and attaching a network are one call to the daemon, not a run:
#: a slow image pull is not what this bounds, and a stuck daemon must not hold the trigger.
CONNECT_TIMEOUT_S = 120
TMPFS = "/tmp:rw,noexec,nosuid,size=32m"  # noqa: S108 - a container tmpfs, not the host's

# Matched as prefixes, so ``--network=host`` is caught as well as ``--network host``.
FORBIDDEN_PREFIXES = (
    "--privileged",
    "--cap-add",
    "--device",
    "--network",  # the network is chosen here, never by the caller
    "--pid",
    "--ipc",
    "--userns",
    "--volume",  # mounts are derived, not requested
    "--mount",
    "--security-opt",
    "--user",
    "-v",
)


def _carries_container_flag(token: str) -> bool:
    """Whether an argv token asks docker for something, rather than for the program.

    A flag is the token itself or the token with its value after ``=``: ``--user 0`` and
    ``--user=0`` are both refused, while a program's own ``--user-data-dir`` is not. A
    prefix match alone refused the second along with the first, which is the kind of
    over-refusal that makes a real flag look like a security problem (#200).
    """
    return any(token == prefix or token.startswith(f"{prefix}=") for prefix in FORBIDDEN_PREFIXES)


class LaunchRefused(PermissionError):
    """Raised when a request asks for something the launcher will not do."""


#: A request stream is a few JSON-RPC messages, not a payload channel.
STDIN_LIMIT_BYTES = 64_000


@dataclass(frozen=True)
class ContainerRequest:
    """What a caller may ask for. Nothing else is accepted."""

    unit_id: str
    image: str
    argv: list[str]
    #: Which role the container plays: a unit, the lead. The role decides the mounts and
    #: the networks, so a caller chooses a role rather than a shape.
    role: str = "unit"
    #: The run the container belongs to. Every role's mounts are relative to it.
    run_id: str = ""
    #: The inputs path as this process sees it. A role that mounts the inputs needs it,
    #: and the deployment's host path (ORCH_HOST_INPUTS) wins when it is set.
    inputs: str = ""
    unit_path: str = ""  # relative to the workspace; a unit's own directory
    timeout_s: int = 30
    network: str = "none"
    #: Networks beyond the first. A Docker container joins one network when it is created
    #: and the rest afterwards, which is why the launcher creates and starts in two steps
    #: for a role that needs more than one.
    extra_networks: tuple[str, ...] = ()
    #: References to entries the launcher mounts for the container. Never values: the
    #: value goes to its own file, and this field is a name (#338).
    mount_refs: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    #: Environment the container reads but that never appears in argv: `docker run --env NAME`
    #: takes the value from the docker client's own environment, which the launcher sets for
    #: that one call. A store credential goes here, so it is not visible in `ps` on the host.
    secret_env: dict[str, str] = field(default_factory=dict)
    #: Values handed over by path instead of by value, for the path that goes through the
    #: request queue: the orchestrator writes each value to a file only its user can read, the
    #: launcher reads it, and the file is removed once the container is gone. A queued request
    #: is a file on disk, and a credential in it would be one more copy with no owner.
    secret_env_files: dict[str, str] = field(default_factory=dict)
    #: The queue directory whose broker holds this run's credentials (#416). When it is set, the
    #: launcher asks the supervisor over the broker socket, in memory, instead of being handed a
    #: value by file: the credential then never exists on disk, which is what the clear-text
    #: storage rule is about. A path, not a secret, so a queued request may carry it.
    broker_queue: str = ""
    #: Requests written to the container's stdin, one JSON-RPC message per line.
    #: Empty means no stdin stream at all, which is what a plain command wants.
    stdin: str = ""
    #: How long to hold the stream open after the last message (#200). A server that answers
    #: in milliseconds does not care; a browser that launches Chromium does. Closing at once
    #: made the server see end-of-input while the call was still running, and it exited
    #: cleanly with no answer - which looked like a broken server.
    stdin_linger_s: float = 0.0
    #: `/dev/shm` for the container, when the process needs a real one (#200). Chromium
    #: crashes on the 64 MB default, and the crash reads as "the browser closed" rather than
    #: as a missing mount option.
    shm_size: str = ""
    #: How many answer lines to wait for before closing the stream (#200). A session knows
    #: how many requests it sent; a server that has answered them all is done, and waiting
    #: for the linger would only make the container sit idle until its timeout.
    stdin_expect_lines: int = 0


def validate(request: ContainerRequest, *, workspace: Path, store: Path) -> None:
    """Refuse anything that would give the container a way out."""
    if not UNIT.match(request.unit_id):
        raise LaunchRefused(f"invalid unit id: {request.unit_id!r}")
    try:
        role = roles.get(request.role)
    except RoleError as exc:
        raise LaunchRefused(str(exc)) from None
    if request.run_id and not re.match(r"^[a-z0-9][a-z0-9-]{5,40}$", request.run_id):
        raise LaunchRefused(f"invalid run id: {request.run_id!r}")
    if role.name != "unit" and not request.run_id:
        raise LaunchRefused(f"a {role.name} container needs the run it belongs to")
    if request.unit_path:
        candidate = Path(request.unit_path)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise LaunchRefused(f"invalid unit path: {request.unit_path!r}")
    if request.image not in IMAGE_ALLOWLIST:
        raise LaunchRefused(f"image not in the allowlist: {request.image!r}")
    if not request.argv:
        raise LaunchRefused("empty command")
    if len(request.stdin.encode("utf-8")) > STDIN_LIMIT_BYTES:
        raise LaunchRefused(f"stdin is limited to {STDIN_LIMIT_BYTES} bytes")
    for token in request.argv:
        if _carries_container_flag(token):
            raise LaunchRefused(f"argv may not carry container flags: {token!r}")
    if request.network not in role.networks:
        raise LaunchRefused(f"network not allowed for a {role.name}: {request.network!r}")
    for extra in request.extra_networks:
        if extra not in role.networks:
            raise LaunchRefused(f"network not allowed for a {role.name}: {extra!r}")
    if len({request.network, *request.extra_networks}) != len([request.network, *request.extra_networks]):
        raise LaunchRefused("a network is asked for twice")
    ceiling = max_timeout_s()
    if not 1 <= request.timeout_s <= ceiling:
        raise LaunchRefused(
            f"timeout out of range: {request.timeout_s} (this deployment allows at most "
            f"{ceiling}s; raise {MAX_TIMEOUT_ENV} to allow longer)"
        )
    for key in request.env:
        if not re.match(r"^[A-Z][A-Z0-9_]{0,63}$", key):
            raise LaunchRefused(f"invalid environment name: {key!r}")
    for key in request.secret_env:
        if not re.match(r"^[A-Z][A-Z0-9_]{0,63}$", key):
            raise LaunchRefused(f"invalid environment name: {key!r}")
    for key, path in request.secret_env_files.items():
        if not re.match(r"^[A-Z][A-Z0-9_]{0,63}$", key):
            raise LaunchRefused(f"invalid environment name: {key!r}")
        try:
            mode = Path(path).stat().st_mode
        except OSError as exc:
            raise LaunchRefused(f"credential file for {key!r} is not readable: {exc}") from None
        if mode & 0o077:
            raise LaunchRefused(
                f"credential file for {key!r} is readable by others: {path}"
            )
    both = sorted(set(request.env) & (set(request.secret_env) | set(request.secret_env_files)))
    if both:
        raise LaunchRefused(f"environment set twice: {both[0]!r}")
    unit_dir = workspace / "runs" / "exec" / request.unit_id
    if store in unit_dir.parents or unit_dir == store:
        raise LaunchRefused("the unit directory may not contain the store")


def volume_mount(volume: str, mount: roles.Mount) -> list[str]:
    """The argv for one mount of the workspace volume.

    A role names a directory of the workspace, and a named volume cannot be narrowed with
    ``-v``: ``volume-subpath`` is the option that keeps each role's isolation intact once
    the workspace stops being a directory (#184). It needs Docker Engine 26.0 or newer, and
    it refuses a subdirectory that does not exist - the good failure, where a bind source
    the daemon creates is a silent empty mount. A role that mounts the whole workspace
    asks for no subpath.
    """
    if not mount.source:
        return ["-v", f"{volume}:{mount.target}:{mount.mode}"]
    options = [
        "type=volume",
        f"src={volume}",
        f"dst={mount.target}",
        f"volume-subpath={mount.source}",
    ]
    if mount.mode == "ro":
        options.append("ro")
    return ["--mount", ",".join(options)]


def docker_args(
    request: ContainerRequest,
    *,
    workspace: Path,
    name: str,
    mounts: tuple[Mount, ...],
    network: str = "none",
    workspace_volume: str = "",
    verb: str = "run",
    extra_env_names: tuple[str, ...] = (),
) -> list[str]:
    """Build the ``docker`` argv for a validated request.

    Everything that keeps the container small is set here and cannot be overridden
    by the caller: no privileged, no capabilities, no network unless the role declares
    one, only the role's own mounts, a read-only root, a pids limit, and ``--rm`` so
    nothing survives.
    """
    args = [
        "docker",
        verb,
        "--rm",
        # -i only when there is something to say: a command with no stdin should not
        # wait on a stream nobody will close.
        *(["-i"] if request.stdin else []),
        "--name",
        name,
        "--network",
        network,
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges:true",
        "--pids-limit",
        "128",
        "--memory",
        "512m",
        "--user",
        "10001:10001",
        "--workdir",
        roles.get(request.role).workdir,
        "--tmpfs",
        TMPFS,  # noexec, nosuid, bounded: a scratch space, not a hiding place
        # The image's own entrypoint would swallow the command, so the first argv
        # element becomes the entrypoint and the rest its arguments.
        "--entrypoint",
        request.argv[0],
        # A browser needs more than the 64 MB default, and only asks for it (#200).
        *(["--shm-size", request.shm_size] if request.shm_size else []),
    ]
    for mount in mounts:
        if mount.queue:
            # A named volume: the daemon resolves it, not this container's filesystem.
            args += ["-v", f"{roles.queue_volume()}:{mount.target}:{mount.mode}"]
        elif mount.inputs:
            args += ["-v", f"{roles.inputs_source(request.inputs)}:{mount.target}:{mount.mode}"]
        elif workspace_volume:
            args += volume_mount(workspace_volume, mount)
        else:
            args += ["-v", f"{workspace / mount.source}:{mount.target}:{mount.mode}"]
    for key, value in sorted(request.env.items()):
        args += ["--env", f"{key}={value}"]
    # Name only: the value travels in the docker client's environment, never in argv. A
    # credential the broker hands over at launch is named here too, by its name.
    for key in sorted({*request.secret_env, *request.secret_env_files, *extra_env_names}):
        args += ["--env", key]
    args.append(request.image)
    args += request.argv[1:]
    return args


@dataclass
class LaunchOutcome:
    unit_id: str
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    timed_out: bool
    container: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_lingering(
    args: list[str],
    *,
    stdin_text: str,
    linger_s: float,
    expect_lines: int,
    timeout_s: int,
    env: dict[str, str],
    popen: Any = None,
) -> subprocess.CompletedProcess:
    """Run a container, write its input, and keep the stream open until it has answered (#200).

    `subprocess.run(input=...)` writes everything and closes the stream in the same breath.
    A server that answers instantly never notices; a browser that launches Chromium reads
    end-of-input first, treats it as a shutdown, and exits 0 with the call unanswered.

    So the stream closes on the condition the caller knows: when `expect_lines` answers have
    arrived, or after `linger_s` when the caller did not say. The container is still bounded
    by `timeout_s`, and a container that overruns is killed and reported as a timeout.
    """
    spawn = popen or subprocess.Popen
    process = spawn(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    chunks: list[str] = []
    try:
        assert process.stdin is not None and process.stdout is not None and process.stderr is not None

        def _read() -> None:
            assert process.stdout is not None
            for line in process.stdout:
                chunks.append(line)

        reader = threading.Thread(target=_read, daemon=True)
        reader.start()
        process.stdin.write(stdin_text)
        process.stdin.flush()
        started = time.monotonic()
        while True:
            if process.poll() is not None:
                break
            answered = sum(1 for line in chunks if line.strip())
            if expect_lines and answered >= expect_lines:
                break
            if not expect_lines and time.monotonic() - started >= linger_s:
                break
            if time.monotonic() - started >= timeout_s:
                raise subprocess.TimeoutExpired(args, timeout_s)
            time.sleep(0.05)
        with contextlib.suppress(OSError, ValueError):
            process.stdin.close()
        process.wait(timeout=max(1.0, float(timeout_s)))
        reader.join(timeout=2.0)
        err = process.stderr.read()
        return subprocess.CompletedProcess(args, process.returncode, "".join(chunks), err)
    except subprocess.TimeoutExpired:
        process.kill()
        with contextlib.suppress(Exception):
            process.wait(timeout=10)
        raise subprocess.TimeoutExpired(args, timeout_s, output="".join(chunks), stderr="") from None


def execute(
    request: ContainerRequest,
    *,
    workspace: Path,
    store: Path,
    runner: Any = subprocess.run,
    clock: Any = time.monotonic,
    popen: Any = None,
) -> LaunchOutcome:
    """Validate, run one container, remove it. The only place that talks to Docker."""
    validate(request, workspace=workspace, store=store)
    if request.mount_refs:
        # Secrets are handed to a container by the launcher, and the launcher has no
        # vault. Refusing is better than silently dropping them and pretending.
        raise LaunchRefused("secret references are not wired into the launcher yet")

    role = roles.get(request.role)
    try:
        if role.name == "unit":
            # A unit's directory is created here: the request names it and nothing else
            # owns it. Every other role is prepared by the process that owns the workspace
            # (the supervisor), and the trigger only checks that it is there - it must not
            # write into another container's run directory.
            prepared = roles.prepare(
                request.role,
                workspace=workspace,
                run_id=request.run_id,
                unit_id=request.unit_id,
                unit_path=request.unit_path,
            )
        else:
            prepared = roles.mounts(
                request.role,
                run_id=request.run_id,
                unit_id=request.unit_id,
                unit_path=request.unit_path,
            )
            # An image can add a workspace-level mount (#180 added `profile`), and an
            # existing workspace would then refuse every run. Those directories are
            # scaffolding; a run directory is still the run's alone.
            roles.ensure_scaffolding(prepared, workspace)
            roles.require_sources(prepared, workspace)
        if any(mount.queue for mount in prepared):
            # Fail here, as a refusal with a reason, rather than inside the argv builder.
            roles.queue_volume()
        if any(mount.inputs for mount in prepared):
            roles.inputs_source(request.inputs)
    except (RoleError, OSError) as exc:
        raise LaunchRefused(str(exc)) from None
    networks = [roles.network_name(name) for name in (request.network, *request.extra_networks)]
    name = roles.container_name(role.name, request.unit_id, _secrets.token_hex(4))
    volume = roles.workspace_volume()
    inside = Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    if not volume and inside and any(
        not mount.queue and not mount.inputs for mount in prepared
    ):
        # With a directory workspace the daemon resolves the bind source on the host, not
        # inside this container, so a launcher in a container cannot know that path. The
        # failure would surface much later as an empty directory inside a container nobody
        # is looking at, so it is a refusal here - and the answer is a volume name, which
        # the daemon resolves itself (#184).
        raise LaunchRefused(
            f"{roles.WORKSPACE_VOLUME_ENV} is not set: this trigger runs in a container and "
            "this deployment keeps the workspace in a directory, so the daemon would resolve "
            "the bind source on the host and give the container an empty mount"
        )
    if inside and any(mount.inputs for mount in prepared) and not os.environ.get(roles.INPUTS_HOST_ENV, "").strip():
        # Same reason for the inputs: the fallback is this process's own path, which the
        # daemon creates on the host as an empty directory the lead then reads as its corpus.
        raise LaunchRefused(
            f"{roles.INPUTS_HOST_ENV} is not set: this trigger runs in a container, and the "
            "daemon would resolve the inputs on the host, giving the container an empty /data"
        )
    broker_env: dict[str, str] = {}
    if request.broker_queue:
        from .broker import BrokerError, ask_socket

        try:
            broker_env = ask_socket(
                Path(request.broker_queue),
                run_id=request.run_id,
                unit_id=request.unit_id,
                inputs=(request.inputs,) if request.inputs else (),
            )
        except BrokerError as exc:
            # No credential, no container: starting it without one would fail inside the unit,
            # where the reason reads as a store problem instead of a broker problem.
            raise LaunchRefused(
                f"no credential for {request.unit_id or 'this container'}: {exc}"
            ) from None
    secret_env = dict(request.secret_env)
    for key, path in request.secret_env_files.items():
        secret_env[key] = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    secret_env.update(broker_env)
    # The values of `--env NAME` come from here. The launcher's own environment is
    # passed through so docker keeps finding its configuration.
    docker_env = {**os.environ, **secret_env}
    started = clock()
    timed_out = False
    try:
        if len(networks) == 1:
            args = docker_args(
                request, workspace=workspace, name=name, mounts=prepared,
                network=networks[0], workspace_volume=volume,
                extra_env_names=tuple(sorted(broker_env)),
            )
            if request.stdin and (request.stdin_linger_s > 0 or request.stdin_expect_lines > 0):
                completed = _run_lingering(
                    args,
                    stdin_text=request.stdin,
                    linger_s=request.stdin_linger_s,
                    expect_lines=request.stdin_expect_lines,
                    timeout_s=request.timeout_s,
                    env=docker_env,
                    popen=popen,
                )
            else:
                completed = runner(
                    args,
                    capture_output=True,
                    timeout=request.timeout_s,
                    check=False,
                    text=True,
                    env=docker_env,
                    **({"input": request.stdin} if request.stdin else {}),
                )
        else:
            # A container joins one network when it is created; the rest are attached
            # before it starts. The lead needs the memory database, the vault, the store
            # and the model relay, and merging those into one network would make each of
            # them reachable from the others - which is what the split prevents.
            created = runner(
                docker_args(
                    request, workspace=workspace, name=name, mounts=prepared,
                    network=networks[0], workspace_volume=volume, verb="create",
                    extra_env_names=tuple(sorted(broker_env)),
                ),
                capture_output=True,
                timeout=CONNECT_TIMEOUT_S,
                check=False,
                text=True,
                env=docker_env,
            )
            if int(created.returncode) != 0:
                raise LaunchRefused(
                    f"docker create failed: {(created.stderr or created.stdout or '').strip()[:400]}"
                )
            for extra in networks[1:]:
                attached = runner(
                    ["docker", "network", "connect", extra, name],
                    capture_output=True,
                    timeout=CONNECT_TIMEOUT_S,
                    check=False,
                    text=True,
                    env=docker_env,
                )
                if int(attached.returncode) != 0:
                    runner(["docker", "rm", "-f", name], capture_output=True, check=False)
                    raise LaunchRefused(
                        f"the container could not join {extra}: "
                        f"{(attached.stderr or attached.stdout or '').strip()[:400]}"
                    )
            completed = runner(
                ["docker", "start", "-a", name],
                capture_output=True,
                timeout=request.timeout_s,
                check=False,
                text=True,
                env=docker_env,
            )
        code = int(completed.returncode)
        out, err = completed.stdout or "", completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        code = 124
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = (
            f"timeout after {request.timeout_s}s; container removed. The run was stopped by "
            f"its wall-clock budget (ORCH_WALLCLOCK_BUDGET_S) or by {MAX_TIMEOUT_ENV}: raise "
            "the one that is too small, and the run directory keeps what was already done"
        )
        runner(["docker", "rm", "-f", name], capture_output=True, check=False)
    finally:
        # A credential handed over by path lives exactly as long as the container it was for.
        for path in request.secret_env_files.values():
            Path(path).unlink(missing_ok=True)

    return LaunchOutcome(
        unit_id=request.unit_id,
        exit_code=code,
        stdout=out[-64_000:],
        stderr=err[-16_000:],
        duration_s=round(clock() - started, 3),
        timed_out=timed_out,
        container=name,
    )


def handle(line: str, *, workspace: Path, store: Path, runner: Any = subprocess.run) -> str:
    """One request, one response. Kept pure so it can be tested without a socket."""
    try:
        payload = json.loads(line)
    except ValueError:
        return json.dumps({"ok": False, "error": "malformed request"})
    if not isinstance(payload, dict):
        return json.dumps({"ok": False, "error": "request must be an object"})
    try:
        request = ContainerRequest(
            unit_id=str(payload["unit_id"]),
            image=str(payload["image"]),
            argv=[str(part) for part in payload["argv"]],
            role=str(payload.get("role", "unit")),
            run_id=str(payload.get("run_id", "")),
            extra_networks=tuple(str(name) for name in payload.get("extra_networks", ())),
            timeout_s=int(payload.get("timeout_s", 30)),
            network=str(payload.get("network", "none")),
            stdin_linger_s=float(payload.get("stdin_linger_s", 0.0)),
            stdin_expect_lines=int(payload.get("stdin_expect_lines", 0)),
            shm_size=str(payload.get("shm_size", "")),
            # `secrets` is what the field was called before #338: a queue volume outlives
            # a rebuild, so a request written by the previous version still parses.
            mount_refs=tuple(
                str(ref) for ref in (payload.get("mount_refs") or payload.get("secrets") or ())
            ),
            env={str(k): str(v) for k, v in dict(payload.get("env", {})).items()},
        )
    except (KeyError, TypeError, ValueError) as exc:
        return json.dumps({"ok": False, "error": f"bad request: {exc}"})
    try:
        outcome = execute(request, workspace=workspace, store=store, runner=runner)
    except LaunchRefused as exc:
        return json.dumps({"ok": False, "refused": str(exc)})
    return json.dumps({"ok": True, "outcome": outcome.as_dict()})


def serve(socket_path: Path, *, workspace: Path, store: Path, runner: Any = subprocess.run) -> None:
    """Serve requests on a unix socket. The only process that holds the Docker socket."""
    import socketserver

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:  # pragma: no cover - exercised through call() in tests
            line = self.rfile.readline(64 * 1024).decode("utf-8", "replace")
            if not line.strip():
                # A caller that connected and left - a readiness probe, or a client
                # killed before it spoke - asks nothing and gets nothing. Answering it
                # would write to a closed socket and print a traceback nobody can act on.
                return
            response = handle(line, workspace=workspace, store=store, runner=runner)
            try:
                self.wfile.write((response + "\n").encode("utf-8"))
            except OSError:  # the caller went away while the container was running
                return

    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists():
        socket_path.unlink()
    with socketserver.ThreadingUnixStreamServer(str(socket_path), Handler) as server:
        server.serve_forever()


def call(socket_path: Path, request: ContainerRequest, timeout: float = 900.0) -> dict[str, Any]:
    """Ask the launcher to run one container, and return what it said."""
    import socket

    payload = {
        "unit_id": request.unit_id,
        "image": request.image,
        "argv": request.argv,
        "timeout_s": request.timeout_s,
        "network": request.network,
        "mount_refs": list(request.mount_refs),
        "env": request.env,
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(str(socket_path))
        sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    return json.loads(data.decode("utf-8", "replace") or "{}")
