"""The console answers "what is happening", not only "what happened" (#157).

An exchange row is written once, after the model answers, and the catalog refuses UPDATE
on that table on purpose: the chain is append-only. So the prompt in flight lives in its
own small table, written before the request and removed when it ends, and the console reads
it. These tests hold the three things that makes true: it is readable while the call blocks,
it is gone when the call completes, and a call that fails leaves a row with the reason.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from orchestra.catalog import Catalog
from orchestra.config import Config
from orchestra.web import Console


class InflightTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "state" / "catalog.sqlite"
        self.catalog = Catalog(self.path)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.catalog.close)

    def test_a_call_is_readable_while_it_blocks_and_gone_once_it_ends(self) -> None:
        release = threading.Event()
        started = threading.Event()

        def block() -> None:
            # SQLite connections belong to the thread that made them, and a model call
            # runs on its own: the writer opens its own, the console reads with another.
            writer = Catalog(self.path)
            try:
                with writer.call(
                    session_id="run-live-01",
                    actor="lead",
                    kind="plan",
                    model="mock-lead",
                    prompt="Task: audit the modules",
                ):
                    started.set()
                    release.wait(5)
                # What the lead does when the answer arrives: the completed row.
                writer.append(
                    session_id="run-live-01",
                    actor="lead",
                    kind="plan",
                    model="mock-lead",
                    prompt="Task: audit the modules",
                    response="{}",
                    tokens_in=1,
                    tokens_out=1,
                )
            finally:
                writer.close()

        thread = threading.Thread(target=block)
        thread.start()
        self.assertTrue(started.wait(5))
        try:
            # A second connection, as the console opens it: the page is another process.
            reader = Catalog(self.path)
            try:
                (row,) = reader.inflight("run-live-01")
            finally:
                reader.close()
            self.assertEqual(row["actor"], "lead")
            self.assertEqual(row["kind"], "plan")
            self.assertEqual(row["model"], "mock-lead")
            self.assertEqual(row["prompt"], "Task: audit the modules")
            self.assertGreaterEqual(row["running_s"], 0)
            # Nothing in the chain yet: the answer has not arrived.
            self.assertEqual(self.catalog.exchanges("run-live-01"), [])
        finally:
            release.set()
            thread.join(5)
        self.assertEqual(self.catalog.inflight(), [])
        (exchange,) = self.catalog.exchanges("run-live-01")
        self.assertEqual(exchange.prompt, "Task: audit the modules")

    def test_a_call_that_fails_keeps_its_prompt_and_the_reason(self) -> None:
        with self.assertRaises(RuntimeError), self.catalog.call(
            session_id="run-live-02",
            actor="lead",
            kind="curate",
            model="mock-lead",
            prompt="Review possible missing links.",
        ):
            raise RuntimeError("the model endpoint timed out")
        self.assertEqual(self.catalog.inflight(), [])
        (exchange,) = self.catalog.exchanges("run-live-02")
        self.assertEqual(exchange.kind, "curate")
        self.assertEqual(exchange.prompt, "Review possible missing links.")
        self.assertEqual(exchange.data["error"], "the model endpoint timed out")
        self.assertEqual(exchange.data["error_class"], "RuntimeError")
        # The chain still verifies: a failed call is a row like any other.
        self.assertTrue(self.catalog.verify().intact)


class _BlockingProvider:
    """Answers only when the test lets it, so the call can be observed in flight."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.started = threading.Event()
        self.release = threading.Event()

    def complete(self, *, tag: str, system: str, user: str, model: str = "", metadata: object = None):  # noqa: ANN001, ARG002
        from types import SimpleNamespace

        self.started.set()
        self.release.wait(10)
        return SimpleNamespace(text=self.reply, model=model or "mock-lead", tokens_in=1, tokens_out=1)


