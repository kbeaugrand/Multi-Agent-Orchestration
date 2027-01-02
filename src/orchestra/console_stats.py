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

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .catalog import read_uri

#: The windows every page reports. One definition, so the flight deck, the runs table and the
#: analytics page cannot disagree about what "last 7 days" means.
WINDOWS: tuple[tuple[str, int], ...] = (("24h", 24), ("7d", 24 * 7), ("30d", 24 * 30))
#: A session that finished with one of these did what it was asked. Anything else that has an
#: end time is counted as an error, because a person reading "errors" means "runs that did not
#: work", not "runs whose status is literally the word failed".
SUCCESS_STATUSES = frozenset({"accepted", "ok", "done", "success"})
#: A session with no end time and this status is running now.
RUNNING = "running"
#: A row of the ledger that can be attributed to a model. A session event is recorded as an
#: exchange with no model and no tokens; a "(none)" row in a model table would claim a model
#: did work, and counting it in the share would shrink every real model's share. So a row with
#: neither a model nor tokens is not a model call, and both pages use this one definition.
MODEL_CALL = "(model != '' OR tokens_in != 0 OR tokens_out != 0)"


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
        query = read_uri(path)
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


def empty_overview(now: datetime | None = None) -> Overview:
    """An Overview with every window at zero: what a page shows when it has no numbers.

    It carries the same windows a real read does, so a page that asks for "24h" gets zeroes. A
    fallback built with no windows is what turned "the numbers cannot be read" into a
    `KeyError: '24h'` on the flight deck (#273).
    """
    moment = now or _now()
    return Overview(0, 0, tuple(WindowStats(label, hours, 0, 0, 0, 0) for label, hours in WINDOWS),
                    0.0, 0.0, 0, 0, 0, (), (), moment.isoformat(timespec="seconds"))


def overview(workspace: Path, *, now: datetime | None = None, recent: int = 10) -> Overview:
    """One pass over the catalog, for every page that needs a number."""
    moment = now or _now()
    empty = empty_overview(moment)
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
            f"SELECT model, COUNT(*) AS exchanges, SUM(tokens_in) AS tokens_in,"  # noqa: S608
            f" SUM(tokens_out) AS tokens_out FROM exchanges WHERE {MODEL_CALL} GROUP BY model"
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


# -- analytics ---------------------------------------------------------------
#
# Everything below answers the questions a person asks about a week of runs rather than about
# one run: what did it cost, which model did the work, and what keeps failing the same way.

#: Prices live in the environment, as JSON of model -> {"in": x, "out": y} in dollars per
#: million tokens. Absent means "nobody told me what a token costs", which the page says out
#: loud; a confident zero would be worse than no number at all.
PRICES_ENV = "ORCH_MODEL_PRICES"
#: The page charts this many days by default. One definition, so the chart and the totals agree.
ANALYTICS_DAYS = 30


@dataclass(frozen=True)
class PriceTable:
    """What a million tokens cost, per model, or the reason that is unknown."""

    prices: dict[str, tuple[float, float]] = field(default_factory=dict)
    error: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.prices)


def _price_pair(price: object) -> tuple[float, float] | None:
    if isinstance(price, dict):
        raw_in, raw_out = price.get("in"), price.get("out")
    elif isinstance(price, (list, tuple)) and len(price) == 2:
        raw_in, raw_out = price
    elif isinstance(price, (int, float)) and not isinstance(price, bool):
        # One number for both directions: a provider that charges the same in and out.
        return float(price), float(price)
    else:
        return None
    try:
        return float(raw_in), float(raw_out)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def price_table(raw: str | None = None) -> PriceTable:
    """Read `ORCH_MODEL_PRICES`, and say why when it cannot be used.

    A price table that half-parses is worse than none: a cost computed from two of three models
    looks authoritative and is wrong. So one bad entry disables the whole table, and the reason
    is reported next to it.
    """
    text = (os.environ.get(PRICES_ENV, "") if raw is None else raw).strip()
    if not text:
        return PriceTable()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        return PriceTable(error=f"{PRICES_ENV} is not valid JSON ({exc.msg}); cost is not shown")
    if not isinstance(parsed, dict):
        return PriceTable(error=f"{PRICES_ENV} must be a JSON object of model -> price")
    prices: dict[str, tuple[float, float]] = {}
    for model, price in parsed.items():
        pair = _price_pair(price)
        if pair is None:
            return PriceTable(
                error=f"{PRICES_ENV}: {model} has no usable in/out price; cost is not shown"
            )
        prices[str(model)] = pair
    return PriceTable(prices)


