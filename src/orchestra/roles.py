"""One place that says what each container of a run may touch.

Kevin's requirement (#166): the orchestrator, the lead and every worker get only the
files they need for their execution, each isolated in its own session. "Only what it
needs" is easy to claim and hard to prove, so the list lives here: a role names its
mounts, the networks it may join, and the name its container carries. The launcher
builds the container from this description, so a caller cannot widen it by asking.

Three rules hold for every role, and tests assert each one:

* nothing mounts the workspace root - a role that needs a directory names it;
* the only writable mounts are the ones the role writes, and the rest are read-only;
* a role joins only the networks listed here, and a deployment maps those names to
  its own Docker networks.

A role's mounts are created, and handed to the container's uid, before it starts: a
bind mount whose source is missing is created by Docker as a root-owned empty
directory, which is how a container ends up unable to write its own run.
"""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from pathlib import Path

#: The Docker name of the queue volume. The supervisor and the lead both need the queue
#: (one to ask for the lead, the other to ask for units), and it is a named volume rather
#: than a directory so a request file's credential never lands in someone's checkout.
QUEUE_VOLUME_ENV = "ORCH_QUEUE_VOLUME"

#: The prefix a deployment gives its Docker networks - the compose project name. A role
#: asks for ``memory``; the container joins ``<prefix>_memory``.
NETWORK_PREFIX_ENV = "ORCH_NETWORK_PREFIX"

#: The host path of the read-only inputs. The lead container mounts them, and the daemon
#: resolves a bind source on the host, so the path this process sees is not the one to use.
INPUTS_HOST_ENV = "ORCH_HOST_INPUTS"

#: The Docker name of the workspace volume. When a deployment names one, the daemon
#: resolves the source itself: no host path has to cross into this container, which is
#: what #184 asked for - a workspace that is not a directory on somebody's machine.
WORKSPACE_VOLUME_ENV = "ORCH_WORKSPACE_VOLUME"

#: What a logical network is called in the deployment. The role names stay short and
#: stable, and this is the one place the compose naming is spelled out.
NETWORK_ALIASES = {"store": "storage"}


class RoleError(RuntimeError):
    """Raised when a role cannot be built from this deployment's configuration."""


@dataclass(frozen=True)
class Mount:
    """One mount. ``queue`` names the deployment's queue volume instead of a path."""

    source: str
    target: str
    mode: str = "ro"
    queue: bool = False
    #: A single file rather than a directory: Docker creates a missing bind source as a
    #: directory, so a file mount is touched and handed over before the container starts.
    file: bool = False
    #: The deployment's read-only inputs. They are not under the workspace, so the host
    #: path comes from the deployment (ORCH_HOST_INPUTS), not from a relative source.
    inputs: bool = False


@dataclass(frozen=True)
class Role:
    """A kind of container a run uses: its mounts, its networks, its name prefix."""

    name: str
    mounts: tuple[Mount, ...]
    networks: tuple[str, ...]
    #: Where the container starts: the directory its command is written against.
    workdir: str = "/workspace"


SUPERVISOR = Role(
    name="supervisor",
    mounts=(
        # The run tree, and nothing above it (#186): the supervisor creates the run
        # directory and hands it to the agent uid, which is the only write it has. It plans
        # nothing, runs no agent code and has no network. The workspace root belongs to the
        # trigger alone - a container that can write it can write every other run, the
        # profile files and the catalog.
        Mount("runs", "/workspace/runs", "rw"),
        # The catalog: the supervisor records the run and every call in it, and SQLite writes
        # its journal next to the database, so the directory is the mount (#186 keeps it a
        # subdirectory - the workspace root is the trigger's alone).
        Mount("state", "/workspace/state", "rw"),
        # It asks for the lead the way the lead asks for a unit: one request file.
        Mount("", "/queue", "rw", queue=True),
    ),
    networks=("none",),
)

