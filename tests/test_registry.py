import json
import tempfile
import unittest
from pathlib import Path

from orchestra.registry import ACCEPTED, PENDING, REVISE, Registry


def contract(unit_id, depends_on=()):
    return {
        "id": unit_id,
        "objective": "do a thing that can be verified on its own",
        "deliverable": f"runs/run-1/artifacts/{unit_id}.json",
        "acceptance": ["the thing is true"],
        "allowed_tools": ["workspace.write"],
        "out_of_scope": ["anything else"],
        "depends_on": list(depends_on),
        "kind": "audit",
        "payload": {},
    }


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "registry.sqlite"
        self.registry = Registry(self.path, "run-1")

    def tearDown(self):
        self.registry.close()
        self._tmp.cleanup()

    def test_dependency_holds_a_unit_back(self):
        self.registry.add(contract("a1"))
        self.registry.add(contract("b1", depends_on=["a1"]))
        self.assertEqual([t.id for t in self.registry.claim(10)], ["a1"])
        self.registry.finish("a1", ACCEPTED, verdict="ACCEPT")
        self.assertEqual([t.id for t in self.registry.claim(10)], ["b1"])

    def test_claim_respects_the_limit(self):
        for index in range(5):
            self.registry.add(contract(f"u{index}"))
        self.assertEqual(len(self.registry.claim(2)), 2)

    def test_attempts_are_counted_on_claim(self):
        self.registry.add(contract("a1"))
        self.assertEqual(self.registry.claim(1)[0].attempts, 1)
        self.registry.finish("a1", REVISE, verdict="REVISE")
        self.registry.requeue("a1")
        self.assertEqual(self.registry.claim(1)[0].attempts, 2)

    def test_verdicts_are_stored_and_exported(self):
        self.registry.add(contract("a1"))
        self.registry.claim(1)
        self.registry.record_verdict("a1", 1, REVISE, {"defects": [{"severity": "blocking", "detail": "x"}]})
        stored = self.registry.verdicts("a1")
        self.assertEqual(stored[0]["verdict"], REVISE)
        self.assertEqual(stored[0]["report"]["defects"][0]["detail"], "x")
        export = Path(self._tmp.name) / "snapshot.json"
        self.registry.export(export)
        self.assertEqual(json.loads(export.read_text())["run_id"], "run-1")

    def test_counts_reflect_state(self):
        self.registry.add(contract("a1"))
        self.assertEqual(self.registry.counts(), {PENDING: 1})
        self.registry.claim(1)
        self.assertEqual(self.registry.counts(), {"running": 1})


if __name__ == "__main__":
    unittest.main()
