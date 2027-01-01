"""Structured logs, per-run events and the human report."""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LEVELS = {"debug": 10, "info": 20, "warn": 30, "error": 40}


@dataclass
class EventLog:
    """Append-only JSONL log plus a compact console rendering."""

    path: Path
    level: str = "info"
    _started: float = field(default_factory=time.monotonic)

    def emit(self, kind: str, message: str, **fields: Any) -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "t": round(time.monotonic() - self._started, 3),
            "kind": kind,
            "message": message,
            **fields,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        if LEVELS.get(self.level, 20) <= LEVELS.get(kind, 20):
            print(self._render(record), file=sys.stderr, flush=True)

    @staticmethod
    def _render(record: Mapping[str, Any]) -> str:
        head = f"[{record['t']:>7.2f}s] {record['kind']:<16}"
        extras = {k: v for k, v in record.items() if k not in {"ts", "t", "kind", "message"}}
        tail = f" {extras}" if extras else ""
        return f"{head} {record['message']}{tail}"


def _curation_line(curation: Mapping[str, Any]) -> str:
    """The memory review, in one line a person can act on."""
    status = str(curation.get("status", "unknown"))
    line = f"- **Memory review**: `{status}`"
    if curation.get("request"):
        line += f" (container request `{curation['request']}`)"
    if curation.get("reason"):
        line += f" - {curation['reason']}"
    return line


def _skill_search_line(search: Mapping[str, Any]) -> str:
    """What the skill index was asked, and what it answered (#194)."""
    if not search.get("queried"):
        line = f"- **Skill index**: not consulted - {search.get('reason') or 'no vector API'}; the exact lookup ran"
    elif search.get("matched"):
        line = f"- **Skill index**: `{search['matched']}` at {float(search.get('score', 0.0)):.2f} for this task"
    else:
        line = f"- **Skill index**: nothing offered - {search.get('reason') or 'no match'}"
    # A plan may ask for a skill of its own and wait a bounded time for it (#195). The run
    # says which of the two happened, because the units were handed one or not.
    proposal = str(search.get("plan_proposal", ""))
    if proposal == "ready":
        line += "; its own proposal was ready in time, so the units carried it"
    elif proposal:
        line += f"; its own proposal was {proposal}, so the units started without it"
    return line


def _agent_search_line(search: Mapping[str, Any]) -> str:
    """What the agent index offered for the plan (#198), in one line."""
    chosen = search.get("chosen") or {}
    if not search.get("queried"):
        return f"- **Agent index**: not consulted - {search.get('reason') or 'no vector API'}"
    if chosen:
        names = ", ".join(f"`{item['name']}`" for item in chosen.values())
        return f"- **Agent index**: picked {names} for {len(chosen)} unit(s) by intent"
    return f"- **Agent index**: nothing offered - {search.get('reason') or 'no agent near this work'}"


def _agent_job_line(job: Mapping[str, Any]) -> str:
    """The agent proposal, in one line: queued, disabled, or what it kept (#198)."""
    status = str(job.get("status", "unknown"))
    line = f"- **Agent proposal**: `{status}`"
    if job.get("request"):
        line += f" (container request `{job['request']}`)"
    if job.get("agent"):
        line += f" - `{job['agent']}`"
        if job.get("version"):
            line += f" v{job['version']}"
    if job.get("reason"):
        line += f" - {job['reason']}"
    return line


def _skill_job_line(job: Mapping[str, Any]) -> str:
    """The skill proposal, in one line: queued, not queued and why, or what it produced."""
    status = str(job.get("status", "unknown"))
    line = f"- **Skill proposal**: `{status}`"
    if job.get("request"):
        line += f" (container request `{job['request']}`)"
    if job.get("skill"):
        line += f" - `{job['skill']}`"
    if job.get("at") == "plan":
        line += " - asked while planning"
    if job.get("reason"):
        line += f" - {job['reason']}"
    return line


def _failure_section(failure: Mapping[str, Any]) -> list[str]:
    """Why the run stopped, in the words the person was given (#208).

    The report keeps the same reasons as the answer, so the record and the conversation cannot
    disagree about what happened.
    """
    lines = ["## Why the run stopped", "", str(failure.get("headline", ""))]
    reasons = failure.get("reasons") or []
    if reasons:
        lines.append("")
        for reason in reasons:
            line = f"- {reason.get('sentence', reason.get('kind', 'unknown'))}"
            units = reason.get("units") or []
            if units:
                line += f" (units: {', '.join('`' + str(unit) + '`' for unit in units)})"
            lines.append(line)
    lines.append("")
    return lines


