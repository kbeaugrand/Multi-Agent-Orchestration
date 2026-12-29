"""Worker agent: one process, one contract, one deliverable.

Run as ``python -m orchestra.agents.worker --contract <file> --result <file>``.
The lead never imports this module in-process: each unit gets its own OS process
with a fresh context and a small environment.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import Config
from ..contracts import KNOWN_TOOLS, TaskContract
from ..demo import audit
from ..jsonio import JSONExtractionError, extract_json
from ..providers import build_provider
from ..sandbox import Sandbox

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "worker.md"


class ToolDenied(PermissionError):
    """Raised when a worker calls a tool its contract did not grant."""


class Toolbox:
    """Only the tools named in the contract exist for this worker."""

    def __init__(
        self,
        allowed: tuple[str, ...],
        sandbox: Sandbox,
        provider: Any,
        skill_scan: Callable[[str, str], list[dict[str, Any]]] | None = None,
        unit_id: str = "",
        config: Config | None = None,
    ) -> None:
        self.allowed = frozenset(allowed)
        self.sandbox = sandbox
        self.provider = provider
        self.skill_scan = skill_scan
        self.unit_id = unit_id
        self.config = config
        self.calls: list[str] = []
        self.tokens_in = 0
        self.tokens_out = 0
        self.exchanges: list[dict[str, Any]] = []
        self._registry: dict[str, Callable[..., Any]] = {
            "inputs.list": self._inputs_list,
            "inputs.read": self._inputs_read,
            "workspace.read": self._workspace_read,
            "workspace.write": self._workspace_write,
            "audit.scan": self._audit_scan,
            "audit.classify": self._audit_classify,
            "code.run": self._code_run,
        }
        # An installed MCP server becomes a tool only when the contract grants it.
        if config is not None and config.mcp_dir:
            from .. import mcp as mcpmod

            for tool in mcpmod.tool_names(Path(config.mcp_dir)):
                if tool in self.allowed:
                    self._registry[tool] = self._mcp_call(tool.split(":", 1)[1])
        unknown = self.allowed - KNOWN_TOOLS - set(self._registry)
        if unknown:
            raise ToolDenied(f"contract grants unknown tools: {sorted(unknown)}")

    def call(self, name: str, **kwargs: Any) -> Any:
        if name not in self.allowed:
            raise ToolDenied(f"tool {name!r} is not granted by the contract")
        handler = self._registry.get(name)
        if handler is None:  # pragma: no cover - KNOWN_TOOLS keeps this in sync
            raise ToolDenied(f"tool {name!r} does not exist")
        self.calls.append(name)
        return handler(**kwargs)

    # -- tools --------------------------------------------------------------
    def _inputs_list(self, relative: str = ".") -> list[str]:
        return self.sandbox.listdir(relative, where="inputs")

    def _inputs_read(self, relative: str) -> str:
        return self.sandbox.read_text(relative, where="inputs")

    def _workspace_read(self, relative: str) -> str:
        return self.sandbox.read_text(relative, where="workspace")

    def _code_run(self, script: str, timeout_s: int | None = None) -> dict[str, Any]:
        """Run a script in the unit's own directory and return what happened."""
        if self.config is None:  # pragma: no cover - every real worker has a config
            raise ToolDenied("code.run needs a configured runtime")
        from ..execution import run_python

        # The worker is not a writer of the registry: the lead records executions
        # from the result.json files, so the store has a single writer.
        result = run_python(self.config, self.sandbox, None, self.unit_id, script, timeout_s=timeout_s)
        return result.as_dict()

    def _mcp_call(self, server: str) -> Callable[..., Any]:
        """A granted MCP server runs in a sibling container, never in this process."""

        def call(**kwargs: Any) -> dict[str, Any]:
            from .. import mcp as mcpmod

            if self.config is None or not self.config.mcp_dir:  # pragma: no cover - guarded above
                raise ToolDenied(f"mcp:{server} needs a configured MCP directory")
            if not self.config.queue_dir:
                raise ToolDenied(f"mcp:{server} needs the queue: a server runs in a sibling container")
            install_dir = Path(self.config.mcp_dir)
            queue_dir = Path(self.config.queue_dir)
            timeout_s = int(kwargs.get("timeout_s") or self.config.exec_timeout_s)
            agent = f"worker:{self.unit_id}"
            tool = kwargs.get("tool")
            if tool:
                return mcpmod.session(
                    server,
                    install_dir=install_dir,
                    queue_dir=queue_dir,
                    unit_id=self.unit_id,
                    agent=agent,
                    tool=str(tool),
                    arguments=kwargs.get("arguments"),
                    timeout_s=timeout_s,
                )
            return mcpmod.spawn(
                server,
                install_dir=install_dir,
                queue_dir=queue_dir,
                unit_id=self.unit_id,
                agent=agent,
                timeout_s=timeout_s,
            )

        return call

    def _workspace_write(self, relative: str, text: str) -> str:
        self.sandbox.write_text(relative, text)
        return relative

    def _audit_scan(self, source: str, filename: str) -> list[dict[str, Any]]:
        if self.skill_scan is not None:
            # A validated skill from the catalog is preferred over the built-in engine.
            return self.skill_scan(source, filename)
        return [finding.as_dict() for finding in audit.scan_source(source, filename=filename)]

    def _audit_classify(self, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        user = json.dumps({"findings": findings}, indent=2)
        completion = self.provider.complete(
            tag="classify",
            system="Classify each static-analysis finding: severity, one-line rationale, one-line fix.",
            user=user,
            metadata={"findings": findings},
        )
        self.tokens_in += completion.tokens_in
        self.tokens_out += completion.tokens_out
        self.exchanges.append(
            {
                "actor": f"worker:{self.unit_id}",
                "kind": "classify",
                "model": completion.model,
                "prompt": user,
                "response": completion.text,
                "tokens_in": completion.tokens_in,
                "tokens_out": completion.tokens_out,
            }
        )
        try:
            payload = extract_json(completion.text)
        except JSONExtractionError:
            return []
        if isinstance(payload, dict):
            return payload.get("findings", [])
        return payload if isinstance(payload, list) else []


def _merge(findings: list[dict[str, Any]], classified: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach the model's judgement to the deterministic detections."""
    by_key = {(item.get("rule"), item.get("line")): item for item in classified}
    merged = []
    for finding in findings:
        judgement = by_key.get((finding["rule"], finding["line"]), {})
        merged.append(
            {
                "rule": finding["rule"],
                "line": finding["line"],
                "severity": judgement.get("severity", finding["severity"]),
                "evidence": finding["evidence"],
                "rationale": judgement.get("rationale", audit.RULES[finding["rule"]]["detail"]),
                "fix": judgement.get("fix", "Review manually."),
            }
        )
    return merged


def run_audit_unit(
    contract: TaskContract, toolbox: Toolbox, sandbox: Sandbox, *, inject_fault: bool
) -> tuple[str, dict[str, Any]]:
    # The scripted fault only happens on a first attempt: it exists to show the
    # verifier catching it, not to make the demo fail forever.
    first_attempt = "previous_verdict" not in contract.payload
    module = contract.payload["module"]
    source = toolbox.call("inputs.read", relative=f"sample_repo/{module}")
    detections = toolbox.call("audit.scan", source=source, filename=module)
    classified = toolbox.call("audit.classify", findings=detections)
    findings = _merge(detections, classified)

    injected = False
    if inject_fault and first_attempt and module == "mod_04_runner.py" and len(findings) > 1:
        # Scripted fault: the worker drops one real hit. The verifier must catch it,
        # because it recomputes the ground truth instead of trusting this file.
        dropped = findings.pop()
        injected = True
        findings_note = f"dropped {dropped['rule']} line {dropped['line']} (injected fault)"
    else:
        findings_note = "none"

    payload = {
        "module": module,
        "findings": findings,
        "counts": {severity: sum(1 for f in findings if f["severity"] == severity) for severity in audit.SEVERITIES},
        "producer": contract.id,
        "injected_fault": injected,
    }
    toolbox.call("workspace.write", relative=contract.deliverable, text=json.dumps(payload, indent=2) + "\n")

    summary = "\n".join(
        [
            f"module: {module}",
            f"findings: {len(findings)}",
            f"blocking: {payload['counts']['blocking']}, major: {payload['counts']['major']}, minor: {payload['counts']['minor']}",  # noqa: E501
            f"injected fault: {findings_note}",
            f"deliverable: {contract.deliverable}",
        ]
    )
    return summary, payload


def run_synthesis_unit(contract: TaskContract, toolbox: Toolbox, sandbox: Sandbox) -> tuple[str, dict[str, Any]]:
    modules: list[str] = list(contract.payload.get("modules", []))
    collected: dict[str, dict[str, Any]] = {}
    prefix = contract.deliverable.rsplit("/artifacts/", 1)[0]
    for module in modules:
        stem = module.replace(".py", "")
        path = f"{prefix}/artifacts/findings/{stem}.json"
        payload = json.loads(toolbox.call("workspace.read", relative=path))
        collected[module] = payload

    totals = dict.fromkeys(audit.SEVERITIES, 0)
    rows: list[tuple[str, int, str, str]] = []
    for module, payload in collected.items():
        for finding in payload.get("findings", []):
            totals[finding["severity"]] = totals.get(finding["severity"], 0) + 1
            rows.append((module, finding["line"], finding["rule"], finding["severity"]))

    order = {"blocking": 0, "major": 1, "minor": 2}
    rows.sort(key=lambda row: (order.get(row[3], 9), row[0], row[1]))

    lines = [
        "# Repository audit",
        "",
        f"Modules audited: {len(collected)}. Findings: {sum(totals.values())}.",
        "",
        "| severity | count |",
        "| --- | --- |",
    ]
    for severity in ("blocking", "major", "minor"):
        lines.append(f"| {severity} | {totals[severity]} |")
    lines += ["", "## Top defects", ""]
    for index, (module, line, rule, severity) in enumerate(rows[:3], start=1):
        lines.append(f"{index}. `{module}` line {line}: {rule} ({severity})")
    lines += ["", "## Modules", ""]
    for module, payload in sorted(collected.items()):
        lines.append(f"### {module}")
        lines.append("")
        if not payload.get("findings"):
            lines.append("- no finding")
        for finding in payload["findings"]:
            lines.append(
                f"- `{finding['rule']}` line {finding['line']} ({finding['severity']}): "
                f"{finding.get('rationale', '')} Fix: {finding.get('fix', '')}"
            )
        lines.append("")

    toolbox.call("workspace.write", relative=contract.deliverable, text="\n".join(lines))
    summary = "\n".join(
        [
            f"modules: {len(collected)}",
            f"findings: {sum(totals.values())}",
            f"blocking: {totals['blocking']}, major: {totals['major']}, minor: {totals['minor']}",
            f"deliverable: {contract.deliverable}",
        ]
    )
    return summary, {"totals": totals, "modules": sorted(collected)}


def load_skill_scan(sandbox: Sandbox, skill_path: str) -> Callable[[str, str], list[dict[str, Any]]]:
    """Load a validated skill's scanner, so the worker consumes the catalog."""
    import importlib.util
    import sys as _sys

    script = sandbox.wpath(f"{skill_path.rstrip('/')}/scripts/scan.py")
    if not script.is_file():
        raise FileNotFoundError(f"skill has no scripts/scan.py: {skill_path}")
    spec = importlib.util.spec_from_file_location(f"catalog_skill_{abs(hash(str(script)))}", script)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load {script}")
    module = importlib.util.module_from_spec(spec)
    previous = _sys.dont_write_bytecode
    _sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        _sys.dont_write_bytecode = previous
    return lambda source, filename: [finding.as_dict() for finding in module.scan_source(source, filename=filename)]


def _guarded(provider: Any) -> Any:
    """Refuse to send a prompt that carries a secret value."""
    from ..vault import GuardedProvider, from_env

    vault = from_env()
    return GuardedProvider(provider, vault) if vault.names() else provider


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute one task contract")
    parser.add_argument("--contract", required=True)
    parser.add_argument("--result", required=True)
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
    sandbox = Sandbox(config.workspace, config.inputs, config.write_quota_mb * 1024 * 1024)
    provider = build_provider(config)
    skill_scan = None
    skill_path = str(contract.payload.get("skill_path") or "")
    if skill_path:
        try:
            skill_scan = load_skill_scan(sandbox, skill_path)
        except Exception:  # a broken skill must not fail the unit
            skill_scan = None
    provider = _guarded(provider)

    toolbox = Toolbox(
        contract.allowed_tools, sandbox, provider, skill_scan=skill_scan, unit_id=contract.id, config=config
    )

    started = time.monotonic()
    result: dict[str, Any] = {"contract": contract.id, "status": "ok"}
    try:
        if contract.kind == "audit":
            summary, payload = run_audit_unit(contract, toolbox, sandbox, inject_fault=config.inject_fault)
        elif contract.kind == "synthesis":
            summary, payload = run_synthesis_unit(contract, toolbox, sandbox)
        else:
            raise ValueError(f"no handler for unit kind {contract.kind!r}")
        result.update(
            {
                "summary": summary,
                "deliverable": contract.deliverable,
                "tool_calls": len(toolbox.calls),
                "tools": toolbox.calls,
                "tokens_in": toolbox.tokens_in,
                "tokens_out": toolbox.tokens_out,
                "payload": payload,
                "exchanges": toolbox.exchanges,
                "skill_reused": skill_path or None,
            }
        )
    except Exception as exc:  # a worker failure is data, not a crash of the run
        result.update(
            {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(limit=3),
                "tool_calls": len(toolbox.calls),
                "tokens_in": toolbox.tokens_in,
                "tokens_out": toolbox.tokens_out,
            }
        )
    result["duration_s"] = round(time.monotonic() - started, 3)

    sandbox.write_text(args.result, json.dumps(result, indent=2) + "\n")
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":  # pragma: no cover - process entry point
    sys.exit(main())
