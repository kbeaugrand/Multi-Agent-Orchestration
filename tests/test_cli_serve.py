"""`orchestra serve` is the door to Orchestra, without chat mode (#243).

The owner asked for exactly this: the CLI starts the server, says where the interface is, and
optionally opens the browser on it. A person who wants to look at their runs should not have to
attach to a conversation to get a page.
"""

from __future__ import annotations

import argparse
import io
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from orchestra import cli
from orchestra.catalog import open_catalog


class ServeTest(unittest.TestCase):
    def setUp(self) -> None:
        # The server is not what this test is about: it must start, say where it is, and stop.
        self.server = mock.Mock()
        self.server.server_port = 8123
        self.server.serve_forever.side_effect = KeyboardInterrupt
        self.serve = mock.patch("orchestra.web.serve", return_value=self.server)
        self.serve.start()
        self.addCleanup(self.serve.stop)

    def _run(self, **kwargs: object) -> str:
        args = argparse.Namespace(host="127.0.0.1", port=8080, open=False, workspace="")
        for key, value in kwargs.items():
            setattr(args, key, value)
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli._cmd_serve(args)
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_it_says_where_the_interface_is(self) -> None:
        printed = self._run()
        self.assertIn("Orchestra on http://127.0.0.1:8123", printed)
        self.server.serve_forever.assert_called_once()
        self.server.server_close.assert_called_once()

    def test_open_hands_the_url_to_the_browser_once(self) -> None:
        with mock.patch("orchestra.cli._open_in_browser", return_value=True) as opened:
            printed = self._run(open=True)
        opened.assert_called_once_with("http://127.0.0.1:8123")
        self.assertIn("opened http://127.0.0.1:8123", printed)

    def test_no_browser_is_not_an_error(self) -> None:
        with mock.patch("orchestra.cli._open_in_browser", return_value=False):
            printed = self._run(open=True)
        self.assertIn("no browser could be opened here", printed)
        self.assertIn("http://127.0.0.1:8123", printed)
        # The server still ran: a browser that cannot start does not stop the interface.
        self.server.serve_forever.assert_called_once()

    def test_without_open_no_browser_is_touched(self) -> None:
        with mock.patch("orchestra.cli._open_in_browser") as opened:
            self._run()
        opened.assert_not_called()

    def test_a_browser_that_raises_is_a_false_not_a_crash(self) -> None:
        with mock.patch("webbrowser.open_new_tab", side_effect=RuntimeError("no display")):
            self.assertFalse(cli._open_in_browser("http://127.0.0.1:8123"))


class ServeShowsWhatTest(unittest.TestCase):
    """The console names the directory it reads, and where the runs are when it reads nothing.

    `orchestra serve` defaults to the containers' `/workspace`. On a host that directory is not
    where the runs are - the stack keeps its own in a docker volume and serves its own console -
    so a page of zeroes looked like a broken command rather than an empty workspace (#275).
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir()
        self.server = mock.Mock()
        self.server.server_port = 8123
        self.server.serve_forever.side_effect = KeyboardInterrupt
        patcher = mock.patch("orchestra.web.serve", return_value=self.server)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, **kwargs: object) -> str:
        args = argparse.Namespace(host="127.0.0.1", port=8080, open=False, workspace="")
        for key, value in kwargs.items():
            setattr(args, key, value)
        out = io.StringIO()
        with redirect_stdout(out):
            cli._cmd_serve(args)
        return out.getvalue()

    def test_it_names_the_workspace_it_reads(self) -> None:
        printed = self._run(workspace=str(self.workspace))
        self.assertIn(f"showing {self.workspace.resolve()}", printed)

    def test_a_workspace_with_a_catalogue_is_not_explained_away(self) -> None:
        writer = open_catalog(self.workspace)
        writer.append(session_id="run-1", actor="lead", kind="session_started", model="m")
        writer.close()
        printed = self._run(workspace=str(self.workspace))
        self.assertNotIn("no catalogue", printed)
        self.assertNotIn("make docker-up", printed)

    def test_an_empty_default_workspace_points_at_the_stack(self) -> None:
        # No --workspace and no ORCH_WORKSPACE: the person is looking at the default, which is
        # the containers' path, and the runs are in the stack.
        config = mock.Mock(workspace=self.workspace)
        env = mock.patch.dict(os.environ, {"ORCH_WORKSPACE": ""})
        with mock.patch("orchestra.cli.Config.from_env", return_value=config), env:
            printed = self._run()
        self.assertIn("no catalogue there yet", printed)
        self.assertIn("make docker-up", printed)
        self.assertIn("the same port", printed)

    def test_a_workspace_the_person_chose_is_not_second_guessed(self) -> None:
        printed = self._run(workspace=str(self.workspace))
        self.assertIn("no catalogue there yet", printed)
        self.assertNotIn("make docker-up", printed)

    def test_a_workspace_that_does_not_exist_says_so(self) -> None:
        printed = self._run(workspace=str(Path(self._tmp.name) / "nowhere"))
        self.assertIn("does not exist yet", printed)
        self.assertIn("--workspace", printed)


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
