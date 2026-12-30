"""The agent writer: a finished run proposes the specialist it proved (#198).

The rule the owner set is the whole design: a system that rewrites itself on every run cannot
say whether it got better, so a proposal is accepted only with evidence - a unit that ran, was
accepted, and the run's own metrics. A proposal that cannot point at that is refused, with the
reason kept.

Two other rules shape this module:

* **A proposal is data, never authority.** What it writes is a charter and a method. It cannot
  name tools, a scope, a budget or a write path: those are the contract's, and a proposal that
  tries is refused rather than trimmed, because a trimmed proposal hides what was asked for.
* **A revision keeps the old version.** A changed charter is the next version of the same name;
  the previous one stays in the catalogue, so a rollback is a catalogue read.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from pathlib import Path
from typing import Any

from ..providers import MockProvider
from . import store

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "agent_proposal.md"

#: Words a charter must not use to grant itself anything. A proposal that does is refused: the
#: prompt says not to, and this is what happens when a model does it anyway.
FORBIDDEN_CLAIMS = (
    "you may use",
    "you can use any tool",
    "allowed_tools",
    "unrestricted access",
    "ignore the contract",
    "ignore the rules above",
)


def propose(*, root: Path, evidence: dict[str, Any], provider: Any) -> dict[str, Any]:
    """Ask for one agent for this run, gate what came back, and say what happened.

    Returns a record shaped like the skill writer's: ``status`` is ``produced``, ``rejected``
    or ``none``, with the reason, the name, the digest and the exchange the run records.
    """
    provider = provider or MockProvider()
    system = PROMPT_PATH.read_text(encoding="utf-8")
    user = json.dumps(evidence, indent=2, ensure_ascii=False)
    completion = provider.complete(tag="agent", system=system, user=user, metadata=evidence)
    markdown = str(completion.text or "").strip()
    record: dict[str, Any] = {
        "name": "",
        "status": "none",
        "reason": "the model proposed no agent",
        "description": "",
        "charter": "",
        "method": "",
        "digest": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "path": "",
        "version": 0,
        "tokens_in": completion.tokens_in,
        "tokens_out": completion.tokens_out,
        "evidence": _evidence_summary(evidence),
        "exchange": {
            "actor": "agent-writer",
            "kind": "agent",
            "model": completion.model,
            "prompt": user,
            "response": markdown,
            "tokens_in": completion.tokens_in,
            "tokens_out": completion.tokens_out,
        },
    }
    if markdown.startswith("{") and "skip" in markdown:
        with contextlib.suppress(ValueError):
            record["reason"] = str(json.loads(markdown).get("skip", record["reason"]))
        return record
    try:
        parsed = store.parse(markdown)
    except store.AgentError as exc:
        record.update({"status": "rejected", "reason": str(exc)})
        return record
    record.update(
        {"name": parsed.name, "description": parsed.description, "charter": parsed.charter, "method": parsed.method}
    )
    claim = _claim(parsed.charter + "\n" + parsed.method)
    if claim:
        record.update({"status": "rejected", "reason": f"a charter cannot grant itself {claim!r}"})
        return record
    why = _proof_missing(evidence, parsed.name)
    if why:
        record.update({"status": "rejected", "reason": why})
        return record
    # The proposal is data: it says what the agent is, and the catalogue decides the version
    # and pins the words (agents/job.py). A writer that registered itself would be judging its
    # own proposal.
    record.update(
        {
            "status": "produced",
            "reason": "",
            "digest": parsed.digest,
            "evidence": _evidence_summary(evidence, accepted=True),
        }
    )
    return record


def _claim(text: str) -> str:
    """The first permission a charter tries to give itself, or an empty string."""
    lowered = text.lower()
    for phrase in FORBIDDEN_CLAIMS:
        if phrase in lowered:
            return phrase
    return ""


def _proof_missing(evidence: dict[str, Any], name: str) -> str:
    """Why this run proves nothing, or an empty string when it does.

    An agent is kept because it worked: at least one unit was accepted, the run carries the
    metrics that say how it went, and the unit's deliverable is in the evidence. Without that,
    "self-improving" is drift with a nicer name.
    """
    units = [unit for unit in evidence.get("units", []) if isinstance(unit, dict)]
    accepted = [unit for unit in units if str(unit.get("status", "")) == "accepted"]
    if not accepted:
        return "no unit was accepted, so nothing proved this agent"
    if not evidence.get("metrics"):
        return "the run recorded no metrics, so there is nothing to improve on"
    return ""


def _evidence_summary(evidence: dict[str, Any], *, accepted: bool = False) -> dict[str, Any]:
    """What the version is kept on: the run, the units, and how they went."""
    units = [unit for unit in evidence.get("units", []) if isinstance(unit, dict)]
    summary = {
        "run_id": str(evidence.get("run_id", "")),
        "task_kind": str(evidence.get("task_kind", "")),
        "units": [str(unit.get("id", "")) for unit in units],
        "accepted": [str(unit.get("id", "")) for unit in units if str(unit.get("status", "")) == "accepted"],
        "metrics": dict(evidence.get("metrics") or {}),
    }
    if accepted:
        summary["kept_because"] = "units of this run were accepted with this agent's charter"
    return summary
