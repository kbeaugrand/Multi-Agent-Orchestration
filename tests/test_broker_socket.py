"""The trigger asks the supervisor for a unit's credential, over a socket (#416).

The point of the socket is that nothing secret is written down: the supervisor mints with the
store's admin key, the trigger receives the unit's environment in memory, and the `docker run`
that follows carries it. A refusal names what failed - a wrong want, another run, a store that
said no - because a unit that cannot start should say which one it was.
"""

from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from orchestra import broker
from orchestra.broker import BrokerError, Request, ask_socket, socket_path


class FakeMinter:
    """Stands in for the supervisor's own minting function: it never sees the admin key."""

    def __init__(self, *, answer: dict | None = None, refuse: str = "") -> None:
        self.answer = answer if answer is not None else {
            "access_key": "AKIA-fake-access",
            "secret_key": "fake-secret",
        }
        self.refuse = refuse
        self.seen: list[Request] = []

    def __call__(self, request: Request) -> dict:
        self.seen.append(request)
        if self.refuse:
            raise BrokerError(self.refuse)
        return self.answer


class SocketTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        self.stop = threading.Event()

    def serve(self, minter: FakeMinter) -> threading.Thread:
        thread = threading.Thread(
            target=broker.serve_socket, args=(self.queue, minter), kwargs={"stop": self.stop},
            daemon=True,
        )
        thread.start()
        path = socket_path(self.queue)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not path.exists():
            time.sleep(0.01)
        return thread

    def tearDown(self) -> None:
        self.stop.set()

    def test_a_unit_gets_its_credential_as_an_environment(self) -> None:
        minter = FakeMinter()
        self.serve(minter)
        env = ask_socket(self.queue, run_id="run-1", unit_id="u1", timeout=5)
        self.assertEqual(env, {broker._ENV_NAMES["access"]: "AKIA-fake-access",
                               broker._ENV_NAMES["secret"]: "fake-secret"})
        self.assertEqual([request.unit_id for request in minter.seen], ["u1"])
        self.assertEqual(minter.seen[0].action, "mint")

    def test_the_socket_is_readable_and_writable_by_its_group_only(self) -> None:
        self.serve(FakeMinter())
        mode = socket_path(self.queue).stat().st_mode & 0o777
        self.assertEqual(mode, 0o660)

    def test_a_refusal_comes_back_with_the_broker_s_words(self) -> None:
        self.serve(FakeMinter(refuse="this supervisor serves run run-2, not run-1"))
        with self.assertRaises(BrokerError) as caught:
            ask_socket(self.queue, run_id="run-1", unit_id="u1", timeout=5)
        self.assertIn("run-2", str(caught.exception))

    def test_no_broker_says_so_and_names_the_socket(self) -> None:
        with self.assertRaises(BrokerError) as caught:
            ask_socket(self.queue, run_id="run-1", unit_id="u1", timeout=2)
        message = str(caught.exception)
        self.assertIn("no credential broker is listening", message)
        self.assertIn(str(socket_path(self.queue)), message)

    def test_an_unknown_want_is_refused_by_name(self) -> None:
        self.serve(FakeMinter())
        answer = broker.answer_for({"want": "shell", "run_id": "run-1", "unit_id": "u1"},
                                   FakeMinter())
        self.assertFalse(answer["ok"])
        self.assertIn("shell", answer["refused"])

    def test_a_mint_that_returns_nothing_usable_is_not_a_credential(self) -> None:
        answer = broker.answer_for({"want": "store", "run_id": "run-1", "unit_id": "u1"},
                                   FakeMinter(answer={"access_key": "", "secret_key": ""}))
        self.assertFalse(answer["ok"])
        self.assertIn("no usable credential", answer["refused"])

    def test_a_request_that_is_not_json_is_refused_rather_than_answered_empty(self) -> None:
        with self.assertRaises(BrokerError) as caught:
            broker._parse(b"{not json")
        self.assertIn("not JSON", str(caught.exception))

    def test_a_silent_broker_times_out_with_a_sentence(self) -> None:
        # A socket that accepts and never answers: the trigger must not hang on it.
        path = socket_path(self.queue)
        path.parent.mkdir(parents=True, exist_ok=True)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        server.listen(1)
        self.addCleanup(server.close)
        self.addCleanup(lambda: path.unlink(missing_ok=True))

        def accept_and_wait() -> None:
            connection, _ = server.accept()
            time.sleep(3)
            connection.close()

        threading.Thread(target=accept_and_wait, daemon=True).start()
        started = time.monotonic()
        with self.assertRaises(BrokerError) as caught:
            ask_socket(self.queue, run_id="run-1", unit_id="u1", timeout=0.5)
        self.assertIn("did not answer", str(caught.exception))
        self.assertLess(time.monotonic() - started, 3)

    def test_the_socket_is_removed_when_the_broker_stops(self) -> None:
        thread = self.serve(FakeMinter())
        self.assertTrue(socket_path(self.queue).exists())
        self.stop.set()
        thread.join(timeout=5)
        self.assertFalse(socket_path(self.queue).exists())


class ProtocolLineTests(unittest.TestCase):
    """What a launcher receives, exactly: the environment, and nothing else."""

    def test_the_answer_carries_only_the_two_names_the_launcher_passes(self) -> None:
        answer = broker.answer_for(
            {"want": "store", "run_id": "run-1", "unit_id": "u1"},
            FakeMinter(),
        )
        self.assertEqual(sorted(answer["env"]), sorted(broker._ENV_NAMES.values()))
        self.assertEqual(json.loads(json.dumps(answer))["ok"], True)

    def test_the_inputs_a_unit_asked_for_reach_the_grant(self) -> None:
        minter = FakeMinter()
        broker.answer_for(
            {"want": "store", "run_id": "run-1", "unit_id": "u1", "inputs": ["inputs/a.txt"]},
            minter,
        )
        self.assertEqual(minter.seen[0].inputs, ("inputs/a.txt",))


if __name__ == "__main__":
    unittest.main()
