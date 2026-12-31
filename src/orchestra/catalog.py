"""The catalog: a persistent, append-only record of agents, skills and sessions.

Three things live here, and only one of them is authoritative:

* ``exchanges`` - an append-only, hash-chained log. Every prompt, every response,
  every session boundary and every registration is a row. Each row stores the hash
  of the previous row, so the log is tamper-**evident**: change a row and the chain
  no longer recomputes.
* ``sessions``, ``agents``, ``skills`` - projections rebuilt from the log. They are
  a convenience for queries and for the console; delete them and ``rebuild()``
  restores them from the chain.

What "immutable" means here, precisely: the SQLite triggers below refuse UPDATE and
DELETE on ``exchanges``, and only the orchestrator process ever holds a write
connection (workers and verifiers run in their own processes and return their
exchanges to the lead, which appends them). What it does not mean: a process with
write access to the workspace file could rewrite the whole log and recompute the
chain, and nothing here would notice. That needs an external anchor - a signed head
hash published somewhere the agents cannot write. ``verify()`` returns the head hash
so it can be anchored that way.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS = "0" * 64

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS exchanges (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    ts          TEXT NOT NULL,
    actor       TEXT NOT NULL,
    kind        TEXT NOT NULL,
    model       TEXT NOT NULL DEFAULT '',
    prompt      TEXT NOT NULL DEFAULT '',
    response    TEXT NOT NULL DEFAULT '',
    data        TEXT NOT NULL DEFAULT '{}',
    tokens_in   INTEGER NOT NULL DEFAULT 0,
    tokens_out  INTEGER NOT NULL DEFAULT 0,
    prev_hash   TEXT NOT NULL,
    hash        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS exchanges_session ON exchanges(session_id, seq);

-- What is running right now. An exchange row cannot hold it: that table is append-only,
-- enforced by the triggers below, so a row cannot be opened before the answer and completed
-- after it. This one is deliberately not append-only - a call that ends removes its row -
-- and it is never part of the chain: the console reads it to show the prompt that is in
-- flight, and nothing else does.
CREATE TABLE IF NOT EXISTS inflight (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    ts         TEXT NOT NULL,
    actor      TEXT NOT NULL,
    kind       TEXT NOT NULL,
    model      TEXT NOT NULL DEFAULT '',
    prompt     TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS inflight_session ON inflight(session_id, id);

-- Append-only, enforced by the database rather than by convention.
CREATE TRIGGER IF NOT EXISTS exchanges_no_update
BEFORE UPDATE ON exchanges
BEGIN
    SELECT RAISE(ABORT, 'exchanges is append-only: UPDATE is refused');
END;

CREATE TRIGGER IF NOT EXISTS exchanges_no_delete
BEFORE DELETE ON exchanges
BEGIN
    SELECT RAISE(ABORT, 'exchanges is append-only: DELETE is refused');
END;

-- Projections. Never authoritative: rebuilt from exchanges.
CREATE TABLE IF NOT EXISTS sessions (
    id             TEXT PRIMARY KEY,
    task           TEXT NOT NULL,
    status         TEXT NOT NULL,
    provider       TEXT NOT NULL DEFAULT '',
    model_lead     TEXT NOT NULL DEFAULT '',
    model_worker   TEXT NOT NULL DEFAULT '',
    started_at     TEXT NOT NULL,
    ended_at       TEXT,
    units_total    INTEGER NOT NULL DEFAULT 0,
    units_accepted INTEGER NOT NULL DEFAULT 0,
    attempts       INTEGER NOT NULL DEFAULT 0,
    tokens         INTEGER NOT NULL DEFAULT 0,
    reused_skill   TEXT,
    produced_skill TEXT
);

CREATE TABLE IF NOT EXISTS agents (
    role         TEXT NOT NULL,
    version      INTEGER NOT NULL,
    prompt_path  TEXT NOT NULL,
    prompt_sha   TEXT NOT NULL,
    model        TEXT NOT NULL DEFAULT '',
    tools        TEXT NOT NULL DEFAULT '[]',
    created_at   TEXT NOT NULL,
    -- 'active' until curation retires it (#198). A retired version keeps its row and its
    -- words: it stops being offered, it is not erased.
    gate         TEXT NOT NULL DEFAULT 'active',
    PRIMARY KEY (role, version)
);

CREATE TABLE IF NOT EXISTS skills (
    name        TEXT NOT NULL,
    version     INTEGER NOT NULL,
    task_kind   TEXT NOT NULL DEFAULT 'generic',
    description TEXT NOT NULL DEFAULT '',
    path        TEXT NOT NULL,
    digest      TEXT NOT NULL,
    gate        TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    PRIMARY KEY (name, version)
);
"""


