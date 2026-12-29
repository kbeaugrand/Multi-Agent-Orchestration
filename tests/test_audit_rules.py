import unittest
from pathlib import Path

from orchestra.agents.worker import Toolbox, _merge
from orchestra.demo.audit import RULES, scan_source, verify_findings
from orchestra.providers.base import Completion
from orchestra.sandbox import Sandbox

SNIPPET = """\
import subprocess


def f(path, cache={}):
    token = "abc123"
    try:
        return eval(path)
    except:
        return subprocess.run(path, shell=True)


def g(x):
    print(x)
"""


class AuditRuleTests(unittest.TestCase):
    def test_every_rule_fires_on_the_snippet(self):
        found = {(f.rule, f.line) for f in scan_source(SNIPPET)}
        self.assertEqual(found, {("R002", 4), ("R005", 5), ("R003", 7), ("R001", 8), ("R006", 9), ("R004", 13)})

    def test_clean_module_has_no_finding(self):
        self.assertEqual(scan_source("def add(a, b):\n    return a + b\n"), [])

    def test_severities_come_from_the_rule_table(self):
        findings = {f.rule: f.severity for f in scan_source(SNIPPET)}
        for rule, severity in findings.items():
            self.assertEqual(severity, RULES[rule]["severity"])

    def test_verifier_accepts_a_faithful_deliverable(self):
        findings = [{**f.as_dict(), "rationale": "why it matters", "fix": "what to do"} for f in scan_source(SNIPPET)]
        result = verify_findings(SNIPPET, {"findings": findings})
        self.assertTrue(result["passed"], result["defects"])

    def test_verifier_requires_a_fix_per_finding(self):
        findings = [f.as_dict() for f in scan_source(SNIPPET)]
        result = verify_findings(SNIPPET, {"findings": findings})
        self.assertFalse(result["passed"])
        self.assertTrue(any("no fix" in defect["detail"] for defect in result["defects"]))

    def test_verifier_catches_a_missing_finding(self):
        findings = [f.as_dict() for f in scan_source(SNIPPET)][:-1]
        result = verify_findings(SNIPPET, {"findings": findings})
        self.assertFalse(result["passed"])
        self.assertEqual(len(result["missing"]), 1)

    def test_verifier_catches_an_invented_finding(self):
        findings = [f.as_dict() for f in scan_source(SNIPPET)]
        findings.append({"rule": "R001", "line": 2, "severity": "major", "evidence": "import subprocess", "fix": "x"})
        result = verify_findings(SNIPPET, {"findings": findings})
        self.assertFalse(result["passed"])
        self.assertEqual(result["extra"], [("R001", 2)])

    def test_verifier_catches_wrong_evidence(self):
        findings = [f.as_dict() for f in scan_source(SNIPPET)]
        findings[0]["evidence"] = "something else"
        result = verify_findings(SNIPPET, {"findings": findings})
        self.assertFalse(result["passed"])
        self.assertTrue(result["bad_evidence"])


class _Reply:
    def __init__(self, text):
        self.text = text

    def complete(self, **_):
        return Completion(text=self.text, model="scripted", tokens_in=1, tokens_out=1)


class ClassificationTests(unittest.TestCase):
    """A real model formats its judgement loosely; the deliverable must still verify."""

    def _classified(self, reply):
        detections = [f.as_dict() for f in scan_source(SNIPPET)]
        toolbox = Toolbox(("audit.classify",), Sandbox(Path("."), Path("."), 1024), _Reply(reply))
        findings = _merge(detections, toolbox.call("audit.classify", findings=detections))
        self.assertTrue(verify_findings(SNIPPET, {"findings": findings})["passed"])
        return {f["rule"]: f for f in findings}

    def test_a_loose_json_judgement_is_normalised(self):
        reply = (
            '```json\n{"findings": [\n'
            '{"rule": "r002", "line": "4", "severity": "**Major**", "rationale": "shared", "fix": "use None"},\n'
            '{"rule": "R005", "line": 5, "severity": "critical", "rationale": "", "fix": " "}]}\n```'
        )
        found = self._classified(reply)
        self.assertEqual((found["R002"]["severity"], found["R002"]["fix"]), ("major", "use None"))
        self.assertEqual(found["R005"]["severity"], RULES["R005"]["severity"])
        self.assertEqual(found["R005"]["fix"], "Review manually.")

    def test_a_reply_that_is_not_json_keeps_the_detector_values(self):
        found = self._classified("| Rule | Line | Severity |\n|---|---|---|\n| R002 | 4 | Major |")
        self.assertEqual(found["R002"]["rationale"], RULES["R002"]["detail"])


if __name__ == "__main__":
    unittest.main()
