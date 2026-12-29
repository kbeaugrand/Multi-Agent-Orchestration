"""What a chat session has already asked, and what came of it.

`orchestra chat` sends each line as a run of its own, which keeps every run small and
reviewable - but it also meant the second request knew nothing about the first. A person
who asked to audit a repository and then said "now summarise it" got a lead that had
never heard of the repository.

This is the smallest thing that fixes it: an append-only file per chat session, holding
the request, the run, its status and its report path. The lead reads it into its planning
prompt, so a later request can build on an earlier one instead of guessing or repeating.
It is deliberately not a conversation: no model output, no reasoning, no tool traffic -
just what was asked and what was produced.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: How many earlier requests the lead is shown, newest last.
DEFAULT_ENTRIES = 8
#: A hard ceiling on the block, so a long session cannot crowd out the task itself.
DEFAULT_MAX_CHARS = 4000


@dataclass(frozen=True)
class Entry:
    """One request in a chat session, and what it produced."""

    at: float
    run_id: str
    task: str
    status: str
    report: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "run_id": self.run_id,
            "task": self.task,
            "status": self.status,
            "report": self.report,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Entry | None:
        task = str(data.get("task") or "").strip()
        if not task:
            return None
        try:
            at = float(data.get("at") or 0.0)
        except (TypeError, ValueError):
            at = 0.0
        return cls(
            at=at,
            run_id=str(data.get("run_id") or ""),
            task=task,
            status=str(data.get("status") or "unknown"),
            report=str(data.get("report") or ""),
        )


class SessionHistory:
    """The append-only record of one chat session."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def append(self, entry: Entry) -> None:
        """Record a finished request. A failure here must not fail the run."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry.to_dict(), ensure_ascii=False) + "\n")
        except OSError:
            return

    def entries(self) -> list[Entry]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        found: list[Entry] = []
        for line in lines:
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue  # a half-written line from a killed run is not an error
            if not isinstance(data, dict):
                continue
            entry = Entry.from_dict(data)
            if entry is not None:
                found.append(entry)
        return found

    def context(self, limit: int = DEFAULT_ENTRIES, max_chars: int = DEFAULT_MAX_CHARS) -> str:
        """The block the lead reads: earlier requests, their status and their report.

        Empty when there is nothing earlier, so a first request is planned exactly as
        before. Bounded from the end: the most recent requests matter most.
        """
        earlier = self.entries()[-limit:]
        if not earlier:
            return ""
        lines = [
            "Earlier in this chat session (the person is continuing it, so build on "
            "these instead of starting over):",
        ]
        for entry in earlier:
            when = time.strftime("%H:%M", time.localtime(entry.at)) if entry.at else "earlier"
            report = f", report {entry.report}" if entry.report else ""
            lines.append(f"- {when} [{entry.run_id}] {entry.status}: {entry.task}{report}")
        lines.append(
            "If the new request refers to something above (\"it\", \"that report\", \"the same "
            "repository\"), use that. Do not repeat work already accepted unless asked."
        )
        block = "\n".join(lines)
        if len(block) > max_chars:
            block = block[:max_chars].rstrip() + "\n[...earlier requests truncated]"
        return block
