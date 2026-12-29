"""Static audit rules R001-R006 and their verifier.

This module is intentionally self-contained (standard library only) so that it can
be copied verbatim into a generated skill and replayed on held-out cases.
"""

from __future__ import annotations

import ast
import json
import re
import sys
from dataclasses import dataclass, asdict
from typing import Any, Iterable

RULES: dict[str, dict[str, str]] = {
    "R001": {
        "title": "Bare except",
        "severity": "major",
        "detail": "an except clause without an exception type swallows everything",
    },
    "R002": {
        "title": "Mutable default argument",
        "severity": "major",
        "detail": "a list, dict or set literal as a default value is shared across calls",
    },
    "R003": {
        "title": "eval or exec on data",
        "severity": "blocking",
        "detail": "eval/exec turns data into code",
    },
    "R004": {
        "title": "print in a library module",
        "severity": "minor",
        "detail": "library code should return values or log, not write to stdout",
    },
    "R005": {
        "title": "Hardcoded credential",
        "severity": "blocking",
        "detail": "a credential-looking name is assigned a string literal",
    },
    "R006": {
        "title": "subprocess with shell=True",
        "severity": "blocking",
        "detail": "shell=True hands the command line to a shell",
    },
}

SEVERITIES = ("blocking", "major", "minor")
_SECRET_NAME = re.compile(r"(?i)(password|passwd|secret|token|api_?key|access_?key)")
_SHELL_CALLS = {"run", "call", "check_call", "check_output", "Popen"}


@dataclass(frozen=True)
class Finding:
    rule: str
    line: int
    severity: str
    evidence: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _severity(rule: str) -> str:
    return RULES[rule]["severity"]


def scan_source(source: str, *, filename: str = "<memory>") -> list[Finding]:
    """Return every R001-R006 hit in ``source``, ordered by line then rule."""
    lines = source.splitlines()
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError as exc:
        raise ValueError(f"{filename}: cannot parse: {exc}") from exc

    hits: list[tuple[str, int]] = []

    def evidence(line: int) -> str:
        return lines[line - 1].strip() if 0 < line <= len(lines) else ""

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            hits.append(("R001", node.lineno))

        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            defaults = list(node.args.defaults) + [d for d in node.args.kw_defaults if d is not None]
            for default in defaults:
                if isinstance(default, (ast.List, ast.Dict, ast.Set)):
                    hits.append(("R002", default.lineno))
                elif (
                    isinstance(default, ast.Call)
                    and isinstance(default.func, ast.Name)
                    and default.func.id in {"list", "dict", "set"}
                ):
                    hits.append(("R002", default.lineno))

        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in {"eval", "exec"}:
                hits.append(("R003", node.lineno))
            elif node.func.id == "print":
                hits.append(("R004", node.lineno))

        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and _SECRET_NAME.search(target.id):
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        if node.value.value.strip():
                            hits.append(("R005", node.lineno))
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if _SECRET_NAME.search(node.target.id) and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str) and node.value.value.strip():
                    hits.append(("R005", node.lineno))

        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in _SHELL_CALLS:
                for keyword in node.keywords:
                    if keyword.arg == "shell" and isinstance(keyword.value, ast.Constant):
                        if keyword.value.value is True:
                            hits.append(("R006", node.lineno))

    unique = sorted(set(hits), key=lambda item: (item[1], item[0]))
    return [
        Finding(rule=rule, line=line, severity=_severity(rule), evidence=evidence(line))
        for rule, line in unique
    ]


