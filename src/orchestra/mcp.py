"""MCP servers: found locally, installed with a decision, recorded with a hash.

Model Context Protocol servers extend what an agent can do. They are also code the
repository did not write, which is why this module refuses to install one silently.

Two rules shape it:

* **stdio only, in v1.** No HTTP transport, so the container's `network_mode: none`
  stays true. A server that needs the network is a different decision, and it will
  need its own issue.
* **Approval by default.** `install` prints the exact argv and asks. Turning the
  question off is possible (`ORCH_MCP_REQUIRE_APPROVAL=0`) and, when it is off, the
  catalog records that the server was installed without a decision - because "nobody
  asked" is a fact worth keeping.

The manifest is hashed and the hash is stored. Editing the manifest afterwards makes
a new installation, never a silent upgrade of the old one.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

NAME = re.compile(r"^[a-z][a-z0-9-]{1,63}$")
ALLOWED_TRANSPORTS = {"stdio"}


class McpError(RuntimeError):
    """Raised when a manifest is malformed or an installation is refused."""


@dataclass
class Manifest:
    name: str
    version: str
    description: str
    transport: str
    command: str
    args: list[str] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "transport": self.transport,
            "command": self.command,
            "args": list(self.args),
            "secrets": list(self.secrets),
        }

    def digest(self) -> str:
        payload = json.dumps(self.as_dict(), sort_keys=True).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    def validate(self) -> None:
        if not NAME.match(self.name):
            raise McpError(f"invalid server name: {self.name!r}")
        if self.transport not in ALLOWED_TRANSPORTS:
            raise McpError(f"transport not supported in v1: {self.transport!r} (stdio only)")
        if not self.command.strip():
            raise McpError("the manifest has no command")
        forbidden = ("--privileged", "--network", "--volume", "--mount", "--cap-add", "-v")
        for part in [self.command, *self.args]:
            if part.startswith(forbidden):
                raise McpError(f"argv may not carry container flags: {part!r}")
        for name in self.secrets:
            if not name.isupper():
                raise McpError(f"a secret reference is a NAME, not a value: {name!r}")


def load_manifest(path: Path) -> Manifest:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpError(f"unreadable manifest {path}: {exc}") from exc
    try:
        manifest = Manifest(
            name=str(payload["name"]),
            version=str(payload.get("version", "0")),
            description=str(payload.get("description", "")),
            transport=str(payload.get("transport", "stdio")),
            command=str(payload["command"]),
            args=[str(a) for a in payload.get("args", [])],
            secrets=[str(s) for s in payload.get("secrets", [])],
        )
    except (KeyError, TypeError) as exc:
        raise McpError(f"incomplete manifest {path}: {exc}") from exc
    manifest.validate()
    return manifest


def search(index_path: Path, query: str) -> list[Manifest]:
    """Search the local index. No network: the index is a file in this repository."""
    if not index_path.is_file():
        return []
    try:
        entries = json.loads(index_path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    found: list[Manifest] = []
    needle = query.lower()
    for entry in entries:
        if needle in json.dumps(entry).lower():
            try:
                found.append(
                    Manifest(
                        name=str(entry["name"]),
                        version=str(entry.get("version", "0")),
                        description=str(entry.get("description", "")),
                        transport=str(entry.get("transport", "stdio")),
                        command=str(entry["command"]),
                        args=[str(a) for a in entry.get("args", [])],
                        secrets=[str(s) for s in entry.get("secrets", [])],
                    )
                )
            except (KeyError, TypeError):
                continue
    return found


def search_for_task(index_path: Path, task: str) -> list[Manifest]:
    """Rank the index against the words of a task, not against the whole sentence.

    `search` matches the query as one substring, which is what a person typing a
    name wants. A task is a sentence, so it is split into words and the entries are
    ranked by how many of them they mention. Still one file read, still no network.
    """
    if not index_path.is_file():
        return []
    try:
        entries = json.loads(index_path.read_text(encoding="utf-8"))
    except ValueError:
        return []
    words = set(re.findall(r"[a-z0-9_-]{4,}", task.lower()))
    if not words:
        return []
    scored: list[tuple[int, int, Manifest]] = []
    for position, entry in enumerate(entries):
        haystack = json.dumps(entry).lower()
        score = sum(1 for word in words if word in haystack)
        if score == 0:
            continue
        try:
            manifest = Manifest(
                name=str(entry["name"]),
                version=str(entry.get("version", "0")),
                description=str(entry.get("description", "")),
                transport=str(entry.get("transport", "stdio")),
                command=str(entry["command"]),
                args=[str(a) for a in entry.get("args", [])],
                secrets=[str(s) for s in entry.get("secrets", [])],
            )
        except (KeyError, TypeError):
            continue
        scored.append((score, -position, manifest))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [manifest for _, _, manifest in scored]


def approval_required() -> bool:
    return os.environ.get("ORCH_MCP_REQUIRE_APPROVAL", "1").strip() not in {"0", "false", "no"}


def install(
    manifest: Manifest,
    *,
    install_dir: Path,
    approved: bool,
    approver: str,
    require_approval: bool | None = None,
    agent: str = "user",
) -> Path:
    """Record an installation. Refuses without approval unless that was turned off."""
    manifest.validate()
    required = approval_required() if require_approval is None else require_approval
    if required and not approved:
        raise McpError(
            f"{manifest.name} was not approved: installs ask by default "
            "(ORCH_MCP_REQUIRE_APPROVAL=0 disables the question and is recorded)"
        )
    install_dir.mkdir(parents=True, exist_ok=True)
    record = {
        **manifest.as_dict(),
        "manifest_sha256": manifest.digest(),
        "approved_by": approver if approved else "none (approval disabled)",
        "approval_required": required,
        "installed_by": agent,
    }
    target = install_dir / f"{manifest.name}.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(target)
    return target


def installed(install_dir: Path) -> list[dict[str, Any]]:
    if not install_dir.is_dir():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(install_dir.glob("*.json")):
        try:
            rows.append(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return rows


def tool_names(install_dir: Path) -> list[str]:
    """The tools an installed server makes available, as ``mcp:<name>``."""
    return [f"mcp:{row['name']}" for row in installed(install_dir) if row.get("name")]


def uninstall(install_dir: Path, name: str) -> bool:
    path = install_dir / f"{name}.json"
    if path.is_file():
        path.unlink()
        return True
    return False


def spawn(
    name: str,
    *,
    install_dir: Path,
    queue_dir: Path,
    unit_id: str,
    agent: str = "",
    timeout_s: int = 60,
    image: str = "orchestra-demo:local",
) -> dict[str, Any]:
    """Run an installed server in a sibling container, through the same queue.

    An MCP server is code someone else wrote. It gets no privileged path: the
    request goes through the queue like a unit, the trigger validates it, and the
    container has one mount, no socket and no network unless the manifest says
    otherwise (which v1 does not allow).
    """
    from .launcher import ContainerRequest
    from .queue import await_result, submit

    record_path = install_dir / f"{name}.json"
    if not record_path.is_file():
        raise McpError(f"{name} is not installed")
    record = json.loads(record_path.read_text(encoding="utf-8"))
    manifest = Manifest(
        name=str(record["name"]),
        version=str(record.get("version", "0")),
        description=str(record.get("description", "")),
        transport=str(record.get("transport", "stdio")),
        command=str(record["command"]),
        args=[str(a) for a in record.get("args", [])],
        secrets=[str(a) for a in record.get("secrets", [])],
    )
    manifest.validate()
    if manifest.secrets:
        raise McpError(f"{name} needs {', '.join(manifest.secrets)}; the launcher has no vault yet")

    request_id = submit(
        queue_dir,
        ContainerRequest(
            unit_id=unit_id,
            image=image,
            argv=[manifest.command, *manifest.args],
            timeout_s=timeout_s,
            network="none",
            unit_path=f"runs/{unit_id}/exec/{name}",
        ),
    )
    answer = await_result(queue_dir, request_id, timeout=timeout_s + 60)
    if not answer.get("ok"):
        raise McpError(f"the trigger refused {name}: {answer.get('refused') or answer.get('error')}")
    return {
        "agent": agent,
        "server": name,
        "manifest_sha256": record.get("manifest_sha256", ""),
        **answer["outcome"],
    }
