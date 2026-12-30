"""What a run that could not finish says to the person (#208).

A blocked run used to answer with the unit table:

    Run blocked. Unfinished units:
    - diagnostic-voies: failed (timeout after 900s)

That sentence names a number and not the setting it belongs to, so the person holding it can
only guess. Kevin's rule: when a run could not execute - for a reason that is a setting - the
answer is clear and non-technical, says what happened, and says what to change.

So the lead builds this summary instead of a list, and the same summary goes into the answer,
the manifest and the report. The detail of what each unit was doing stays in `report.md`: an
answer is a conversation, a report is a record.

Every reason is one of a small set of kinds. A kind with a setting names it, the value in
force, and a value to try; a kind without one says what happened and does not invent a knob.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

#: The setting that bounds each kind of failure, and the multiplier worth trying. A timeout
#: that was too short is the common case; doubling is the smallest change that can help.
SETTINGS: dict[str, tuple[str, float]] = {
    "unit_timeout": ("ORCH_UNIT_TIMEOUT_S", 2.0),
    "container_timeout": ("ORCH_MAX_CONTAINER_TIMEOUT_S", 2.0),
    "wallclock": ("ORCH_WALLCLOCK_BUDGET_S", 2.0),
    "token_budget": ("ORCH_TOKEN_BUDGET", 2.0),
    "unit_budget": ("ORCH_MAX_UNITS", 2.0),
    "model_unreachable": ("ORCH_BASE_URL", 0.0),
    "web_refused": ("ORCH_WEB_ALLOWED_HOSTS", 0.0),
}

_TIMEOUT = re.compile(r"timeout after (\d+)s")
_SECONDS = re.compile(r"(\d+)")

#: What each kind is called in a sentence a person reads.
_TITLES = {
    "unit_timeout": "a unit hit its own time limit",
    "container_timeout": "a container hit the ceiling for one container",
    "wallclock": "the run used up its wall clock",
    "token_budget": "the run used up its token budget",
    "unit_budget": "the run used up its unit budget",
    "not_started": "a unit never started",
    "model_unreachable": "the model could not be reached",
    "web_refused": "the web refused a host",
    "dependency_failed": "a unit was waiting on one that failed",
    "failed": "a unit failed",
}


@dataclass(frozen=True)
class Reason:
    """One kind of failure, the units it hit, and the setting that would change it."""

    kind: str
    units: tuple[str, ...] = ()
    detail: str = ""
    setting: str = ""
    current: int = 0
    suggested: int = 0

    @property
    def title(self) -> str:
        return _TITLES.get(self.kind, self.kind.replace("_", " "))

    def sentence(self) -> str:
        """One line a person can act on."""
        who = ""
        if self.units:
            shown = ", ".join(self.units[:3])
            more = f" and {len(self.units) - 3} more" if len(self.units) > 3 else ""
            who = f" ({shown}{more})"
        line = f"{self.title}{who}"
        if self.setting and self.suggested:
            line += f": `{self.setting}` is {self.current}, try {self.suggested}"
        elif self.setting:
            line += f": check `{self.setting}`"
        elif self.detail:
            line += f": {self.detail}"
        return line

    def as_dict(self) -> dict[str, Any]:
        found: dict[str, Any] = {"kind": self.kind, "units": list(self.units), "sentence": self.sentence()}
        if self.setting:
            found["setting"] = self.setting
            found["current"] = self.current
            found["suggested"] = self.suggested
        if self.detail:
            found["detail"] = self.detail
        return found


@dataclass(frozen=True)
class Summary:
    """What the run could not finish, in the order a person needs it."""

    status: str
    reasons: tuple[Reason, ...] = ()
    report: str = ""
    accepted: int = 0
    total: int = 0
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def headline(self) -> str:
        if not self.reasons:
            return "The run stopped before it finished."
        if self.accepted:
            return (
                f"The run could not finish: {self.accepted} of {self.total} units were accepted, "
                f"and {self.reasons[0].title}."
            )
        return f"The run could not finish: {self.reasons[0].title}."

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "headline": self.headline,
            "reasons": [reason.as_dict() for reason in self.reasons],
            "accepted": self.accepted,
            "total": self.total,
            "report": self.report,
        }

    def render(self) -> str:
        """The prose answer: what happened, what it means, what to change."""
        lines = [self.headline, ""]
        for reason in self.reasons:
            lines.append(f"- {reason.sentence()}")
        if any(reason.setting and reason.suggested for reason in self.reasons):
            lines.append("")
            lines.append(
                "These are settings, not a failure of the work: change the one above and ask again."
            )
        if self.report:
            lines.append("")
            lines.append(f"The detail of what each unit was doing is in `{self.report}`.")
        return "\n".join(lines)


def _kind_and_values(error: str) -> tuple[str, int]:
    """What a unit's recorded error means, and the number in it when there is one."""
    text = (error or "").strip().lower()
    found = _TIMEOUT.search(text)
    if found:
        return "unit_timeout", int(found.group(1))
    if "timeout" in text or "timed out" in text:
        return "unit_timeout", 0
    if "dependency" in text:
        return "dependency_failed", 0
    if "unreachable" in text or "connection refused" in text or "connection error" in text:
        return "model_unreachable", 0
    if "allowlist" in text or "not in orch_web" in text:
        return "web_refused", 0
    # The budget messages name their own limit: "wallclock budget exhausted (3600 / 3600)".
    for kind, budget in (
        ("token_budget", "token budget"),
        ("wallclock", "wallclock budget"),
        ("unit_budget", "unit budget"),
    ):
        if budget in text:
            return kind, 0
    if not text:
        # A unit the run never reached records no error of its own: it did not fail, it did not run.
        return "not_started", 0
    return "failed", 0


def explain(
    *,
    status: str,
    tasks: Iterable[Any],
    report: str = "",
    config: Mapping[str, Any] | None = None,
) -> Summary:
    """Turn the unfinished units into a few reasons a person can act on.

    `tasks` are the registry rows; `config` is the run's configuration when the caller has it,
    so the value in force can be named instead of guessed from the message.
    """
    settings = dict(config or {})
    rows = [task for task in tasks if str(getattr(task, "status", "")) != "accepted"]
    accepted = sum(1 for task in tasks if str(getattr(task, "status", "")) == "accepted")
    total = accepted + len(rows)
    grouped: dict[tuple[str, int], list[str]] = {}
    details: dict[tuple[str, int], str] = {}
    for task in rows:
        kind, number = _kind_and_values(str(getattr(task, "last_error", "") or ""))
        grouped.setdefault((kind, number), []).append(str(getattr(task, "id", "")))
        details.setdefault((kind, number), str(getattr(task, "last_error", "") or ""))
    reasons: list[Reason] = []
    for (kind, number), units in grouped.items():
        setting, factor = SETTINGS.get(kind, ("", 0.0))
        current = int(settings.get(setting, 0) or number) if setting else 0
        suggested = int(current * factor) if setting and current and factor else 0
        reasons.append(
            Reason(
                kind=kind,
                units=tuple(sorted(units)),
                detail=details[(kind, number)],
                setting=setting,
                current=current,
                suggested=suggested,
            )
        )
    reasons.sort(key=lambda reason: (-len(reason.units), reason.kind))
    return Summary(status=status, reasons=tuple(reasons), report=report, accepted=accepted, total=total)