def _cost_of(prices: tuple[float, float], tokens_in: int, tokens_out: int) -> float:
    price_in, price_out = prices
    return tokens_in / 1_000_000 * price_in + tokens_out / 1_000_000 * price_out


@dataclass(frozen=True)
class DayPoint:
    """One day of the chart: what it burned, how many runs, how many of them failed."""

    day: str
    tokens_in: int = 0
    tokens_out: int = 0
    sessions: int = 0
    errors: int = 0

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True)
class ModelUse:
    """One model over the window, with the share of the tokens it is responsible for."""

    model: str
    exchanges: int
    tokens_in: int
    tokens_out: int
    share: float = 0.0

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True)
class ModelCost:
    """What one model cost, or `None` when no price is configured for it."""

    model: str
    tokens_in: int
    tokens_out: int
    amount: float | None = None


@dataclass(frozen=True)
class ErrorSignature:
    """A failure message with its volatile parts folded, so the same bug counts once."""

    signature: str
    count: int
    last_seen: str
    sample: str


@dataclass(frozen=True)
class Analytics:
    """The analytics page, computed once: a chart, a model split, a cost, and the repeat
    offenders."""

    days: tuple[DayPoint, ...] = ()
    per_model: tuple[ModelUse, ...] = ()
    costs: tuple[ModelCost, ...] = ()
    signatures: tuple[ErrorSignature, ...] = ()
    prices: PriceTable = field(default_factory=PriceTable)
    sessions_total: int = 0
    errors_total: int = 0
    tokens: int = 0
    generated_at: str = ""

    @property
    def unpriced(self) -> tuple[str, ...]:
        return tuple(cost.model for cost in self.costs if cost.amount is None)

    @property
    def total_cost(self) -> float | None:
        """The sum of what is priced, or `None` when nothing is.

        Models without a price are left out rather than counted as free, and the page names
        them next to the total so the number is never read as the whole bill.
        """
        known = [cost.amount for cost in self.costs if cost.amount is not None]
        if not known:
            return None
        return sum(known)

    def as_dict(self) -> dict[str, Any]:
        total_cost = self.total_cost
        return {
            "days": [
                {"day": day.day, "tokens_in": day.tokens_in, "tokens_out": day.tokens_out,
                 "tokens": day.tokens, "sessions": day.sessions, "errors": day.errors}
                for day in self.days
            ],
            "per_model": [
                {"model": use.model, "exchanges": use.exchanges, "tokens_in": use.tokens_in,
                 "tokens_out": use.tokens_out, "tokens": use.tokens, "share": round(use.share, 4)}
                for use in self.per_model
            ],
            "cost": {
                "configured": self.prices.configured,
                "error": self.prices.error,
                "per_model": [
                    {"model": cost.model, "amount": None if cost.amount is None
                     else round(cost.amount, 6)}
                    for cost in self.costs
                ],
                "unpriced": list(self.unpriced),
                "total": None if total_cost is None else round(total_cost, 6),
            },
            "errors": {
                "total": self.errors_total,
                "signatures": [
                    {"signature": sig.signature, "count": sig.count, "last_seen": sig.last_seen,
                     "sample": sig.sample}
                    for sig in self.signatures
                ],
            },
            "sessions_total": self.sessions_total,
            "tokens": self.tokens,
            "generated_at": self.generated_at,
        }


