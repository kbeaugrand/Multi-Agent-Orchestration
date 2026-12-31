"""A streamed answer, from the model to the person's screen (#259).

Three places have to agree for this to be worth anything: the console link must carry the
pieces, the terminal must print them as they come, and the console page must read them back
from the run's own event log while the run is still going.
"""

from __future__ import annotations

import contextlib
import io
import json
import socket
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from orchestra import cli
from orchestra.catalog import open_catalog
from orchestra.console_link import ORCHESTRATOR_TYPES, Session, Transcript, render
from orchestra.web import Console


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        (self.workspace / "runs" / "run-1").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class LinkTest(_Base):
    def test_a_piece_is_allowed_rendered_empty_and_kept_out_of_the_transcript(self) -> None:
        self.assertIn("token", ORCHESTRATOR_TYPES)
        self.assertEqual(render({"type": "token", "text": "Bonjour"}), "")
        left, right = socket.socketpair()
        self.addCleanup(left.close)
        self.addCleanup(right.close)
        transcript = Transcript(self.workspace / "console.log")
        session = Session(connection=left, _lock=threading.Lock(), transcript=transcript)
        session.token("Bon", phase="plan")
        session.say("Bonjour")
        lines = right.makefile("rb")
        sent = [json.loads(lines.readline().decode()), json.loads(lines.readline().decode())]
        self.assertEqual(sent[0]["type"], "token")
        self.assertEqual(sent[0]["phase"], "plan")
        # The finished sentence is a turn; the half-words that built it are not.
        kinds = [entry["message"]["type"] for entry in transcript.entries() if entry.get("message")]
        self.assertEqual(kinds, ["say"])


class _Client:
    """The terminal side of the link, with the messages it will receive, in order."""

    def __init__(self, messages: list[dict]) -> None:
        self.messages = list(messages)
        self.sent: list[dict] = []

    def receive(self, timeout: float | None = None) -> dict | None:
        return self.messages.pop(0) if self.messages else None

    def send(self, message: dict) -> None:
        self.sent.append(message)

    def close(self) -> None:
        return


class TalkTest(_Base):
    def test_the_terminal_prints_the_pieces_without_a_line_between_them(self) -> None:
        client = _Client(
            [
                {"type": "token", "text": "Bon", "phase": "plan"},
                {"type": "token", "text": "jour"},
                {"type": "say", "text": "Bonjour", "final": True},
            ]
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._talk(client, "run-1")  # noqa: SLF001 - the loop is what is being tested
        # The pieces are the display and the `say` is the turn: the same sentence, once.
        self.assertEqual(out.getvalue(), "Bonjour\n")

    def test_a_say_that_says_more_than_the_stream_is_printed_in_full(self) -> None:
        client = _Client(
            [
                {"type": "token", "text": "Le plan", "phase": "plan"},
                {"type": "say", "text": "Le plan est accepte.", "final": True},
            ]
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli._talk(client, "run-1")  # noqa: SLF001
        self.assertEqual(out.getvalue(), "Le plan\nLe plan est accepte.\n")


class PageTest(_Base):
    def _run(self) -> None:
        catalog = open_catalog(self.workspace)
        catalog.append(session_id="run-1", actor="lead", kind="session_started", model="lead-model")
        catalog.close()
        registry = sqlite3.connect(self.workspace / "runs" / "run-1" / "registry.sqlite")
        registry.execute(
            "CREATE TABLE events (seq INTEGER PRIMARY KEY, ts TEXT, task_id TEXT, kind TEXT, payload TEXT)"
        )
        for piece in ("Le plan ", "consiste a ", "lire les modules."):
            registry.execute(
                "INSERT INTO events (ts, task_id, kind, payload) VALUES (?,?,?,?)",
                ("2026-12-31T20:00:00+00:00", None, "token", json.dumps({"phase": "plan", "text": piece})),
            )
        registry.commit()
        registry.close()

    def test_the_run_page_shows_what_is_being_written(self) -> None:
        self._run()
        status, page = Console(self.workspace).render("/runs/run-1")
        self.assertEqual(status, 200)
        self.assertIn("Writing now", page)
        self.assertIn("Le plan consiste a lire les modules.", page)

    def test_a_finished_run_shows_no_writing_block(self) -> None:
        self._run()
        catalog = open_catalog(self.workspace)
        catalog.append(session_id="run-1", actor="lead", kind="session_finished",
                       data={"status": "accepted", "units_total": 1, "units_accepted": 1,
                             "attempts": 1, "tokens": 10})
        catalog.close()
        _, page = Console(self.workspace).render("/runs/run-1")
        self.assertNotIn("Writing now", page)


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
