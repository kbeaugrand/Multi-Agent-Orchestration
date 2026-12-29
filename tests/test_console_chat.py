"""`orchestra chat`: find the session that is actually running.

`assistant` requires the run id, which means reading the workspace first. `chat`
looks for a live console socket itself, newest first, and skips the stale files that
a dead run leaves behind - a socket file outlives its process, so its presence proves
nothing.
"""

from __future__ import annotations

import io
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from orchestra import console_link
from orchestra.cli import _cmd_chat
from orchestra.console_link import ConsoleServer, discover, probe


class DiscoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _socket(self, run_id: str, age: float = 0.0) -> Path:
        path = self.workspace / "runs" / run_id / "console.sock"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        if age:
            stamp = time.time() - age
            os.utime(path, (stamp, stamp))
        return path

    def test_a_stale_socket_file_is_not_live(self) -> None:
        path = self._socket("run-stale")
        self.assertFalse(probe(path))

    def test_a_served_socket_is_live(self) -> None:
        path = self.workspace / "runs" / "run-live" / "console.sock"
        server = ConsoleServer(path, lambda message, session: None).open()
        try:
            self.assertTrue(probe(path))
        finally:
            server.close()

    def test_discovery_is_newest_first_and_marks_what_answers(self) -> None:
        old = self._socket("run-old", age=600)
        new = self._socket("run-new", age=1)
        with mock.patch.object(console_link, "probe", side_effect=lambda path: path == new):
            found = discover(self.workspace)
        self.assertEqual([item.run_id for item in found], ["run-new", "run-old"])
        self.assertTrue(found[0].live)
        self.assertFalse(found[1].live)
        self.assertEqual(found[1].path, old)

    def test_no_runs_directory_is_an_empty_list(self) -> None:
        self.assertEqual(discover(self.workspace), [])


class ChatCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(self.workspace / "data"),
                "ORCH_PROVIDER": "mock",
            },
        )
        self.env.start()
        (self.workspace / "data").mkdir()

    def tearDown(self) -> None:
        self.env.stop()
        self._tmp.cleanup()

    def _socket(self, run_id: str) -> Path:
        path = self.workspace / "runs" / run_id / "console.sock"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        return path

    def test_with_nothing_listening_it_says_what_to_start(self) -> None:
        self._socket("run-dead")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(
            console_link, "probe", return_value=False
        ):
            code = _cmd_chat(_args())
        self.assertEqual(code, 1)
        self.assertIn("no orchestrator is listening", err.getvalue())
        self.assertIn("stale file", err.getvalue())
        self.assertIn("ORCH_CONSOLE=1", err.getvalue())

    def test_list_shows_each_session_and_its_state(self) -> None:
        self._socket("run-a")
        self._socket("run-b")
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(
            console_link, "probe", side_effect=lambda path: path.parent.name == "run-a"
        ):
            code = _cmd_chat(_args(list_only=True))
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("run-a\tlive ", text)
        self.assertIn("run-b\tstale", text)

    def test_it_attaches_to_the_live_one_and_reports_the_run(self) -> None:
        self._socket("run-stale")
        self._socket("run-live")
        fake = mock.MagicMock()
        fake.connect.return_value = fake
        fake.receive.return_value = None  # the orchestrator closed the link
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(
            console_link, "probe", side_effect=lambda path: path.parent.name == "run-live"
        ), mock.patch.object(console_link, "ConsoleClient", return_value=fake):
            code = _cmd_chat(_args())
        self.assertEqual(code, 0)
        self.assertIn("attached to run-live", out.getvalue())
        fake.connect.assert_called_once()

    def test_run_still_wins_when_it_is_given(self) -> None:
        path = self._socket("run-chosen")
        with mock.patch.object(console_link, "probe", return_value=True), mock.patch(
            "orchestra.cli._cmd_assistant", return_value=7
        ) as assistant:
            code = _cmd_chat(_args(run="run-chosen"))
        self.assertEqual(code, 7)
        assistant.assert_called_once()
        self.assertEqual(assistant.call_args.args[0].run, "run-chosen")
        self.assertTrue(path.exists())


def _args(**kwargs: object) -> object:
    list_only = bool(kwargs.pop("list_only", False))
    defaults: dict[str, object] = {"run": "", "socket": "", "list": list_only}
    defaults.update(kwargs)
    return type("Args", (), defaults)()


if __name__ == "__main__":
    unittest.main()
