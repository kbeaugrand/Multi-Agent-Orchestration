"""Every `make` target the documents name is a target the Makefile has (#326).

The Commands table promised `make isolation`, `make netcheck` and `make docker-export`.
None of the three exists: the commands behind them do, and the Makefile's own `help` prints
them as commands, under the line that says everything else is a command rather than a
target. A person following the table top to bottom hit three failures in a row.

The document is what this test reads, so a target renamed in the Makefile without the
documents following fails here too.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

#: `name:` at the start of a line, with no indentation, and not a variable assignment.
TARGET = re.compile(r"^([a-zA-Z][a-zA-Z0-9_-]*):(?!=)", re.M)

#: `make <name>` inside backticks, or at the start of a line in a shell block.
NAMED = re.compile(r"`make ([a-z][a-z0-9-]+)|^\s*make ([a-z][a-z0-9-]+)", re.M)


def makefile_targets() -> set[str]:
    text = Path("Makefile").read_text(encoding="utf-8")
    return set(TARGET.findall(text))


def documented_targets() -> dict[str, str]:
    """Every `make <target>` the documents show, with the file it came from."""
    found: dict[str, str] = {}
    paths = [Path("README.md"), *sorted(Path("docs").glob("*.md"))]
    for path in paths:
        for match in NAMED.finditer(path.read_text(encoding="utf-8")):
            name = match.group(1) or match.group(2)
            found.setdefault(name, str(path))
    return found


class DocumentedMakeTargetsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.targets = makefile_targets()
        self.documented = documented_targets()

    def test_the_makefile_has_targets(self) -> None:
        # A parse that found nothing would make the next test pass for the wrong reason.
        self.assertGreater(len(self.targets), 5)

    def test_every_documented_target_exists(self) -> None:
        missing = {
            name: where for name, where in self.documented.items() if name not in self.targets
        }
        self.assertEqual(
            missing,
            {},
            "documents name make targets the Makefile does not have: "
            + ", ".join(f"make {name} ({where})" for name, where in sorted(missing.items())),
        )

    def test_the_help_lists_the_targets_that_exist(self) -> None:
        # `make help` is what a person reads first when they do not know the targets.
        text = Path("Makefile").read_text(encoding="utf-8")
        help_block = text.split("help:", 1)[-1].split("\n\n", 1)[0]
        listed = set(re.findall(r"make ([a-z][a-z0-9-]+)", help_block))
        unknown = sorted(name for name in listed if name not in self.targets)
        self.assertEqual(unknown, [], "the help text names targets that do not exist: " + ", ".join(unknown))
