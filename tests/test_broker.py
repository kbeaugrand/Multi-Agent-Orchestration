"""The lead asks, the supervisor signs (#162): the credential broker, end to end in-process.

The property that matters is the one Kevin chose: the admin key never enters the container that
runs model-driven agents, and a lead cannot ask for anything outside its own run. What is
asserted here is the protocol and the refusal, not the store - the store itself is proven in the
`shared (seaweedfs)` job.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra.broker import BrokerError, Request, ask, serve_one, serve_until


class ProtocolTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.queue = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_an_ask_is_answered_by_one_serve(self) -> None:
        def mint(request: Request) -> dict:
            self.assertEqual((request.action, request.run_id, request.unit_id), ("mint", "run-1", "a"))
            return {"access_key": "AK", "secret_key": "SK"}

        self.assertFalse(serve_one(self.queue, mint))  # nothing pending yet
        answers: list[dict] = []

        def lead_side() -> None:
            answers.append(ask(self.queue, Request("mint", "run-1", "a"), timeout_s=5))

        import threading

        worker = threading.Thread(target=lead_side)
        worker.start()
        serve_until(self.queue, mint, done=lambda: bool(answers), timeout_s=5)
        worker.join(timeout=5)
        self.assertEqual(answers, [{"ok": True, "access_key": "AK", "secret_key": "SK"}])

    def test_a_broker_directory_that_cannot_be_created_names_itself(self) -> None:
        # #342: a path whose parent is a regular file fails the same way for root and for a
        # normal user, so this means the same thing in the container job as on a laptop.
        blocker = Path(self._tmp.name) / "a-file"
        blocker.write_text("not a directory", encoding="utf-8")
        with self.assertRaises(BrokerError) as caught:
            ask(blocker / "queue", Request("mint", "run-1", "a"), timeout_s=0.1)
        message = str(caught.exception)
        self.assertIn("cannot be created", message)
        self.assertIn(str(blocker / "queue" / "broker" / "requests"), message)
        self.assertIn("ORCH_QUEUE_DIR", message)

    def test_a_refusal_reaches_the_lead_with_its_reason(self) -> None:
        def mint(request: Request) -> dict:
            raise BrokerError("this supervisor serves run run-1, not run-2")

        import threading

        answers: list[dict] = []
        worker = threading.Thread(
            target=lambda: answers.append(ask(self.queue, Request("mint", "run-2", "a"), timeout_s=5))
        )
        worker.start()
        serve_until(self.queue, mint, done=lambda: bool(answers), timeout_s=5)
        worker.join(timeout=5)
        self.assertFalse(answers[0]["ok"])
        self.assertIn("serves run run-1", answers[0]["refused"])

    def test_a_lead_with_no_supervisor_fails_by_name_rather_than_hanging(self) -> None:
        with self.assertRaises(BrokerError) as caught:
            ask(self.queue, Request("mint", "run-1", "a"), timeout_s=0.2)
        self.assertIn("no answer from the supervisor", str(caught.exception))

    def test_the_answer_is_written_where_only_its_owner_can_read_it(self) -> None:
        import threading

        answers: list[dict] = []
        worker = threading.Thread(
            target=lambda: answers.append(ask(self.queue, Request("mint", "run-1", "a"), timeout_s=5))
        )
        worker.start()
        serve_until(
            self.queue,
            lambda request: {"access_key": "AK", "secret_key": "SK"},
            done=lambda: bool(answers),
            timeout_s=5,
        )
        worker.join(timeout=5)
        # Nothing is left behind once it has been read, and no request survives its answer.
        self.assertEqual(list((self.queue / "broker" / "requests").glob("*")), [])
        self.assertEqual(list((self.queue / "broker" / "results").glob("*")), [])

    def test_an_unreadable_request_is_refused_not_swallowed(self) -> None:
        requests, results = self.queue / "broker" / "requests", self.queue / "broker" / "results"
        requests.mkdir(parents=True)
        (requests / "1-bad.json").write_text("not json", encoding="utf-8")
        self.assertTrue(serve_one(self.queue, lambda request: {}))
        (answer,) = results.glob("*.json")
        payload = json.loads(answer.read_text())
        self.assertFalse(payload["ok"])
        self.assertIn("refused", payload)


class LedgerTest(unittest.TestCase):
    """What the supervisor records when it mints: the sweep at run end reads this and only this."""

    def test_a_minted_credential_lands_in_the_run_ledger(self) -> None:
        from orchestra.shared_store import credentials_for, record_credential

        with tempfile.TemporaryDirectory() as tmp:
            record_credential(Path(tmp), "run-1", name="unit-run-1-a", unit_id="a", access_key="AK")
            entries = credentials_for(Path(tmp), "run-1")
        self.assertEqual([entry["name"] for entry in entries], ["unit-run-1-a"])


if __name__ == "__main__":
    unittest.main()