#: Digits that are an identifier rather than a fact. A run id, a millisecond count or a request
#: id makes every occurrence of one bug look like a different bug; a status code does not, so
#: short numbers stay.
_LONG_NUMBER = re.compile(r"\d{4,}")
_HEX = re.compile(r"0x[0-9a-fA-F]+")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_PATH = re.compile(r"(?:/[^\s:,;'\"]+)+")
#: A clock time is the most common volatile part of an error message: "failed at 09:41" and
#: "failed at 10:03" are one bug, and the person fixing it wants one row.
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?\b")


def error_signature(text: str) -> str:
    """The shape of a failure message: same bug, same signature.

    A run that fails with "HTTP 500 from host at 09:41:02" and one that fails at 10:03:55 are
    one problem with two timestamps, and a person fixing them wants one row, not two.
    """
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    line = _CLOCK.sub("<time>", line)
    line = _UUID.sub("<id>", line)
    line = _HEX.sub("<hex>", line)
    line = _QUOTED.sub("<value>", line)
    line = _PATH.sub("<path>", line)
    line = _LONG_NUMBER.sub("<n>", line)
    line = " ".join(line.split())
    return line[:160] or "(no message)"


def _run_errors(workspace: Path, session_id: str) -> list[tuple[str, str]]:
    """(last_error, updated_at) for the units of one run that recorded a failure."""
    path = Path(workspace) / "runs" / session_id / "registry.sqlite"
    if not path.is_file():
        return []
    try:
        connection = sqlite3.connect(f"file:{path}?{read_uri(path)}", uri=True, timeout=1)
    except (OSError, sqlite3.Error):
        return []
    try:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT last_error, updated_at FROM tasks"
            " WHERE last_error IS NOT NULL AND last_error != ''"
        ).fetchall()
        return [(str(row["last_error"]), str(row["updated_at"] or "")) for row in rows]
    except sqlite3.Error:
        return []
    finally:
        connection.close()


