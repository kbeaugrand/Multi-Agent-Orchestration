"""The numbers the console shows, computed once and served to every view (#232).

The console used to read the catalog page by page, so every page counted what it happened to
need and no page could answer "how many tokens this week". This module is the one place that
answers those questions: one read-only pass over the catalog, the aggregates the flight deck,
the runs table and the analytics page all share.

Three decisions shape it:

* **Read-only, and never the writer's connection.** The catalog is append-only and the console
  is a viewer: this opens it `mode=ro`, the same way the console already does.
* **Aggregates in SQL, arithmetic in Python only where SQL cannot.** Tokens per window and per
  model are sums; durations are a median and a p95, which SQLite has no function for, over the
  few thousand rows a demo produces.
* **No invented numbers.** A window with no rows says zero, not "n/a"; a cost is only reported
  when prices are configured (that part lives with the analytics page, not here).
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

#: The windows every page reports. One definition, so the flight deck, the runs table and the
#: analytics page cannot disagree about what "last 7 days" means.
WINDOWS: tuple[tuple[str, int], ...] = (("24h", 24), ("7d", 24 * 7), ("30d", 24 * 30))
#: A session that finished with one of these did what it was asked. Anything else that has an
#: end time is counted as an error, because a person reading "errors" means "runs that did not
#: work", not "runs whose status is literally the word failed".
SUCCESS_STATUSES = frozenset({"accepted", "ok", "done", "success"})
#: A session with no end time and this status is running now.
RUNNING = "running"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(moment: str | None) -> datetime | None:
    if not moment:
        return None
    try:
        parsed = datetime.fromisoformat(moment)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _connect(workspace: Path) -> sqlite3.Connection | None:
    from .catalog import catalog_path

    path = catalog_path(Path(workspace))
    if not path.is_file():
        return None
    # The catalogue is WAL, and a reader that is not its owner must not create the WAL index:
    # the console runs as root, the lead as the agent uid, and a root-owned `-shm` next to the
    # database is exactly what makes the lead fail to open its own catalogue ("unable to open
    # database file"). So a viewer that does not own the file reads a snapshot instead, which
    # creates no locking state at all. Slightly stale numbers during a run are the right price
    # for a monitoring page; a run that cannot start is not.
    try:
        query = _uri_for(path, os.geteuid())
    except OSError:
        return None
    try:
        connection = sqlite3.connect(f"file:{path}?{query}", uri=True, timeout=2)
    except sqlite3.Error:
        # A console that cannot open the catalogue shows zeroes; it does not fail the page the
        # person is looking at, and it never blocks a run that is writing.
        return None
    connection.row_factory = sqlite3.Row
    return connection


def _uri_for(path: Path, euid: int) -> str:
    """How this process should open the catalogue: live when it owns it, a snapshot when not.

    A read-only open of a WAL database creates the `-shm` index, owned by whoever opened it.
    The console runs as root and the lead as the agent uid, so a console that opens the file
    first leaves a root-owned `-shm` and the lead cannot open its own catalogue any more
    ("unable to open database file"). A viewer that does not own the file therefore reads a
    snapshot, which takes no locks and creates nothing.
    """
    return "mode=ro" if path.stat().st_uid == euid else "mode=ro&immutable=1"


def _median(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _percentile(values: list[float], share: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(share * (len(ordered) - 1)))))
    return ordered[index]


@dataclass(frozen=True)
class ModelSlice:
    """What one model did, over the whole catalog."""

    model: str
    exchanges: int
    tokens_in: int
    tokens_out: int

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True)
class WindowStats:
    """One window: what went wrong in it, and what it cost in tokens."""

    label: str
    hours: int
    errors: int
    sessions: int
    tokens_in: int
    tokens_out: int

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True)
class RunRow:
    """One session, as the tables show it."""

    id: str
    task: str
    status: str
    started_at: str
    duration_s: float
    units_total: int
    units_accepted: int
    attempts: int
    tokens: int
    models: str
    running: bool


@dataclass(frozen=True)
class Overview:
    """Everything the flight deck needs, and nothing it does not."""

    sessions_total: int
    sessions_active: int
    windows: tuple[WindowStats, ...]
    median_duration_s: float
    p95_duration_s: float
    units_accepted: int
    units_attempted: int
    attempts: int
    per_model: tuple[ModelSlice, ...]
    recent: tuple[RunRow, ...]
    generated_at: str

    @property
    def tokens(self) -> int:
        return sum(slice_.tokens for slice_ in self.per_model)

    def window(self, label: str) -> WindowStats:
        for stats in self.windows:
            if stats.label == label:
                return stats
        raise KeyError(label)

    def as_dict(self) -> dict[str, Any]:
        return {
            "sessions_total": self.sessions_total,
            "sessions_active": self.sessions_active,
            "windows": [
                {"label": w.label, "hours": w.hours, "errors": w.errors, "sessions": w.sessions,
                 "tokens_in": w.tokens_in, "tokens_out": w.tokens_out, "tokens": w.tokens}
                for w in self.windows
            ],
            "median_duration_s": round(self.median_duration_s, 3),
            "p95_duration_s": round(self.p95_duration_s, 3),
            "units_accepted": self.units_accepted,
            "units_attempted": self.units_attempted,
            "attempts": self.attempts,
            "tokens": self.tokens,
            "per_model": [
                {"model": m.model, "exchanges": m.exchanges, "tokens_in": m.tokens_in,
                 "tokens_out": m.tokens_out, "tokens": m.tokens}
                for m in self.per_model
            ],
            "recent": [
                {"id": r.id, "task": r.task, "status": r.status, "started_at": r.started_at,
                 "duration_s": round(r.duration_s, 3), "units_total": r.units_total,
                 "units_accepted": r.units_accepted, "attempts": r.attempts,
                 "tokens": r.tokens, "models": r.models, "running": r.running}
                for r in self.recent
            ],
            "generated_at": self.generated_at,
        }


def overview(workspace: Path, *, now: datetime | None = None, recent: int = 10) -> Overview:
    """One pass over the catalog, for every page that needs a number."""
    moment = now or _now()
    empty = Overview(0, 0, tuple(WindowStats(label, hours, 0, 0, 0, 0) for label, hours in WINDOWS),
                     0.0, 0.0, 0, 0, 0, (), (), moment.isoformat(timespec="seconds"))
    try:
        connection = _connect(workspace)
    except sqlite3.Error:
        return empty
    if connection is None:
        return empty
    try:
        return _read(connection, moment, recent)
    except sqlite3.Error:
        # A run holds the catalogue while it works. A reader that loses that race answers
        # zeroes for a page render; it does not raise into the console, and it cannot be
        # allowed to make a session fail.
        return empty
    finally:
        connection.close()


def _read(connection: sqlite3.Connection, moment: datetime, recent: int) -> Overview:
    sessions = [dict(row) for row in connection.execute("SELECT * FROM sessions")]
    models = [
        ModelSlice(str(row["model"] or "(none)"), int(row["exchanges"]),
                   int(row["tokens_in"] or 0), int(row["tokens_out"] or 0))
        for row in connection.execute(
            "SELECT model, COUNT(*) AS exchanges, SUM(tokens_in) AS tokens_in,"
            " SUM(tokens_out) AS tokens_out FROM exchanges GROUP BY model"
            " ORDER BY (SUM(tokens_in) + SUM(tokens_out)) DESC"
        )
    ]
    windows: list[WindowStats] = []
    for label, hours in WINDOWS:
        since = (moment - timedelta(hours=hours)).isoformat(timespec="seconds")
        tokens = connection.execute(
            "SELECT COALESCE(SUM(tokens_in),0) AS i, COALESCE(SUM(tokens_out),0) AS o"
            " FROM exchanges WHERE ts >= ?", (since,)
        ).fetchone()
        in_window = [
            session for session in sessions
            if (_parse(str(session.get("started_at", ""))) or moment) >= moment - timedelta(hours=hours)
        ]
        errors = sum(
            1 for session in in_window
            if str(session.get("ended_at") or "")
            and str(session.get("status", "")) not in SUCCESS_STATUSES
        )
        windows.append(WindowStats(label, hours, errors, len(in_window),
                                   int(tokens["i"] or 0), int(tokens["o"] or 0)))

    durations: list[float] = []
    rows: list[RunRow] = []
    for session in sessions:
        started = _parse(str(session.get("started_at", "")))
        ended = _parse(str(session.get("ended_at") or ""))
        running = not ended
        if started is not None:
            # A clock that moved backwards, or a session still open, must not print a negative
            # duration: a person reading "-4h" learns nothing and stops trusting the page.
            durations.append(max(0.0, ((ended or moment) - started).total_seconds()))
        rows.append(
            RunRow(
                id=str(session.get("id", "")),
                task=str(session.get("task", "")),
                status=str(session.get("status", "")),
                started_at=str(session.get("started_at", "")),
                duration_s=max(0.0, ((ended or moment) - started).total_seconds())
                if started else 0.0,
                units_total=int(session.get("units_total") or 0),
                units_accepted=int(session.get("units_accepted") or 0),
                attempts=int(session.get("attempts") or 0),
                tokens=int(session.get("tokens") or 0),
                models=", ".join(
                    sorted({str(session.get("model_lead") or ""), str(session.get("model_worker") or "")}
                           - {""})
                ),
                running=running,
            )
        )
    rows.sort(key=lambda row: row.started_at, reverse=True)
    return Overview(
        sessions_total=len(sessions),
        sessions_active=sum(1 for session in sessions if str(session.get("status")) == RUNNING),
        windows=tuple(windows),
        median_duration_s=_median(durations),
        p95_duration_s=_percentile(durations, 0.95),
        units_accepted=sum(int(s.get("units_accepted") or 0) for s in sessions),
        units_attempted=sum(int(s.get("units_total") or 0) for s in sessions),
        attempts=sum(int(s.get("attempts") or 0) for s in sessions),
        per_model=tuple(models),
        recent=tuple(rows[:recent]),
        generated_at=moment.isoformat(timespec="seconds"),
    )


@dataclass(frozen=True)
class RunsQuery:
    """What the runs table asks for: a filter, a sort, a page. All of it URL-shaped."""

    text: str = ""
    status: str = ""
    model: str = ""
    since: str = ""
    until: str = ""
    errors_only: bool = False
    min_tokens: int = 0
    min_duration_s: float = 0.0
    sort: str = "started"
    limit: int = 25
    offset: int = 0


SORTS = ("started", "tokens", "duration", "units", "status")


def runs(workspace: Path, query: RunsQuery, *, now: datetime | None = None) -> tuple[list[RunRow], int]:
    """One page of runs, and how many matched. Filtering in SQL, paging in SQL.

    The page a person can bookmark is the page they see: every filter is a parameter, and this
    function is the only place that turns those parameters into SQL.
    """
    moment = now or _now()
    connection = None
    try:
        connection = _connect(workspace)
    except sqlite3.Error:
        connection = None
    if connection is None:
        return [], 0
    clauses: list[str] = []
    values: list[Any] = []
    if query.text.strip():
        clauses.append("(lower(task) LIKE ? OR lower(id) LIKE ?)")
        needle = f"%{query.text.strip().lower()}%"
        values.extend([needle, needle])
    if query.status.strip():
        clauses.append("status = ?")
        values.append(query.status.strip())
    if query.model.strip():
        clauses.append("(model_lead = ? OR model_worker = ?)")
        values.extend([query.model.strip(), query.model.strip()])
    if query.since.strip():
        clauses.append("started_at >= ?")
        values.append(query.since.strip())
    if query.until.strip():
        clauses.append("started_at <= ?")
        values.append(query.until.strip())
    if query.errors_only:
        marks = ", ".join("?" for _ in SUCCESS_STATUSES)
        clauses.append(f"ended_at IS NOT NULL AND status NOT IN ({marks})")
        values.extend(sorted(SUCCESS_STATUSES))
    if query.min_tokens:
        clauses.append("tokens >= ?")
        values.append(int(query.min_tokens))
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    order = {
        "started": "started_at DESC",
        "tokens": "tokens DESC",
        "duration": "started_at DESC",
        "units": "units_accepted DESC",
        "status": "status ASC, started_at DESC",
    }.get(query.sort, "started_at DESC")
    try:
        total = int(connection.execute(
            f"SELECT COUNT(*) AS n FROM sessions{where}", values  # noqa: S608 - clauses are literals
        ).fetchone()["n"])
        rows = [
            dict(row) for row in connection.execute(
                f"SELECT * FROM sessions{where} ORDER BY {order} LIMIT ? OFFSET ?",  # noqa: S608
                [*values, max(1, min(200, query.limit)), max(0, query.offset)],
            )
        ]
    except sqlite3.Error:
        return [], 0
    finally:
        connection.close()
    out: list[RunRow] = []
    for session in rows:
        started = _parse(str(session.get("started_at", "")))
        ended = _parse(str(session.get("ended_at") or ""))
        duration = max(0.0, ((ended or moment) - started).total_seconds()) if started else 0.0
        if query.min_duration_s and duration < query.min_duration_s:
            continue
        out.append(
            RunRow(
                id=str(session.get("id", "")),
                task=str(session.get("task", "")),
                status=str(session.get("status", "")),
                started_at=str(session.get("started_at", "")),
                duration_s=duration,
                units_total=int(session.get("units_total") or 0),
                units_accepted=int(session.get("units_accepted") or 0),
                attempts=int(session.get("attempts") or 0),
                tokens=int(session.get("tokens") or 0),
                models=", ".join(sorted(
                    {str(session.get("model_lead") or ""), str(session.get("model_worker") or "")} - {""}
                )),
                running=not ended,
            )
        )
    return out, total


def human_duration(seconds: float) -> str:
    """A duration a person reads at a glance: 8s, 4m12s, 2h05m."""
    total = int(max(0.0, seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m{total % 60:02d}s"
    return f"{total // 3600}h{(total % 3600) // 60:02d}m"


def human_tokens(count: int) -> str:
    """1234 -> 1.2k, 1234567 -> 1.2M. A KPI strip has no room for seven digits."""
    value = float(max(0, count))
    for limit, suffix in ((1_000_000, "M"), (1_000, "k")):
        if value >= limit:
            return f"{value / limit:.1f}{suffix}"
    return str(int(value))
