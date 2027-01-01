"""Where the run is, in words: the cadence, the floor, and what a failure costs (#259).

The rules are three, and each has a test that would fail if the rule were dropped: a critical
step is worth a line, a budget decides the rest, and a floor keeps a fast run from narrating
itself. The last test is the one that matters most: a status that cannot be written is not a
reason for a run to die.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra.agents.lead import Lead
from orchestra.console_link import render
from orchestra.registry import Registry
from orchestra.status import FLOOR_S, StatusLine, user_prompt


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class CadenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock()
        self.emitted: list[dict] = []
        self.asked: list[str] = []

    def line(self, every_s: float = 60.0) -> StatusLine:
        def generate(step: str, context: dict) -> str:
            self.asked.append(step)
            return f"working on {step}"

        return StatusLine(generate=generate, emit=self.emitted.append, every_s=every_s, clock=self.clock)

    def test_a_critical_step_is_worth_a_line(self) -> None:
        line = self.line()
        self.assertEqual(line.maybe("the plan is ready", critical=True), "working on the plan is ready")
        self.assertEqual(self.emitted[0]["type"], "status")
        self.assertEqual(self.emitted[0]["text"], "working on the plan is ready")

    def test_nothing_is_said_twice_inside_the_floor(self) -> None:
        line = self.line()
        line.maybe("start", critical=True)
        self.clock.now += FLOOR_S - 1
        self.assertEqual(line.maybe("a unit failed", critical=True), "")
        self.clock.now += 1
        self.assertNotEqual(line.maybe("a unit failed", critical=True), "")

    def test_the_budget_decides_when_nothing_critical_happened(self) -> None:
        line = self.line(every_s=60)
        line.maybe("start", critical=True)
        self.clock.now += 30
        self.assertEqual(line.maybe("waiting"), "")  # inside the budget
        self.clock.now += 31
        self.assertEqual(line.maybe("waiting"), "working on waiting")

    def test_zero_turns_the_status_off(self) -> None:
        line = self.line(every_s=0)
        self.clock.now += 10_000
        self.assertEqual(line.maybe("the plan is ready", critical=True), "")
        self.assertEqual(self.emitted, [])

    def test_a_failure_is_recorded_and_not_raised(self) -> None:
        def broken(step: str, context: dict) -> str:
            raise RuntimeError("the model is down")

        line = StatusLine(generate=broken, emit=self.emitted.append, every_s=60, clock=self.clock)
        self.assertEqual(line.maybe("the plan is ready", critical=True), "")
        self.assertEqual(self.emitted[0]["type"], "status_missing")
        self.assertIn("the model is down", self.emitted[0]["error"])

    def test_an_empty_answer_is_an_absence_not_a_status(self) -> None:
        line = StatusLine(generate=lambda step, context: "   ", emit=self.emitted.append, clock=self.clock)
        self.assertEqual(line.maybe("start", critical=True), "")
        self.assertEqual(self.emitted[0]["type"], "status_missing")

    def test_what_happened_since_the_last_line_goes_into_the_prompt(self) -> None:
        seen: list[dict] = []

        def generate(step: str, context: dict) -> str:
            seen.append(context)
            return "ok"

        line = StatusLine(generate=generate, emit=self.emitted.append, every_s=60, clock=self.clock)
        line.note("a unit was accepted")
        line.maybe("start", critical=True)
        self.assertEqual(seen[0]["events"], ["a unit was accepted"])
        self.clock.now += 61
        line.maybe("later")
        self.assertEqual(seen[1]["events"], [])  # the last line consumed them


class PromptTest(unittest.TestCase):
    def test_the_prompt_carries_the_request_the_moment_and_the_events(self) -> None:
        text = user_prompt("audit the modules", "a wave of units is done", ["a unit was accepted"])
        self.assertIn("audit the modules", text)
        self.assertIn("a wave of units is done", text)
        self.assertIn("- a unit was accepted", text)


class ConsoleTest(unittest.TestCase):
    def test_a_status_reads_as_a_line_the_person_can_scan(self) -> None:
        self.assertEqual(render({"type": "status", "text": "deux unités sur trois"}), "· deux unités sur trois")


class _Failing:
    """A provider whose status call fails and whose other calls are never reached."""

    name = "failing"

    def complete(self, **request: object):  # noqa: ANN201
        raise RuntimeError("no model for this tag")


class LeadTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.registry = Registry(root / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.registry = self.registry
        self.lead.provider = _Failing()
        self.lead.task = "audit the modules"
        self.lead.console = None
        config = type("C", (), {"status_every_s": 60.0, "model_status": "cheap-model",
                                "model_worker": "worker"})()
        self.lead.config = config

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def test_a_failing_status_call_leaves_the_run_alone_and_is_recorded(self) -> None:
        self.assertEqual(self.lead._status("the plan is ready", critical=True), "")  # noqa: SLF001
        rows = self.registry._conn.execute(  # noqa: SLF001 - reading the log is the assertion
            "SELECT payload FROM events WHERE kind = 'status_missing'"
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("no model for this tag", json.loads(rows[0]["payload"])["error"])


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
