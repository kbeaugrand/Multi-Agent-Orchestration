"""A skill for any kind of run, and a report that says why there is none (#168).

The skill writer used to run only for audit plans, because only the audit scanner had
something the gate could run. Kevin's design: the lead proposes a skill for whatever kind of
work it just did, the runtime gates it, and a run that produces none says why instead of
showing a dash.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra.agents import skill_writer
from orchestra.observability import render_report
from orchestra.skills.store import SkillStore

GOOD = """---
name: weekly-inventory
description: Use when someone asks for a file inventory of a repository tree
task_kind: generic
---

# Weekly inventory

## Procedure

1. List the tree two levels deep before opening any file.
2. Group by extension and count, then name the outliers.

## Traps

- A symlinked directory appears twice; resolve before counting.

## Evidence

- run `run-0042`, units: inventory-1
"""


class _Provider:
    def __init__(self, text: str) -> None:
        self.text = text

    def complete(self, *, tag: str, system: str, user: str, model: str = "", metadata: object = None):  # noqa: ANN001, ARG002
        from types import SimpleNamespace

        return SimpleNamespace(text=self.text, model="mock-lead", tokens_in=3, tokens_out=4)


EVIDENCE = {"run_id": "run-0042", "units": ["inventory-1"], "task_kind": "generic"}


class ProposalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = SkillStore(self.root / "skills")
        self.addCleanup(self._tmp.cleanup)

    def test_a_good_proposal_is_written_and_passes_its_gate(self) -> None:
        record = skill_writer.propose(
            store=self.store, kind="generic", evidence=EVIDENCE, provider=_Provider(GOOD)
        )
        self.assertEqual(record["status"], "produced")
        self.assertEqual(record["name"], "weekly-inventory")
        self.assertTrue((self.root / "skills" / "weekly-inventory" / "SKILL.md").is_file())

    def test_a_proposal_without_a_procedure_is_rejected_with_its_reason(self) -> None:
        thin = GOOD.replace("## Procedure", "## Notes").replace("1. List", "* List").replace("2. Group", "* Group")
        record = skill_writer.propose(
            store=self.store, kind="generic", evidence=EVIDENCE, provider=_Provider(thin)
        )
        self.assertEqual(record["status"], "rejected")
        self.assertIn("procedure", record["reason"])
        self.assertFalse((self.root / "skills" / "weekly-inventory").exists())

    def test_a_proposal_that_names_no_run_is_rejected(self) -> None:
        record = skill_writer.propose(
            store=self.store,
            kind="generic",
            evidence={"run_id": "run-9999", "units": ["inventory-1"]},
            provider=_Provider(GOOD),
        )
        self.assertEqual(record["status"], "rejected")
        self.assertIn("run", record["reason"])

    def test_a_model_that_declines_says_why(self) -> None:
        record = skill_writer.propose(
            store=self.store,
            kind="generic",
            evidence=EVIDENCE,
            provider=_Provider(json.dumps({"skip": "the run repeated a script it already had"})),
        )
        self.assertEqual(record["status"], "none")
        self.assertIn("already had", record["reason"])


class ReportTest(unittest.TestCase):
    def _report(self, skill: dict) -> str:
        return render_report(
            run_id="run-0042",
            task="inventory",
            status="accepted",
            plan_markdown="",
            tasks=[],
            verdicts=[],
            metrics={},
            skill=skill,
        )

    def test_a_run_that_produced_no_skill_says_why(self) -> None:
        body = self._report({"status": "none", "reason": "no unit was accepted, so nothing proved a procedure"})
        self.assertIn("## Generated skill", body)
        self.assertIn("**none**", body)
        self.assertIn("no unit was accepted", body)

    def test_a_rejected_proposal_is_in_the_report_with_its_reason(self) -> None:
        body = self._report({"status": "rejected", "reason": "no ordered procedure", "name": "x"})
        self.assertIn("**rejected**", body)
        self.assertIn("no ordered procedure", body)

    def test_a_disabled_run_says_so(self) -> None:
        body = self._report({"status": "disabled", "reason": "skills are disabled (ORCH_GENERATE_SKILL)"})
        self.assertIn("**disabled**", body)


if __name__ == "__main__":
    unittest.main()
