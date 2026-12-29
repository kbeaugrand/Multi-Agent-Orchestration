"""The acceptance gate for a generated skill.

Writing a skill is not the same as having one. The gate replays held-out cases
against the skill's own script and refuses the skill if it is worse than the
baseline or if a case that used to pass now fails (regression budget).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..demo.audit import scan_source


@dataclass
class GateResult:
    passed: bool
    skill_pass_rate: float
    baseline_pass_rate: float
    cases: list[dict[str, Any]] = field(default_factory=list)
    regressions: list[str] = field(default_factory=list)
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "skill_pass_rate": round(self.skill_pass_rate, 3),
            "baseline_pass_rate": round(self.baseline_pass_rate, 3),
            "cases": self.cases,
            "regressions": self.regressions,
            "reason": self.reason,
        }


def _load_scan(skill_dir: Path) -> Callable[[str], list[tuple[str, int]]]:
    script = skill_dir / "scripts" / "scan.py"
    if not script.is_file():
        raise FileNotFoundError(f"skill has no scripts/scan.py: {skill_dir}")
    spec = importlib.util.spec_from_file_location(f"skill_scan_{abs(hash(script))}", script)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load {script}")
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True  # never leave a __pycache__ inside the skill folder
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    if not hasattr(module, "scan_source"):
        raise AttributeError("skill script must expose scan_source(source, filename=...)")

    def scan(source: str) -> list[tuple[str, int]]:
        return [(finding.rule, finding.line) for finding in module.scan_source(source)]

    return scan


def _cases(cases_dir: Path) -> list[dict[str, Any]]:
    cases = []
    for path in sorted(Path(cases_dir).glob("*.json")):
        cases.append(json.loads(path.read_text(encoding="utf-8")))
    return cases


def run_gate(skill_dir: Path, cases_dir: Path) -> GateResult:
    cases = _cases(cases_dir)
    if not cases:
        return GateResult(False, 0.0, 0.0, reason="no held-out case found")

    skill_scan = _load_scan(skill_dir)

    skill_passes = 0
    baseline_passes = 0
    regressions: list[str] = []
    details: list[dict[str, Any]] = []
    for case in cases:
        expected = {tuple(item) for item in case["expected"]}
        got = set(skill_scan(case["source"]))
        baseline = {(f.rule, f.line) for f in scan_source(case["source"])}
        ok = got == expected
        baseline_ok = baseline == expected
        skill_passes += 1 if ok else 0
        baseline_passes += 1 if baseline_ok else 0
        if baseline_ok and not ok:
            regressions.append(case["name"])
        details.append(
            {
                "name": case["name"],
                "passed": ok,
                "expected": sorted(expected),
                "got": sorted(got),
            }
        )

    rate = skill_passes / len(cases)
    baseline_rate = baseline_passes / len(cases)
    if regressions:
        return GateResult(False, rate, baseline_rate, details, regressions, f"regression on {', '.join(regressions)}")
    if rate < baseline_rate:
        return GateResult(False, rate, baseline_rate, details, [], "skill is worse than the baseline")
    if rate < 1.0:
        return GateResult(False, rate, baseline_rate, details, [], "skill does not pass every held-out case")
    return GateResult(True, rate, baseline_rate, details, [], "all held-out cases pass, no regression")
