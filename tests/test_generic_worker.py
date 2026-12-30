"""A generic unit is worked by the model, one JSON action per turn, under the contract's grants."""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from orchestra.agents.verifier import deterministic_check
from orchestra.agents.worker import Toolbox, ToolDenied, UnitBlocked, run_generic_unit
from orchestra.agents.worker import main as worker_main
from orchestra.contracts import ContractError, TaskContract
from orchestra.providers.base import Completion
from orchestra.sandbox import Sandbox


class _Scripted:
    """Answers each work turn with the next scripted reply and keeps the prompts it saw."""

    def __init__(self, *replies: Any) -> None:
        self.replies = [r if isinstance(r, str) else json.dumps(r) for r in replies]
        self.prompts: list[str] = []

    def complete(self, *, tag: str, system: str, user: str, metadata: dict[str, Any], **_: Any) -> Completion:
        assert tag == "work"
        self.prompts.append(user)
        return Completion(text=self.replies.pop(0), model="scripted", tokens_in=1, tokens_out=1)


def _contract(deliverable: str = "runs/run-1/artifacts/answer.md", **extra: Any) -> TaskContract:
    return TaskContract.from_dict(
        {
            "id": "answer",
            "objective": "Summarise what notes.txt says about the release date in one paragraph.",
            "deliverable": deliverable,
            "acceptance": ["the release date found in notes.txt is stated"],
            "allowed_tools": ["inputs.list", "inputs.read", "workspace.write"],
            "out_of_scope": ["changing the inputs"],
            **extra,
        }
    )


class GenericWorkerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        (self.root / "ws").mkdir()
        (self.root / "in").mkdir()
        (self.root / "in" / "notes.txt").write_text("Release on 2027-03-01.\n", encoding="utf-8")
        self.sandbox = Sandbox(self.root / "ws", self.root / "in", 1024 * 1024)

    def _run(self, contract: TaskContract, provider: _Scripted, **kwargs: Any) -> tuple[str, dict[str, Any]]:
        toolbox = Toolbox(contract.allowed_tools, self.sandbox, provider, unit_id=contract.id,
                          deliverable=contract.deliverable)
        return run_generic_unit(contract, toolbox, self.sandbox, **kwargs)

    def test_tool_results_reach_the_model_and_the_runtime_writes_the_deliverable(self) -> None:
        provider = _Scripted(
            {"tool": "inputs.list", "args": {}},
            {"tool": "inputs.read", "args": {"relative": "notes.txt"}},
            {"final": {"summary": "found it", "content": "The release is on 2027-03-01."}},
        )
        summary, meta = self._run(_contract(), provider)
        self.assertIn('"notes.txt"', provider.prompts[1])
        self.assertIn("Release on 2027-03-01.", provider.prompts[2])
        written = (self.root / "ws" / "runs/run-1/artifacts/answer.md").read_text(encoding="utf-8")
        self.assertEqual(written, "The release is on 2027-03-01.\n")
        self.assertEqual(meta["tools"], ["inputs.list", "inputs.read"])
        self.assertIn("deliverable: runs/run-1/artifacts/answer.md", summary)

    def test_a_malformed_turn_or_a_refused_tool_is_reported_back_not_fatal(self) -> None:
        provider = _Scripted(
            "I will read the file first.",
            {"tool": "code.run", "args": {"script": "print(1)"}},
            {"tool": "workspace.write", "args": {"relative": "runs/run-1/report.md", "text": "x"}},
            {"final": {"content": "done"}},
        )
        self._run(_contract(), provider)
        self.assertIn("no JSON action found", provider.prompts[1])
        self.assertIn("denied: tool 'code.run' is not granted", provider.prompts[2])
        self.assertIn("denied: workspace.write is limited to", provider.prompts[3])
        self.assertFalse((self.root / "ws" / "runs/run-1/report.md").exists())

    def test_a_json_deliverable_must_parse_before_it_is_written(self) -> None:
        provider = _Scripted({"final": {"content": "{not json"}}, {"final": {"content": {"date": "2027-03-01"}}})
        self._run(_contract("runs/run-1/artifacts/answer.json"), provider)
        self.assertIn("must be valid JSON", provider.prompts[1])
        written = (self.root / "ws" / "runs/run-1/artifacts/answer.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(written), {"date": "2027-03-01"})

    def test_a_blocker_or_running_out_of_turns_fails_the_unit(self) -> None:
        with self.assertRaisesRegex(UnitBlocked, "notes.txt is missing"):
            self._run(_contract(), _Scripted({"blocked": "notes.txt is missing"}))
        with self.assertRaisesRegex(UnitBlocked, "after 2 turns"):
            self._run(_contract(), _Scripted({"tool": "inputs.list", "args": {}}, {"tool": "inputs.list"}),
                      max_steps=2)

    def test_upstream_deliverables_are_given_to_the_dependent_unit(self) -> None:
        self.sandbox.write_text("runs/run-1/artifacts/facts.md", "fact: shipped in March\n")
        contract = _contract(depends_on=["facts"], payload={"upstream": {"facts": "runs/run-1/artifacts/facts.md"}})
        provider = _Scripted({"final": {"content": "March"}})
        self._run(contract, provider)
        self.assertIn("fact: shipped in March", provider.prompts[0])

    def test_a_unit_never_writes_into_another_run(self) -> None:
        earlier = self.root / "ws" / "runs/run-0/artifacts/answer.md"
        self.sandbox.write_text("runs/run-0/artifacts/answer.md", "accepted earlier\n")
        toolbox = Toolbox(("workspace.write",), self.sandbox, None, deliverable="runs/run-0/artifacts/answer.md",
                          run_dir="runs/run-1")
        with self.assertRaises(ToolDenied):
            toolbox.call("workspace.write", relative="runs/run-0/artifacts/other.md", text="x")
        toolbox.call("workspace.write", relative="runs/run-1/artifacts/other.md", text="x")

        stale = {**_contract().to_dict(), "deliverable": "runs/run-0/artifacts/answer.md"}
        self.sandbox.write_text("runs/run-1/contracts/answer.json", json.dumps(stale))
        env = {"ORCH_WORKSPACE": str(self.root / "ws"), "ORCH_INPUTS": str(self.root / "in"), "ORCH_PROVIDER": "mock"}
        with mock.patch.dict(os.environ, env), self.assertRaisesRegex(ContractError, "runs/run-1/"):
            worker_main(["--contract", "runs/run-1/contracts/answer.json", "--result", "runs/run-1/results/a.json"])
        self.assertEqual(earlier.read_text(encoding="utf-8"), "accepted earlier\n")

    def test_proposals_in_the_final_answer_are_returned_for_the_lead(self) -> None:
        memory = {"scope": "repository", "text": "notes.txt dates the release to 2027-03-01."}
        entity = {"name": "the release", "kind": "concept"}
        provider = _Scripted(
            {
                "final": {
                    "content": "The release is on 2027-03-01.",
                    "memory_proposals": [memory, memory, "not an object"],
                    "proposals": {"entity_proposals": [entity]},
                }
            }
        )
        _, meta = self._run(_contract(), provider)
        self.assertEqual(meta["proposals"], {"memory_proposals": [memory], "entity_proposals": [entity]})

    def test_a_curator_may_put_its_proposals_in_a_json_deliverable(self) -> None:
        merge = {"name": "the queue", "kind": "service", "duplicates": ["queue"], "why": "the same service"}
        provider = _Scripted({"final": {"content": {"proposals": {"merge_proposals": [merge]}}}})
        _, meta = self._run(_contract("runs/run-1/artifacts/curation.json", kind="curate"), provider)
        self.assertEqual(meta["proposals"], {"merge_proposals": [merge]})


class GenericVerifierCheckTest(unittest.TestCase):
    def test_only_what_holds_for_every_deliverable_is_checked(self) -> None:
        sandbox = Sandbox(Path(tempfile.gettempdir()), Path(tempfile.gettempdir()), 1024)
        self.assertFalse(deterministic_check(_contract(), "  \n", sandbox)["passed"])
        self.assertFalse(deterministic_check(_contract("runs/run-1/artifacts/a.json"), "{x", sandbox)["passed"])
        self.assertTrue(deterministic_check(_contract(), "any non-empty answer", sandbox)["passed"])


if __name__ == "__main__":
    unittest.main()
