"""`orchestra serve` is the door to Orchestra, without chat mode (#243).

The owner asked for exactly this: the CLI starts the server, says where the interface is, and
optionally opens the browser on it. A person who wants to look at their runs should not have to
attach to a conversation to get a page.
"""

from __future__ import annotations

import argparse
import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from orchestra import cli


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
        args = argparse.Namespace(host="127.0.0.1", port=8080, open=False)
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


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