def _web_section(web: Mapping[str, Any]) -> list[str]:
    """What the run did in a browser, action by action, and where the pictures are (#200)."""
    steps = web.get("steps") or []
    lines = ["## Browser", "", f"{len(steps)} action(s), {len(web.get('images') or [])} screenshot(s).", ""]
    lines += ["| unit | tool | target | result | took |", "| --- | --- | --- | --- | --- |"]
    for step in steps:
        lines.append(
            "| `{unit}` | `{tool}` | {target} | exit {code} | {ms} ms |".format(
                unit=step.get("unit", ""),
                tool=step.get("tool", ""),
                target=str(step.get("target", "") or "-")[:80],
                code=step.get("exit_code", 0),
                ms=step.get("duration_ms", 0),
            )
        )
    refused = [step for step in steps if step.get("layer")]
    if refused:
        # Which layer refused, and what to change: a report that says "refused" sends the
        # person through four modules to find out (#237).
        lines += ["", "Refused, and the layer that refused:", ""]
        lines += [
            "- `{tool}` on {target}: layer `{layer}` - {fix}".format(
                tool=step.get("tool", ""),
                target=str(step.get("target", "") or "-")[:80],
                layer=step.get("layer", ""),
                fix=str(step.get("fix", "")) or "no fix recorded",
            )
            for step in refused
        ]
    images = web.get("images") or []
    if images:
        lines += ["", "Screenshots, kept with the run:", ""]
        lines += [f"- `{path}`" for path in images]
        shown = any(step.get("vision") for step in steps)
        if not shown:
            # A picture the model never saw is not evidence the model read the page (#200).
            lines += [
                "",
                "These screenshots were **not** sent to the model: set `ORCH_VISION_IMAGES=1` "
                "for a model that reads images, and the next turn carries them.",
            ]
    if web.get("error"):
        lines += ["", f"The trace could not be read: {web['error']}"]
    lines.append("")
    return lines


def render_report(
    *,
    run_id: str,
    task: str,
    status: str,
    plan_markdown: str,
    tasks: Sequence[Mapping[str, Any]],
    verdicts: Sequence[Mapping[str, Any]],
    metrics: Mapping[str, Any],
    skill: Mapping[str, Any] | None,
    curation: Mapping[str, Any] | None = None,
    skill_job: Mapping[str, Any] | None = None,
    skill_search: Mapping[str, Any] | None = None,
    agent_job: Mapping[str, Any] | None = None,
    agent_search: Mapping[str, Any] | None = None,
    failure: Mapping[str, Any] | None = None,
    web: Mapping[str, Any] | None = None,
) -> str:
    """Render the run report that a human actually reads."""
    lines = [
        f"# Run `{run_id}`",
        "",
        f"- **Task**: {task}",
        f"- **Status**: `{status}`",
        f"- **Units**: {metrics.get('units_total', 0)} planned, "
        f"{metrics.get('units_accepted', 0)} accepted, "
        f"{metrics.get('units_failed', 0)} failed",
        f"- **Attempts**: {metrics.get('attempts', 0)}",
        f"- **Tokens**: {metrics.get('tokens', 0)} "
        f"({metrics.get('tokens_in', 0)} in / {metrics.get('tokens_out', 0)} out)",
        f"- **Wall clock**: {metrics.get('elapsed_s', 0)} s over {metrics.get('waves_count', 0)} waves "
        f"({metrics.get('wave_seconds', 0)} s of wave time for {metrics.get('unit_seconds', 0)} s of unit work, "
        f"up to {metrics.get('max_workers', 1)} units in parallel)",
        "",
        *([_curation_line(curation)] if curation else []),
        *([_skill_job_line(skill_job)] if skill_job else []),
        *([_skill_search_line(skill_search)] if skill_search else []),
        *([_agent_job_line(agent_job)] if agent_job else []),
        *([_agent_search_line(agent_search)] if agent_search else []),
        "",
    ]
    if failure:
        lines += _failure_section(failure)
    if web and web.get("steps"):
        lines += _web_section(web)
    # The agent column appears only when a unit ran as a stored agent (#198): a run of plain
    # workers keeps the table it always had.
    named = any(task_row.get("agent") for task_row in tasks)
    header = "| unit | status | attempts | verdict | deliverable |" + (" agent |" if named else "")
    rule = "| --- | --- | --- | --- | --- |" + (" --- |" if named else "")
    lines += ["## Units", "", header, rule]
    for task_row in tasks:
        row = "| `{id}` | {status} | {attempts} | {verdict} | `{deliverable}` |".format(
            id=task_row["id"],
            status=task_row["status"],
            attempts=task_row["attempts"],
            verdict=task_row.get("verdict") or "-",
            deliverable=task_row["deliverable"],
        )
        if named:
            row += f" `{task_row.get('agent') or '-'}` |"
        lines.append(row)

    if verdicts:
        lines += ["", "## Verification", ""]
        for verdict in verdicts:
            report = verdict["report"]
            deterministic = report.get("deterministic", {})
            lines.append(
                f"- `{verdict['task_id']}` attempt {verdict['attempt']}: "
                f"**{verdict['verdict']}** "
                f"(deterministic checks: {deterministic.get('passed_count', '?')}/"
                f"{deterministic.get('total', '?')} passed)"
            )
            for defect in report.get("defects", []):
                lines.append(f"  - [{defect.get('severity', 'minor')}] {defect.get('detail', '')}")

    if skill:
        # Always say what happened to the skill (#168): a run that produced none used to show
        # a dash and nothing else, which is indistinguishable from a run that forgot to try.
        lines += ["", "## Generated skill", ""]
        status = str(skill.get("status") or ("produced" if skill.get("gate") == "passed" else "rejected"))
        lines.append(f"- Outcome: **{status}**")
        if skill.get("name"):
            lines.append(f"- Name: `{skill['name']}`")
        lines.append(f"- Gate: **{skill.get('gate', 'not run')}**")
        if skill.get("reason"):
            lines.append(f"- Reason: {skill['reason']}")
        if skill.get("path"):
            lines.append(f"- Path: `{skill['path']}`")

    lines += [
        "",
        "## Plan",
        "",
        plan_markdown.strip(),
        "",
        "---",
        "",
        "Artifacts live under this run directory; `metrics.json` and `events.jsonl` hold the",
        "machine-readable trace.",
        "",
    ]
    return "\n".join(lines)