def analytics(
    workspace: Path,
    *,
    now: datetime | None = None,
    days: int = ANALYTICS_DAYS,
    prices: PriceTable | None = None,
) -> Analytics:
    """Tokens, models, cost and errors over the last `days` days, in one pass.

    Same contract as `overview`: read-only, a snapshot when the catalogue belongs to someone
    else, and zeroes rather than an exception when the data cannot be read.
    """
    moment = now or _now()
    span = max(1, min(365, days))
    table = price_table() if prices is None else prices
    start = (moment - timedelta(days=span - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    labels = [(start + timedelta(days=offset)).date().isoformat() for offset in range(span)]
    empty = Analytics(
        days=tuple(DayPoint(label) for label in labels),
        prices=table,
        generated_at=moment.isoformat(timespec="seconds"),
    )
    try:
        connection = _connect(workspace)
    except sqlite3.Error:
        return empty
    if connection is None:
        return empty
    try:
        return _read_analytics(connection, Path(workspace), moment, start, labels, table)
    except sqlite3.Error:
        return empty
    finally:
        connection.close()


def _read_analytics(
    connection: sqlite3.Connection,
    workspace: Path,
    moment: datetime,
    start: datetime,
    labels: list[str],
    table: PriceTable,
) -> Analytics:
    since = start.isoformat(timespec="seconds")
    days = {label: DayPoint(label) for label in labels}

    def point(day: str) -> DayPoint:
        return days.setdefault(day, DayPoint(day))

    total = 0
    for row in connection.execute(
        "SELECT substr(ts, 1, 10) AS day, COALESCE(SUM(tokens_in), 0) AS i,"
        " COALESCE(SUM(tokens_out), 0) AS o FROM exchanges WHERE ts >= ? GROUP BY day",
        (since,),
    ):
        day = point(str(row["day"]))
        days[day.day] = DayPoint(day.day, int(row["i"]), int(row["o"]), day.sessions, day.errors)
        total += int(row["i"]) + int(row["o"])

    sessions = [
        dict(row) for row in connection.execute(
            "SELECT id, status, started_at, ended_at FROM sessions WHERE started_at >= ?", (since,)
        )
    ]
    for session in sessions:
        started = _parse(str(session.get("started_at", "")))
        if started is None:
            continue
        day = point(started.date().isoformat())
        failed = bool(session.get("ended_at")) and (
            str(session.get("status", "")) not in SUCCESS_STATUSES
        )
        days[day.day] = DayPoint(day.day, day.tokens_in, day.tokens_out,
                                 day.sessions + 1, day.errors + (1 if failed else 0))

    models: list[ModelUse] = []
    for row in connection.execute(
        f"SELECT model, COUNT(*) AS exchanges, COALESCE(SUM(tokens_in), 0) AS i,"  # noqa: S608
        f" COALESCE(SUM(tokens_out), 0) AS o FROM exchanges WHERE ts >= ? AND {MODEL_CALL}"
        " GROUP BY model"
        " ORDER BY (COALESCE(SUM(tokens_in), 0) + COALESCE(SUM(tokens_out), 0)) DESC",
        (since,),
    ):
        models.append(ModelUse(str(row["model"] or "(none)"), int(row["exchanges"]),
                               int(row["i"]), int(row["o"])))
    per_model = tuple(
        ModelUse(use.model, use.exchanges, use.tokens_in, use.tokens_out,
                 (use.tokens / total) if total else 0.0)
        for use in models
    )

    costs = tuple(
        ModelCost(
            use.model, use.tokens_in, use.tokens_out,
            _cost_of(table.prices[use.model], use.tokens_in, use.tokens_out)
            if use.model in table.prices else None,
        )
        for use in per_model
    )

    counts: dict[str, list[Any]] = {}
    for session in sessions:
        failed = bool(session.get("ended_at")) and (
            str(session.get("status", "")) not in SUCCESS_STATUSES
        )
        if not failed:
            continue
        # A run that failed without a unit-level message still has a status worth counting: a
        # person reading "what keeps failing" wants the run failures too, not only the units'.
        key = error_signature(f"session status: {session.get('status', '')}")
        seen_at = str(session.get("ended_at") or session.get("started_at") or "")
        entry = counts.setdefault(key, [0, seen_at, f"run {session.get('id', '')}"])
        entry[0] += 1
        if str(seen_at) > str(entry[1]):
            entry[1] = seen_at
    for session in sessions:
        for message, seen_at in _run_errors(workspace, str(session.get("id", ""))):
            key = error_signature(message)
            entry = counts.setdefault(key, [0, seen_at, message])
            entry[0] += 1
            if str(seen_at) > str(entry[1]):
                entry[1] = seen_at
    signatures = tuple(
        ErrorSignature(key, int(value[0]), str(value[1]), str(value[2]))
        for key, value in sorted(counts.items(), key=lambda item: (-item[1][0], item[0]))[:15]
    )

    points = tuple(days[label] for label in labels)
    return Analytics(
        days=points,
        per_model=per_model,
        costs=costs,
        signatures=signatures,
        prices=table,
        sessions_total=len(sessions),
        # Run failures only: a unit that failed and was then fixed by a retry is a working run,
        # and counting it here would make "errors" mean two different things on two pages.
        errors_total=sum(point.errors for point in points),
        tokens=total,
        generated_at=moment.isoformat(timespec="seconds"),
    )


# -- the catalog page --------------------------------------------------------
#
# Agents and skills are two tables with one question in common: which versions exist, which
# are still offered, and which ones actually ran. The counts come from what the stack records
# and nothing else: a version with no recorded use says zero, and a use the catalogue cannot
# attribute is not guessed at.

#: What an agent's gate says when it is still offered. Anything else was retired (#198).
AGENT_ACTIVE = "active"
#: A skill is offered when its gate passed; retirement rewrites the same column.
SKILL_ACTIVE = "passed"
RETIRED = "retired"


@dataclass(frozen=True)
class AgentRow:
    """One prompt version, with how often the orchestrator picked it."""

    role: str
    version: int
    gate: str
    model: str
    registered_at: str
    selected: int = 0
    last_selected: str = ""

    @property
    def active(self) -> bool:
        return self.gate == AGENT_ACTIVE


@dataclass(frozen=True)
class SkillRow:
    """One skill version: when it was produced, in which run, and how often it was reused."""

    name: str
    version: int
    gate: str
    task_kind: str
    produced_at: str
    produced_in: str
    reused: int = 0
    last_reused: str = ""

    @property
    def active(self) -> bool:
        return self.gate == SKILL_ACTIVE


@dataclass(frozen=True)
class CatalogView:
    """The catalog page: both tables, their counts, and the window the counts cover."""

    agents: tuple[AgentRow, ...] = ()
    skills: tuple[SkillRow, ...] = ()
    window_days: int = ANALYTICS_DAYS
    generated_at: str = ""

    @property
    def agents_active(self) -> int:
        return sum(1 for agent in self.agents if agent.active)

    @property
    def agents_retired(self) -> int:
        return sum(1 for agent in self.agents if agent.gate == RETIRED)

    @property
    def skills_active(self) -> int:
        return sum(1 for skill in self.skills if skill.active)

    @property
    def skills_retired(self) -> int:
        return sum(1 for skill in self.skills if skill.gate == RETIRED)

    @property
    def skills_other(self) -> int:
        """A gate that is neither passed nor retired: rejected, or a kind nobody has met."""
        return sum(
            1 for skill in self.skills if skill.gate not in {SKILL_ACTIVE, RETIRED}
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "agents": [
                {"role": agent.role, "version": agent.version, "gate": agent.gate,
                 "model": agent.model, "registered_at": agent.registered_at,
                 "selected": agent.selected, "last_selected": agent.last_selected}
                for agent in self.agents
            ],
            "skills": [
                {"name": skill.name, "version": skill.version, "gate": skill.gate,
                 "task_kind": skill.task_kind, "produced_at": skill.produced_at,
                 "produced_in": skill.produced_in, "reused": skill.reused,
                 "last_reused": skill.last_reused}
                for skill in self.skills
            ],
            "counts": {
                "agents": len(self.agents),
                "agents_active": self.agents_active,
                "agents_retired": self.agents_retired,
                "skills": len(self.skills),
                "skills_active": self.skills_active,
                "skills_retired": self.skills_retired,
                "skills_other": self.skills_other,
            },
            "window_days": self.window_days,
            "generated_at": self.generated_at,
        }


def _run_agent_selections(workspace: Path, session_id: str) -> list[tuple[str, int, str]]:
    """(name, version, ts) for every stored agent this run picked for a unit.

    The choice is recorded in the run's own registry, not in the catalogue: a unit's exchanges
    carry the unit's actor, so the catalogue alone cannot say which stored agent ran.
    """
    path = Path(workspace) / "runs" / session_id / "registry.sqlite"
    if not path.is_file():
        return []
    try:
        connection = sqlite3.connect(f"file:{path}?{read_uri(path)}", uri=True, timeout=1)
    except (OSError, sqlite3.Error):
        return []
    try:
        rows = connection.execute(
            "SELECT ts, payload FROM events WHERE kind = 'unit_agent_selected'"
        ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    out: list[tuple[str, int, str]] = []
    for ts, payload in rows:
        try:
            data = json.loads(payload or "{}")
        except json.JSONDecodeError:
            continue
        name = str(data.get("name") or "")
        if not name:
            continue
        try:
            version = int(data.get("version") or 0)
        except (TypeError, ValueError):
            version = 0
        out.append((name, version, str(ts or "")))
    return out


def catalog_view(
    workspace: Path, *, now: datetime | None = None, days: int = ANALYTICS_DAYS
) -> CatalogView:
    """Both tables, with the usage the stack actually records and nothing it does not."""
    moment = now or _now()
    span = max(1, min(365, days))
    since = (moment - timedelta(days=span)).isoformat(timespec="seconds")
    try:
        connection = _connect(workspace)
    except sqlite3.Error:
        return CatalogView(window_days=span, generated_at=moment.isoformat(timespec="seconds"))
    if connection is None:
        return CatalogView(window_days=span, generated_at=moment.isoformat(timespec="seconds"))
    try:
        selections: dict[tuple[str, int], list[str]] = {}
        for (session_id,) in connection.execute(
            "SELECT id FROM sessions WHERE started_at >= ?", (since,)
        ):
            for name, version, ts in _run_agent_selections(Path(workspace), str(session_id)):
                selections.setdefault((name, version), []).append(ts)
        agents = []
        for row in connection.execute("SELECT * FROM agents ORDER BY role, version"):
            seen = sorted(selections.get((str(row["role"]), int(row["version"])), []))
            agents.append(AgentRow(
                role=str(row["role"]), version=int(row["version"]), gate=str(row["gate"]),
                model=str(row["model"] or ""), registered_at=str(row["created_at"] or ""),
                selected=len(seen), last_selected=seen[-1] if seen else "",
            ))
        reuse: dict[tuple[str, int], list[str]] = {}
        for ts, data in connection.execute(
            "SELECT ts, data FROM exchanges WHERE kind = 'skill_reused' AND ts >= ?", (since,)
        ):
            try:
                payload = json.loads(data or "{}")
            except json.JSONDecodeError:
                continue
            try:
                key = (str(payload.get("name") or ""), int(payload.get("version") or 0))
            except (TypeError, ValueError):
                continue
            if key[0]:
                reuse.setdefault(key, []).append(str(ts or ""))
        skills = []
        for row in connection.execute("SELECT * FROM skills ORDER BY name, version"):
            used = sorted(reuse.get((str(row["name"]), int(row["version"])), []))
            skills.append(SkillRow(
                name=str(row["name"]), version=int(row["version"]), gate=str(row["gate"]),
                task_kind=str(row["task_kind"] or ""), produced_at=str(row["created_at"] or ""),
                produced_in=str(row["session_id"] or ""), reused=len(used),
                last_reused=used[-1] if used else "",
            ))
    except sqlite3.Error:
        return CatalogView(window_days=span, generated_at=moment.isoformat(timespec="seconds"))
    finally:
        connection.close()
    return CatalogView(
        agents=tuple(agents), skills=tuple(skills), window_days=span,
        generated_at=moment.isoformat(timespec="seconds"),
    )


# -- the conversation --------------------------------------------------------
#
# A run started with its console on writes the whole exchange to `console.log` next to its
# socket: who spoke, what they said, and what the lead asked. The console reads that file and
# nothing else. It is a view of the conversation, not a way into it - answering still happens
# through `orchestra chat`, because a page that could write would stop being a page that
# cannot change a run.

#: Who said a turn. The transcript records the direction, and the two sides are not symmetric:
#: one asks and one answers.
PERSON = "person"
ORCHESTRATOR = "orchestrator"


@dataclass(frozen=True)
class ChatTurn:
    """One line of the conversation, with what it was and when it was said."""

    at: str
    speaker: str
    kind: str
    text: str
    choices: tuple[str, ...] = ()
    #: The question id, on an `ask` and on the `answer` that closes it. A person answering from
    #: the page has to name the question, or the lead is waiting for an id nobody sent.
    ref: str = ""
    #: What a `validate` is asking about. The page needs it to know what the person approved:
    #: an MCP install carries the package, the version and the integrity (#260).
    details: dict[str, Any] = field(default_factory=dict)
    #: A file the person shared (#372): its key in the attachments bucket, its name, its size and
    #: its type. Empty on every other turn.
    attachment: dict[str, Any] = field(default_factory=dict)

    @property
    def is_attachment(self) -> bool:
        return bool(self.attachment)

    @property
    def from_person(self) -> bool:
        return self.speaker == PERSON


@dataclass(frozen=True)
class Conversation:
    """One run's conversation, oldest turn first."""

    run_id: str
    turns: tuple[ChatTurn, ...] = ()
    path: str = ""

    @property
    def last_at(self) -> str:
        return self.turns[-1].at if self.turns else ""

    @property
    def pending_question(self) -> ChatTurn | None:
        """The last question the lead asked that nobody has answered since.

        A conversation where the lead is waiting is the one thing on this page that needs a
        person, so the page says so rather than leaving them to read the whole exchange.
        """
        open_ask: ChatTurn | None = None
        for turn in self.turns:
            # The lead asks one thing at a time and waits for it, so any turn from the person
            # closes the question that was open. Matching question ids would be stricter than
            # the protocol is: a plain message from the person also answers the ask.
            if turn.from_person:
                open_ask = None
            elif turn.kind in {"ask", "validate"}:
                # A validation is a question with a yes/no answer, and the page has to show it as
                # one: an MCP install is approved here, and an approval nobody can give is a
                # server nobody can install (#260).
                open_ask = turn
        return open_ask

    def as_dict(self) -> dict[str, Any]:
        pending = self.pending_question
        return {
            "run_id": self.run_id,
            "turns": [
                {"at": turn.at, "speaker": turn.speaker, "kind": turn.kind, "text": turn.text,
                 "choices": list(turn.choices), "ref": turn.ref, "attachment": turn.attachment}
                for turn in self.turns
            ],
            "turns_count": len(self.turns),
            "last_at": self.last_at,
            "pending_question": None if pending is None else {"text": pending.text,
                                                              "at": pending.at,
                                                              "ref": pending.ref},
        }


def _chat_turn(record: dict[str, Any]) -> ChatTurn | None:
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    # A validation carries what it is asking about in `what`, not in `text`: without the fallback
    # the page dropped the question entirely, so a person could not approve an MCP install (#260).
    # A shared file carries no text: its name is what the conversation shows, and the turn keeps
    # the key so the page can serve the bytes and the bubble can show an image as an image (#372).
    attachment: dict[str, Any] = {}
    if str(message.get("type") or "") == "attachment":
        attachment = {
            "key": str(message.get("key") or ""),
            "name": str(message.get("name") or "file"),
            "size": int(message.get("size") or 0),
            "content_type": str(message.get("content_type") or ""),
        }
    text = str(message.get("text") or message.get("what") or "").strip()
    if not text and attachment:
        text = attachment["name"]
    if not text:
        return None
    # The transcript records the moment as an epoch float. A line without one is still worth
    # showing, so it takes the moment the page was rendered rather than 1970.
    try:
        stamp = float(record.get("at") or 0.0)
    except (TypeError, ValueError):
        stamp = 0.0
    try:
        moment = datetime.fromtimestamp(stamp, tz=timezone.utc) if stamp > 0 else _now()
    except (OSError, OverflowError, ValueError):
        moment = _now()
    raw_details = message.get("details")
    choices = message.get("choices")
    return ChatTurn(
        at=moment.isoformat(timespec="seconds"),
        speaker=str(record.get("from") or ""),
        kind=str(message.get("type") or ""),
        text=text,
        choices=tuple(str(choice) for choice in choices) if isinstance(choices, list) else (),
        ref=str(message.get("id") or ""),
        details=dict(raw_details) if isinstance(raw_details, dict) else {},
        attachment=attachment,
    )


def conversation(workspace: Path, run_id: str) -> Conversation | None:
    """One run's conversation, or `None` when the run never had a console."""
    from .console_link import Transcript

    path = Path(workspace) / "runs" / run_id / "console.log"
    if not path.is_file():
        return None
    turns = [turn for turn in (_chat_turn(record) for record in Transcript(path).entries())
             if turn is not None]
    return Conversation(run_id=run_id, turns=tuple(turns), path=str(path))


def conversations(workspace: Path) -> tuple[Conversation, ...]:
    """Every run that has a conversation, the most recently active first."""
    runs = Path(workspace) / "runs"
    if not runs.is_dir():
        return ()
    found: list[Conversation] = []
    for path in runs.glob("*/console.log"):
        conversation_ = conversation(Path(workspace), path.parent.name)
        if conversation_ is not None and conversation_.turns:
            found.append(conversation_)
    found.sort(key=lambda item: item.last_at, reverse=True)
    return tuple(found)
