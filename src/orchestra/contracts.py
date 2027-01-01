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
from .knowledge import KINDS, PREDICATES
from .memory import SCOPES

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,48}$")

#: What one lead decision may ask the runtime to keep. Memory holds facts later runs
#: need, not a transcript, so the list and each sentence are short.
REMEMBER_LIMIT = 8
REMEMBER_TEXT_LIMIT = 500
#: How many entities one entry may name, and how many relations it may state: an entry
#: is one sentence, and a sentence is about a few things, not a catalogue.
LINKS_LIMIT = 4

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
        "web.fetch",
        # A mailbox is reached on its own protocol, and only with a grant (#236).
        "mail.list",
        "mail.search",
        "mail.fetch",
        "mail.send",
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
    "mail.list": 'args {"folder": "INBOX"}: the folders of the mailbox the contract grants',
    "mail.search": 'args {"text": "invoice", "folder": "INBOX"}: message numbers whose text '
    "matches, in a folder opened read-only",
    "mail.fetch": 'args {"id": "12", "folder": "INBOX"}: one message, by number, read without '
    "marking it seen",
    "mail.send": 'args {"to": ["you@example.com"], "subject": "...", "body": "..."}: send to a '
    "recipient the contract names, and to no other",
    "web.fetch": 'args {"url": "https://host/path", "method": "GET", "body": "", '
    '"content_type": "application/json", "selectors": {"password": "#pass"}, "submit": "#go", '
    '"credential": "<request id>"}: call one URL through the allowlisted proxy; returns '
    "status, final url, text (capped), the method and the rule that allowed it. Any method is "
    "sent, so the allowlist is the boundary for writes too. A host outside ORCH_WEB_ALLOWED_HOSTS "
    "is refused before any connection is opened. When the API is refused, a read falls back to "
    "the browser; a write does too only with its form route - selectors, submit and the "
    "credential request id from a needs_credentials answer - because a navigation is not the "
    "action. A write is never retried after an unknown outcome, and a rate limit is never "
    "retried through the browser",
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


#: What a unit may say about the agent that runs it: which stored agent, and which version.
#: `version` 0 means the newest the catalogue holds. Nothing else is accepted here on purpose:
#: tools, scope and budget come from the contract, never from the agent a unit names.
AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")
AGENT_KEYS = frozenset({"name", "version"})


@dataclass(frozen=True)
class UnitAgent:
    """A named, reusable agent a unit runs as (#198).

    The charter and the method are not here: they belong to the stored agent, so a run cannot
    invent a persona that no other run can find, and a specialist improves in one place.
    """

    name: str
    version: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "version": self.version}


