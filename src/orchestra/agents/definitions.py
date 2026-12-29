"""Agent definitions, registered in the catalog.

An agent here is a role: a prompt file, a model slot and the tools that role may
use. Registering it in the catalog gives every run a version to point at, so a
prompt change is a new version rather than an invisible edit, and a session can say
exactly which definition produced it.

The prompt is read from the file every time and hashed; the catalog keeps one row
per distinct prompt, which is why an unchanged prompt does not inflate the version
count.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..catalog import Catalog
    from ..config import Config

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


@dataclass(frozen=True)
class AgentDefinition:
    role: str
    prompt_file: str
    model_slot: str
    tools: tuple[str, ...]

    @property
    def prompt_path(self) -> Path:
        return PROMPTS_DIR / self.prompt_file

    def prompt(self) -> str:
        return self.prompt_path.read_text(encoding="utf-8")

    def prompt_sha(self) -> str:
        return hashlib.sha256(self.prompt().encode("utf-8")).hexdigest()

    def model(self, config: Config) -> str:
        return config.model_lead if self.model_slot == "lead" else config.model_worker


DEFINITIONS: tuple[AgentDefinition, ...] = (
    AgentDefinition("lead", "lead.md", "lead", ("plan", "spawn", "read-artifacts", "verify")),
    AgentDefinition(
        "worker",
        "worker.md",
        "worker",
        ("inputs.list", "inputs.read", "audit.scan", "audit.classify", "workspace.write"),
    ),
    AgentDefinition("verifier", "verifier.md", "worker", ("read-deliverable", "deterministic-check")),
    # A curator is an ordinary role: it reads what the units produced and proposes
    # merges, re-filings and re-pointed relations. The lead decides every one of them,
    # like any other proposal - a model never writes the graph itself.
    AgentDefinition(
        "curator",
        "curator.md",
        "worker",
        ("inputs.list", "inputs.read", "workspace.read", "workspace.write"),
    ),
    AgentDefinition("skill-writer", "skill_writer.md", "worker", ("read-traces", "write-skill", "gate")),
)


def load_prompt(role: str) -> str:
    for definition in DEFINITIONS:
        if definition.role == role:
            return definition.prompt()
    raise KeyError(f"unknown agent role: {role}")


def register(catalog: Catalog, config: Config, session_id: str) -> dict[str, dict]:
    """Register every definition, one append per new prompt version."""
    registered: dict[str, dict] = {}
    for definition in DEFINITIONS:
        sha = definition.prompt_sha()
        version = catalog.next_agent_version(definition.role, sha)
        record = {
            "role": definition.role,
            "version": version,
            "prompt_path": f"src/orchestra/prompts/{definition.prompt_file}",
            "prompt_sha": sha,
            "model": definition.model(config),
            "tools": list(definition.tools),
        }
        catalog.append(
            session_id=session_id,
            actor="orchestrator",
            kind="agent_registered",
            data=record,
        )
        registered[definition.role] = record
    return registered
