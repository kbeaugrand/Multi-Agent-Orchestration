"""Worker agent: one process, one contract, one deliverable.

Run as ``python -m orchestra.agents.worker --contract <file> --result <file>``.
The lead never imports this module in-process: each unit gets its own OS process
with a fresh context and a small environment.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import posixpath
import sys
import time
import traceback
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import Config
from ..contracts import KNOWN_TOOLS, REMEMBER_TEXT_LIMIT, TaskContract, tool_guide
from ..demo import audit
from ..jsonio import JSONExtractionError, extract_json
from ..knowledge import KINDS, PREDICATES
from ..memory import SCOPES
from ..providers import build_provider
from ..sandbox import Sandbox, open_sandbox

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "worker.md"

#: Model turns a generic unit may take, tool calls included, before it must finish.
MAX_STEPS = 12
#: Bounds on what one turn shows the model, so a large file cannot crowd out the contract.
MAX_OBSERVATION_CHARS = 12_000
MAX_TRANSCRIPT_CHARS = 60_000
MAX_UPSTREAM_CHARS = 20_000


class ToolDenied(PermissionError):
    """Raised when a worker calls a tool its contract did not grant."""


class UnitBlocked(RuntimeError):
    """The worker stopped because a missing input, permission or tool prevents the objective."""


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
        deliverable: str = "",
        run_dir: str = "",
        web_hosts: str = "",
        protocols: tuple[Any, ...] = (),
    ) -> None:
        self.allowed = frozenset(allowed)
        self.sandbox = sandbox
        self.provider = provider
        self.skill_scan = skill_scan
        self.unit_id = unit_id
        self.config = config
        self.deliverable = deliverable
        self.run_dir = run_dir.rstrip("/")
        self.web_hosts = web_hosts
        #: The services this unit's contract grants (#236). Empty is the norm.
        self.protocols = tuple(protocols)
        self.calls: list[str] = []
        #: The screenshots this unit took, as data the model can be given (#200). A browser
        #: answers with an image; whether that image reaches the model is the deployment's
        #: decision, and the trace says which it was.
        self.vision: list[dict[str, str]] = []
        #: True when a screenshot was kept but the model was not given it.
        self.vision_withheld = False
        self.written: list[str] = []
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
            "web.fetch": self._web_fetch,
            "mail.list": self._mail,
            "mail.search": self._mail,
            "mail.fetch": self._mail,
            "mail.send": self._mail,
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

    def _web_fetch(
        self,
        url: str,
        method: str = "GET",
        body: str = "",
        content_type: str = "application/json",
        selectors: dict[str, str] | None = None,
        submit: str = "",
        credential: str = "",
    ) -> dict[str, Any]:
        """Read one page through the proxy, then through the browser if the API is refused.

        The allowlist is the proxy's own matcher, so a unit that asks for a host the deployment
        did not allow gets the reason as an observation and can carry on with what it has (#200).

        A site that answers its API with a wall - a 403, a login page, HTML where JSON was
        promised - is the case the fallback exists for (#229): the same intent is tried once
        through the browser sidecar. When that lands on a sign-in, the unit does not guess: it
        writes a credential request, hands the model the link, and the person fills it. The
        value goes from the vault to the page, never through this process or the model.
        """
        if self.config is None:  # pragma: no cover - every real worker has a config
            raise ToolDenied("web.fetch needs a configured runtime")
        from ..webactions import Action, ActionRefused, NeedsCredentials, perform
        from ..webfetch import fetch

        config = self.config

        def api(_action: Action) -> dict[str, Any]:
            return fetch(
                url,
                allowlist=config.web_allowed_hosts,
                proxy=config.web_proxy,
                hosts=self.web_hosts,
                method=method,
                body=body,
                content_type=content_type,
            )

        action = Action(
            method=(method or "GET").upper(),
            url=url,
            expect="json" if "json" in (content_type or "") else "text",
            # The form route (#229): which selector each field goes into, what submits it, and
            # which credential request fills it. Without these a write is refused rather than
            # "retried" by a navigation that sends nothing.
            selectors=dict(selectors or {}),
            submit=submit,
            credential=credential,
        )
        started = time.monotonic()
        try:
            outcome = perform(
                action,
                fetch=api,
                browser=self._browser_route(),
                allow_browser=os.environ.get("ORCH_WEB_FALLBACK", "browser").strip().lower() != "off",
            )
        except NeedsCredentials as exc:
            return self._ask_the_person(exc, url, started)
        except ActionRefused as exc:
            # The layer and the fix travel with the refusal, to the trace and to the model: a
            # unit that is told "refused" nine times cannot act, one that is told "the answer
            # layer, save the credential" can (#237).
            # The route carries the layer, so a pasted trace says which door refused without
            # the reader having to find the row's other columns (#237).
            self._record_web_action(f"refused:{exc.layer}" if exc.layer else "refused",
                                    url, started, str(exc), layer=exc.layer, fix=exc.fix)
            return {
                "url": url,
                "refused": str(exc),
                "text": "",
                "layer": exc.layer,
                "fix": exc.fix,
            }
        self._record_web_action(outcome.route, url, started, outcome.api_reason)
        return {
            "url": outcome.url,
            "status": outcome.status,
            "text": outcome.text,
            "route": outcome.route,
            "api_reason": outcome.api_reason,
        }

    def _mail(self, **args: Any) -> dict[str, Any]:
        """One operation on a mailbox the contract grants, and nothing else (#236).

        The tool name decides the operation, so a unit cannot ask for `store` by passing a
        different argument. The client asks the deployment's decision before it dials, and the
        attempt is written to the same trace the web steps use, with the protocol in it.
        """
        from .. import mailtools
        from ..protocols import Protocols

        if self.config is None:  # pragma: no cover - every real worker has a config
            raise ToolDenied("a mailbox tool needs a configured runtime")
        name = self.calls[-1] if self.calls else ""
        if name not in mailtools.TOOL_OPERATIONS:  # pragma: no cover - the registry keeps this true
            raise ToolDenied(f"{name} is not a mailbox tool")
        started = time.monotonic()
        answer = mailtools.call(
            name,
            self.protocols,
            args,
            protocols=Protocols.from_env(),
            allowlist=self.config.web_allowed_hosts,
            proxy=self.config.web_proxy,
            record=lambda step: self._record_net_step(name, step),
        )
        elapsed = max(time.monotonic() - started, 0.0)
        with contextlib.suppress(Exception):
            self._record_browser_step(
                "netclients", name, dict(args), {"exit_code": 0, "duration_s": elapsed},
                layer="protocol" if not answer.get("ok") else "",
                fix=str(answer.get("refused", "")),
            )
        return answer

    def _record_net_step(self, tool: str, step: dict[str, Any]) -> None:
        """One line per connection attempt: the six columns, and which tool asked (#236)."""
        with contextlib.suppress(Exception):
            self._record_browser_step(
                "netclients", tool, dict(step), {"exit_code": 0, "duration_s": 0.0}
            )

    def _browser_route(self) -> Callable[[Any], dict[str, Any]] | None:
        """The browser fallback, or None when this deployment runs no sidecar."""
        # `getattr`: a unit built without a full Config (a test double, an older profile) has
        # no endpoint, and no endpoint means no browser, not an exception on the way to one.
        if self.config is None or not getattr(self.config, "web_endpoint", ""):
            return None
        from ..credential_flow import browser_callable
        from ..webbrowser import WebBrowser

        browser = WebBrowser.from_env(
            endpoint=self.config.web_endpoint,
            proxy=self.config.web_proxy,
            allowed_hosts=self.config.web_allowed_hosts,
            run_dir=Path(self.config.workspace) / "runs" / self.config.run_id,
        )
        return browser_callable(browser)

    def _ask_the_person(self, exc: Any, url: str, started: float) -> dict[str, Any]:
        """Write the credential request and hand the model the link, never a value."""
        from .. import credential_flow

        if self.config is None:  # pragma: no cover - guarded by the caller
            raise ToolDenied("web.fetch needs a configured runtime")
        try:
            request = credential_flow.ask(
                queue_dir=self.config.queue_dir,
                site=exc.site,
                fields=exc.fields,
                run_id=self.config.run_id,
                unit=self.unit_id,
                reason=exc.reason,
            )
        except Exception as error:  # noqa: BLE001 - no page means a named refusal
            self._record_web_action("needs-credentials", url, started, str(error))
            return {"url": url, "refused": f"this site needs a credential, and no page can ask for one: {error}",
                    "text": ""}
        self.calls.append(f"web.credentials:{request.id}")
        self._record_web_action("needs-credentials", url, started, f"request {request.id}")
        return {"url": url, **credential_flow.note_for_the_model(request)}

    def _record_web_action(
        self, route: str, url: str, started: float, reason: str = "", *, layer: str = "", fix: str = ""
    ) -> None:
        """One trace line per action, whichever route answered (#229). No body, no value."""
        elapsed = max(time.monotonic() - started, 0.0)
        with contextlib.suppress(Exception):
            self._record_browser_step(
                "webactions",
                route,
                {"url": url, "reason": reason},
                {"exit_code": 0, "duration_s": elapsed},
                layer=layer,
                fix=fix,
            )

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
                result = mcpmod.session(
                    server,
                    install_dir=install_dir,
                    queue_dir=queue_dir,
                    unit_id=self.unit_id,
                    agent=agent,
                    tool=str(tool),
                    arguments=kwargs.get("arguments"),
                    timeout_s=timeout_s,
                    env=self.config.web_env(),
                )
                # A granted tool is the only route a unit has to that server, so there is no
                # second one to fall back to: what came back is judged here instead of being
                # handed to the model as if it were the answer (#237).
                from ..webactions import answer_wall

                layer, fix = answer_wall(**_mcp_answer(result, kwargs.get("arguments")))
                self._record_browser_step(
                    server, str(tool), kwargs.get("arguments"), result, layer=layer, fix=fix
                )
                if layer:
                    return {**result, "layer": layer, "fix": fix}
                return result
            return mcpmod.spawn(
                server,
                install_dir=install_dir,
                queue_dir=queue_dir,
                unit_id=self.unit_id,
                agent=agent,
                timeout_s=timeout_s,
                env=self.config.web_env(),
            )

        return call

    def _vision_on(self) -> bool:
        return bool(self.config is not None and getattr(self.config, "vision_images", False))

    def _vision_cap(self) -> int:
        if self.config is None:
            return 0
        return max(0, int(getattr(self.config, "vision_max_images", 0) or 0))

    def _record_browser_step(
        self,
        server: str,
        tool: str,
        arguments: Any,
        result: dict[str, Any],
        *,
        layer: str = "",
        fix: str = "",
    ) -> None:
        """One line per browser action, and the screenshots that came back (#200).

        Kevin's request: a worker that drives a browser must say what it did, and keep the
        pictures. The worker cannot write the run's own directory, so it writes under its own
        `artifacts/web/`, and the lead - which owns the run - moves them to `runs/<run>/web/`
        and records them.
        """
        import base64
        import json as _json
        import time as _time

        run_dir = self.run_dir or f"runs/{self.config.run_id if self.config else 'run'}"
        steps_dir = f"{run_dir}/artifacts/web"
        saved: list[str] = []
        for index, image in enumerate(result.get("images") or [], 1):
            data = str(image.get("data", ""))
            if not data:
                continue
            suffix = ".png" if "png" in str(image.get("mime", "")) else ".bin"
            relative = f"{steps_dir}/{self.unit_id}-{tool}-{index}{suffix}"
            try:
                self.sandbox.write_bytes(relative, base64.b64decode(data))
            except (ValueError, OSError) as exc:  # a bad image must not fail the call
                self.calls.append(f"mcp:{server}:screenshot-failed:{exc}")
                continue
            saved.append(relative)
            self.vision.append({"mime": str(image.get("mime", "image/png")), "data": data})
        wanted = arguments if isinstance(arguments, dict) else {}
        target = wanted.get("url") or wanted.get("selector") or wanted.get("element") or ""
        line = {
            "at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
            "unit": self.unit_id,
            "server": server,
            "tool": tool,
            "target": str(target)[:200],
            # Why the call was refused or which route answered, when the caller said (#237).
            "reason": str(wanted.get("reason", ""))[:400],
            "exit_code": int(result.get("exit_code", 0)),
            "duration_ms": int(float(result.get("duration_s", 0.0)) * 1000),
            "images": saved,
            # What the model was given, not what was kept: the report says which (#200).
            "vision": self._vision_on(),
            # Which layer refused the call and what a person can do about it (#237). Empty on a
            # call that answered.
            "layer": layer,
            "fix": fix,
        }
        path = f"{steps_dir}/steps.jsonl"
        try:
            existing = self.sandbox.read_text(path) if self.sandbox.exists(path) else ""
        except OSError:
            existing = ""
        self.sandbox.write_text(path, existing + _json.dumps(line, sort_keys=True) + "\n")

    def _workspace_write(self, relative: str, text: str) -> str:
        if self.deliverable:
            # A worker writes its own deliverable and work files, never the run's
            # registry, contracts, verdicts or another run.
            run_dir = self.run_dir or "/".join(self.deliverable.split("/")[:2])
            artifacts = f"{run_dir}/artifacts/"
            target = posixpath.normpath(str(relative).replace("\\", "/"))
            if target != self.deliverable and not target.startswith(artifacts):
                raise ToolDenied(f"workspace.write is limited to {self.deliverable} and {artifacts}")
        self.sandbox.write_text(relative, text)
        self.written.append(posixpath.normpath(str(relative).replace("\\", "/")))
        return relative

    def _call_file(self) -> Path | None:
        """Where this unit records the call it is waiting on, if it has a directory.

        A unit cannot write the run's catalog: it mounts only its own directory, and a unit
        that could write the chain could rewrite the run's record. It does not need to - the
        console reads the workspace, and the unit already writes here.
        """
        configured = os.environ.get("ORCH_UNIT_DIR", "").strip()
        if configured:
            directory = Path(configured)
        elif self.config is not None and self.unit_id and self.run_dir:
            directory = Path(self.config.workspace) / self.run_dir / "exec" / self.unit_id
        else:
            return None
        return directory / "call.json" if directory.is_dir() else None

    def _record_call(
        self, path: Path, *, tag: str, model: str, prompt: str, error: BaseException | None = None
    ) -> None:
        """One small file: what is being asked, of which model, since when (#177)."""
        record: dict[str, Any] = {
            "unit": self.unit_id,
            "actor": f"worker:{self.unit_id}",
            "kind": tag,
            "model": model,
            "prompt": prompt,
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if error is not None:
            record["error"] = str(error)
            record["error_class"] = type(error).__name__
        with contextlib.suppress(OSError):
            path.write_text(json.dumps(record, indent=1), encoding="utf-8")

    def complete(self, *, tag: str, system: str, user: str, metadata: dict[str, Any] | None = None) -> str:
        """One model call on behalf of this unit, counted and recorded."""
        call_file = self._call_file()
        model = getattr(self.config, "model_worker", "") if self.config is not None else ""
        answered = False
        if call_file is not None:
            self._record_call(call_file, tag=tag, model=model, prompt=user)
        found = dict(metadata or {})
        if self.vision:
            if self._vision_on():
                found["images"] = self.vision[-self._vision_cap():]
            else:
                # Kept, not shown: the run says so rather than implying the model saw the page.
                self.vision_withheld = True
        try:
            completion = self.provider.complete(tag=tag, system=system, user=user, metadata=found)
            answered = True
        except BaseException as exc:
            # A unit that dies on a provider leaves what it was asking, and why it stopped.
            if call_file is not None:
                self._record_call(call_file, tag=tag, model=model, prompt=user, error=exc)
            raise
        finally:
            if call_file is not None and answered:
                with contextlib.suppress(OSError):
                    call_file.unlink()
        self.tokens_in += completion.tokens_in
        self.tokens_out += completion.tokens_out
        self.exchanges.append(
            {
                "actor": f"worker:{self.unit_id}",
                "kind": tag,
                "model": completion.model,
                "prompt": user,
                "response": completion.text,
                "tokens_in": completion.tokens_in,
                "tokens_out": completion.tokens_out,
            }
        )
        return str(completion.text)

    def _audit_scan(self, source: str, filename: str) -> list[dict[str, Any]]:
        if self.skill_scan is not None:
            # A validated skill from the catalog is preferred over the built-in engine.
            return self.skill_scan(source, filename)
        return [finding.as_dict() for finding in audit.scan_source(source, filename=filename)]

    def _audit_classify(self, findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        text = self.complete(
            tag="classify",
            system=CLASSIFY_SYSTEM,
            user=json.dumps({"findings": findings}, indent=2),
            metadata={"findings": findings},
        )
        try:
            payload = extract_json(text)
        except JSONExtractionError:
            return []
        if isinstance(payload, dict):
            payload = payload.get("findings", [])
        return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


CLASSIFY_SYSTEM = (
    "Classify each static-analysis finding you receive. Keep its rule and line unchanged and give a "
    "severity (blocking, major or minor), a one-line rationale and a one-line fix. "
    "Answer with JSON only, no table and no prose: "
    '{"findings":[{"rule":"R001","line":12,"severity":"major","rationale":"...","fix":"..."}]}'
)


def _judgement_key(item: dict[str, Any]) -> tuple[str, int | None]:
    try:
        line: int | None = int(item["line"])
    except (KeyError, TypeError, ValueError):
        line = None
    return str(item.get("rule", "")).strip().upper(), line


def _text(value: Any, default: str) -> str:
    return value.strip() if isinstance(value, str) and value.strip() else default


def _mcp_answer(result: dict[str, Any], arguments: Any) -> dict[str, Any]:
    """What an MCP tool's answer says about itself, in the terms the answer layer judges (#237).

    A server answers a JSON-RPC call with a result holding a content list, and a browser tool
    answers in text; the status and the URL are there when the server passes them on. Anything
    absent is absent - this reads what is there rather than inventing a verdict.
    """
    payload = result.get("result")
    text = ""
    is_error = bool(result.get("is_error"))
    if isinstance(payload, dict):
        is_error = is_error or bool(payload.get("isError"))
        content = payload.get("content")
        if isinstance(content, list):
            text = " ".join(
                str(item.get("text", "")) for item in content if isinstance(item, dict)
            )
        elif isinstance(payload.get("text"), str):
            text = str(payload["text"])
    elif isinstance(payload, str):
        text = payload
    wanted = arguments if isinstance(arguments, dict) else {}
    return {
        "text": text,
        "status": int(result.get("status", 0) or 0),
        "url": str(result.get("url") or wanted.get("url") or ""),
        "is_error": is_error,
        # A browser tool answers in pages: HTML is the answer there, not a wall in front of it.
        "expect": "text",
    }


def _merge(findings: list[dict[str, Any]], classified: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach the model's judgement to the deterministic detections.

    Models format loosely ("**Major**", "6"), so the judgement is normalised and
    anything unusable falls back to the detector's own values.
    """
    by_key = {_judgement_key(item): item for item in classified}
    merged = []
    for finding in findings:
        judgement = by_key.get(_judgement_key(finding), {})
        severity = str(judgement.get("severity", "")).strip(" *_`").lower()
        merged.append(
            {
                "rule": finding["rule"],
                "line": finding["line"],
                "severity": severity if severity in audit.SEVERITIES else finding["severity"],
                "evidence": finding["evidence"],
                "rationale": _text(judgement.get("rationale"), audit.RULES[finding["rule"]]["detail"]),
                "fix": _text(judgement.get("fix"), "Review manually."),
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
        # The deliverable states its own coverage: a rule absent from findings was checked and did not fire.
        "rules_checked": sorted(audit.RULES),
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


CURATOR_PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "curator.md"

#: What a unit may propose for memory and the graph. The lead reads them from the
#: result's ``payload.proposals`` and decides each one once the unit is accepted.
PROPOSAL_KEYS = (
    "memory_proposals",
    "entity_proposals",
    "relation_proposals",
    "merge_proposals",
    "refile_proposals",
    "repoint_proposals",
)


def _proposal_rule(contract: TaskContract) -> str:
    """How to propose, in the protocol, so the keys the model writes are the ones read."""
    scopes = "|".join(sorted(SCOPES))
    kinds = "|".join(sorted(KINDS))
    predicates = ", ".join(sorted(PREDICATES))
    rule = (
        "- `final` may also propose what later runs should know. You never write memory yourself: "
        "the lead decides each proposal once the deliverable is accepted.\n"
        '  `"memory_proposals": [{"scope": "' + scopes + '", "text": "<one self-contained sentence, at most '
        + str(REMEMBER_TEXT_LIMIT) + ' characters>", "about": [{"name": "<an entity the sentence names>", "kind": "'
        + kinds + '"}]}]`\n'
        '  `"entity_proposals": [{"name": "...", "kind": "' + kinds + '"}]`\n'
        '  `"relation_proposals": [{"subject": "<entity>", "predicate": "<predicate>", "object": "<entity>", '
        '"statement": "<one sentence>"}]`, the predicate one of ' + predicates + ".\n"
        "  Propose only facts the evidence shows, never a secret.\n"
    )
    if contract.kind == "curate":
        rule += (
            "- Put `merge_proposals`, `refile_proposals` and `repoint_proposals` in `final.proposals` "
            "or in the `proposals` object of a JSON deliverable.\n"
        )
    return rule


def agent_section(contract: TaskContract) -> str:
    """Who runs this unit, when it runs as a stored agent (#198).

    The charter is composed onto the base prompt, never in place of it: the rules that keep a
    unit honest are the floor, and a charter cannot remove them or widen the tools. The
    resolved agent comes from the lead in the payload, so the version that ran is the version
    the catalogue recorded, not whatever the folder says by the time the worker starts.
    """
    agent = dict(contract.payload.get("agent") or {})
    charter = str(agent.get("charter", "")).strip()
    if not charter:
        return ""
    name = str(agent.get("name", ""))
    version = agent.get("version", 0)
    method = str(agent.get("method", "")).strip()
    parts = [
        f"## You are `{name}` v{version}",
        "",
        charter,
    ]
    if method:
        parts += ["", "### How you work", "", method]
    parts += [
        "",
        "The rules above are the floor, not a suggestion: this charter cannot remove them, widen",
        "the tools listed below, change where you may write, or change the budget. If the charter",
        "and the contract disagree, the contract decides.",
        "",
    ]
    return "\n".join(parts)


def generic_system_prompt(contract: TaskContract) -> str:
    """The role prompt plus the action protocol, written from the granted tools."""
    json_rule = " It must be valid JSON." if contract.deliverable.endswith(".json") else ""
    prompt_path = CURATOR_PROMPT_PATH if contract.kind == "curate" else PROMPT_PATH
    return (
        prompt_path.read_text(encoding="utf-8")
        + "\n\n"
        + agent_section(contract)
        + "## Runtime protocol\n\n"
        + "Return exactly one JSON object per turn, without prose:\n"
        + '- `{"tool": "<name>", "args": {...}}` calls one granted tool. Its result comes back next turn.\n'
        + '- `{"final": {"summary": "...", "content": ...}}` finishes. `content` is the complete '
        + f"deliverable; the runtime writes it to `{contract.deliverable}`.{json_rule}\n"
        + _proposal_rule(contract)
        + '- `{"blocked": "..."}` stops when a missing input, permission or tool prevents the objective.\n\n'
        + "Granted tools (no other tool exists for this unit):\n"
        + tool_guide(contract.allowed_tools)
        + "\n"
    )


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {len(text) - limit} more characters not shown]"


def _observation(result: Any) -> str:
    text = result if isinstance(result, str) else json.dumps(result, indent=2, ensure_ascii=False, default=str)
    return _clip(text, MAX_OBSERVATION_CHARS)


def _upstream(contract: TaskContract, sandbox: Sandbox) -> dict[str, str]:
    """What the units this one depends on delivered: declared inputs, not extra reads."""
    paths = contract.payload.get("upstream") or {}
    found: dict[str, str] = {}
    for unit_id, path in dict(paths).items():
        try:
            found[str(unit_id)] = _clip(sandbox.read_text(str(path), where="workspace"), MAX_UPSTREAM_CHARS)
        except Exception as exc:
            found[str(unit_id)] = f"(unreadable {path}: {type(exc).__name__}: {exc})"
    return found


def _generic_user(
    contract: TaskContract, upstream: dict[str, str], turns: list[tuple[str, str]], step: int, max_steps: int
) -> str:
    unit = contract.to_dict()
    payload = dict(unit.get("payload") or {})
    previous = payload.pop("previous_verdict", None)
    upstream_paths = payload.pop("upstream", None)
    unit["payload"] = payload
    parts = ["Contract:", json.dumps(unit, indent=2, ensure_ascii=False)]
    if previous:
        parts += [
            "",
            "The previous attempt was rejected. Address this verdict:",
            _clip(json.dumps(previous, indent=2, ensure_ascii=False), 8_000),
        ]
    if upstream:
        parts += ["", "Deliverables of the units this one depends on:"]
        for unit_id, text in upstream.items():
            path = dict(upstream_paths or {}).get(unit_id, "")
            parts += [f"### {unit_id} ({path})", text]
    if turns:
        # The newest results matter most; older ones are elided first when the total grows.
        budget = MAX_TRANSCRIPT_CHARS
        shown: list[str] = []
        for index in range(len(turns) - 1, -1, -1):
            action, result = turns[index]
            if len(result) > budget:
                result = "[earlier result elided]"
            budget -= len(result)
            shown.append(f"{index + 1}. action: {action}\n   result: {result}")
        parts += ["", "Turns so far:", *reversed(shown)]
    last = " This is the last turn: return final or blocked." if step + 1 >= max_steps else ""
    parts += ["", f"Turn {step + 1} of {max_steps}.{last}"]
    return "\n".join(parts)


def _deliverable_text(contract: TaskContract, content: Any) -> str:
    """The text to write, or ValueError with what to fix."""
    if content is None:
        raise ValueError("final.content is missing: return the complete deliverable")
    text = content if isinstance(content, str) else json.dumps(content, indent=2, ensure_ascii=False)
    if not text.strip():
        raise ValueError("final.content is empty")
    if contract.deliverable.endswith(".json"):
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"the deliverable must be valid JSON: {exc}") from exc
    return text.rstrip() + "\n"


def _proposals(contract: TaskContract, final: dict[str, Any], deliverable: str) -> dict[str, list[dict[str, Any]]]:
    """What the unit proposes, from `final`, `final.proposals` or a JSON deliverable's `proposals`.

    Collected, not decided: only objects are kept, each once, and the lead decides them.
    """
    sources: list[Any] = [final, final.get("proposals")]
    if contract.deliverable.endswith(".json"):
        try:
            document = json.loads(deliverable)
        except json.JSONDecodeError:
            document = None
        if isinstance(document, dict):
            sources.append(document.get("proposals"))
    found: dict[str, list[dict[str, Any]]] = {}
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in PROPOSAL_KEYS:
            items = source.get(key)
            if not isinstance(items, list):
                continue
            bucket = found.setdefault(key, [])
            for item in items:
                if isinstance(item, dict) and item not in bucket:
                    bucket.append(item)
    return {key: items for key, items in found.items() if items}


def run_generic_unit(
    contract: TaskContract, toolbox: Toolbox, sandbox: Sandbox, *, max_steps: int = MAX_STEPS
) -> tuple[str, dict[str, Any]]:
    """Let the model work the contract with the granted tools, one JSON action per turn.

    The runtime, not the model, enforces the grants, writes the deliverable to the
    contracted path and bounds the number of turns.
    """
    system = generic_system_prompt(contract)
    upstream = _upstream(contract, sandbox)
    turns: list[tuple[str, str]] = []
    for step in range(max_steps):
        user = _generic_user(contract, upstream, turns, step, max_steps)
        text = toolbox.complete(
            tag="work",
            system=system,
            user=user,
            metadata={"contract": contract.to_dict(), "step": step, "turns": len(turns)},
        )
        try:
            action = extract_json(text)
        except JSONExtractionError as exc:
            turns.append((_clip(text.strip(), 400), f"error: no JSON action found ({exc}); return one JSON object"))
            continue
        if not isinstance(action, dict):
            turns.append((_clip(text.strip(), 400), "error: expected a JSON object with tool, final or blocked"))
            continue
        if "blocked" in action:
            raise UnitBlocked(str(action["blocked"]).strip() or "the worker reported a blocker without detail")
        if "final" in action:
            final = action["final"] if isinstance(action["final"], dict) else {"content": action["final"]}
            content = final.get("content")
            if content is None and contract.deliverable in toolbox.written:
                content = sandbox.read_text(contract.deliverable, where="workspace")
            try:
                deliverable = _deliverable_text(contract, content)
            except ValueError as exc:
                turns.append((_clip(json.dumps(action, ensure_ascii=False), 400), f"error: {exc}"))
                continue
            sandbox.write_text(contract.deliverable, deliverable)
            summary = "\n".join(str(final.get("summary") or "").strip().splitlines()[:10])
            summary = (summary + "\n" if summary else "") + f"deliverable: {contract.deliverable}"
            meta: dict[str, Any] = {
                "turns": step + 1,
                "tools": list(toolbox.calls),
                "deliverable": contract.deliverable,
            }
            proposals = _proposals(contract, final, deliverable)
            if proposals:
                meta["proposals"] = proposals
            return summary, meta
        tool = action.get("tool")
        args = action.get("args") or {}
        shown = _clip(json.dumps(action, ensure_ascii=False), 2_000)
        if not isinstance(tool, str) or not isinstance(args, dict):
            turns.append((shown, 'error: expected {"tool": "<name>", "args": {...}}, final or blocked'))
            continue
        try:
            result = _observation(toolbox.call(tool, **args))
        except ToolDenied as exc:
            result = f"denied: {exc}"
        except TypeError as exc:
            result = f"error: bad arguments for {tool}: {exc}"
        except Exception as exc:  # a failed tool call is information for the next turn
            result = f"error: {type(exc).__name__}: {exc}"
        turns.append((shown, result))
    raise UnitBlocked(f"no final deliverable after {max_steps} turns")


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


def _run_of(contract_path: str) -> str:
    """The run id in ``runs/<run-id>/contracts/<unit>.json``, or "" for any other path."""
    parts = str(contract_path).replace("\\", "/").split("/")
    return parts[1] if len(parts) > 2 and parts[0] == "runs" and parts[1] not in {"", ".", ".."} else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Execute one task contract")
    parser.add_argument("--contract", required=True)
    parser.add_argument("--result", required=True)
    args = parser.parse_args(argv)

    config = Config.from_env()
    contract_path = config.workspace / args.contract
    # The lead writes the contract to runs/<run-id>/contracts/, so its location names
    # the run this unit may write to, whatever the deliverable inside claims.
    run_id = _run_of(args.contract)
    installed = []
    if config.mcp_dir:
        from .. import mcp as mcpmod

        installed = mcpmod.installed_names(Path(config.mcp_dir))
    contract = TaskContract.from_dict(
        json.loads(contract_path.read_text(encoding="utf-8")), installed_mcp=installed, run_id=run_id
    )
    sandbox = open_sandbox(config.workspace, config.inputs, config.write_quota_mb * 1024 * 1024)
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
        contract.allowed_tools,
        sandbox,
        provider,
        skill_scan=skill_scan,
        unit_id=contract.id,
        config=config,
        deliverable=contract.deliverable,
        run_dir=f"runs/{run_id}" if run_id else "",
        web_hosts=str(contract.payload.get("web_hosts", "")),
        protocols=contract.protocols,
    )

    started = time.monotonic()
    result: dict[str, Any] = {"contract": contract.id, "status": "ok"}
    try:
        if contract.kind == "audit":
            summary, payload = run_audit_unit(contract, toolbox, sandbox, inject_fault=config.inject_fault)
        elif contract.kind == "synthesis":
            summary, payload = run_synthesis_unit(contract, toolbox, sandbox)
        elif contract.kind in {"generic", "curate"}:
            # A curator is a generic unit with a different brief: it reads what the units
            # produced and proposes structural changes the lead then decides.
            summary, payload = run_generic_unit(contract, toolbox, sandbox)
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
                "exchanges": toolbox.exchanges,
            }
        )
    result["duration_s"] = round(time.monotonic() - started, 3)

    sandbox.write_text(args.result, json.dumps(result, indent=2) + "\n")
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":  # pragma: no cover - process entry point
    sys.exit(main())
