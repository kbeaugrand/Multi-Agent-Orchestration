"""A granted MCP server must survive the whole run, not just the plan.

Kevin's run died after planning, with no worker started: the lead added
`mcp:sqlite-readonly` to the audit contracts and then rejected its own grant when it
re-read the contract it had just claimed. Three places dropped the installed list - the
plan parser, the plan validator, and the claim loop - and the child processes dropped it
again. These tests follow one grant from the manifest to the report.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.catalog import catalog_path
from orchestra.cli import main
from orchestra.contracts import ContractError, TaskContract, parse_plan, validate_plan
from orchestra.mcp import installed_names, tool_names
from orchestra.registry import Registry

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFEST = {"name": "sqlite-readonly", "command": "npx", "args": ["-y", "mcp-sqlite"]}


def _unit(tools: list[str]) -> dict[str, object]:
    return {
        "id": "audit-mod_01",
        "objective": "Audit mod_01_config.py against the six static rules and report every defect.",
        "deliverable": "runs/run-e2e-0001/artifacts/findings/mod_01.json",
        "acceptance": ["every finding names a rule and a line that exists"],
        "allowed_tools": tools,
        "out_of_scope": ["editing the audited module"],
    }


class InstalledNamesTest(unittest.TestCase):
    def test_bare_names_are_what_validation_takes(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            (Path(tmp) / "sqlite-readonly.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
            self.assertEqual(installed_names(Path(tmp)), ["sqlite-readonly"])
            self.assertEqual(tool_names(Path(tmp)), ["mcp:sqlite-readonly"])


class ParsingKeepsTheGrantTest(unittest.TestCase):
    def test_a_plan_that_names_an_installed_server_parses(self) -> None:
        raw = json.dumps({"units": [_unit(["inputs.read", "mcp:sqlite-readonly"])]})
        plan = parse_plan(raw, installed_mcp=["sqlite-readonly"])
        self.assertEqual(plan[0].allowed_tools, ("inputs.read", "mcp:sqlite-readonly"))

    def test_the_validator_keeps_the_grant_too(self) -> None:
        contract = TaskContract.from_dict(
            _unit(["inputs.read", "mcp:sqlite-readonly"]), installed_mcp=["sqlite-readonly"]
        )
        validated = validate_plan([contract], 4, installed_mcp=["sqlite-readonly"])
        self.assertEqual(validated[0].id, "audit-mod_01")

    def test_a_prefixed_list_does_not_become_mcp_mcp(self) -> None:
        contract = TaskContract.from_dict(
            _unit(["inputs.read", "mcp:sqlite-readonly"]), installed_mcp=["mcp:sqlite-readonly"]
        )
        self.assertIn("mcp:sqlite-readonly", contract.allowed_tools)

    def test_a_server_that_is_not_installed_is_still_refused(self) -> None:
        with self.assertRaises(ContractError) as caught:
            TaskContract.from_dict(_unit(["mcp:not-installed"]), installed_mcp=["sqlite-readonly"])
        self.assertIn("mcp:not-installed", str(caught.exception))

    def test_without_a_list_every_mcp_tool_is_still_refused(self) -> None:
        with self.assertRaises(ContractError):
            parse_plan(json.dumps({"units": [_unit(["mcp:sqlite-readonly"])]}))


class TheGrantSurvivesTheRunTest(unittest.TestCase):
    def setUp(self) -> None:
        # Windows keeps a handle on a SQLite file the run opened: the cleanup must not
        # turn a passing test into a failure.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.mcp_dir = root / "mcp"
        self.mcp_dir.mkdir()
        (self.mcp_dir / "sqlite-readonly.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
        self._env = dict(os.environ)
        os.environ.update(
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(REPO_ROOT / "data"),
                "ORCH_PROVIDER": "mock",
                "ORCH_RUN_ID": "run-e2e-0001",
                "ORCH_MAX_WORKERS": "4",
                "ORCH_MAX_ATTEMPTS": "2",
                "ORCH_DEMO_INJECT_FAULT": "1",
                "ORCH_GENERATE_SKILL": "1",
                "ORCH_LOG_LEVEL": "error",
                "ORCH_MCP_DIR": str(self.mcp_dir),
                "ORCH_MCP_INDEX": "",
            }
        )

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env)
        self._tmp.cleanup()

    def test_a_full_audit_runs_with_an_installed_server(self) -> None:
        # The failing path: the lead grants mcp:sqlite-readonly to the audit units, then
        # re-reads the claimed contract. Before the fix this raised and the run died.
        exit_code = main(["demo"])
        self.assertEqual(exit_code, 0)
        report = self.workspace / "runs" / "run-e2e-0001" / "report.md"
        self.assertTrue(report.is_file(), "the run produced no report")
        self.assertIn("accepted", report.read_text(encoding="utf-8"))

    def test_no_task_is_left_running(self) -> None:
        main(["demo"])
        registry = Registry(self.workspace / "runs" / "run-e2e-0001" / "registry.sqlite", "run-e2e-0001")
        try:
            statuses = {task.status for task in registry.all_tasks()}
        finally:
            registry.close()
        self.assertFalse(statuses & {"running", "pending"}, statuses)


class FailureIsTerminalTest(unittest.TestCase):
    def test_a_claimed_task_is_released_when_the_run_cannot_continue(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            registry = Registry(Path(tmp) / "registry.sqlite", "r1")
            try:
                contract = TaskContract.from_dict(_unit(["inputs.read"]))
                registry.add(contract.to_dict())
                registry.claim(1)  # now `running`
                lead = object.__new__(type("Lead", (), {}))
                from orchestra.agents.lead import Lead

                lead = Lead.__new__(Lead)
                lead.registry = registry
                lead._fail_claimed("unknown tools: mcp:x")  # noqa: SLF001
                statuses = {task.status: task.last_error for task in registry.all_tasks()}
            finally:
                registry.close()
        self.assertIn("failed", statuses)
        self.assertIn("unknown tools", str(statuses["failed"]))

    def test_the_cli_reports_a_refused_run_instead_of_a_traceback(self) -> None:
        # The lead is the process that runs a contract, and it is the one that has to say
        # "refused" rather than print a traceback: the supervisor only carries its code.
        from orchestra.config import Config
        from orchestra.supervisor import write_control

        with mock.patch("orchestra.agents.lead.Lead") as lead:
            lead.return_value.execute.side_effect = ContractError("unknown tools: mcp:x")
            with mock.patch.dict(
                os.environ,
                {
                    "ORCH_WORKSPACE": tempfile.mkdtemp(),
                    "ORCH_INPUTS": tempfile.mkdtemp(),
                    "ORCH_PROVIDER": "mock",
                    "ORCH_RUN_ID": "run-refused-01",
                },
            ):
                write_control(Config.from_env(), "audit the sample repo")
                code = main(["lead"])
        self.assertEqual(code, 2)


class TalkEndingsTest(unittest.TestCase):
    def test_a_closed_link_is_not_a_completion(self) -> None:
        from orchestra import cli

        client = mock.Mock()
        client.receive.return_value = None
        self.assertEqual(cli._talk(client, "run-1"), cli.TALK_CLOSED)

    def test_a_detach_is_its_own_ending(self) -> None:
        from orchestra import cli

        client = mock.Mock()
        client.receive.return_value = {"type": "ask", "id": "q1", "text": "which?", "choices": []}
        with mock.patch("builtins.input", side_effect=EOFError):
            self.assertEqual(cli._talk(client, "run-1"), cli.TALK_DETACHED)


if __name__ == "__main__":
    unittest.main()


class StoppedRunTest(unittest.TestCase):
    """A run that is asked to stop still ends in the books.

    A killed process writes nothing: the catalog keeps the session `running`, the claimed
    tasks stay `running`, and the console socket is left behind. The lead turns the signal
    into a normal unwind, so the epilogue's promises hold for a stop too.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir()
        self._env = dict(os.environ)
        os.environ.update(
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(REPO_ROOT / "data"),
                "ORCH_PROVIDER": "mock",
                "ORCH_RUN_ID": "run-stop-0001",
                "ORCH_MAX_WORKERS": "2",
                "ORCH_LOG_LEVEL": "error",
                "ORCH_CONSOLE": "1",
            }
        )

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._env)
        self._tmp.cleanup()

    def test_a_stopped_run_ends_with_a_terminal_status_and_no_socket(self) -> None:
        from orchestra.agents.lead import Lead, RunStopped

        def stop(*_args: object, **_kwargs: object) -> dict:
            raise RunStopped("stopped by signal 15")

        from orchestra.config import Config
        from orchestra.supervisor import write_control

        write_control(Config.from_env(), "audit the sample repo")
        with mock.patch.object(Lead, "_spawn", side_effect=stop):
            code = main(["lead"])
        self.assertEqual(code, 3)

        run_dir = self.workspace / "runs" / "run-stop-0001"
        self.assertFalse((run_dir / "console.sock").exists(), "the console socket was left behind")
        registry = Registry(run_dir / "registry.sqlite", "run-stop-0001")
        try:
            statuses = {task.status for task in registry.all_tasks()}
        finally:
            registry.close()
        self.assertFalse(statuses & {"running", "pending"}, statuses)

        catalog = __import__("sqlite3").connect(catalog_path(run_dir.parent.parent))
        try:
            row = catalog.execute(
                "select data from exchanges where session_id=? and kind='session_finished'", ("run-stop-0001",)
            ).fetchone()
        finally:
            catalog.close()
        self.assertIsNotNone(row, "no session_finished was written")
        self.assertIn("failed", row[0])
        self.assertTrue((run_dir / "report.md").is_file())
