"""The docker stack behind the CLI: is it up, start it, rebuild it (#277).

`orchestra chat` and `orchestra serve` both need the same three answers - which services are
the stack, whether they are running, and how to start them - so they ask here rather than each
holding a copy of the compose invocation. The person asked for exactly this: the commands should
look at the stack themselves instead of telling them to run `make` first.

Two decisions shape it:

* **The stack is what `docker compose up -d` starts**, with no service names: everything without
  a profile, which is what `make docker-up` does. Naming a subset here would drift from the
  compose file the moment a service is added.
* **A rebuild builds every profile.** `docker compose build` skips the images behind `demo`,
  `llm` and `web`, and a stale image is the quiet failure: the container runs the previous code
  and the person reports a bug that was already fixed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

#: What a chat or a console needs running before it is worth starting either. Not every service
#: in the file: the one-shots (`workspace-init`, `registry-token`, `registry-bucket`) finish by
#: design, and counting them as "down" would restart the stack on every chat.
REQUIRED: tuple[str, ...] = (
    "neo4j",
    "openbao",
    "trigger",
    "scheduler",
    "console",
    "webproxy",
    "registry",
)

#: The profiles a full rebuild has to name, or their images stay as they were.
PROFILES: tuple[str, ...] = ("demo", "llm", "web")

#: The port the stack's console publishes, unless the deployment moved it.
CONSOLE_PORT_ENV = "ORCH_CONSOLE_PORT"
DEFAULT_CONSOLE_PORT = 8080

Runner = Callable[..., Any]


def console_url() -> str:
    """Where the stack's console answers, on this machine."""
    port = os.environ.get(CONSOLE_PORT_ENV, "").strip() or str(DEFAULT_CONSOLE_PORT)
    return f"http://127.0.0.1:{port}"


def docker_available() -> bool:
    """Whether there is a docker to talk to at all, before asking it anything."""
    return shutil.which("docker") is not None


def compose_env() -> dict[str, str]:
    """The environment every `docker compose` call runs with.

    The workspace is a named volume, so only the inputs are a host path: the daemon resolves
    that bind source on the host, and without it the lead reads an empty /data. A value the
    shell or `.env` already gives wins.
    """
    env = dict(os.environ)
    for name, folder in (("ORCH_HOST_INPUTS", "data"),):
        if env.get(name, "").strip():
            continue
        # Compose prefers the shell to `.env` even when the shell's value is empty.
        env.pop(name, None)
        if not dotenv_value(name):
            env[name] = (Path.cwd() / folder).resolve().as_posix()
    return env


def dotenv_value(name: str) -> str:
    """A value from `.env` next to the compose file, since compose reads it and we do not."""
    path = Path.cwd() / ".env"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    found = ""
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == name:
            found = value.strip().strip("'\"")
    return found


def compose(arguments: list[str], *, run: Runner | None = None, capture: bool = False) -> Any:
    """Run one `docker compose` command. `run` is the seam the tests replace.

    A command whose output the person reads goes straight to the terminal (`subprocess.call`),
    and one whose output this module parses is captured. `run` replaces either.
    """
    command = ["docker", "compose", *arguments]
    env = compose_env()
    if capture:
        runner = run or subprocess.run
        return runner(command, env=env, check=False, capture_output=True, text=True)
    print("+ " + " ".join(command), file=sys.stderr, flush=True)
    caller = run or subprocess.call
    return caller(command, env=env)


def _returncode(result: Any) -> int:
    if isinstance(result, int):
        return result
    return int(getattr(result, "returncode", 1))


def _stdout(result: Any) -> str:
    return str(getattr(result, "stdout", "") or "")


def running(*, run: Runner | None = None) -> set[str]:
    """The services docker reports as running, by name.

    `docker compose ps --format json` answers one object per line, and older versions answer a
    single JSON array; both are read here, because a parser that assumes one shape reports an
    empty stack and makes every command start it again.
    """
    result = compose(["ps", "--format", "json"], run=run, capture=True)
    if _returncode(result) != 0:
        return set()
    text = _stdout(result).strip()
    if not text:
        return set()
    entries: list[Any] = []
    try:
        parsed = json.loads(text)
    except ValueError:
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue
    else:
        entries = parsed if isinstance(parsed, list) else [parsed]
    up: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("Service") or entry.get("service") or "").strip()
        state = str(entry.get("State") or entry.get("state") or "").strip().lower()
        if name and state == "running":
            up.add(name)
    return up


def missing(*, run: Runner | None = None) -> tuple[str, ...]:
    """The services a chat or a console needs that are not running."""
    up = running(run=run)
    return tuple(name for name in REQUIRED if name not in up)


def up(*, build: bool = False, run: Runner | None = None) -> int:
    """Start the stack, building first when asked. No service names: see the module docstring."""
    if build:
        built = _returncode(compose(["build"], run=run))
        if built != 0:
            print("the images could not be built", file=sys.stderr)
            return built
    started = _returncode(compose(["up", "-d"], run=run))
    if started != 0:
        print(
            "the stack did not start. If docker is installed but not answering, start it; "
            "`orchestra stack status` says which services are up.",
            file=sys.stderr,
        )
    return started


def rebuild(*, no_cache: bool = False, run: Runner | None = None) -> int:
    """Rebuild every image, including the ones behind a profile, then start the stack."""
    arguments: list[str] = []
    for profile in PROFILES:
        arguments += ["--profile", profile]
    arguments.append("build")
    if no_cache:
        arguments.append("--no-cache")
    built = _returncode(compose(arguments, run=run))
    if built != 0:
        print("the images could not be built", file=sys.stderr)
        return built
    return up(run=run)