class CatalogError(RuntimeError):
    """Raised when the catalog cannot be used."""


@dataclass(frozen=True)
class Exchange:
    seq: int
    session_id: str
    ts: str
    actor: str
    kind: str
    model: str
    prompt: str
    response: str
    data: dict[str, Any]
    tokens_in: int
    tokens_out: int
    prev_hash: str
    hash: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "session_id": self.session_id,
            "ts": self.ts,
            "actor": self.actor,
            "kind": self.kind,
            "model": self.model,
            "prompt": self.prompt,
            "response": self.response,
            "data": self.data,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
        }


@dataclass(frozen=True)
class ChainStatus:
    rows: int
    head: str
    intact: bool
    broken_at: int | None = None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "rows": self.rows,
            "head": self.head,
            "intact": self.intact,
            "broken_at": self.broken_at,
            "reason": self.reason,
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _canonical(row: Mapping[str, Any]) -> str:
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _row_hash(prev_hash: str, row: Mapping[str, Any]) -> str:
    material = {
        "session_id": row["session_id"],
        "ts": row["ts"],
        "actor": row["actor"],
        "kind": row["kind"],
        "model": row["model"],
        "prompt": row["prompt"],
        "response": row["response"],
        "data": row["data"],
        "tokens_in": row["tokens_in"],
        "tokens_out": row["tokens_out"],
    }
    return hashlib.sha256((prev_hash + "|" + _canonical(material)).encode("utf-8")).hexdigest()


class CatalogUnavailable(RuntimeError):
    """The catalogue cannot be opened, and the message says what to do about it.

    A bare `sqlite3.OperationalError: unable to open database file` is what a person saw when
    the console had created the catalogue as root and the lead could not open it (#245). The
    uid is the whole diagnosis, and it belongs in the message rather than in a traceback.
    """