LEAD = Role(
    name="lead",
    mounts=(
        # The run the lead owns: its registry, its artifacts, its report, the unit
        # directories it hands to the trigger, and its console socket.
        Mount("runs/{run}", "/workspace/runs/{run}", "rw"),
        # The chat history it reads at startup and appends to, one file per session.
        Mount("chats", "/workspace/chats", "rw"),
        # Skills are read, written and rejected by name.
        Mount("skills", "/workspace/skills", "rw"),
        # The file-backed memory, for a deployment without a graph database.
        Mount("memory", "/workspace/memory", "rw"),
        # MCP manifests: the lead installs one when a task asks for a tool.
        Mount("mcp", "/workspace/mcp", "rw"),
        # The MCP publisher's mailbox (#260). Both read-only, and that is the point: the console
        # writes the request when a person approves, and the lead only reads the answer. A lead
        # that could write a request could ask for a server nobody approved.
        Mount("requests", "/requests", "ro"),
        Mount("outcomes", "/outcomes", "ro"),
        # The files the person owns: the agent keeps them current from its interactions
        # (#179), so this is writable - and only for the lead, which is the only role that
        # talks to a person. A unit that could rewrite them could rewrite how the agent
        # speaks to the person it works for.
        Mount("profile", "/workspace/profile", "rw"),
        # The catalog's directory: SQLite writes its journal next to the database, so the
        # directory has to be the mount, not the file. This is the agent and skill record,
        # and it is the only writable thing outside the run.
        Mount("state", "/workspace/state", "rw"),
        # It asks for units the way the supervisor asks for it.
        Mount("", "/queue", "rw", queue=True),
        # The read-only inputs a run is allowed to read. They live beside the workspace,
        # not inside it, so the deployment names their host path.
        Mount("", "/data", "ro", inputs=True),
    ),
    # The lead is the orchestrator: it plans, remembers, reads its secrets, publishes and
    # reaches the model. Each of these is an internal network whose members are exactly the
    # peers it needs - the memory database, the vault, the page store, the model relay.
    # `weblan` is the proxy's own network: the lead can check a source before it plans, and
    # the only way off it is the proxy, which decides per host (#200). Never `webnet`.
    # `registry` is the internal MCP registry (#260): an approved package is installed from
    # there, into the unit's own directory, before the server container starts - which is why
    # the server itself can keep `network: none`.
    networks=("none", "memory", "secrets", "storage", "model", "weblan", "registry"),
)

CURATOR = Role(
    name="curator",
    mounts=(
        # The job and the outcome: the review of one run, in that run's directory.
        Mount("runs/{run}", "/workspace/runs/{run}", "rw"),
        # It appends its one review to the catalog, and SQLite writes its journal beside the
        # database: this is the one writable thing outside the run, and every process that
        # builds a lead opens it.
        Mount("state", "/workspace/state", "rw"),
        # The entries it reviews are read, never rewritten: a review that could edit the
        # facts it is checking would be judging its own writing.
        Mount("memory", "/workspace/memory", "ro"),
        Mount("", "/data", "ro", inputs=True),
    ),
    # The graph it reviews and the secrets it needs to open it; the model, because reviewing
    # a link is a model call. The store, because a relation it writes is embedded like any
    # other write (#173): the index is derived data, and a review that could not reach it
    # would leave what it linked unsearchable.
    networks=("memory", "secrets", "model", "storage"),
)

SKILL = Role(
    name="skill",
    mounts=(
        # The job and the outcome: one run's proposal, in that run's directory.
        Mount("runs/{run}", "/workspace/runs/{run}", "rw"),
        # The skill it writes, and the catalogue row that registers it (#195): the proposal
        # is the whole point of this container, so both are writable here and nowhere else.
        Mount("skills", "/workspace/skills", "rw"),
        Mount("state", "/workspace/state", "rw"),
        Mount("", "/data", "ro", inputs=True),
    ),
    # The model, because writing a procedure is a model call - and `none`, because the
    # offline demo has no model network to join and a proposal there is a mock call that
    # needs no route at all. Not the store and not the vault: a proposal reads the run it was
    # given and writes one file.
    networks=("none", "model"),
)

AGENT_WRITER = Role(
    name="agent-writer",
    mounts=(
        # The job and the outcome: one run's proposal, in that run's directory.
        Mount("runs/{run}", "/workspace/runs/{run}", "rw"),
        # The agent folder it writes, and the catalogue row that registers it (#198).
        Mount("agents", "/workspace/agents", "rw"),
        Mount("state", "/workspace/state", "rw"),
        Mount("", "/data", "ro", inputs=True),
    ),
    # The model, because writing a charter is a model call, and `none`, because the offline
    # demo's proposal is a mock call with no route. Never the vault, never the store: a
    # proposal reads the run it was given and writes one folder.
    networks=("none", "model"),
)

UNIT = Role(
    name="unit",
    mounts=(),  # derived from the request: exactly one directory, the unit's own
    # The unit reaches the web the same way the lead does: through the proxy network, never
    # through the one that has a route out (#200).
    networks=("none", "store", "weblan"),
    workdir="/unit",
)

