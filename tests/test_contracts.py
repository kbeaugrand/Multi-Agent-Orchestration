import json
import unittest

from orchestra.contracts import ContractError, TaskContract, parse_plan, validate_plan

VALID = {
    "id": "audit-mod_01",
    "objective": "Audit mod_01_config.py against the six static rules and report every defect.",
    "deliverable": "runs/run-1/artifacts/findings/mod_01.json",
    "acceptance": ["every finding names a rule and a line that exists"],
    "allowed_tools": ["inputs.read", "audit.scan"],
    "out_of_scope": ["editing the audited module"],
}


class ContractTests(unittest.TestCase):
    def test_valid_contract_round_trips(self):
        contract = TaskContract.from_dict(VALID)
        self.assertEqual(contract.id, "audit-mod_01")
        self.assertEqual(TaskContract.from_dict(contract.to_dict()), contract)

    def test_missing_mandatory_field_is_rejected(self):
        broken = dict(VALID)
        del broken["acceptance"]
        with self.assertRaises(ContractError) as ctx:
            TaskContract.from_dict(broken)
        self.assertIn("acceptance", str(ctx.exception))

    def test_vague_objective_is_rejected(self):
        with self.assertRaises(ContractError):
            TaskContract.from_dict({**VALID, "objective": "audit the code"})

    def test_deliverable_must_stay_inside_the_run(self):
        for path in ("/etc/passwd", "runs/../escape.json", "notes.json", "runs/run-1/x.txt"):
            with self.subTest(path=path), self.assertRaises(ContractError):
                TaskContract.from_dict({**VALID, "deliverable": path})

    def test_deliverable_cannot_overwrite_what_the_run_keeps(self):
        for path in (
            "runs/run-1/report.md",
            "runs/run-1/metrics.json",
            "runs/run-1/verdicts/a.json",
            "runs/run-1/Plan.md",
            "runs/run-1/Contracts/a.json",
            "runs/run-1/./report.md",
            "runs/run-1//plan.md",
            "runs/run-1/contracts./a.json",
            "runs/run-1/CONTRA~1/a.json",
            "runs/run-1/contracts:$I30:$INDEX_ALLOCATION/a.json",
            "runs/run-1/contracts::$INDEX_ALLOCATION/a.json",
            "runs/run-1\\contracts\\a.json",
        ):
            with self.subTest(path=path), self.assertRaises(ContractError):
                TaskContract.from_dict({**VALID, "deliverable": path})
        self.assertEqual(
            TaskContract.from_dict({**VALID, "deliverable": "runs/run-1/answer.md"}).deliverable,
            "runs/run-1/answer.md",
        )

    def test_with_a_run_id_the_deliverable_must_belong_to_that_run(self):
        with self.assertRaises(ContractError) as ctx:
            TaskContract.from_dict({**VALID, "deliverable": "runs/run-0/artifacts/answer.md"}, run_id="run-1")
        self.assertIn("runs/run-1/", str(ctx.exception))
        with self.assertRaises(ContractError):
            parse_plan('{"units": [' + json.dumps({**VALID, "deliverable": "runs/run-0/a.md"}) + "]}", run_id="run-1")
        self.assertEqual(TaskContract.from_dict(VALID, run_id="run-1").deliverable, VALID["deliverable"])

    def test_unknown_tool_is_rejected(self):
        with self.assertRaises(ContractError) as ctx:
            TaskContract.from_dict({**VALID, "allowed_tools": ["inputs.read", "shell.exec"]})
        self.assertIn("unknown tools", str(ctx.exception))

    def test_out_of_scope_is_mandatory(self):
        with self.assertRaises(ContractError):
            TaskContract.from_dict({**VALID, "out_of_scope": []})

    def test_duplicate_ids_are_rejected(self):
        with self.assertRaises(ContractError):
            validate_plan([TaskContract.from_dict(VALID), TaskContract.from_dict(VALID)], 10)

    def test_unknown_dependency_is_rejected(self):
        contract = TaskContract.from_dict({**VALID, "depends_on": ["ghost"]})
        with self.assertRaises(ContractError):
            validate_plan([contract], 10)

    def test_dependency_cycle_is_rejected(self):
        first = TaskContract.from_dict({**VALID, "id": "a1", "depends_on": ["b1"]})
        second = TaskContract.from_dict({**VALID, "id": "b1", "depends_on": ["a1"]})
        with self.assertRaises(ContractError) as ctx:
            validate_plan([first, second], 10)
        self.assertIn("cycle", str(ctx.exception))

    def test_parse_plan_rejects_non_json(self):
        with self.assertRaises(ContractError):
            parse_plan("not json")


if __name__ == "__main__":
    unittest.main()
