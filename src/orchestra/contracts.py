"""Task contracts: the unit of delegation.

Every worker receives exactly one contract. The four mandatory fields come straight
from the field reports: objective, deliverable, acceptance criteria, out of scope.
A contract that misses one of them is rejected before anything is spawned, because
a vague unit is the most common cause of duplicated work and scope creep.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .jsonio import JSONExtractionError, extract_json

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,48}$")

#: Tools a worker may be granted. A contract can only name tools from this list,
#: and the worker refuses to call anything else at runtime.
KNOWN_TOOLS: frozenset[str] = frozenset(
    {
        "inputs.list",
        "inputs.read",
        "workspace.read",
        "workspace.write",
        "audit.scan",
        "audit.classify",
        "code.run",
    }
)

#: An installed MCP server is granted as ``mcp:<name>``. It is not in KNOWN_TOOLS
#: because the list is only known at run time: the caller passes what is installed.
MCP_PREFIX = "mcp:"

#: What each tool takes and returns. The lead plans with it and a generic worker is
#: told it, so both read the same description of the same runtime.
TOOL_DOCS: dict[str, str] = {
    "inputs.list": 'args {"relative": "."}: names in a read-only input directory',
    "inputs.read": 'args {"relative": "<path>"}: text of a read-only input file',
    "workspace.read": 'args {"relative": "runs/<run-id>/<path>"}: text of a file written by this run',
    "workspace.write": (
        'args {"relative": "runs/<run-id>/artifacts/<path>", "text": "..."}: write the deliverable '
        "or a work file under the run's artifacts"
    ),
    "code.run": 'args {"script": "<python source>", "timeout_s": 30}: run Python offline in a scratch '
    "directory; returns exit code, stdout, stderr and created files",
    "audit.scan": 'args {"source": "...", "filename": "..."}: rules R001-R006 on Python source',
    "audit.classify": 'args {"findings": [...]}: severity, rationale and fix for audit.scan findings',
}
MCP_DOC = (
    'args {"tool": "<name>", "arguments": {...}}: call one tool of this installed MCP server; '
    "without `tool`, start the server and list what it offers"
)


def tool_guide(names: Iterable[str]) -> str:
    """One line per tool: name, arguments and result."""
    lines = []
    for name in names:
        doc = MCP_DOC if name.startswith(MCP_PREFIX) else TOOL_DOCS.get(name, "")
        lines.append(f"- `{name}` {doc}".rstrip())
    return "\n".join(lines)

MANDATORY_FIELDS = ("id", "objective", "deliverable", "acceptance", "allowed_tools", "out_of_scope")

#: What the run keeps for itself under runs/<run-id>/. A deliverable never overwrites it.
RESERVED_RUN_FILES = frozenset({"report.md", "plan.md", "metrics.json", "manifest.json", "registry.json"})
RESERVED_RUN_DIRS = frozenset({"contracts", "results", "verdicts", "logs", "exec", "web"})


class ContractError(ValueError):
    """Raised when a contract is not acceptable."""


@dataclass(frozen=True)
class TaskContract:
    id: str
    objective: str
    deliverable: str
    acceptance: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    out_of_scope: tuple[str, ...]
    depends_on: tuple[str, ...] = ()
    kind: str = "generic"
    payload: Mapping[str, Any] = field(default_factory=dict)

    # -- validation ---------------------------------------------------------
    def validate(self, *, installed_mcp: Iterable[str] = (), run_id: str = "") -> None:
        """Check the contract; with ``run_id``, its deliverable must belong to that run."""
        problems: list[str] = []

        if not ID_RE.match(self.id or ""):
            problems.append("id must match ^[a-z0-9][a-z0-9._-]{1,48}$ (lowercase, no spaces)")
        if len(self.objective.strip()) < 20:
            problems.append("objective must be at least 20 characters and state the goal")
        if len(self.objective) > 600:
            problems.append("objective must stay under 600 characters")
        if not self.deliverable:
            problems.append("deliverable must name the file the worker writes")
        else:
            parts = self.deliverable.split("/")
            if self.deliverable.startswith("/") or ".." in parts:
                problems.append("deliverable must be a relative path inside the run directory")
            # The checks below read the path segment by segment, so `./`, `//`, a
            # backslash or a Windows alias (`plan.md.`, `contracts `, the 8.3 short
            # name `CONTRA~1`, the NTFS stream `contracts:$I30:$INDEX_ALLOCATION`)
            # would slip past them.
            elif (
                any(char in self.deliverable for char in "\\~:")
                or posixpath.normpath(self.deliverable) != self.deliverable
                or any(part.endswith((".", " ")) for part in parts)
            ):
                problems.append("deliverable must be a normalised path: no '.', '//', '\\', '~', ':' or trailing dots")
            if not self.deliverable.startswith("runs/"):
                problems.append("deliverable must live under runs/<run-id>/")
            elif run_id and not self.deliverable.startswith(f"runs/{run_id}/"):
                problems.append(f"deliverable must live under runs/{run_id}/, the current run")
            if not self.deliverable.endswith((".json", ".md")):
                problems.append("deliverable must be a .json or .md file")
            lowered = self.deliverable.lower().split("/")
            if (len(lowered) == 3 and lowered[2] in RESERVED_RUN_FILES) or (
                len(lowered) > 3 and lowered[2] in RESERVED_RUN_DIRS
            ):
                problems.append("deliverable would overwrite a run file; use runs/<run-id>/artifacts/<name>")
        if not self.acceptance:
            problems.append("acceptance needs at least one checkable criterion")
        if len(self.acceptance) > 8:
            problems.append("acceptance is limited to 8 criteria; split the unit instead")
        for criterion in self.acceptance:
            if len(criterion.strip()) < 8:
                problems.append(f"acceptance criterion too vague: {criterion!r}")
        if not self.allowed_tools:
            problems.append("allowed_tools must list the tools the worker may use")
        # Bare names are the contract with the caller (`sqlite-readonly`); a caller that
        # hands over the catalogue form (`mcp:sqlite-readonly`) is normalised here rather
        # than producing `mcp:mcp:...`. The allowlist only ever comes from the installed
        # manifests - never from the contract being checked.
        granted_mcp = {
            f"{MCP_PREFIX}{str(name).strip().removeprefix(MCP_PREFIX)}"
            for name in installed_mcp
            if str(name).strip()
        }
        unknown = sorted(set(self.allowed_tools) - KNOWN_TOOLS - granted_mcp)
        if unknown:
            accepted = ", ".join(sorted(KNOWN_TOOLS | granted_mcp))
            problems.append(f"unknown tools: {', '.join(unknown)} (accepted: {accepted})")
        if not self.out_of_scope:
            problems.append("out_of_scope must say what the worker must not do")
        if self.id in self.depends_on:
            problems.append("a unit cannot depend on itself")
        if self.kind not in {"generic", "audit", "synthesis", "curate"}:
            problems.append(f"unknown unit kind: {self.kind!r}")

        if problems:
            raise ContractError("; ".join(problems))

    # -- (de)serialisation --------------------------------------------------
    @classmethod
    def from_dict(
        cls, raw: Mapping[str, Any], *, installed_mcp: Iterable[str] = (), run_id: str = ""
    ) -> TaskContract:
        missing = [name for name in MANDATORY_FIELDS if name not in raw]
        if missing:
            raise ContractError(f"missing mandatory field(s): {', '.join(missing)}")
        try:
            contract = cls(
                id=str(raw["id"]).strip(),
                objective=str(raw["objective"]).strip(),
                deliverable=str(raw["deliverable"]).strip(),
                acceptance=tuple(str(x).strip() for x in raw["acceptance"]),
                allowed_tools=tuple(str(x).strip() for x in raw["allowed_tools"]),
                out_of_scope=tuple(str(x).strip() for x in raw["out_of_scope"]),
                depends_on=tuple(str(x).strip() for x in raw.get("depends_on", ())),
                kind=str(raw.get("kind", "generic")),
                payload=dict(raw.get("payload", {})),
            )
        except TypeError as exc:
            raise ContractError(f"malformed contract: {exc}") from exc
        contract.validate(installed_mcp=installed_mcp, run_id=run_id)
        return contract

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "objective": self.objective,
            "deliverable": self.deliverable,
            "acceptance": list(self.acceptance),
            "allowed_tools": list(self.allowed_tools),
            "out_of_scope": list(self.out_of_scope),
            "depends_on": list(self.depends_on),
            "kind": self.kind,
            "payload": dict(self.payload),
        }

    def to_markdown(self) -> str:
        lines = [
            f"### {self.id}",
            "",
            f"- **Objective**: {self.objective}",
            f"- **Deliverable**: `{self.deliverable}`",
            f"- **Kind**: `{self.kind}`",
            f"- **Allowed tools**: {', '.join(f'`{t}`' for t in self.allowed_tools)}",
            f"- **Out of scope**: {'; '.join(self.out_of_scope)}",
        ]
        if self.depends_on:
            lines.append(f"- **Depends on**: {', '.join(f'`{d}`' for d in self.depends_on)}")
        lines.append("- **Acceptance**:")
        lines.extend(f"  - {c}" for c in self.acceptance)
        return "\n".join(lines)


def validate_plan(
    contracts: Iterable[TaskContract], max_units: int, *, installed_mcp: Iterable[str] = (), run_id: str = ""
) -> list[TaskContract]:
    """Validate a whole plan: unique ids, known dependencies, no cycles."""
    plan = list(contracts)
    if not plan:
        raise ContractError("the plan is empty")
    if len(plan) > max_units:
        raise ContractError(f"plan has {len(plan)} units, limit is {max_units}")

    seen: dict[str, TaskContract] = {}
    for contract in plan:
        contract.validate(installed_mcp=installed_mcp, run_id=run_id)
        if contract.id in seen:
            raise ContractError(f"duplicate unit id: {contract.id}")
        seen[contract.id] = contract

    for contract in plan:
        for dep in contract.depends_on:
            if dep not in seen:
                raise ContractError(f"{contract.id} depends on unknown unit {dep}")

    # Depth-first cycle detection.
    state: dict[str, int] = {}

    def visit(node: str, trail: list[str]) -> None:
        if state.get(node) == 1:
            raise ContractError("dependency cycle: " + " -> ".join(trail + [node]))
        if state.get(node) == 2:
            return
        state[node] = 1
        for dep in seen[node].depends_on:
            visit(dep, trail + [node])
        state[node] = 2

    for contract in plan:
        visit(contract.id, [])
    return plan


def tool_catalogue(installed_mcp: Iterable[str] = ()) -> str:
    """The tool names a contract may use, as one line for a prompt or an error.

    Built from the same set the validator checks, so a prompt cannot drift from the
    rule it is supposed to describe.
    """
    names = sorted(KNOWN_TOOLS | {f"{MCP_PREFIX}{name}" for name in installed_mcp})
    return ", ".join(f"`{name}`" for name in names)


@dataclass(frozen=True)
class LeadQuestion:
    """A plan reply that asks the person something instead of proposing units."""

    text: str
    choices: tuple[str, ...] = ()


def extract_question(raw: str) -> LeadQuestion | None:
    """The question a plan reply asks, or None when it proposes units.

    The lead may answer ``{"question": {"text": ..., "choices": [...]}}`` when a missing
    fact changes the plan. A reply that carries ``units`` is a plan whatever else it has,
    so a model that adds a stray key is not mistaken for a question. A reply that is
    neither is left to ``parse_plan``, which rejects it with its own message.
    """
    try:
        data = extract_json(raw)
    except JSONExtractionError:
        return None
    if not isinstance(data, dict) or "units" in data or "reply" in data:
        return None
    question = data.get("question")
    if isinstance(question, str):
        text = question.strip()
        return LeadQuestion(text) if text else None
    if not isinstance(question, Mapping):
        return None
    text = str(question.get("text") or "").strip()
    if not text:
        return None
    choices: tuple[str, ...] = ()
    raw_choices = question.get("choices")
    if isinstance(raw_choices, list):
        choices = tuple(str(choice).strip() for choice in raw_choices if str(choice).strip())
    return LeadQuestion(text, choices)


def parse_plan(raw: str, *, installed_mcp: Iterable[str] = (), run_id: str = "") -> list[TaskContract]:
    """Parse the lead agent's JSON plan into validated contracts.

    Local models wrap JSON in prose or fences, so the extraction is tolerant; what
    it finds still has to pass every contract check below.
    """
    result = parse_plan_or_reply(raw, installed_mcp=installed_mcp, run_id=run_id)
    if isinstance(result, str):
        raise ContractError("expected a plan, got a direct reply")
    return result


def parse_plan_or_reply(
    raw: str, *, installed_mcp: Iterable[str] = (), run_id: str = ""
) -> list[TaskContract] | str:
    """A direct reply is a separate outcome, never an empty or unvalidated plan."""
    try:
        data = extract_json(raw)
    except JSONExtractionError as exc:
        raise ContractError(f"plan is not valid JSON: {exc}") from exc
    if isinstance(data, dict) and "reply" in data:
        reply = data["reply"]
        if len(data) != 1 or not isinstance(reply, str) or not reply.strip():
            raise ContractError("a direct reply must contain only a nonempty 'reply' string")
        return reply.strip()
    units = data.get("units") if isinstance(data, dict) else data
    if not isinstance(units, list):
        raise ContractError("plan must be a JSON object with a 'units' array")
    return [TaskContract.from_dict(unit, installed_mcp=installed_mcp, run_id=run_id) for unit in units]