#: The image every role runs today. One image per role is #165; this table is where the
#: image will be named per role, so the change stays a change of one column.
ROLES = {role.name: role for role in (SUPERVISOR, LEAD, CURATOR, SKILL, AGENT_WRITER, UNIT)}


def get(name: str) -> Role:
    role = ROLES.get(name)
    if role is None:
        raise RoleError(f"unknown role: {name!r} (known: {', '.join(sorted(ROLES))})")
    return role


def mounts(
    role: str,
    *,
    run_id: str = "",
    unit_id: str = "",
    unit_path: str = "",
) -> tuple[Mount, ...]:
    """The mounts of one container, with the run and unit names filled in.

    A unit's mount is the one directory the request named - and it is validated to stay
    inside the workspace, so a request cannot name two.
    """
    entry = get(role)
    if entry.name == "unit":
        # A unit's directory is named by the request (execution.py derives it from the run
        # and the unit id); without a run id - a one-off MCP server, a schedule probe - the
        # directory is the unit's own name and nothing more.
        source = unit_path or (f"runs/{run_id}/exec/{unit_id}" if run_id else f"runs/exec/{unit_id}")
        return (Mount(source, "/unit", "rw"),)
    rendered = []
    for mount in entry.mounts:
        rendered.append(
            Mount(
                source=mount.source.format(run=run_id, unit=unit_id),
                target=mount.target.format(run=run_id, unit=unit_id),
                mode=mount.mode,
                queue=mount.queue,
                file=mount.file,
                inputs=mount.inputs,
            )
        )
    return tuple(rendered)


def queue_volume(environment: dict[str, str] | None = None) -> str:
    """The name of the queue volume, or a refusal that names the variable to set."""
    env = os.environ if environment is None else environment
    value = str(env.get(QUEUE_VOLUME_ENV, "")).strip()
    if not value:
        raise RoleError(
            f"{QUEUE_VOLUME_ENV} is not set: this deployment does not say which volume holds "
            "the request queue, so a container that needs it cannot be given it"
        )
    return value


def workspace_volume(environment: dict[str, str] | None = None) -> str:
    """The name of the workspace volume, or "" when this deployment uses a directory.

    An empty answer is not an error: a bare host runs the whole stack against a directory,
    and the tests do the same. It is a container deployment that has to say which volume
    holds the workspace, because a bind source the daemon resolves on the host is a path
    this process cannot know.
    """
    env = os.environ if environment is None else environment
    return str(env.get(WORKSPACE_VOLUME_ENV, "")).strip()


def inputs_source(container_path: str, environment: dict[str, str] | None = None) -> str:
    """The bind source for the inputs: the host path if the deployment names one."""
    env = os.environ if environment is None else environment
    host = str(env.get(INPUTS_HOST_ENV, "")).strip()
    if host:
        return host
    if not container_path:
        raise RoleError(
            "the inputs have no path: this deployment names neither ORCH_HOST_INPUTS nor "
            "the container's own inputs directory"
        )
    return container_path


def network_name(logical: str, environment: dict[str, str] | None = None) -> str:
    """The Docker network a logical name means here.

    A unit that asks for the store joins the deployment's storage network; the role names
    are the vocabulary, and the prefix is what the deployment calls it.
    """
    if logical == "none":
        return "none"
    env = os.environ if environment is None else environment
    prefix = str(env.get(NETWORK_PREFIX_ENV, "")).strip()
    name = NETWORK_ALIASES.get(logical, logical)
    return f"{prefix}_{name}" if prefix else name


def container_name(role: str, subject: str, token: str) -> str:
    """What the container is called in ``docker ps``: the role, the run or unit, a suffix."""
    return f"orchestra-{role}-{subject}-{token}"


def prepare(
    role: str,
    *,
    workspace: Path,
    run_id: str = "",
    unit_id: str = "",
    unit_path: str = "",
    uid: int | None = None,
    gid: int | None = None,
) -> tuple[Mount, ...]:
    """Create every bind source a container will mount, and hand it to its uid.

    Docker creates a missing bind source as a root-owned empty directory, so a container
    that runs as an unprivileged uid finds a directory it cannot write - the failure this
    function exists to prevent. Only the writable mounts are handed over: a read-only
    mount nobody owns is still readable.
    """
    prepared = mounts(role, run_id=run_id, unit_id=unit_id, unit_path=unit_path)
    for mount in prepared:
        if mount.queue or mount.inputs or not mount.source:
            continue
        path = workspace / mount.source
        if mount.file:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=True)
        else:
            path.mkdir(parents=True, exist_ok=True)
        if mount.mode == "rw":
            # The container that writes here runs as another uid, and the process preparing
            # it is root without CAP_CHOWN: chown would fail silently and the container would
            # then fail on its first write. A mode that lets both write is the narrow fix -
            # it grants nothing the sandbox does not already allow, and it needs no
            # capability the deployment deliberately drops.
            with contextlib.suppress(OSError):
                path.chmod(0o666 if mount.file else 0o777)
    return prepared


