"""Shared task registry (SQLite).

The registry is how agents coordinate: not by messaging each other, but by
claiming work and publishing state. The lead only ever reads rows and artifact
references, never the workers' reasoning, which is what keeps its context flat.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PENDING = "pending"
RUNNING = "running"
ACCEPTED = "accepted"
REVISE = "revise"
FAILED = "failed"
BLOCKED = "blocked"

TERMINAL = {ACCEPTED, FAILED}

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS tasks (
    id           TEXT PRIMARY KEY,
    run_id       TEXT NOT NULL,
    objective    TEXT NOT NULL,
    deliverable  TEXT NOT NULL,
    contract     TEXT NOT NULL,
    status       TEXT NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,
    worker       TEXT,
    verdict      TEXT,
    last_error   TEXT,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS verdicts (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id    TEXT NOT NULL,
    attempt    INTEGER NOT NULL,
    verdict    TEXT NOT NULL,
    report     TEXT NOT NULL,
    ts         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS exec_calls (
    seq             INTEGER PRIMARY KEY AUTOINCREMENT,
    ts              TEXT NOT NULL,
    run_id          TEXT NOT NULL,
    unit_id         TEXT NOT NULL,
    command         TEXT NOT NULL,
    exit_code       INTEGER NOT NULL,
    duration_ms     INTEGER NOT NULL,
    stdout_sha256   TEXT NOT NULL,
    stdout_truncated INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS events (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    task_id TEXT,
    kind    TEXT NOT NULL,
    payload TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class TaskRow:
    id: str
    objective: str
    deliverable: str
    status: str
    attempts: int
    verdict: str | None
    last_error: str | None
    contract: dict[str, Any]


class Registry:
    def __init__(self, path: Path, run_id: str) -> None:
        self.path = Path(path)
        self.run_id = run_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The console reader thread records what the person says, so two threads share
        # this connection. sqlite allows that with check_same_thread=False, and the lock
        # below is what keeps the writes serial.
        self._conn = sqlite3.connect(self.path, isolation_level=None, timeout=30, check_same_thread=False)
        self._write_lock = threading.Lock()
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        # Only this process may touch the store: the agent uid must not.
        os.chmod(self.path, 0o600)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Registry:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- writes -------------------------------------------------------------
    def add(self, contract: Mapping[str, Any]) -> None:
        now = _now()
        self._conn.execute(
            "INSERT INTO tasks (id, run_id, objective, deliverable, contract, status,"
            " attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                contract["id"],
                self.run_id,
                contract["objective"],
                contract["deliverable"],
                json.dumps(contract, sort_keys=True),
                PENDING,
                0,
                now,
                now,
            ),
        )
        self.log("task_enqueued", contract["id"], {"deliverable": contract["deliverable"]})

    def requeue(self, task_id: str) -> None:
        self._conn.execute(
            "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
            (PENDING, _now(), task_id),
        )
        self.log("task_requeued", task_id, {})

    def claim(self, limit: int) -> list[TaskRow]:
        """Claim up to ``limit`` ready tasks (all dependencies accepted)."""
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE status=? ORDER BY created_at, id", (PENDING,)
            ).fetchall()
            ready: list[sqlite3.Row] = []
            status_by_id = {r["id"]: r["status"] for r in self._conn.execute("SELECT id, status FROM tasks")}
            for row in rows:
                deps = json.loads(row["contract"]).get("depends_on", [])
                if all(status_by_id.get(dep) == ACCEPTED for dep in deps):
                    ready.append(row)
                if len(ready) >= limit:
                    break
            for row in ready:
                self._conn.execute(
                    "UPDATE tasks SET status=?, attempts=attempts+1, updated_at=? WHERE id=?",
                    (RUNNING, _now(), row["id"]),
                )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        claimed = []
        for row in ready:
            fresh = self._conn.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
            claimed.append(self._to_row(fresh))
        for task in claimed:
            self.log("task_claimed", task.id, {"attempt": task.attempts})
        return claimed

    def finish(self, task_id: str, status: str, *, verdict: str | None = None, error: str | None = None) -> None:
        self._conn.execute(
            "UPDATE tasks SET status=?, verdict=?, last_error=?, updated_at=? WHERE id=?",
            (status, verdict, error, _now(), task_id),
        )
        self.log("task_finished", task_id, {"status": status, "verdict": verdict, "error": error})

    def record_verdict(self, task_id: str, attempt: int, verdict: str, report: Mapping[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO verdicts (task_id, attempt, verdict, report, ts) VALUES (?,?,?,?,?)",
            (task_id, attempt, verdict, json.dumps(report, sort_keys=True), _now()),
        )
        self.log("verdict_recorded", task_id, {"attempt": attempt, "verdict": verdict})

    def record_exec(
        self,
        *,
        run_id: str,
        unit_id: str,
        command: str,
        exit_code: int,
        duration_ms: int,
        stdout_sha256: str,
        stdout_truncated: bool,
    ) -> None:
        """Record one code execution. The output itself stays in the run directory."""
        self._conn.execute(
            "INSERT INTO exec_calls (ts, run_id, unit_id, command, exit_code, duration_ms,"
            " stdout_sha256, stdout_truncated) VALUES (?,?,?,?,?,?,?,?)",
            (_now(), run_id, unit_id, command, exit_code, duration_ms, stdout_sha256, int(stdout_truncated)),
        )
        self.log("exec_recorded", None, {"unit_id": unit_id, "exit_code": exit_code})

    def exec_calls(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT ts, run_id, unit_id, command, exit_code, duration_ms, stdout_sha256,"
            " stdout_truncated FROM exec_calls ORDER BY seq"
        ).fetchall()
        return [dict(row) for row in rows]

    def record_mcp_call(
        self,
        server: str,
        unit_id: str,
        exit_code: int,
        duration_ms: int,
        manifest_sha256: str,
        agent: str = "",
        tool: str = "",
        requests: int = 0,
    ) -> None:
        """One row per MCP call: which agent, which server, which approved manifest."""
        self.log(
            "mcp_call",
            None,
            {
                "agent": agent,
                "server": server,
                "unit": unit_id,
                "exit_code": exit_code,
                "duration_ms": duration_ms,
                "manifest_sha256": manifest_sha256,
                "tool": tool,
                "requests": requests,
            },
        )

    def mcp_calls(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT ts, payload FROM events WHERE kind='mcp_call' ORDER BY seq"
        ).fetchall()
        return [{"ts": row["ts"], **json.loads(row["payload"])} for row in rows]

    def record_web_step(
        self,
        *,
        host: str,
        port: int,
        method: str,
        allowed: bool,
        reason: str,
        layer: str = "",
        fix: str = "",
    ) -> None:
        """One row per proxy decision: the host, the method, and why.

        A refusal also names the layer that refused it and the fix, when the caller knows them:
        the console's Web page reads this table, and "refused" alone is the answer that sends a
        person through four modules (#237).
        """
        self.log(
            "web_step",
            None,
            {
                "host": host,
                "port": port,
                "method": method,
                "allowed": allowed,
                "reason": reason,
                "layer": layer,
                "fix": fix,
            },
        )

    def web_steps(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT ts, payload FROM events WHERE kind='web_step' ORDER BY seq"
        ).fetchall()
        return [{"ts": row["ts"], **json.loads(row["payload"])} for row in rows]

    def record_schedule_fired(self, schedule_id: str, fired_at: float, unit_id: str) -> bool:
        """Record a firing once. Returns False when it was already recorded."""
        marker = f"schedule_fired:{schedule_id}:{int(fired_at)}"
        row = self._conn.execute(
            "SELECT 1 FROM events WHERE kind=? AND payload LIKE ? LIMIT 1", ("schedule_fired", f"%{marker}%")
        ).fetchone()
        if row:
            return False
        self.log(
            "schedule_fired",
            None,
            {"schedule": schedule_id, "fired_at": fired_at, "unit": unit_id, "marker": marker},
        )
        return True

    def log(self, kind: str, task_id: str | None, payload: Mapping[str, Any]) -> None:
        with self._write_lock:
            self._log(kind, task_id, payload)

    def _log(self, kind: str, task_id: str | None, payload: Mapping[str, Any]) -> None:
        self._conn.execute(
            "INSERT INTO events (ts, task_id, kind, payload) VALUES (?,?,?,?)",
            (_now(), task_id, kind, json.dumps(payload, sort_keys=True)),
        )

    # -- reads --------------------------------------------------------------
    def _to_row(self, row: sqlite3.Row) -> TaskRow:
        return TaskRow(
            id=row["id"],
            objective=row["objective"],
            deliverable=row["deliverable"],
            status=row["status"],
            attempts=row["attempts"],
            verdict=row["verdict"],
            last_error=row["last_error"],
            contract=json.loads(row["contract"]),
        )

    def get(self, task_id: str) -> TaskRow:
        row = self._conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(task_id)
        return self._to_row(row)

    def all_tasks(self) -> list[TaskRow]:
        rows = self._conn.execute("SELECT * FROM tasks ORDER BY created_at, id").fetchall()
        return [self._to_row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status").fetchall()
        return {row["status"]: row["n"] for row in rows}

    def verdicts(self, task_id: str | None = None) -> list[dict[str, Any]]:
        if task_id is None:
            rows = self._conn.execute("SELECT * FROM verdicts ORDER BY seq").fetchall()
        else:
            rows = self._conn.execute("SELECT * FROM verdicts WHERE task_id=? ORDER BY seq", (task_id,)).fetchall()
        return [
            {
                "task_id": row["task_id"],
                "attempt": row["attempt"],
                "verdict": row["verdict"],
                "report": json.loads(row["report"]),
                "ts": row["ts"],
            }
            for row in rows
        ]

    def events(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM events ORDER BY seq").fetchall()
        return [
            {"ts": r["ts"], "task_id": r["task_id"], "kind": r["kind"], "payload": json.loads(r["payload"])}
            for r in rows
        ]

    def export(self, destination: Path) -> None:
        """Write a portable JSON snapshot next to the SQLite file."""
        snapshot = {
            "run_id": self.run_id,
            "counts": self.counts(),
            "tasks": [
                {
                    "id": t.id,
                    "objective": t.objective,
                    "deliverable": t.deliverable,
                    "status": t.status,
                    "attempts": t.attempts,
                    "verdict": t.verdict,
                    "last_error": t.last_error,
                }
                for t in self.all_tasks()
            ],
            "verdicts": self.verdicts(),
            "exec_calls": self.exec_calls(),
            "mcp_calls": self.mcp_calls(),
        }
        destination.write_text(json.dumps(snapshot, indent=2, ensure_ascii=False), encoding="utf-8")


def open_registry(path: Path, run_id: str) -> Registry:
    return Registry(path, run_id)


def summarise(counts: Mapping[str, int]) -> str:
    order: Iterable[str] = (PENDING, RUNNING, ACCEPTED, REVISE, FAILED, BLOCKED)
    parts = [f"{key}={counts[key]}" for key in order if counts.get(key)]
    return ", ".join(parts) if parts else "empty"
