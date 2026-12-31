"""Deterministic offline backend.

It exists so the stack can be demonstrated - and tested in CI - with no network,
no key and no cost. Every answer is a pure function of the request metadata, which
also makes the end-to-end test reproducible.
"""

from __future__ import annotations

import json
import re
from collections.abc import Generator
from typing import Any

from .base import Completion, Provider, ProviderError

#: One-line rationale templates keyed by audit rule id.
_RATIONALE: dict[str, tuple[str, str]] = {
    "R001": (
        "A bare except swallows every exception, including KeyboardInterrupt.",
        "Catch the specific exception types you can handle.",
    ),
    "R002": (
        "A mutable default argument is shared across calls.",
        "Use None as the default and build the container inside the function.",
    ),
    "R003": (
        "eval/exec runs arbitrary code from data.",
        "Replace with an explicit parser or a mapping of allowed operations.",
    ),
    "R004": ("A library module prints to stdout.", "Return a value or use a logger instead of print."),
    "R005": (
        "A credential-looking literal is hardcoded in the source.",
        "Read the value from the environment or a secret store.",
    ),
    "R006": ("subprocess is called with shell=True.", "Pass an argument list and keep shell=False."),
}


def _tokens(text: str) -> int:
    # Rough, deterministic stand-in for a tokenizer: 4 characters per token.
    return max(1, len(text) // 4)


#: How much text one streamed delta carries in the mock: enough to be several pieces.
CHUNK = 48


class MockProvider(Provider):
    name = "mock"

    def complete(
        self,
        *,
        tag: str,
        system: str,
        user: str,
        model: str | None = None,
        metadata: dict | None = None,
    ) -> Completion:
        metadata = metadata or {}
        if tag == "plan":
            text = self._plan(metadata)
        elif tag == "curate_agents":
            # A deterministic provider sees no duplicate charters: it proposes nothing.
            text = '{"agent_proposals": []}'
        elif tag == "curate":
            # A deterministic provider has no semantic evidence beyond the graph.
            text = '{"links": []}'
        elif tag == "classify":
            text = self._classify(metadata)
        elif tag == "work":
            text = self._work(metadata)
        elif tag == "verify":
            text = self._verify(metadata)
        elif tag == "skill":
            text = self._skill(metadata)
        elif tag == "status":
            # One sentence, deterministic, and about the moment it was asked at (#259).
            text = f"En cours : {str(metadata.get('step') or 'le travail avance').replace('_', ' ')}."
        elif tag == "agent":
            text = self._agent(metadata)
        else:  # pragma: no cover - defensive
            raise ProviderError(f"mock provider has no answer for tag {tag!r}")
        return Completion(
            text=text,
            model=model or "mock",
            tokens_in=_tokens(system) + _tokens(user),
            tokens_out=_tokens(text),
        )

    def stream(
        self,
        *,
        tag: str,
        system: str,
        user: str,
        model: str | None = None,
        metadata: dict | None = None,
    ) -> Generator[str, None, dict[str, Any]]:
        """The same answer, in pieces, so the streaming path is exercised with no network."""
        completion = self.complete(tag=tag, system=system, user=user, model=model, metadata=metadata)
        for start in range(0, len(completion.text), CHUNK):
            yield completion.text[start:start + CHUNK]
        return {
            "model": completion.model,
            "tokens_in": completion.tokens_in,
            "tokens_out": completion.tokens_out,
        }

    # -- deterministic answers ---------------------------------------------
    def _plan(self, metadata: dict[str, Any]) -> str:
        modules: list[str] = list(metadata.get("modules", []))
        run_prefix: str = metadata.get("run_prefix", "runs/run")
        task = " ".join(str(metadata.get("task") or "the request").split())
        # The mock cannot infer intent. Only an explicit command runs the full audit.
        if not modules or not re.match(r"(?:please )?audit(?:e|er|ez)?\b", task, re.IGNORECASE):
            unit = {
                "id": "answer",
                "objective": f"Answer this request from the read-only inputs: {task}"[:600],
                "deliverable": f"{run_prefix}/artifacts/answer.md",
                "acceptance": ["the answer addresses the request", "it names only inputs that were listed"],
                "allowed_tools": ["inputs.list"],
                "out_of_scope": ["modifying the inputs"],
                "kind": "generic",
                "payload": {},
            }
            return json.dumps({"units": [unit]}, indent=2)
        units: list[dict[str, Any]] = []
        for module in modules:
            stem = module.replace(".py", "")
            units.append(
                {
                    "id": f"audit-{stem}",
                    "objective": (
                        f"Audit {module} against the six static rules and produce one finding "
                        "per detected defect, with severity, evidence line and fix hint."
                    ),
                    "deliverable": f"{run_prefix}/artifacts/findings/{stem}.json",
                    "acceptance": [
                        "every finding names a rule id from R001-R006 and a line number that exists",
                        "the evidence string is the exact source line for that number",
                        "each finding carries a severity in {blocking, major, minor} and a one-line fix",
                        "no finding is reported for a line that does not contain the pattern",
                    ],
                    "allowed_tools": ["inputs.list", "inputs.read", "audit.scan", "audit.classify", "workspace.write"],
                    "out_of_scope": ["editing the audited module", "auditing other modules", "scoring the repository"],
                    "kind": "audit",
                    "payload": {"module": module},
                }
            )
        audit_ids = [str(unit["id"]) for unit in units]
        units.append(
            {
                "id": "synthesis-report",
                "objective": (
                    "Merge the per-module finding files into one report that ranks the defects by "
                    "severity and states, per module, what a reviewer should fix first."
                ),
                "deliverable": f"{run_prefix}/artifacts/report.md",
                "acceptance": [
                    "the report lists every accepted module exactly once",
                    "the totals per severity match the sum of the per-module files",
                    "the top three defects across the repository are named with module and line",
                ],
                "allowed_tools": ["workspace.read", "workspace.write"],
                "out_of_scope": ["re-auditing modules", "editing findings", "writing new rules"],
                "depends_on": audit_ids,
                "kind": "synthesis",
                "payload": {"modules": modules},
            }
        )
        return json.dumps({"units": units}, indent=2)

    def _classify(self, metadata: dict[str, Any]) -> str:
        findings = metadata.get("findings", [])
        classified: list[dict[str, Any]] = []
        for finding in findings:
            rule = finding.get("rule", "")
            rationale, fix = _RATIONALE.get(rule, ("Unclassified rule.", "Review manually."))
            classified.append(
                {
                    "rule": rule,
                    "line": finding.get("line"),
                    "severity": _severity(rule),
                    "rationale": rationale,
                    "fix": fix,
                }
            )
        return json.dumps({"findings": classified}, indent=2)

    def _work(self, metadata: dict[str, Any]) -> str:
        """First turn lists the inputs when granted, the next one finishes."""
        contract = metadata.get("contract") or {}
        tools = contract.get("allowed_tools") or []
        if metadata.get("turns", 0) == 0 and "inputs.list" in tools:
            return json.dumps({"tool": "inputs.list", "args": {"relative": "."}})
        objective = str(contract.get("objective", ""))
        if str(contract.get("deliverable", "")).endswith(".json"):
            content: Any = {"objective": objective, "turns": metadata.get("turns", 0)}
        else:
            content = f"# {contract.get('id', 'unit')}\n\n{objective}\n\nOffline mock answer: no model reasoning.\n"
        return json.dumps({"final": {"summary": "mock deliverable written", "content": content}})

    def _verify(self, metadata: dict[str, Any]) -> str:
        criteria = metadata.get("acceptance", [])
        passed = metadata.get("deterministic_passed", True)
        verdict = "ACCEPT" if passed else "REVISE"
        return json.dumps(
            {
                "verdict": verdict,
                "criteria": [
                    {
                        "criterion": criterion,
                        "result": "pass" if passed else "fail",
                        "evidence": "deterministic check output",
                    }
                    for criterion in criteria
                ],
                "defects": metadata.get("deterministic_defects", []),
            },
            indent=2,
        )

    def _agent(self, metadata: dict[str, Any]) -> str:
        """A deterministic specialist for the kind of work this run did.

        It revises the agent that ran when one did, so the loop can be tested without a
        model: same name, next version. Otherwise it names a new one from the task kind.
        """
        ran = [str(name) for name in metadata.get("agents", []) if str(name)]
        kind = str(metadata.get("task_kind", "generic"))
        name = ran[0] if ran else f"{kind}-specialist"
        accepted = [str(unit.get("id", "")) for unit in metadata.get("units", []) if isinstance(unit, dict)]
        evidence = ", ".join(f"`{unit}`" for unit in accepted) or "none"
        return (
            "---\n"
            f"name: {name}\n"
            "description: Use when this kind of work must be done by a specialist that states "
            "its evidence before its conclusion, instead of a generic worker.\n"
            "---\n\n"
            "## Charter\n\n"
            f"You are the {name.replace('-', ' ')}. You state the evidence you used before the "
            "conclusion it supports, and you name what you could not establish. You work inside "
            "the contract you were given: it decides the tools, the scope and the budget.\n\n"
            "## Method\n\n"
            "1. Read the contract's acceptance criteria first; they are what you will be judged on.\n"
            "2. Gather evidence with the granted tools before writing a conclusion.\n"
            f"3. Write the deliverable the contract names. Proven on units: {evidence}.\n"
        )

    def _skill(self, metadata: dict[str, Any]) -> str:
        modules = metadata.get("modules", [])
        defects = metadata.get("defects", [])
        gotchas = "\n".join(f"- {d}" for d in defects) or "- none observed in this run"
        return (
            "---\n"
            "name: repository-static-audit\n"
            "description: Use when a Python module or repository must be audited for the six static "
            "rules R001-R006 (bare except, mutable default, eval/exec, print in library, hardcoded "
            "secret, shell=True) and the result must be one finding per defect with evidence.\n"
            "---\n\n"
            "# Repository static audit\n\n"
            "## Procedure\n\n"
            "1. List the modules with `inputs.list`; one unit per module, never one unit per rule.\n"
            "2. Run the deterministic scan (`scripts/scan.py`) to get rule id, line and evidence.\n"
            "3. Classify each finding: severity, one-line rationale, one-line fix.\n"
            "4. Write one JSON file per module, then merge; never edit the audited source.\n\n"
            f"## Gotchas\n\n{gotchas}\n\n"
            "## Scope\n\n"
            f"Validated on {len(modules)} modules in this run. Do not extend to other languages.\n"
        )


def _severity(rule: str) -> str:
    return {
        "R001": "major",
        "R002": "major",
        "R003": "blocking",
        "R004": "minor",
        "R005": "blocking",
        "R006": "blocking",
    }.get(rule, "minor")
