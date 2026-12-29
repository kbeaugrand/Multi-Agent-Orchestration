"""Agents use installed MCP servers: a grant, a sibling run, and who called."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra.contracts import ContractError, TaskContract
from orchestra.mcp import tool_names
from orchestra.registry import Registry


def _contract(tools: list[str]) -> dict[str, object]:
    return {
        "id": "unit-a",
        "objective": "Read the module list and write the finding to the deliverable.",
        "deliverable": "runs/r1/unit-a.json",
        "acceptance": ["the finding names every module it read"],
        "allowed_tools": tools,
        "out_of_scope": ["editing source files"],
    }


class McpGrantTest(unittest.TestCase):
    def test_an_installed_server_can_be_granted(self) -> None:
        contract = TaskContract.from_dict(
            _contract(["workspace.read", "mcp:filesystem-readonly"]), installed_mcp=["filesystem-readonly"]
        )
        self.assertIn("mcp:filesystem-readonly", contract.allowed_tools)

    def test_a_server_that_is_not_installed_cannot_be_granted(self) -> None:
        with self.assertRaises(ContractError) as caught:
            TaskContract.from_dict(
                _contract(["workspace.read", "mcp:not-installed"]), installed_mcp=["filesystem-readonly"]
            )
        self.assertIn("mcp:not-installed", str(caught.exception))

    def test_without_an_install_list_every_mcp_tool_is_refused(self) -> None:
        with self.assertRaises(ContractError):
            TaskContract.from_dict(_contract(["mcp:filesystem-readonly"]))


class McpToolNamesTest(unittest.TestCase):
    def test_installed_servers_become_grantable_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = Path(tmp)
            (install_dir / "filesystem-readonly.json").write_text(
                json.dumps({"name": "filesystem-readonly", "command": "npx", "args": []}), encoding="utf-8"
            )
            (install_dir / "broken.json").write_text("{not json", encoding="utf-8")
            self.assertEqual(tool_names(install_dir), ["mcp:filesystem-readonly"])


class McpRegistryAgentTest(unittest.TestCase):
    def test_the_row_names_the_calling_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            registry = Registry(Path(tmp) / "registry.sqlite", "r1")
            try:
                registry.record_mcp_call(
                    server="filesystem-readonly",
                    unit_id="unit-a",
                    exit_code=0,
                    duration_ms=12,
                    manifest_sha256="abc",
                    agent="worker:unit-a",
                )
                row = registry.mcp_calls()[0]
            finally:
                registry.close()
            self.assertEqual(row["agent"], "worker:unit-a")
            self.assertEqual(row["server"], "filesystem-readonly")


class ToolboxGrantTest(unittest.TestCase):
    def _toolbox(self, allowed: tuple[str, ...], mcp_dir: str, queue_dir: str):
        from orchestra.agents.worker import Toolbox
        from orchestra.config import Config

        with tempfile.TemporaryDirectory() as tmp:
            sandbox = type("S", (), {"root": Path(tmp)})()
            config = Config.__new__(Config)
            for name, value in (("mcp_dir", mcp_dir), ("queue_dir", queue_dir), ("exec_timeout_s", 30)):
                object.__setattr__(config, name, value)
            return Toolbox(allowed, sandbox, None, unit_id="unit-a", config=config)

    def test_a_granted_server_exists_as_a_tool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "filesystem-readonly.json").write_text(
                json.dumps({"name": "filesystem-readonly", "command": "npx", "args": []}), encoding="utf-8"
            )
            box = self._toolbox(("mcp:filesystem-readonly",), tmp, "/queue")
            self.assertIn("mcp:filesystem-readonly", box._registry)  # noqa: SLF001 - the point of the test

    def test_an_unknown_server_is_still_refused(self) -> None:
        from orchestra.agents.worker import ToolDenied

        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(ToolDenied):
            self._toolbox(("mcp:ghost",), tmp, "/queue")


if __name__ == "__main__":
    unittest.main()
