"""Every command the CLI accepts is in the table that says whose it is (#324).

`orchestra --help` lists 33 commands; `docs/operations.md` documented the handful a person
types and silently left the other twelve out, which reads like an oversight rather than a
category. A list that lives in two places drifts, so this test asks the CLI itself what it
accepts and then looks for each name in the document.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

DOC = Path("docs/operations.md")


def commands_the_cli_accepts() -> set[str]:
    env = {**os.environ, "PYTHONPATH": str(Path("src").resolve())}
    result = subprocess.run(
        [sys.executable, "-m", "orchestra", "--help"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    # The choices are listed once, indented, after "positional arguments:". Reading them from
    # the rendered help keeps the test on the same surface a person reads.
    section = result.stdout.split("positional arguments:", 1)[-1].split("\n\n", 1)[0]
    return set(re.findall(r"^\s{4}([a-z][a-z-]+)\s{2,}", section, re.M))


class DocumentedCommandsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.document = DOC.read_text(encoding="utf-8")
        self.accepted = commands_the_cli_accepts()

    def test_the_cli_accepts_something(self) -> None:
        # A parse that silently returned nothing would make the next test pass for the wrong
        # reason, which is the one failure mode this file cannot afford.
        self.assertGreater(len(self.accepted), 20)

    def test_every_command_is_in_the_document(self) -> None:
        missing = sorted(name for name in self.accepted if f"`orchestra {name}" not in self.document)
        self.assertEqual(missing, [], "commands the CLI accepts and the document never shows: " + ", ".join(missing))

    def test_the_document_does_not_name_a_command_the_cli_refuses(self) -> None:
        named = set(re.findall(r"`orchestra ([a-z][a-z-]+)", self.document))
        unknown = sorted(name for name in named if name not in self.accepted)
        self.assertEqual(unknown, [], "the document shows commands the CLI does not accept: " + ", ".join(unknown))