class LeadPlanInFlightTest(unittest.TestCase):
    def test_the_console_shows_the_plan_prompt_while_the_model_is_still_thinking(self) -> None:
        from orchestra.agents.lead import Lead

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            variables = {
                "ORCH_PROVIDER": "mock",
                "ORCH_WORKSPACE": str(root),
                "ORCH_INPUTS": str(root),
                "ORCH_RUN_ID": "run-live-03",
            }
            provider = _BlockingProvider(json.dumps({"reply": "Noted."}))
            result: dict = {}

            def run() -> None:
                # The lead owns its catalog connection, so it is built in the thread that
                # runs the model call.
                with mock.patch.dict(os.environ, variables, clear=True):
                    lead = Lead(Config.from_env(), "note that the team ships on Fridays")
                with mock.patch.object(lead, "provider", provider):
                    try:
                        result.update(lead.execute())
                    finally:
                        lead.registry.close()
                        lead.catalog.close()

            thread = threading.Thread(target=run)
            thread.start()
            try:
                self.assertTrue(provider.started.wait(10))
                console = Console(root)
                deadline = time.monotonic() + 5
                body = ""
                while time.monotonic() < deadline:
                    body = console.page_live().body
                    if "In flight" in body:
                        break
                    time.sleep(0.05)
                self.assertIn("In flight", body)
                self.assertIn("plan", body)
                self.assertIn("note that the team ships on Fridays", body)
            finally:
                provider.release.set()
                thread.join(15)
            self.assertEqual(result.get("reply"), "Noted.")
            # Once the run is over the page has nothing in flight, and the exchange is there.
            self.assertNotIn("In flight", console.page_live().body)


if __name__ == "__main__":
    unittest.main()


class UnitCallTest(unittest.TestCase):
    """A unit cannot write the run's catalog, so it writes its call beside itself (#177)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.unit_dir = self.root / "runs" / "run-live-09" / "exec" / "unit-0001"
        self.unit_dir.mkdir(parents=True)
        self.call_file = self.unit_dir / "call.json"
        self._env = mock.patch.dict(os.environ, {"ORCH_UNIT_DIR": str(self.unit_dir)}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)

    def _worker(self, provider: object):
        from orchestra.agents.worker import Toolbox

        sandbox = mock.Mock()
        sandbox.wpath.return_value = self.unit_dir
        return Toolbox((), sandbox, provider, unit_id="unit-0001")

    def test_a_unit_call_is_readable_while_it_blocks_and_gone_when_it_answers(self) -> None:
        provider = _BlockingProvider("the answer")
        worker = self._worker(provider)
        thread = threading.Thread(target=lambda: worker.complete(tag="classify", system="s", user="read the module"))
        thread.start()
        try:
            self.assertTrue(provider.started.wait(10))
            record = json.loads(self.call_file.read_text())
            self.assertEqual(record["unit"], "unit-0001")
            self.assertEqual(record["kind"], "classify")
            self.assertEqual(record["prompt"], "read the module")
            self.assertNotIn("error", record)
        finally:
            provider.release.set()
            thread.join(10)
        self.assertFalse(self.call_file.exists())

    def test_a_unit_call_that_fails_keeps_what_it_was_asking_and_why(self) -> None:
        class _Broken:
            def complete(self, **_: object) -> object:
                raise RuntimeError("the endpoint closed the connection")

        worker = self._worker(_Broken())
        with self.assertRaises(RuntimeError):
            worker.complete(tag="classify", system="s", user="read the module")
        record = json.loads(self.call_file.read_text())
        self.assertEqual(record["error"], "the endpoint closed the connection")
        self.assertEqual(record["error_class"], "RuntimeError")
        self.assertEqual(record["prompt"], "read the module")

    def test_the_console_shows_the_unit_beside_the_lead(self) -> None:
        self.call_file.write_text(
            json.dumps(
                {
                    "unit": "unit-0001",
                    "actor": "worker:unit-0001",
                    "kind": "classify",
                    "model": "mock-worker",
                    "prompt": "read the module",
                    "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
            )
        )
        console = Console(self.root)
        body = console.page_live().body
        self.assertIn("In flight", body)
        self.assertIn("worker:unit-0001", body)
        self.assertIn("read the module", body)