def verify_findings(source: str, payload: Any, *, filename: str = "<memory>") -> dict[str, Any]:
    """Recompute the ground truth and compare it with a worker's deliverable."""
    defects: list[dict[str, str]] = []
    expected = scan_source(source, filename=filename)
    expected_pairs = {(f.rule, f.line) for f in expected}

    findings = payload.get("findings") if isinstance(payload, dict) else None
    if not isinstance(findings, list):
        return {
            "passed": False,
            "total": len(expected_pairs),
            "passed_count": 0,
            "missing": sorted(expected_pairs),
            "extra": [],
            "bad_evidence": [],
            "defects": [
                {
                    "severity": "blocking",
                    "detail": "deliverable has no 'findings' array",
                    "fix": "write {\"findings\": [...]}",
                }
            ],
        }

    seen: set[tuple[str, int]] = set()
    bad_evidence: list[dict[str, Any]] = []
    invalid: list[str] = []
    lines = source.splitlines()

    for index, finding in enumerate(findings):
        if not isinstance(finding, dict):
            invalid.append(f"finding {index} is not an object")
            continue
        rule = finding.get("rule")
        line = finding.get("line")
        if rule not in RULES:
            invalid.append(f"finding {index} has unknown rule {rule!r}")
            continue
        if not isinstance(line, int) or not (1 <= line <= len(lines)):
            invalid.append(f"finding {index} has out-of-range line {line!r}")
            continue
        if finding.get("severity") not in SEVERITIES:
            invalid.append(f"finding {index} has invalid severity {finding.get('severity')!r}")
        if not str(finding.get("fix") or "").strip():
            invalid.append(f"finding {index} has no fix")
        seen.add((rule, line))
        expected_line = lines[line - 1].strip()
        if str(finding.get("evidence", "")).strip() != expected_line:
            bad_evidence.append(
                {"rule": rule, "line": line, "expected": expected_line, "got": finding.get("evidence")}
            )

    missing = sorted(expected_pairs - seen)
    extra = sorted(seen - expected_pairs)

    for rule, line in missing:
        defects.append(
            {
                "severity": "blocking",
                "detail": f"{rule} at line {line} was not reported",
                "fix": f"report {rule} for line {line}",
            }
        )
    for rule, line in extra:
        defects.append(
            {
                "severity": "blocking",
                "detail": f"{rule} at line {line} is not a real hit",
                "fix": f"remove {rule} for line {line}",
            }
        )
    for item in bad_evidence:
        defects.append(
            {
                "severity": "major",
                "detail": f"evidence for {item['rule']} at line {item['line']} does not match the source",
                "fix": "copy the exact source line, stripped",
            }
        )
    for message in invalid:
        defects.append({"severity": "major", "detail": message, "fix": "fix the finding shape"})

    total = len(expected_pairs)
    passed_count = total - len(missing) - len(extra)
    return {
        "passed": not defects,
        "total": total,
        "passed_count": max(0, passed_count),
        "missing": missing,
        "extra": extra,
        "bad_evidence": bad_evidence,
        "defects": defects,
    }


def verify_report(report_markdown: str, findings_by_module: dict[str, Any]) -> dict[str, Any]:
    """Check the synthesis deliverable against the per-module deliverables."""
    defects: list[dict[str, str]] = []
    text = report_markdown or ""
    totals = {"blocking": 0, "major": 0, "minor": 0}
    for module, payload in findings_by_module.items():
        if module not in text:
            defects.append(
                {
                    "severity": "blocking",
                    "detail": f"{module} is missing from the report",
                    "fix": f"add a section for {module}",
                }
            )
        for finding in (payload or {}).get("findings", []):
            severity = finding.get("severity")
            if severity in totals:
                totals[severity] += 1
    for severity, count in totals.items():
        marker = f"| {severity} | {count} |"
        if marker not in text:
            defects.append(
                {
                    "severity": "major",
                    "detail": f"severity total for {severity} should be {count}",
                    "fix": f"write the row '{marker}'",
                }
            )
    return {
        "passed": not defects,
        "total": 3 + len(findings_by_module),
        "passed_count": 3 + len(findings_by_module) - len(defects),
        "missing": [],
        "extra": [],
        "bad_evidence": [],
        "defects": defects,
    }


def scan_files(paths: Iterable[str]) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for path in paths:
        with open(path, "r", encoding="utf-8") as handle:
            source = handle.read()
        result[path] = [finding.as_dict() for finding in scan_source(source, filename=path)]
    return result


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: scan.py <file.py> [<file.py> ...]", file=sys.stderr)
        return 2
    payload = scan_files(argv)
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main(sys.argv[1:]))
