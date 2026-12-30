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

import json
import os
import re
import secrets as _secrets
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

IMAGE_ALLOWLIST = frozenset(
    {
        "orchestra-demo:local",
        "python:3.12-slim",
    }
)

UNIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_TIMEOUT_S = 900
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
    unit_path: str = ""  # relative to the workspace; defaults to runs/exec/<unit_id>
    timeout_s: int = 30
    network: str = "none"
    secrets: tuple[str, ...] = ()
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
    #: Requests written to the container's stdin, one JSON-RPC message per line.
    #: Empty means no stdin stream at all, which is what a plain command wants.
    stdin: str = ""


def validate(request: ContainerRequest, *, workspace: Path, store: Path) -> None:
    """Refuse anything that would give the container a way out."""
    if not UNIT.match(request.unit_id):
        raise LaunchRefused(f"invalid unit id: {request.unit_id!r}")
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
        if any(token.startswith(prefix) for prefix in FORBIDDEN_PREFIXES):
            raise LaunchRefused(f"argv may not carry container flags: {token!r}")
    if request.network not in {"none", "model", "store"}:
        raise LaunchRefused(f"network not allowed: {request.network!r}")
    if not 1 <= request.timeout_s <= MAX_TIMEOUT_S:
        raise LaunchRefused(f"timeout out of range: {request.timeout_s}")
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


def docker_args(
    request: ContainerRequest,
    *,
    workspace: Path,
    unit_dir: Path,
    name: str,
    host_workspace: Path | None = None,
) -> list[str]:
    """Build the ``docker run`` argv for a validated request.

    Everything that keeps the container small is set here and cannot be overridden
    by the caller: no privileged, no capabilities, no network unless declared, one
    bind mount, a read-only root, a pids limit, and ``--rm`` so nothing survives.
    """
    # The daemon resolves bind sources on the host, not inside this container. When
    # the launcher runs in a container with the workspace mounted, the host path of
    # that same directory must be passed in, or the sibling gets an empty mount.
    bind_source = unit_dir
    if host_workspace is not None:
        bind_source = Path(host_workspace) / unit_dir.relative_to(workspace)
    args = [
        "docker",
        "run",
        "--rm",
        # -i only when there is something to say: a command with no stdin should not
        # wait on a stream nobody will close.
        *(["-i"] if request.stdin else []),
        "--name",
        name,
        "--network",
        request.network,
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
        "/unit",
        "--tmpfs",
        TMPFS,  # noexec, nosuid, bounded: a scratch space, not a hiding place
        # The image's own entrypoint would swallow the command, so the first argv
        # element becomes the entrypoint and the rest its arguments.
        "--entrypoint",
        request.argv[0],
        "-v",
        f"{bind_source}:/unit:rw",
    ]
    for key, value in sorted(request.env.items()):
        args += ["--env", f"{key}={value}"]
    # Name only: the value travels in the docker client's environment, never in argv.
    for key in sorted({*request.secret_env, *request.secret_env_files}):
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


def execute(
    request: ContainerRequest,
    *,
    workspace: Path,
    store: Path,
    runner: Any = subprocess.run,
    clock: Any = time.monotonic,
) -> LaunchOutcome:
    """Validate, run one container, remove it. The only place that talks to Docker."""
    validate(request, workspace=workspace, store=store)
    if request.secrets:
        # Secrets are handed to a container by the launcher, and the launcher has no
        # vault. Refusing is better than silently dropping them and pretending.
        raise LaunchRefused("secret references are not wired into the launcher yet")

    relative = request.unit_path or f"runs/exec/{request.unit_id}"
    unit_dir = workspace / relative
    unit_dir.mkdir(parents=True, exist_ok=True)
    name = f"orchestra-unit-{request.unit_id}-{_secrets.token_hex(4)}"
    host_workspace = os.environ.get("ORCH_HOST_WORKSPACE", "").strip()
    args = docker_args(
        request,
        workspace=workspace,
        unit_dir=unit_dir,
        name=name,
        host_workspace=Path(host_workspace) if host_workspace else None,
    )
    secret_env = dict(request.secret_env)
    for key, path in request.secret_env_files.items():
        secret_env[key] = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    started = clock()
    timed_out = False
    try:
        completed = runner(
            args,
            capture_output=True,
            timeout=request.timeout_s,
            check=False,
            text=True,
            # The values of `--env NAME` come from here. The launcher's own environment is
            # passed through so docker keeps finding its configuration.
            env={**os.environ, **secret_env},
            **({"input": request.stdin} if request.stdin else {}),
        )
        code = int(completed.returncode)
        out, err = completed.stdout or "", completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        code = 124
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        err = f"timeout after {request.timeout_s}s; container removed"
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
            timeout_s=int(payload.get("timeout_s", 30)),
            network=str(payload.get("network", "none")),
            secrets=tuple(str(name) for name in payload.get("secrets", ())),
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
        "secrets": list(request.secrets),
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
