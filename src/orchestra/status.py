"""Where a run is, in words (#259).

A streamed answer tells a person the model is writing. It does not tell them what is being
done, and between two long model calls the page can be silent for minutes. This is the other
half: one short sentence, from the cheap model, saying what is happening now and what is left.

Three rules keep it from becoming noise:

* **a critical step always deserves a line** - the plan is accepted, the first unit goes out, a
  wave ends, a unit fails, the report is written;
* **otherwise a budget decides**: nothing is said until ``ORCH_STATUS_EVERY_S`` has passed;
* **and a floor always applies**: two statuses are never closer than ``FLOOR_S``, so a fast run
  does not spend its budget talking about itself.

A status that cannot be written is not an error. The run carries on, and the absence is
recorded rather than hidden: a person who sees no status should be able to find out why.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

#: Two statuses are never closer than this, whatever asks for one.
FLOOR_S = 15.0
#: How often a status is worth writing when nothing critical happens.
DEFAULT_EVERY_S = 60.0

#: What a status is allowed to be: one sentence, no markdown, no lists.
SYSTEM = (
    "You tell a person, in one short sentence, where their automated run is. Write in the "
    "language of the request. Say what is being done now and, when you know it, what is left. "
    "No greeting, no markdown, no list, no repetition of the request. At most 20 words. "
    "Never claim something finished that the events do not show."
)


def user_prompt(task: str, step: str, events: list[str]) -> str:
    lines = [f"Request: {task.strip()[:600]}", f"Moment: {step}"]
    if events:
        lines.append("Since the last status:")
        lines.extend(f"- {event}" for event in events[-8:])
    return "\n".join(lines)


class StatusLine:
    """Decides whether this moment deserves a sentence, and writes it when it does."""

    def __init__(
        self,
        *,
        generate: Callable[[str, dict[str, Any]], str],
        emit: Callable[[dict[str, Any]], None],
        every_s: float = DEFAULT_EVERY_S,
        floor_s: float = FLOOR_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.generate = generate
        self.emit = emit
        self.every_s = float(every_s)
        self.floor_s = float(floor_s)
        self._clock = clock
        self._last: float | None = None
        self._pending: list[str] = []
        self.count = 0

    def note(self, text: str) -> None:
        """Remember something that happened, for the next status to describe."""
        if text:
            self._pending.append(text)
            del self._pending[:-20]

    def due(self, *, critical: bool) -> bool:
        """Whether a status is wanted now. The only place the three rules live."""
        if self.every_s <= 0:
            return False  # 0 turns it off, including at critical steps
        now = self._clock()
        if self._last is not None:
            since = now - self._last
            if since < self.floor_s:
                return False
            if not critical and since < self.every_s:
                return False
        return True

    def maybe(self, step: str, *, critical: bool = False, **context: Any) -> str:
        """Write a status if this moment deserves one; return it, or "" if none was written."""
        if not self.due(critical=critical):
            return ""
        self._last = self._clock()
        events, self._pending = self._pending, []
        try:
            text = str(self.generate(step, {"events": events, **context})).strip()
        except Exception as exc:  # noqa: BLE001 - a status must never fail a run
            self.emit({"type": "status_missing", "step": step, "error": f"{type(exc).__name__}: {exc}"})
            return ""
        if not text:
            self.emit({"type": "status_missing", "step": step, "error": "the model wrote nothing"})
            return ""
        self.count += 1
        self.emit({"type": "status", "step": step, "text": text})
        return text


def summarise(events: Mapping[str, Any]) -> str:
    """One line for an event a person would recognise, or "" when it says nothing to them."""
    kind = str(events.get("kind", ""))
    known = {
        "accepted": "a unit was accepted",
        "requeued": "a unit is being revised",
        "failed": "a unit failed",
        "planned": "the plan is ready",
        "done": "the run is ending",
    }
    return known.get(kind, "")
