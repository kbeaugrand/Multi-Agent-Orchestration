import unittest

from orchestra.demo.audit import RULES, scan_source, verify_findings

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


if __name__ == "__main__":
    unittest.main()
