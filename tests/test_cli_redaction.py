import unittest

from orchestra.cli import _redact_argv


class RedactTest(unittest.TestCase):
    def test_a_flag_and_its_value_are_masked(self) -> None:
        self.assertEqual(
            _redact_argv(["--token", "abc123", "--port", "8080"]),
            ["--token", "***", "--port", "8080"],
        )

    def test_a_joined_value_is_masked(self) -> None:
        self.assertEqual(
            _redact_argv(["API_KEY=abc123", "--verbose"]), ["API_KEY=***", "--verbose"]
        )

    def test_an_ordinary_argument_is_untouched(self) -> None:
        args = ["/app/server.py", "--root", "/data", "echo"]
        self.assertEqual(_redact_argv(args), args)

    def test_a_dangling_flag_at_the_end_does_not_invent_a_value(self) -> None:
        self.assertEqual(_redact_argv(["--token"]), ["--token"])
