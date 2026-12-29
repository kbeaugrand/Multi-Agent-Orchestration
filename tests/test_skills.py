import inspect
import shutil
import tempfile
import unittest
from pathlib import Path

from orchestra.demo import audit
from orchestra.skills.store import SkillError, SkillStore
from orchestra.skills.validation import run_gate

REPO_ROOT = Path(__file__).resolve().parents[1]
CASES = REPO_ROOT / "data" / "evals" / "cases"

GOOD_SKILL = """---
name: repository-static-audit
description: Use when a Python module must be audited for rules R001-R006 and the result must list every defect with evidence.
---

# Repository static audit

## Procedure

1. Scan each module with the deterministic rule engine.
2. Classify every finding with a severity and a fix.
3. Write one JSON file per module and never edit the audited source.
"""  # noqa: E501


def scan_script(source: str) -> str:
    body = source.replace("from __future__ import annotations\n", "", 1)
    return body + '\n\nif __name__ == "__main__":\n    raise SystemExit(main(sys.argv[1:]))\n'


class SkillStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = SkillStore(Path(self._tmp.name) / "skills")

    def tearDown(self):
        self._tmp.cleanup()

    def test_good_skill_is_written(self):
        base = self.store.write("repository-static-audit", {"SKILL.md": GOOD_SKILL})
        self.assertTrue((base / "SKILL.md").is_file())

    def test_missing_front_matter_is_rejected(self):
        with self.assertRaises(SkillError):
            self.store.write("no-front-matter", {"SKILL.md": "# just a title\n" + "x" * 200})

    def test_description_must_be_a_trigger(self):
        broken = GOOD_SKILL.replace("Use when", "This skill is")
        with self.assertRaises(SkillError) as ctx:
            self.store.write("bad-description", {"SKILL.md": broken})
        self.assertIn("trigger", str(ctx.exception))

    def test_skill_name_must_be_slug(self):
        with self.assertRaises(SkillError):
            self.store.write("Not A Slug", {"SKILL.md": GOOD_SKILL})


class GateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.skill = self.root / "skill"
        (self.skill / "scripts").mkdir(parents=True)
        (self.skill / "scripts" / "scan.py").write_text(scan_script(inspect.getsource(audit)), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_gate_passes_on_a_faithful_skill(self):
        result = run_gate(self.skill, CASES)
        self.assertTrue(result.passed, result.reason)
        self.assertEqual(result.skill_pass_rate, 1.0)

    def test_gate_rejects_a_regression(self):
        script = self.skill / "scripts" / "scan.py"
        broken = script.read_text(encoding="utf-8").replace(
            'hits.append(("R006", node.lineno))', "pass  # rule removed by the mutation"
        )
        script.write_text(broken, encoding="utf-8")
        result = run_gate(self.skill, CASES)
        self.assertFalse(result.passed)
        self.assertTrue(result.regressions or result.skill_pass_rate < result.baseline_pass_rate)

    def test_gate_rejects_a_skill_without_script(self):
        shutil.rmtree(self.skill / "scripts")
        with self.assertRaises(FileNotFoundError):
            run_gate(self.skill, CASES)


if __name__ == "__main__":
    unittest.main()
