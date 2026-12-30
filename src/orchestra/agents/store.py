"""Agents are capital, not scaffolding: a named specialist a run can summon again.

A unit agent is a folder on disk, in the same spirit as a skill folder:

    workspace/agents/epidemiologist/
      AGENT.md          front matter (name, description) + "## Charter" and "## Method"

The description is a trigger, not a summary: "Use when incidence and prevalence must be
separated before two populations are compared" is an agent a later run can find; "an
epidemiologist" is a label nothing can match.

The catalogue holds the versions (role, version, sha, tools); this module owns the words. A
charter re-registered unchanged keeps its version because the version is keyed by the sha of
this text, not by the act of registering it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

AGENT_FILE = "AGENT.md"
#: The directory agents live in, under the workspace, next to `skills/`.
AGENTS_DIR = "agents"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")

#: A description is a trigger (what the agent is for), a charter is who it is, a method is how
#: it works. All three are prompt text, so all three are bounded: a charter is not a place to
#: paste a repository.
DESCRIPTION_LIMIT = 400
CHARTER_LIMIT = 2000
METHOD_LIMIT = 2000


class AgentError(ValueError):
    """Raised when an agent folder is malformed."""


@dataclass(frozen=True)
class AgentRecord:
    name: str
    description: str
    charter: str
    method: str
    path: str
    digest: str

    @property
    def version_text(self) -> str:
        return f"{self.name}@{self.digest[:12]}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "charter": self.charter,
            "method": self.method,
            "path": self.path,
            "digest": self.digest,
        }


def agents_root(workspace: Path) -> Path:
    return Path(workspace) / AGENTS_DIR


def parse(text: str, *, path: str = "") -> AgentRecord:
    """Read one AGENT.md: front matter, then a charter, then an optional method."""
    if not text.startswith("---"):
        raise AgentError("AGENT.md must start with a --- front matter block")
    try:
        _, front, body = text.split("---", 2)
    except ValueError as exc:
        raise AgentError("unterminated front matter") from exc
    fields: dict[str, str] = {}
    for line in front.strip().splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        if ":" not in line:
            raise AgentError(f"invalid front matter line: {line!r}")
        key, value = line.split(":", 1)
        fields[key.strip()] = value.strip().strip('"').strip("'")
    name = fields.get("name", "")
    if not NAME_RE.match(name):
        raise AgentError("name must match ^[a-z0-9][a-z0-9-]{1,48}$ (lowercase, no spaces)")
    description = fields.get("description", "").strip()
    if not description:
        raise AgentError("description is the trigger a later run matches on; it is required")
    if len(description) > DESCRIPTION_LIMIT:
        raise AgentError(f"description must stay under {DESCRIPTION_LIMIT} characters")
    sections = _sections(body)
    charter = sections.get("charter", "").strip()
    method = sections.get("method", "").strip()
    if not charter:
        raise AgentError('the body needs a "## Charter" section: who this agent is')
    if len(charter) > CHARTER_LIMIT:
        raise AgentError(f"charter must stay under {CHARTER_LIMIT} characters")
    if len(method) > METHOD_LIMIT:
        raise AgentError(f"method must stay under {METHOD_LIMIT} characters")
    digest = hashlib.sha256(_canonical(name, description, charter, method).encode("utf-8")).hexdigest()
    return AgentRecord(name=name, description=description, charter=charter, method=method, path=path, digest=digest)


def _sections(body: str) -> dict[str, str]:
    """The ``## heading`` sections of the body, keyed by their lowercased heading."""
    found: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        if line.startswith("## "):
            current = line[3:].strip().lower()
            found.setdefault(current, [])
            continue
        if current is not None:
            found[current].append(line)
    return {heading: "\n".join(lines) for heading, lines in found.items()}


def _canonical(name: str, description: str, charter: str, method: str) -> str:
    """What the digest covers: the words that decide how the agent behaves, nothing else."""
    return "\n".join(["name: " + name, "description: " + description, "charter: " + charter, "method: " + method])


def render(name: str, description: str, charter: str, method: str = "") -> str:
    """The AGENT.md text for one agent, so writing one is not a formatting exercise."""
    lines = ["---", f"name: {name}", f"description: {description}", "---", "", "## Charter", "", charter.strip(), ""]
    if method.strip():
        lines += ["## Method", "", method.strip(), ""]
    return "\n".join(lines)


def write(root: Path, *, name: str, description: str, charter: str, method: str = "") -> AgentRecord:
    """Write an agent folder under ``root`` and return what was written."""
    folder = Path(root) / name
    folder.mkdir(parents=True, exist_ok=True)
    text = render(name, description, charter, method)
    record = parse(text, path=f"{AGENTS_DIR}/{name}")
    (folder / AGENT_FILE).write_text(text, encoding="utf-8")
    return record


def read(root: Path, name: str) -> AgentRecord:
    """Read one agent folder, or raise AgentError saying what is wrong with it."""
    if not NAME_RE.match(name or ""):
        raise AgentError(f"not an agent name: {name!r}")
    path = Path(root) / name / AGENT_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AgentError(f"no agent at {AGENTS_DIR}/{name}/{AGENT_FILE}: {exc}") from exc
    return parse(text, path=f"{AGENTS_DIR}/{name}")


def version_dir(root: Path, name: str, version: int) -> Path:
    """Where one version's words are pinned: `agents/<name>/versions/v<N>/AGENT.md`."""
    return Path(root) / name / "versions" / f"v{int(version)}"


def write_version(
    root: Path, *, name: str, version: int, description: str, charter: str, method: str = ""
) -> AgentRecord:
    """Pin one version, and refresh the readable copy at `agents/<name>/AGENT.md`.

    A version is never overwritten: the folder it lives in is its own, so a revised charter is
    a new folder and the previous version stays readable - rollback is a catalogue read, not a
    restore.
    """
    text = render(name, description, charter, method)
    record = parse(text, path=f"{AGENTS_DIR}/{name}/versions/v{int(version)}")
    folder = version_dir(root, name, version)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / AGENT_FILE).write_text(text, encoding="utf-8")
    newest = Path(root) / name
    newest.mkdir(parents=True, exist_ok=True)
    (newest / AGENT_FILE).write_text(text, encoding="utf-8")
    return record


def read_version(root: Path, name: str, version: int) -> AgentRecord:
    """One pinned version, or AgentError saying it is not there."""
    path = version_dir(root, name, version) / AGENT_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AgentError(f"no version v{version} of {name}: {exc}") from exc
    return parse(text, path=f"{AGENTS_DIR}/{name}/versions/v{int(version)}")


def catalogue(root: Path) -> tuple[list[AgentRecord], list[str]]:
    """Every agent folder that reads, and one line per folder that does not."""
    found: list[AgentRecord] = []
    refused: list[str] = []
    base = Path(root)
    if not base.is_dir():
        return found, refused
    for folder in sorted(path for path in base.iterdir() if path.is_dir()):
        try:
            found.append(read(base, folder.name))
        except AgentError as exc:
            refused.append(f"{folder.name}: {exc}")
    return found, refused
