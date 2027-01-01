"""The exit codes the supervisor sets are a contract, and the document lists them (#328).

A caller - a CI job, a `make` target, a scheduler - reads the exit code, not the report. The
code is defined once, in `src/orchestra/supervisor.py`, and documented once, in
`docs/operations.md`; this test keeps the two in step in both directions, because a table that
drifts from the constants is worse than no table: a caller acts on it.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

DEFINITION = re.compile(r"^EXIT_([A-Z_]+)\s*=\s*(\d+)\s*$", re.M)
DOC = Path("docs/operations.md")


def defined_codes() -> dict[str, str]:
    text = Path("src/orchestra/supervisor.py").read_text(encoding="utf-8")
    return {f"EXIT_{name}": number for name, number in DEFINITION.findall(text)}


class DocumentedExitCodesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.codes = defined_codes()
        self.document = DOC.read_text(encoding="utf-8")

    def test_the_supervisor_defines_the_four_codes(self) -> None:
        # A parse that found nothing would let the next test pass for the wrong reason.
        self.assertGreaterEqual(len(self.codes), 4)

    def test_every_defined_code_is_in_the_table(self) -> None:
        for name, number in sorted(self.codes.items()):
            with self.subTest(code=name):
                row = next(
                    (line for line in self.document.splitlines() if f"`{name}`" in line), ""
                )
                self.assertTrue(row, f"{name} is defined in the code and absent from {DOC}")
                self.assertIn(
                    f"`{number}`",
                    row,
                    f"{name} is {number} in the code and the document says something else",
                )

    def test_the_table_names_no_code_the_code_does_not_define(self) -> None:
        named = set(re.findall(r"`(EXIT_[A-Z_]+)`", self.document))
        unknown = sorted(named - set(self.codes))
        self.assertEqual(unknown, [], "the document names exit codes nothing defines: " + ", ".join(unknown))
