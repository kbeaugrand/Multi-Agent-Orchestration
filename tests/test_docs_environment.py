"""Every setting the code reads is in the table a person reads (#322).

The README points at `docs/operations.md` as the full table. It was not: the code read
124 `ORCH_*` variables and the table named 62, so half of a deployment's knobs were
invisible. A list like that drifts the moment somebody adds a setting and does not think
about the document, so this test reads the source and the document instead of restating
either: a setting the code reads and the table does not mention fails here, in the same
run that would otherwise pass.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

#: `ORCH_S3_` and friends are prefixes the code builds a name from, not settings.
NAME = re.compile(r"\bORCH_[A-Z0-9_]+\b")


def settings_read(source: Path) -> set[str]:
    found: set[str] = set()
    for path in sorted(source.rglob("*.py")):
        found.update(NAME.findall(path.read_text(encoding="utf-8")))
    return {name for name in found if not name.endswith("_")}


class DocumentedSettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.documented = set(NAME.findall(Path("docs/operations.md").read_text(encoding="utf-8")))

    def test_every_setting_the_code_reads_is_in_the_table(self) -> None:
        missing = sorted(settings_read(Path("src/orchestra")) - self.documented)
        self.assertEqual(
            missing,
            [],
            "settings the code reads that docs/operations.md never mentions: " + ", ".join(missing),
        )

    def test_the_table_does_not_name_a_setting_that_does_not_exist(self) -> None:
        # The other direction, which is the one that makes a document a liability: a name in
        # the table that nothing reads sends a person to set something that does nothing.
        # Compose and the deployment scripts read some of them, so they count as read.
        read = settings_read(Path("src/orchestra"))
        for extra in ("compose.yaml", ".env.example"):
            path = Path(extra)
            if path.exists():
                read |= set(NAME.findall(path.read_text(encoding="utf-8")))
        unknown = sorted(
            name
            for name in self.documented - read
            if not name.endswith("_") and not name.startswith("ORCH_S3_")
        )
        self.assertEqual(unknown, [], "the table names settings nothing reads: " + ", ".join(unknown))
