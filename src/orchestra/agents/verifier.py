"""Verifier agent: fresh context, deterministic checks first, then judgement.

Run as ``python -m orchestra.agents.verifier --contract <file> --attempt N --verdict <file>``.
It receives the deliverable and the acceptance criteria - never the worker's
reasoning - and it cannot rewrite the deliverable.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ..config import Config
from ..contracts import TaskContract
from ..demo import audit
from ..jsonio import JSONExtractionError, extract_json
from ..providers import build_provider
from ..sandbox import Sandbox, open_sandbox

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "verifier.md"


def deterministic_check(contract: TaskContract, deliverable_text: str, sandbox: Sandbox) -> dict[str, Any]:
    """Recompute the ground truth from the inputs, never from the worker's claims."""
    if contract.kind == "audit":
        module = contract.payload["module"]
        source = sandbox.read_text(f"sample_repo/{module}", where="inputs")
        try:
            payload = json.loads(deliverable_text)
        except json.JSONDecodeError as exc:
            return {
                "passed": False,
                "total": 0,
                "passed_count": 0,
                "missing": [],
                "extra": [],
                "bad_evidence": [],
                "defects": [
                    {"severity": "blocking", "detail": f"deliverable is not JSON: {exc}", "fix": "write valid JSON"}
                ],
            }
        return audit.verify_findings(source, payload, filename=module)

    if contract.kind == "synthesis":
        findings_by_module: dict[str, Any] = {}
        for module in contract.payload.get("modules", []):
            stem = module.replace(".py", "")
            prefix = contract.deliverable.rsplit("/artifacts/", 1)[0]
            path = f"{prefix}/artifacts/findings/{stem}.json"
            try:
                findings_by_module[module] = json.loads(sandbox.read_text(path, where="workspace"))
            except Exception:
                findings_by_module[module] = {"findings": []}
        return audit.verify_report(deliverable_text, findings_by_module)

    # Any other unit: only what holds for every deliverable is checked here; the
    # acceptance criteria are judged by the model against the text.
    defects: list[dict[str, str]] = []
    if not deliverable_text.strip():
        defects.append({"severity": "blocking", "detail": "the deliverable is empty", "fix": "write the deliverable"})
    elif contract.deliverable.endswith(".json"):
        try:
            json.loads(deliverable_text)
        except json.JSONDecodeError as exc:
            defects.append(
                {"severity": "blocking", "detail": f"deliverable is not JSON: {exc}", "fix": "write valid JSON"}
            )
    return {
        "passed": not defects,
        "total": 1,
        "passed_count": 0 if defects else 1,
        "missing": [],
        "extra": [],
        "bad_evidence": [],
        "defects": defects,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify one deliverable")
    parser.add_argument("--contract", required=True)
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--verdict", required=True)
    args = parser.parse_args(argv)

    config = Config.from_env()
    contract_path = config.workspace / args.contract
    installed = []
    if config.mcp_dir:
        from .. import mcp as mcpmod

        installed = mcpmod.installed_names(Path(config.mcp_dir))
    contract = TaskContract.from_dict(
        json.loads(contract_path.read_text(encoding="utf-8")), installed_mcp=installed
    )
    sandbox = open_sandbox(config.workspace, config.inputs, config.write_quota_mb * 1024 * 1024)
    provider = build_provider(config)

    verdict: dict[str, Any] = {
        "task_id": contract.id,
        "attempt": args.attempt,
        "verdict": "REVISE",
        "criteria": [],
        "defects": [],
        "deterministic": {},
    }
    try:
        deliverable_text = sandbox.read_text(contract.deliverable, where="workspace")
    except Exception as exc:
        verdict.update(
            {
                "verdict": "REVISE",
                "defects": [
                    {"severity": "blocking", "detail": f"deliverable unreadable: {exc}", "fix": "write the deliverable"}
                ],
            }
        )
        sandbox.write_text(args.verdict, json.dumps(verdict, indent=2) + "\n")
        return 0

    deterministic = deterministic_check(contract, deliverable_text, sandbox)
    user = json.dumps(
        {
            "unit": contract.to_dict(),
            "deliverable": deliverable_text[:20_000],
            "deterministic_checks": deterministic,
        },
        indent=2,
    )
    completion = provider.complete(
        tag="verify",
        system=PROMPT_PATH.read_text(encoding="utf-8"),
        user=user,
        metadata={
            "acceptance": list(contract.acceptance),
            "deterministic_passed": deterministic["passed"],
            "deterministic_defects": deterministic["defects"],
        },
    )
    try:
        judgement = extract_json(completion.text)
        if not isinstance(judgement, dict):
            raise JSONExtractionError("verdict is not a JSON object")
    except JSONExtractionError:
        judgement = {
            "verdict": "REVISE",
            "criteria": [],
            "defects": [
                {"severity": "major", "detail": "verifier returned invalid JSON", "fix": "re-run the verifier"}
            ],
        }

    # A deliverable is accepted only if the deterministic checks and the reviewer agree.
    accepted = bool(deterministic["passed"]) and judgement.get("verdict") == "ACCEPT"
    verdict.update(
        {
            "verdict": "ACCEPT" if accepted else "REVISE",
            "criteria": judgement.get("criteria", []),
            "defects": deterministic["defects"]
            + [defect for defect in judgement.get("defects", []) if defect not in deterministic["defects"]],
            "deterministic": deterministic,
            "tokens_in": completion.tokens_in,
            "tokens_out": completion.tokens_out,
            "exchange": {
                "actor": f"verifier:{contract.id}",
                "kind": "verify",
                "model": completion.model,
                "prompt": user,
                "response": completion.text,
                "tokens_in": completion.tokens_in,
                "tokens_out": completion.tokens_out,
            },
        }
    )
    sandbox.write_text(args.verdict, json.dumps(verdict, indent=2) + "\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - process entry point
    sys.exit(main())
