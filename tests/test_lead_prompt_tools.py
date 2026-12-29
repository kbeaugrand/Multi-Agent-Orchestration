"""A real model must be told which tools exist, or it invents them."""

from __future__ import annotations

import unittest

from orchestra.agents.lead import plan_system_prompt
from orchestra.contracts import KNOWN_TOOLS, ContractError, TaskContract, tool_catalogue


def _unit(tools: list[str]) -> dict[str, object]:
    return {
        "id": "unit-a",
        "objective": "Read the module list and write the finding to the deliverable.",
        "deliverable": "runs/r1/unit-a.json",
        "acceptance": ["the finding names every module it read"],
        "allowed_tools": tools,
        "out_of_scope": ["editing source files"],
    }


class PromptNamesTheToolsTest(unittest.TestCase):
    def test_every_known_tool_appears_in_the_prompt(self) -> None:
        prompt = plan_system_prompt([])
        for name in KNOWN_TOOLS:
            self.assertIn(f"`{name}`", prompt, f"{name} is missing from the plan prompt")

    def test_an_installed_mcp_server_is_offered_to_the_plan(self) -> None:
        self.assertIn("`mcp:echo-local`", plan_system_prompt(["echo-local"]))

    def test_the_catalogue_is_built_from_the_validator_set(self) -> None:
        # Adding a tool to KNOWN_TOOLS has to change the prompt with no other edit.
        self.assertEqual(
            tool_catalogue([]), ", ".join(f"`{name}`" for name in sorted(KNOWN_TOOLS))
        )


class RefusalNamesTheAcceptedToolsTest(unittest.TestCase):
    def test_the_error_says_what_is_accepted(self) -> None:
        with self.assertRaises(ContractError) as caught:
            TaskContract.from_dict(_unit(["list_dir", "read_file"]))
        message = str(caught.exception)
        self.assertIn("unknown tools: list_dir, read_file", message)
        self.assertIn("accepted:", message)
        self.assertIn("workspace.read", message)

    def test_a_known_tool_is_still_accepted(self) -> None:
        contract = TaskContract.from_dict(_unit(["workspace.read", "workspace.write"]))
        self.assertIn("workspace.read", contract.allowed_tools)


if __name__ == "__main__":
    unittest.main()