#: Directories a role mounts at the workspace root. An image can add one (``profile`` in
#: #180), and an existing workspace then has a mount whose source was never created: the
#: trigger may create these empty, because they are scaffolding the workspace owns, and a
#: run that cannot start after an upgrade is the worst failure this stack can have.
#: Anything under ``runs/`` is not in this list on purpose: that directory belongs to the run.
WORKSPACE_SCAFFOLDING = frozenset(
    {
        "runs",
        "chats",
        "skills",
        "memory",
        "mcp",
        # The MCP publisher's mailbox (#260): requests out, outcomes back.
        "requests",
        "outcomes",
        "state",
        "profile",
        "console",
    }
)


def prepare_workspace(workspace: Path) -> list[Path]:
    """Create every directory a service mounts, before any container starts.

    A service mounts its subdirectories of the workspace volume when it is created, and a
    volume subpath that does not exist makes the mount fail (#186). The trigger is the one
    container allowed to write the workspace root, so it is the one that prepares them -
    at startup, not at the first launch, because the operator containers start too.
    """
    created: list[Path] = []
    for name in sorted(WORKSPACE_SCAFFOLDING):
        path = workspace / name
        if path.exists():
            continue
        try:
            path.mkdir(parents=True, exist_ok=True)
            # The containers that write here run as another uid, and the deployment drops
            # CAP_CHOWN: a mode is the only lever, and it is the one `ensure_scaffolding`
            # and `prepare` use for the same reason.
            path.chmod(0o777)
        except OSError as exc:
            raise RoleError(f"the workspace cannot be prepared at {path}: {exc}") from None
        created.append(path)
    return created


def ensure_scaffolding(prepared: tuple[Mount, ...], workspace: Path) -> list[Path]:
    """Create the missing workspace-level directories a role mounts, and only those.

    Returns what it created, so the caller can say so. A path under ``runs/`` is never
    created here: the trigger does not write into another container's run directory.
    """
    created: list[Path] = []
    for mount in prepared:
        if mount.queue or mount.inputs or not mount.source:
            continue
        head = mount.source.split("/", 1)[0]
        if head not in WORKSPACE_SCAFFOLDING:
            continue
        # `runs` is scaffolding; a run inside it is the run's own, and creating it here is
        # the one thing this function must not do (#183, #186).
        path = workspace / ("runs" if head == "runs" else mount.source)
        if path.exists():
            continue
        try:
            path.mkdir(parents=True, exist_ok=True)
            if mount.mode == "rw":
                # The container that writes here runs as another uid, and the deployment
                # drops CAP_CHOWN: a mode is the only lever, and it is the same one
                # `prepare` uses for the directories the supervisor creates.
                path.chmod(0o777)
        except OSError as exc:
            raise RoleError(f"the {mount.target} mount cannot be created at {path}: {exc}") from None
        created.append(path)
    return created


def require_sources(prepared: tuple[Mount, ...], workspace: Path) -> None:
    """Refuse a container whose mounts are not there, naming the one that is missing.

    Only the caller that owns the workspace creates a role's directories: the trigger does
    not write into the lead's run, and a bind source the daemon creates instead is a
    root-owned empty directory the container cannot use.
    """
    for mount in prepared:
        if mount.queue or mount.inputs or not mount.source:
            continue
        path = workspace / mount.source
        if not path.exists():
            raise RoleError(
                f"the {mount.target} mount is not there: {path} does not exist, and the "
                "container that owns this directory is the one that creates it"
            )


def hand_over(path: Path, uid: int, gid: int) -> None:
    """Give a path, and everything under it, to the uid that will write it."""
    if not hasattr(os, "chown"):  # Windows has no Unix ownership to hand over
        return
    targets = [path, *path.rglob("*")] if path.is_dir() else [path]
    for target in targets:
        try:
            os.chown(target, uid, gid)
        except OSError:
            continue