def parse_unit_agent(raw: Any) -> UnitAgent | None:
    """The agent a contract declares, validated, or a refusal that says what is wrong."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ContractError("agent must be an object with a name")
    unknown = sorted(set(raw) - AGENT_KEYS)
    if unknown:
        raise ContractError(
            "agent only names a stored agent: "
            + ", ".join(unknown)
            + " belongs to the contract or to the stored agent, not here"
        )
    name = str(raw.get("name", "")).strip()
    if not AGENT_NAME_RE.match(name):
        raise ContractError("agent.name must match ^[a-z0-9][a-z0-9-]{1,48}$ (lowercase, no spaces)")
    try:
        version = int(raw.get("version", 0))
    except (TypeError, ValueError) as exc:
        raise ContractError(f"agent.version must be an integer: {raw.get('version')!r}") from exc
    if version < 0:
        raise ContractError("agent.version must be 0 (newest) or a positive version")
    return UnitAgent(name=name, version=version)


#: A hostname, and nothing that could become a URL, a path or a port smuggled in a name.
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")


@dataclass(frozen=True)
class ProtocolGrant:
    """What a contract lets one unit do on one service, and nothing else (#236).

    A grant names a declared protocol, the host and port it is reached on, the operations the
    unit may ask for - a subset of what the declaration lists - and, for a sender, the exact
    recipients. The credential is named by the request id the person answered on the vault
    page; the value is never part of a contract.
    """

    protocol: str
    host: str
    port: int
    operations: tuple[str, ...] = ()
    recipients: tuple[str, ...] = ()
    credential: str = ""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "protocol": self.protocol, "host": self.host, "port": self.port,
            "operations": list(self.operations),
        }
        if self.recipients:
            out["recipients"] = list(self.recipients)
        if self.credential:
            out["credential"] = self.credential
        return out

    def to_markdown(self) -> str:
        what = f"`{self.protocol}://{self.host}:{self.port}`"
        if self.operations:
            what += " (" + ", ".join(self.operations) + ")"
        if self.recipients:
            what += " to " + ", ".join(self.recipients)
        return what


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
    #: The stored agent this unit runs as (#198). None means the default worker.
    agent: UnitAgent | None = None
    #: The services this unit may speak to on their own protocol (#236). Empty is the norm:
    #: a unit reaches the web, and nothing else, unless its contract says so.
    protocols: tuple[ProtocolGrant, ...] = ()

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
        problems.extend(protocol_problems(self.protocols))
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
                agent=parse_unit_agent(raw.get("agent")),
                protocols=parse_protocol_grants(raw.get("protocols", ())),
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
            **({"agent": self.agent.as_dict()} if self.agent else {}),
            **({"protocols": [grant.as_dict() for grant in self.protocols]} if self.protocols else {}),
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
        if self.protocols:
            # Shown in the plan, so a person sees the mailbox a run may read before it does.
            lines.append(
                "- **Protocols**: " + "; ".join(grant.to_markdown() for grant in self.protocols)
            )
        if self.agent:
            # The plan says who runs each unit, so a person can see it before the run spends
            # tokens and correct it (#198). It is shown, not waited on.
            wanted = f" v{self.agent.version}" if self.agent.version else " (newest)"
            lines.append(f"- **Agent**: `{self.agent.name}`{wanted}")
        lines.append("- **Acceptance**:")
        lines.extend(f"  - {c}" for c in self.acceptance)
        return "\n".join(lines)


def parse_protocol_grants(raw: Any) -> tuple[ProtocolGrant, ...]:
    """Read the ``protocols`` field of a contract: a list of grants, or nothing."""
    if not raw:
        return ()
    if not isinstance(raw, (list, tuple)):
        raise ContractError("protocols must be a list of grants")
    grants: list[ProtocolGrant] = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ContractError("each protocol grant must be an object")
        unknown = set(item) - {"protocol", "host", "port", "operations", "recipients", "credential"}
        if unknown:
            raise ContractError(f"a protocol grant may not name {sorted(unknown)}")
        try:
            grants.append(
                ProtocolGrant(
                    protocol=str(item.get("protocol", "")).strip().lower(),
                    host=str(item.get("host", "")).strip().lower(),
                    port=int(item.get("port", 0) or 0),
                    operations=tuple(str(op).strip().lower() for op in item.get("operations", ())),
                    recipients=tuple(str(address).strip() for address in item.get("recipients", ())),
                    credential=str(item.get("credential", "")).strip(),
                )
            )
        except (TypeError, ValueError) as exc:
            raise ContractError(f"malformed protocol grant: {exc}") from exc
    return tuple(grants)


def protocol_problems(grants: Iterable[ProtocolGrant]) -> list[str]:
    """Every way a grant can be wrong, in the words the lead has to correct it with.

    The declaration is the authority, not this function: the operations must be ones the
    protocol lists, the port one it uses, and a sender must name its recipients, because
    "send to anyone" is the one thing a contract must never be able to say.
    """
    from .protocols import DECLARED

    problems: list[str] = []
    declared = {protocol.name: protocol for protocol in DECLARED}
    seen: set[tuple[str, str, int]] = set()
    for grant in grants:
        label = f"{grant.protocol or 'no protocol'}://{grant.host}:{grant.port}"
        declaration = declared.get(grant.protocol)
        if declaration is None:
            problems.append(
                f"protocols: {grant.protocol or 'no protocol'} is not a declared protocol "
                f"(one of {', '.join(sorted(declared))})"
            )
            continue
        if grant.protocol in {"http", "https"}:
            problems.append(f"protocols: {label} is the web; use the web tools and web_hosts")
            continue
        if not HOST_RE.match(grant.host or ""):
            problems.append(f"protocols: {label} needs a plain hostname, not a URL")
        if grant.port not in declaration.ports:
            problems.append(
                f"protocols: {label} is not a port {grant.protocol} uses "
                f"({', '.join(str(number) for number in declaration.ports)})"
            )
        if not grant.operations:
            problems.append(f"protocols: {label} names no operation")
        for operation in grant.operations:
            if not declaration.allows(operation):
                problems.append(
                    f"protocols: {label} may not {operation}; {grant.protocol} lists "
                    f"{', '.join(declaration.operations)}"
                )
        if grant.operations and declaration.fields and not grant.credential:
            problems.append(
                f"protocols: {label} needs a credential request id, because {grant.protocol} "
                f"asks for {', '.join(declaration.fields)}"
            )
        if "send" in grant.operations and not grant.recipients:
            problems.append(f"protocols: {label} sends, so it must name the recipients")
        if "send" not in grant.operations and grant.recipients:
            problems.append(f"protocols: {label} does not send, so it must not name recipients")
        for address in grant.recipients:
            if "@" not in address or any(char.isspace() for char in address):
                problems.append(f"protocols: {address!r} is not an email address")
        key = (grant.protocol, grant.host, grant.port)
        if key in seen:
            problems.append(f"protocols: {label} is granted twice")
        seen.add(key)
    return problems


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
        if set(data) - {"reply", "remember", "profile"} or not isinstance(reply, str) or not reply.strip():
            raise ContractError(
                "a direct reply must contain only a nonempty 'reply' string and, optionally, "
                "'remember' and 'profile'"
            )
        return reply.strip()
    units = data.get("units") if isinstance(data, dict) else data
    if not isinstance(units, list):
        raise ContractError("plan must be a JSON object with a 'units' array")
    return [TaskContract.from_dict(unit, installed_mcp=installed_mcp, run_id=run_id) for unit in units]


PROFILE_LIMIT = 4000


def parse_profile(raw: str) -> dict[str, str]:
    """What the lead proposes for the profile files (#179).

    ``"profile": {"identity": "...", "soul": "...", "user": "..."}`` - each one optional, each
    one a replacement for that whole file, written by the runtime under its budget. A proposal
    is checked here so a malformed one gets the same repair round as a malformed plan.
    """
    try:
        data = extract_json(raw)
    except JSONExtractionError as exc:
        raise ContractError(f"plan is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or "profile" not in data:
        return {}
    proposed = data["profile"]
    if not isinstance(proposed, dict) or not proposed:
        raise ContractError("'profile' must be an object with at least one of identity, soul, user")
    unknown = set(proposed) - {"identity", "soul", "user"}
    if unknown:
        raise ContractError(f"'profile' may only name identity, soul or user, not {sorted(unknown)}")
    out: dict[str, str] = {}
    for kind, text in proposed.items():
        if not isinstance(text, str) or not text.strip():
            raise ContractError(f"'profile.{kind}' must be a nonempty string")
        if len(text.strip()) > PROFILE_LIMIT:
            raise ContractError(f"'profile.{kind}' is longer than {PROFILE_LIMIT} characters")
        out[kind] = text.strip()
    return out


def parse_remember(raw: str) -> list[dict[str, Any]]:
    """What the lead asks the runtime to keep, next to its reply or its plan.

    ``"remember": [{"scope": "person", "text": "...", "about": [...], "relations": [...]}]``,
    ``about`` and ``relations`` optional (see parse_links). A malformed value is an error,
    not an empty list: a reply that says "noted" while its entry is dropped is exactly
    the failure this exists to prevent. The memory store checks each entry again
    (source, secrets) when it is written, and the graph checks each link.
    """
    try:
        data = extract_json(raw)
    except JSONExtractionError:
        return []
    if not isinstance(data, dict) or "remember" not in data:
        return []
    items = data["remember"]
    if not isinstance(items, list):
        raise ContractError("'remember' must be a list of {\"scope\": ..., \"text\": ...} objects")
    if len(items) > REMEMBER_LIMIT:
        raise ContractError(f"'remember' may hold at most {REMEMBER_LIMIT} entries")
    entries: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            raise ContractError("each 'remember' entry must be an object with 'scope' and 'text'")
        scope = item.get("scope")
        text = item.get("text")
        if not isinstance(scope, str) or scope not in SCOPES:
            raise ContractError(f"'remember' scope must be one of {', '.join(sorted(SCOPES))}, not {scope!r}")
        if not isinstance(text, str) or not text.strip():
            raise ContractError("each 'remember' entry needs a nonempty 'text' sentence")
        if len(text.strip()) > REMEMBER_TEXT_LIMIT:
            raise ContractError(f"a 'remember' text may be at most {REMEMBER_TEXT_LIMIT} characters")
        entry: dict[str, Any] = {"scope": scope, "text": text.strip(), **parse_links(item)}
        if entry not in entries:
            entries.append(entry)
    return entries


def parse_links(item: Mapping[str, Any]) -> dict[str, list[dict[str, str]]]:
    """What one memory entry is about, and the relations its sentence states.

    ``"about": [{"name": "Kevin Beaugrand", "kind": "person"}]`` names the entities the
    entry mentions; a bare name, or a name without a kind, is a ``concept``.
    ``"relations": [{"subject": "...", "predicate": "uses", "object": "..."}]`` joins two
    of them, and the entry's text is what the relation says. Both ends of a relation are
    mentioned too, so the entry reaches every entity its sentence names.

    Only the keys that hold something are returned, so an entry without links stays
    ``{"scope", "text"}``. A malformed value is an error, as for the entry itself.
    """
    about: list[dict[str, str]] = []

    def mention(name: str, kind: str) -> None:
        if all(known["name"].casefold() != name.casefold() for known in about):
            about.append({"name": name, "kind": kind})

    named = item.get("about")
    if named is None:
        named = []
    if not isinstance(named, list):
        raise ContractError("'about' must be a list of {\"name\": ..., \"kind\": ...} objects")
    if len(named) > LINKS_LIMIT:
        raise ContractError(f"'about' may name at most {LINKS_LIMIT} entities")
    for value in named:
        entity = {"name": value} if isinstance(value, str) else value
        if not isinstance(entity, Mapping):
            raise ContractError("each 'about' entity must be an object with a 'name' and a 'kind'")
        name = entity.get("name")
        kind = entity.get("kind") or "concept"
        if not isinstance(name, str) or not name.strip():
            raise ContractError("each 'about' entity needs a nonempty 'name'")
        if not isinstance(kind, str) or kind.strip().lower() not in KINDS:
            raise ContractError(f"an entity 'kind' must be one of {', '.join(sorted(KINDS))}, not {kind!r}")
        mention(name.strip(), kind.strip().lower())
    stated = item.get("relations")
    if stated is None:
        stated = []
    if not isinstance(stated, list):
        raise ContractError(
            "'relations' must be a list of {\"subject\": ..., \"predicate\": ..., \"object\": ...} objects"
        )
    if len(stated) > LINKS_LIMIT:
        raise ContractError(f"'relations' may hold at most {LINKS_LIMIT} relations")
    relations: list[dict[str, str]] = []
    for value in stated:
        if not isinstance(value, Mapping):
            raise ContractError("each relation must be an object with 'subject', 'predicate' and 'object'")
        subject, predicate, object_ = value.get("subject"), value.get("predicate"), value.get("object")
        if not (isinstance(subject, str) and subject.strip() and isinstance(object_, str) and object_.strip()):
            raise ContractError("each relation needs a nonempty 'subject' and 'object'")
        if not isinstance(predicate, str) or predicate.strip().lower() not in PREDICATES:
            raise ContractError(
                f"a relation 'predicate' must be one of {', '.join(sorted(PREDICATES))}, not {predicate!r}"
            )
        relation = {"subject": subject.strip(), "predicate": predicate.strip().lower(), "object": object_.strip()}
        if relation not in relations:
            relations.append(relation)
        mention(relation["subject"], "concept")
        mention(relation["object"], "concept")
    links: dict[str, list[dict[str, str]]] = {}
    if about:
        links["about"] = about
    if relations:
        links["relations"] = relations
    return links
