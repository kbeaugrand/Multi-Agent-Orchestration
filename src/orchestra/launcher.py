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

import re
from dataclasses import dataclass, field
from pathlib import Path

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


@dataclass(frozen=True)
class ContainerRequest:
    """What a caller may ask for. Nothing else is accepted."""

    unit_id: str
    image: str
    argv: list[str]
    timeout_s: int = 30
    network: str = "none"
    secrets: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)


def validate(request: ContainerRequest, *, workspace: Path, store: Path) -> None:
    """Refuse anything that would give the container a way out."""
    if not UNIT.match(request.unit_id):
        raise LaunchRefused(f"invalid unit id: {request.unit_id!r}")
    if request.image not in IMAGE_ALLOWLIST:
        raise LaunchRefused(f"image not in the allowlist: {request.image!r}")
    if not request.argv:
        raise LaunchRefused("empty command")
    for token in request.argv:
        if any(token.startswith(prefix) for prefix in FORBIDDEN_PREFIXES):
            raise LaunchRefused(f"argv may not carry container flags: {token!r}")
    if request.network not in {"none", "model"}:
        raise LaunchRefused(f"network not allowed: {request.network!r}")
    if not 1 <= request.timeout_s <= MAX_TIMEOUT_S:
        raise LaunchRefused(f"timeout out of range: {request.timeout_s}")
    for key in request.env:
        if not re.match(r"^[A-Z][A-Z0-9_]{0,63}$", key):
            raise LaunchRefused(f"invalid environment name: {key!r}")
    unit_dir = workspace / "runs" / "exec" / request.unit_id
    if store in unit_dir.parents or unit_dir == store:
        raise LaunchRefused("the unit directory may not contain the store")


def docker_args(request: ContainerRequest, *, workspace: Path, unit_dir: Path, name: str) -> list[str]:
    """Build the ``docker run`` argv for a validated request.

    Everything that keeps the container small is set here and cannot be overridden
    by the caller: no privileged, no capabilities, no network unless declared, one
    bind mount, a read-only root, a pids limit, and ``--rm`` so nothing survives.
    """
    args = [
        "docker",
        "run",
        "--rm",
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
        "-v",
        f"{unit_dir}:/unit:rw",
    ]
    for key, value in sorted(request.env.items()):
        args += ["--env", f"{key}={value}"]
    args.append(request.image)
    args += request.argv
    return args
