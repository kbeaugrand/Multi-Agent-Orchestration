"""What a run has in its workspace: the files it was given and the files it made (#419).

The lead's model can only reason over files it knows about, and until now it knew only what the
units chose to mention in their reports. This module answers one question from the filesystem
itself - what is in `runs/<run>/` right now - so a file a unit forgot to mention is still visible,
and a file that vanished since the last look is named as gone.

It lists; it does not read. A path, a size and an age are enough for the lead to decide what is
worth opening, and a listing that carried contents would cost the run its budget on files nobody
asked about.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path

from .attachments import human_size

#: The names in a run directory that are the run's machinery, not a file anyone made: the event
#: log, the registry and its sidecars, the control file, the result, the broker socket and the
#: console's transcript. Listing them would tell the lead about its own plumbing on every prompt.
MACHINERY = frozenset(
    {
        "events.jsonl",
        "registry.sqlite",
        "registry.sqlite-wal",
        "registry.sqlite-shm",
        "control.json",
        "result.json",
        "broker.sock",
        "console.log",
    }
)

#: Where the person's files land. Everything else in the run directory is the run's own output.
GIVEN_DIR = "inputs"

#: How many files one listing names, and how large the rendered block may get. A run that writes
#: hundreds of files is a run whose listing must stay readable, and the count of what was left out
#: is what keeps it honest.
MAX_ENTRIES = 200
MAX_BLOCK_BYTES = 8 * 1024


@dataclass(frozen=True)
class Entry:
    """One file in the run's workspace, as the listing names it."""

    path: str
    size: int
    mtime: float

    @property
    def given(self) -> bool:
        """Whether the person gave this file, rather than the run making it."""
        return self.path == GIVEN_DIR or self.path.startswith(f"{GIVEN_DIR}/")


@dataclass
class Snapshot:
    """The run's workspace at one moment, and what changed since the one before."""

    entries: tuple[Entry, ...] = ()
    omitted: int = 0
    gone: tuple[str, ...] = ()
    at: float = field(default_factory=time.time)

    @property
    def given(self) -> tuple[Entry, ...]:
        return tuple(entry for entry in self.entries if entry.given)

    @property
    def made(self) -> tuple[Entry, ...]:
        return tuple(entry for entry in self.entries if not entry.given)


def _skip(path: Path) -> bool:
    name = path.name
    return name in MACHINERY or name.endswith(".sock") or name.endswith(".tmp")


def snapshot(run_dir: Path, *, previous: Snapshot | None = None,
             limit: int = MAX_ENTRIES) -> Snapshot:
    """Walk the run's directory and return what is in it, newest first when it does not fit.

    `previous` is the listing the lead saw last time: a path that was there and is not any more is
    named as gone, because a unit deleting an input is something the lead should notice rather than
    discover when a step fails.
    """
    run_dir = Path(run_dir)
    found: list[Entry] = []
    if run_dir.is_dir():
        for path in run_dir.rglob("*"):
            if not path.is_file() or _skip(path):
                continue
            try:
                stat = path.stat()
            except OSError:
                # A file that disappears between the walk and the stat is a file that is gone; the
                # next snapshot says so, and this one does not fail over it.
                continue
            found.append(
                Entry(path=path.relative_to(run_dir).as_posix(), size=stat.st_size,
                      mtime=stat.st_mtime)
            )
    # The person's files first, then the run's, each in path order: a listing a person reads is
    # easier to follow when it is stable between prompts.
    found.sort(key=lambda entry: (not entry.given, entry.path))
    omitted = max(0, len(found) - limit)
    if omitted:
        # Keep the newest, because the newest is what the run is working on.
        kept = sorted(found, key=lambda entry: entry.mtime, reverse=True)[:limit]
        found = sorted(kept, key=lambda entry: (not entry.given, entry.path))
    present = {entry.path for entry in found}
    gone = tuple(sorted(entry.path for entry in (previous.entries if previous else ())
                        if entry.path not in present))
    return Snapshot(entries=tuple(found), omitted=omitted, gone=gone)


def _age(seconds: float) -> str:
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    return f"{int(seconds // 86400)} d ago"


def block(snap: Snapshot, *, now: float | None = None, limit_bytes: int = MAX_BLOCK_BYTES) -> str:
    """The listing as the lead's prompt carries it. Empty when the run has no files at all."""
    if not snap.entries and not snap.gone:
        return ""
    moment = time.time() if now is None else now

    def line(entry: Entry) -> str:
        return f"- {entry.path} ({human_size(entry.size)}, {_age(max(0.0, moment - entry.mtime))})"

    given = [line(entry) for entry in snap.given]
    made = [line(entry) for entry in snap.made]
    parts = [f"The run's workspace holds {len(snap.entries) + snap.omitted} file(s)."]
    if not snap.entries:
        # Everything it had is gone. That is worth saying on its own: an empty listing with a
        # deletion behind it is not the same as a run that never wrote anything.
        parts = ["The run's workspace holds no file now."]
    if given:
        parts.append("The person gave:\n" + "\n".join(given))
    if made:
        parts.append("The run made:\n" + "\n".join(made))
    if snap.omitted:
        parts.append(f"{snap.omitted} more file(s) are not listed; the newest are.")
    if snap.gone:
        parts.append("Gone since the last look: " + ", ".join(snap.gone))
    text = "\n".join(parts) + "\n\n"
    if len(text.encode("utf-8")) <= limit_bytes:
        return text
    # A listing that does not fit says so and keeps what fits, rather than being silently cut in
    # the middle of a path.
    kept: list[str] = []
    used = 0
    for entry in snap.entries:
        rendered = line(entry) + "\n"
        size = len(rendered.encode("utf-8"))
        if used + size > limit_bytes - 200:
            break
        kept.append(rendered)
        used += size
    dropped = len(snap.entries) - len(kept) + snap.omitted
    return (
        f"The run's workspace holds {len(snap.entries) + snap.omitted} file(s); "
        f"{dropped} are not listed here because the listing is long:\n"
        + "".join(kept)
        + "\n"
    )