class Catalog:
    """Append-only session/agent/skill registry."""

    def __init__(self, path: Path, *, readonly: bool = False) -> None:
        self.path = Path(path)
        self.readonly = readonly
        # The anchor records how far the chain got, outside SQLite. Without it a
        # deleted or replaced catalog looks exactly like a fresh one, and verify()
        # would call an empty database intact - the worst possible answer.
        self.anchor_path = self.path.parent / "catalog.anchor.json"
        if readonly:
            # A viewer opens what is already there and touches nothing: no directory, no
            # schema, no mode. The console runs as root and the lead as the agent uid, so a
            # viewer that created the file would leave it owned by root and the lead could
            # never open its own catalogue (#245).
            self._conn = _open_for_reading(self.path)
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
            self._conn.row_factory = sqlite3.Row
            self._conn.executescript(SCHEMA)
            self._migrate()
        except (OSError, sqlite3.Error) as exc:
            raise CatalogUnavailable(_unwritable(self.path, exc)) from exc
        # Only the process that owns the store may touch it. A reader that does not own the
        # file cannot tighten its mode - the console opens the catalog the lead wrote, as a
        # uid that does not own it - and that is not a reason to fail the read.
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)

    def _migrate(self) -> None:
        """Bring a catalogue written by an older version up to this schema.

        `CREATE TABLE IF NOT EXISTS` leaves an existing table alone, so a column added to the
        schema is invisible in a workspace that already has a catalogue - and the retirement
        of an agent (#198) would silently do nothing there. Checked rather than versioned: the
        catalogue has one table that has ever gained a column, and a migration framework for
        one column is a bigger thing than the problem.
        """
        columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(agents)").fetchall()}
        if "gate" not in columns:
            self._conn.execute("ALTER TABLE agents ADD COLUMN gate TEXT NOT NULL DEFAULT 'active'")

    # -- lifecycle ----------------------------------------------------------
    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Catalog:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- append -------------------------------------------------------------
    def append(
        self,
        *,
        session_id: str,
        actor: str,
        kind: str,
        model: str = "",
        prompt: str = "",
        response: str = "",
        data: Mapping[str, Any] | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> Exchange:
        """Append one row and keep the projections in step."""
        payload = dict(data or {})
        row: dict[str, Any] = {
            "session_id": session_id,
            "ts": _now(),
            "actor": actor,
            "kind": kind,
            "model": model,
            "prompt": prompt,
            "response": response,
            "data": payload,
            "tokens_in": int(tokens_in),
            "tokens_out": int(tokens_out),
        }
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            head = self._conn.execute("SELECT hash FROM exchanges ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash = head["hash"] if head else GENESIS
            row_hash = _row_hash(prev_hash, row)
            cursor = self._conn.execute(
                "INSERT INTO exchanges (session_id, ts, actor, kind, model, prompt, response, data,"
                " tokens_in, tokens_out, prev_hash, hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    row["session_id"],
                    row["ts"],
                    row["actor"],
                    row["kind"],
                    row["model"],
                    row["prompt"],
                    row["response"],
                    _canonical(payload),
                    row["tokens_in"],
                    row["tokens_out"],
                    prev_hash,
                    row_hash,
                ),
            )
            seq = int(cursor.lastrowid or 0)
            self._apply(session_id, actor, kind, payload, row)
            self._conn.execute("COMMIT")
            total = self._conn.execute("SELECT COUNT(*) AS n FROM exchanges").fetchone()["n"]
            self._write_anchor(int(total), row_hash)
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        return Exchange(
            seq=seq,
            session_id=str(row["session_id"]),
            ts=str(row["ts"]),
            actor=str(row["actor"]),
            kind=str(row["kind"]),
            model=str(row["model"]),
            prompt=str(row["prompt"]),
            response=str(row["response"]),
            data=dict(payload),
            tokens_in=int(row["tokens_in"]),
            tokens_out=int(row["tokens_out"]),
            prev_hash=prev_hash,
            hash=row_hash,
        )

    # -- what is running right now -----------------------------------------
    def start_inflight(
        self,
        *,
        session_id: str,
        actor: str,
        kind: str,
        model: str = "",
        prompt: str = "",
    ) -> int:
        """Record a call before it is sent, so the console can show it while it runs.

        The prompt is stored as it will be appended: the caller redacts it first, so the
        rule the finished row obeys is the rule this one obeys.
        """
        cursor = self._conn.execute(
            "INSERT INTO inflight (session_id, ts, actor, kind, model, prompt) VALUES (?,?,?,?,?,?)",
            (session_id, _now(), actor, kind, model, prompt),
        )
        return int(cursor.lastrowid or 0)

    def clear_inflight(self, inflight_id: int) -> None:
        with contextlib.suppress(sqlite3.Error):
            self._conn.execute("DELETE FROM inflight WHERE id = ?", (inflight_id,))

    def inflight(self, session_id: str | None = None) -> list[dict[str, Any]]:
        """The calls in flight, oldest first, each with how long it has been running."""
        query = "SELECT * FROM inflight"
        params: tuple[Any, ...] = ()
        if session_id is not None:
            query += " WHERE session_id = ?"
            params = (session_id,)
        rows = self._conn.execute(query + " ORDER BY id", params).fetchall()
        now = datetime.now(timezone.utc).timestamp()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                started = datetime.fromisoformat(row["ts"]).timestamp()
            except ValueError:
                started = now
            out.append({**dict(row), "running_s": round(max(0.0, now - started), 1)})
        return out

    @contextlib.contextmanager
    def call(
        self,
        *,
        session_id: str,
        actor: str,
        kind: str,
        model: str = "",
        prompt: str = "",
    ) -> Iterator[None]:
        """One model call: visible while it runs, and recorded if it fails.

        A failed call leaves a row with the error and its class, so a run that dies on a
        provider does not lose the prompt it was asking about.
        """
        inflight_id = self.start_inflight(
            session_id=session_id, actor=actor, kind=kind, model=model, prompt=prompt
        )
        try:
            yield
        except BaseException as exc:
            self.append(
                session_id=session_id,
                actor=actor,
                kind=kind,
                model=model,
                prompt=prompt,
                data={"error": str(exc), "error_class": type(exc).__name__},
            )
            raise
        finally:
            self.clear_inflight(inflight_id)

    # -- projections --------------------------------------------------------
    def _apply(self, session_id: str, actor: str, kind: str, data: Mapping[str, Any], row: Mapping[str, Any]) -> None:
        if kind == "session_started":
            self._conn.execute(
                "INSERT OR REPLACE INTO sessions (id, task, status, provider, model_lead, model_worker, started_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    session_id,
                    str(data.get("task", "")),
                    "running",
                    str(data.get("provider", "")),
                    str(data.get("model_lead", "")),
                    str(data.get("model_worker", "")),
                    row["ts"],
                ),
            )
        elif kind == "session_finished":
            self._conn.execute(
                "UPDATE sessions SET status=?, ended_at=?, units_total=?, units_accepted=?, attempts=?,"
                " tokens=?, produced_skill=? WHERE id=?",
                (
                    str(data.get("status", "")),
                    row["ts"],
                    int(data.get("units_total", 0)),
                    int(data.get("units_accepted", 0)),
                    int(data.get("attempts", 0)),
                    int(data.get("tokens", 0)),
                    data.get("produced_skill"),
                    session_id,
                ),
            )
        elif kind == "skill_reused":
            self._conn.execute(
                "UPDATE sessions SET reused_skill=? WHERE id=?",
                (str(data.get("name", "")), session_id),
            )
        elif kind == "agent_registered":
            self._conn.execute(
                "INSERT OR IGNORE INTO agents (role, version, prompt_path, prompt_sha, model, tools, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (
                    str(data.get("role", "")),
                    int(data.get("version", 1)),
                    str(data.get("prompt_path", "")),
                    str(data.get("prompt_sha", "")),
                    str(data.get("model", "")),
                    json.dumps(data.get("tools", [])),
                    row["ts"],
                ),
            )
        elif kind == "agent_retired":
            # A retired agent version keeps its row and its words; it stops being offered to a
            # plan and leaves the index. The log carries the decision, so `rebuild` agrees.
            self._conn.execute(
                "UPDATE agents SET gate='retired' WHERE role=? AND version=?",
                (str(data.get("role", "")), int(data.get("version", 0))),
            )
        elif kind == "skill_retired":
            # A retired version keeps its row and its words; it stops being reusable. The
            # log carries the decision, so `rebuild` reaches the same view (#194).
            self._conn.execute(
                "UPDATE skills SET gate='retired' WHERE name=? AND version=?",
                (str(data.get("name", "")), int(data.get("version", 0))),
            )
        elif kind == "skill_registered":
            self._conn.execute(
                "INSERT OR IGNORE INTO skills (name, version, task_kind, description, path, digest, gate,"
                " session_id, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    str(data.get("name", "")),
                    int(data.get("version", 1)),
                    str(data.get("task_kind", "generic")),
                    str(data.get("description", "")),
                    str(data.get("path", "")),
                    str(data.get("digest", "")),
                    str(data.get("gate", "")),
                    session_id,
                    row["ts"],
                ),
            )

    def rebuild(self) -> None:
        """Recompute every projection from the log. The log is the truth."""
        rows = self._conn.execute("SELECT * FROM exchanges ORDER BY seq").fetchall()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            self._conn.execute("DELETE FROM sessions")
            self._conn.execute("DELETE FROM agents")
            self._conn.execute("DELETE FROM skills")
            for raw in rows:
                self._apply(
                    raw["session_id"],
                    raw["actor"],
                    raw["kind"],
                    json.loads(raw["data"]),
                    {"ts": raw["ts"]},
                )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise

    # -- verification -------------------------------------------------------
    def _write_anchor(self, rows: int, head: str) -> None:
        self.anchor_path.write_text(
            json.dumps({"rows": rows, "head": head}, sort_keys=True), encoding="utf-8"
        )

    def _read_anchor(self) -> dict[str, Any] | None:
        if not self.anchor_path.is_file():
            return None
        try:
            payload = json.loads(self.anchor_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"rows": -1, "head": "unreadable"}
        if not isinstance(payload, dict):
            return {"rows": -1, "head": "unreadable"}
        return payload

    def verify(self) -> ChainStatus:
        """Recompute the chain and report the first row that does not match."""
        prev = GENESIS
        count = 0
        for raw in self._conn.execute("SELECT * FROM exchanges ORDER BY seq").fetchall():
            count += 1
            row = {
                "session_id": raw["session_id"],
                "ts": raw["ts"],
                "actor": raw["actor"],
                "kind": raw["kind"],
                "model": raw["model"],
                "prompt": raw["prompt"],
                "response": raw["response"],
                "data": json.loads(raw["data"]),
                "tokens_in": raw["tokens_in"],
                "tokens_out": raw["tokens_out"],
            }
            expected = _row_hash(prev, row)
            if raw["prev_hash"] != prev:
                return ChainStatus(
                    count, raw["hash"], False, int(raw["seq"]), "prev_hash does not match the previous row"
                )
            if raw["hash"] != expected:
                return ChainStatus(count, raw["hash"], False, int(raw["seq"]), "row content does not match its hash")
            prev = raw["hash"]
        anchor = self._read_anchor()
        if anchor is not None:
            anchored = int(anchor.get("rows", -1))
            if anchored < 0:
                return ChainStatus(count, prev, False, None, "the anchor file is unreadable")
            if count < anchored:
                return ChainStatus(
                    count,
                    prev,
                    False,
                    None,
                    f"the catalog holds {count} rows but the anchor recorded {anchored}:"
                    " rows were removed, or the file was replaced",
                )
            if count == anchored and prev != anchor.get("head"):
                return ChainStatus(
                    count, prev, False, None, "the chain head does not match the anchor: the catalog was rewritten"
                )
        return ChainStatus(count, prev, True)

    def head(self) -> str:
        row = self._conn.execute("SELECT hash FROM exchanges ORDER BY seq DESC LIMIT 1").fetchone()
        return row["hash"] if row else GENESIS

    # -- queries ------------------------------------------------------------
    def sessions(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM sessions ORDER BY started_at DESC").fetchall()
        return [dict(row) for row in rows]

    def session(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        return dict(row) if row else None

    def exchanges(self, session_id: str | None = None, limit: int | None = None) -> list[Exchange]:
        if session_id is None:
            rows = self._conn.execute("SELECT * FROM exchanges ORDER BY seq").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM exchanges WHERE session_id=? ORDER BY seq", (session_id,)
            ).fetchall()
        items = [
            Exchange(
                seq=int(row["seq"]),
                session_id=row["session_id"],
                ts=row["ts"],
                actor=row["actor"],
                kind=row["kind"],
                model=row["model"],
                prompt=row["prompt"],
                response=row["response"],
                data=json.loads(row["data"]),
                tokens_in=int(row["tokens_in"]),
                tokens_out=int(row["tokens_out"]),
                prev_hash=row["prev_hash"],
                hash=row["hash"],
            )
            for row in rows
        ]
        return items[-limit:] if limit else items

    def agents(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM agents ORDER BY role, version").fetchall()
        return [{**dict(row), "tools": json.loads(row["tools"])} for row in rows]

    def skills(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM skills ORDER BY name, version").fetchall()
        return [dict(row) for row in rows]

    def latest_agent(self, role: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM agents WHERE role=? ORDER BY version DESC LIMIT 1", (role,)).fetchone()
        return {**dict(row), "tools": json.loads(row["tools"])} if row else None

    def next_agent_version(self, role: str, prompt_sha: str) -> int:
        """Same prompt keeps its version; a changed prompt gets the next one."""
        rows = self._conn.execute(
            "SELECT version, prompt_sha FROM agents WHERE role=? ORDER BY version DESC", (role,)
        ).fetchall()
        for row in rows:
            if row["prompt_sha"] == prompt_sha:
                return int(row["version"])
        return (int(rows[0]["version"]) + 1) if rows else 1

    def next_skill_version(self, name: str) -> int:
        row = self._conn.execute("SELECT MAX(version) AS v FROM skills WHERE name=?", (name,)).fetchone()
        return int(row["v"] or 0) + 1

    def usable_skill(self, task_kind: str) -> dict[str, Any] | None:
        """The newest validated skill for this kind of task, if any."""
        row = self._conn.execute(
            "SELECT * FROM skills WHERE task_kind=? AND gate='passed' ORDER BY version DESC LIMIT 1",
            (task_kind,),
        ).fetchone()
        return dict(row) if row else None

    def counts(self) -> dict[str, int]:
        return {
            "exchanges": self._conn.execute("SELECT COUNT(*) AS n FROM exchanges").fetchone()["n"],
            "sessions": self._conn.execute("SELECT COUNT(*) AS n FROM sessions").fetchone()["n"],
            "agents": self._conn.execute("SELECT COUNT(*) AS n FROM agents").fetchone()["n"],
            "skills": self._conn.execute("SELECT COUNT(*) AS n FROM skills").fetchone()["n"],
        }


def catalog_path(workspace: Path) -> Path:
    """Where the catalog lives: a directory of its own, not the workspace root.

    SQLite writes a journal next to its database, so the directory has to be writable by
    the process that opens it. The lead container runs as the agent uid and mounts only
    the directories it owns, so the catalog needs a directory of its own rather than a
    single file at the workspace root.
    """
    return Path(workspace) / "state" / "catalog.sqlite"


def _open_for_reading(path: Path) -> sqlite3.Connection:
    """Open an existing catalogue without the right to change it.

    A read-only open of a WAL database creates the `-shm` index, owned by whoever opened it, so
    a reader that does not own the file asks for a snapshot instead: no locks, no files, and no
    way to leave the writer unable to open its own catalogue.
    """
    if not path.is_file():
        raise CatalogUnavailable(
            f"no catalogue at {path} yet: it appears with the first run"
        )
    try:
        query = read_uri(path)
        connection = sqlite3.connect(f"file:{path}?{query}", uri=True, timeout=5)
    except (OSError, sqlite3.Error) as exc:
        raise CatalogUnavailable(_unreadable(path, exc)) from exc
    connection.row_factory = sqlite3.Row
    return connection


def _uid() -> int:
    """This process's uid, or -1 where the platform has none.

    Windows has no uid: its own file permissions decide who may open a file, and there is no
    root/agent split to protect the writer from a viewer (#273). -1 is what a caller compares
    against, so on such a platform the comparison finds "the same owner" and the reader opens
    the catalogue live - the distinction only means something where a uid does.
    """
    getter = getattr(os, "geteuid", None)
    return int(getter()) if getter is not None else -1


def read_uri(path: Path) -> str:
    """How a viewer opens the catalogue: live when it owns the file, a snapshot when not.

    A read-only open of a WAL database creates the `-shm` index, owned by whoever opened it, so
    a reader that does not own the file asks for a snapshot instead: no locks, no files, and no
    way to leave the writer unable to open its own catalogue. One definition, because the console
    and the CLI both read this file and a second copy of the rule is a second answer (#245, #273).
    """
    uid = _uid()
    if uid < 0:
        # No uid on this platform: its own permissions decide who may open the file, and there
        # is no other writer's uid to keep out of the `-shm`. The live read is what a person
        # watching a run wants, so the snapshot branch would only make them read stale numbers.
        return "mode=ro"
    return "mode=ro" if int(getattr(path.stat(), "st_uid", -1)) == uid else "mode=ro&immutable=1"


def _whose() -> str:
    """Who this process is, in the terms the platform has. Never raises."""
    uid = _uid()
    if uid < 0:
        return "This platform has no uid, so the file's own permissions decide who may open it."
    return f"This process runs as uid {uid}."


def _unwritable(path: Path, exc: BaseException) -> str:
    return (
        f"cannot open the catalogue at {path}: {exc}. {_whose()} "
        "The file (or the directory holding it) belongs to another uid. A catalogue created "
        "by another user - an older console opened it as root - leaves a file this one cannot "
        "open. Repair it once, then start again: see docs/operations.md, 'a catalogue another "
        "uid owns'."
    )


def _unreadable(path: Path, exc: BaseException) -> str:
    return (
        f"cannot read the catalogue at {path}: {exc}. The file exists but this process "
        f"may not open it. {_whose()} See docs/operations.md, 'a catalogue another uid owns'."
    )


def open_catalog(workspace: Path, *, readonly: bool = False) -> Catalog:
    """The catalogue, for writing by default and for reading when a viewer asks.

    `readonly=True` never creates the file, never migrates the schema and never changes its
    mode: it is the only safe way for a process that does not own the workspace to look.
    """
    return Catalog(catalog_path(workspace), readonly=readonly)


def export_json(catalog: Catalog, destination: Path) -> None:
    payload = {
        "chain": catalog.verify().as_dict(),
        "counts": catalog.counts(),
        "sessions": catalog.sessions(),
        "agents": catalog.agents(),
        "skills": catalog.skills(),
        "exchanges": [exchange.as_dict() for exchange in catalog.exchanges()],
    }
    destination.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def summarise_actors(exchanges: Iterable[Exchange]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for exchange in exchanges:
        counts[exchange.actor] = counts.get(exchange.actor, 0) + 1
    return counts
