"""The lead on the console: it opens the link, pushes progress, and waits for an answer."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.config import Config
from orchestra.console_link import ConsoleClient, Responder
from orchestra.registry import Registry

INDEX = [
    {
        "name": "echo-local",
        "version": "0.1.0",
        "description": "A local stdio MCP server that echoes text, used to read files.",
        "transport": "stdio",
        "command": "python",
        "args": ["/app/docker/mcp/echo_server.py"],
        "secrets": [],
    }
]
TASK = "Read the modules of the sample repository and echo a summary of what they contain."


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "workspace"
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(self.workspace / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = TASK
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        self.lead.console = None
        self.lead.responder = None
        self.lead.run_dir = "runs/r1"
        self.mcp_dir = self.root / "mcp"
        self.index = self.root / "index.json"
        self.index.write_text(json.dumps(INDEX), encoding="utf-8")
        config = Config.__new__(Config)
        for name, value in (
            ("workspace", self.workspace),
            ("mcp_dir", str(self.mcp_dir)),
            ("mcp_index", str(self.index)),
            ("console", True),
            ("console_socket", ""),
            ("console_timeout_s", 2),
        ):
            object.__setattr__(config, name, value)
        self.lead.config = config

    def tearDown(self) -> None:
        self.lead._console_close()  # noqa: SLF001
        self.registry.close()
        self._tmp.cleanup()

    def _events(self, kind: str) -> list[dict]:
        rows = self.registry._conn.execute(  # noqa: SLF001 - reading the log is the assertion
            "SELECT payload FROM events WHERE kind=? ORDER BY seq", (kind,)
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]


class SocketLifecycleTest(_Base):
    def test_the_socket_exists_private_and_is_removed_at_the_end(self) -> None:
        self.lead._console_open()  # noqa: SLF001
        path = self.workspace / "runs" / "r1" / "console.sock"
        self.assertTrue(path.exists())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.lead._console_close()  # noqa: SLF001
        self.assertFalse(path.exists())

    def test_without_the_setting_nothing_listens(self) -> None:
        object.__setattr__(self.lead.config, "console", False)
        self.lead._console_open()  # noqa: SLF001
        self.assertFalse((self.workspace / "runs" / "r1" / "console.sock").exists())

    def test_what_the_person_says_is_recorded(self) -> None:
        self.lead._console_open()  # noqa: SLF001
        path = self.workspace / "runs" / "r1" / "console.sock"
        client = ConsoleClient(path).connect()
        self.addCleanup(client.close)
        time.sleep(0.1)
        client.send({"type": "message", "text": "how is it going?"})
        time.sleep(0.2)
        self.assertEqual(self._events("console_message")[0]["text"], "how is it going?")


class ValidationTest(_Base):
    def _answer(self, reply: dict | None, delay: float = 0.1, hold: float = 0.3) -> threading.Event:
        """Attach a person and answer, returning an event that fires once they are attached.

        The caller has to wait for that event before it asks the question. Without it the
        question can be asked before the thread has connected, the lead correctly sees an
        empty console and records "no-console", and the test fails on a slow runner for a
        reason that has nothing to do with what it checks.
        """
        path = self.workspace / "runs" / "r1" / "console.sock"
        attached = threading.Event()

        def run() -> None:
            client = ConsoleClient(path).connect()
            attached.set()
            try:
                time.sleep(delay)
                if reply is not None:
                    client.send(reply)
                time.sleep(hold)
            finally:
                client.close()

        threading.Thread(target=run, daemon=True).start()
        return attached

    def test_approve_installs_and_names_the_person(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "1"
        self.addCleanup(os.environ.pop, "ORCH_MCP_REQUIRE_APPROVAL", None)
        self.lead._console_open()  # noqa: SLF001
        self.assertTrue(self._answer({"type": "approve", "id": "mcp-install-echo-local"}).wait(5))
        granted = self.lead._acquire_mcp()  # noqa: SLF001
        self.assertEqual(granted, ["mcp:echo-local"])
        record = self._events("mcp_install")[0]
        self.assertTrue(record["applied"])
        self.assertEqual(record["decision"], "approve")
        installed = json.loads((self.mcp_dir / "echo-local.json").read_text(encoding="utf-8"))
        self.assertEqual(installed["approved_by"], "user")

    def test_deny_records_the_refusal_and_carries_on(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "1"
        self.addCleanup(os.environ.pop, "ORCH_MCP_REQUIRE_APPROVAL", None)
        self.lead._console_open()  # noqa: SLF001
        self.assertTrue(self._answer({"type": "deny", "id": "mcp-install-echo-local"}).wait(5))
        self.assertEqual(self.lead._acquire_mcp(), [])  # noqa: SLF001
        record = self._events("mcp_install")[0]
        self.assertFalse(record["applied"])
        self.assertEqual(record["decision"], "deny")
        self.assertFalse((self.mcp_dir / "echo-local.json").exists())

    def test_no_answer_times_out_and_the_run_carries_on(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "1"
        self.addCleanup(os.environ.pop, "ORCH_MCP_REQUIRE_APPROVAL", None)
        object.__setattr__(self.lead.config, "console_timeout_s", 0.2)
        self.lead._console_open()  # noqa: SLF001
        # Someone is attached and says nothing: that is a timeout, not an absent console.
        self.assertTrue(self._answer(None, delay=0.0, hold=1.0).wait(5))
        time.sleep(0.2)
        self.assertEqual(self.lead._acquire_mcp(), [])  # noqa: SLF001
        self.assertEqual(self._events("mcp_install")[0]["decision"], "timeout")

    def test_without_a_console_the_proposal_is_recorded_as_before(self) -> None:
        os.environ["ORCH_MCP_REQUIRE_APPROVAL"] = "1"
        self.addCleanup(os.environ.pop, "ORCH_MCP_REQUIRE_APPROVAL", None)
        self.assertEqual(self.lead._acquire_mcp(), [])  # noqa: SLF001
        self.assertEqual(self._events("mcp_install")[0]["decision"], "no-console")

    def test_progress_reaches_the_person(self) -> None:
        self.lead._console_open()  # noqa: SLF001
        path = self.workspace / "runs" / "r1" / "console.sock"
        client = ConsoleClient(path).connect()
        self.addCleanup(client.close)
        time.sleep(0.1)
        self.lead._progress("unit-a", "accepted", verdict="ACCEPT")  # noqa: SLF001
        message = client.receive(timeout=2)
        self.assertEqual(message["type"], "progress")
        self.assertEqual(message["unit"], "unit-a")


class ResponderTest(unittest.TestCase):
    def test_an_answer_lands_with_whoever_waits_for_that_id(self) -> None:
        responder = Responder()
        responder.expect("q1")
        self.assertFalse(responder.deliver({"type": "answer", "id": "other"}))
        self.assertTrue(responder.deliver({"type": "answer", "id": "q1", "text": "x"}))
        self.assertEqual(responder.wait("q1", timeout=1)["text"], "x")

    def test_no_answer_is_none_not_an_error(self) -> None:
        responder = Responder()
        responder.expect("q1")
        self.assertIsNone(responder.wait("q1", timeout=0.05))


if __name__ == "__main__":
    unittest.main()
