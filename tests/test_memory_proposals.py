"""A worker proposes, the lead decides: agent-run code never writes memory itself."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.config import Config
from orchestra.registry import Registry


class ProposalTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(self.workspace / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        self.vault_path = root / "vault.env"
        self.vault_path.write_text("PORTAL_PASSWORD=hunter2-not-a-real-one # portal\n", encoding="utf-8")
        config = Config.__new__(Config)
        for name, value in (
            ("workspace", self.workspace),
            ("memory", True),
            ("memory_dir", ""),
            ("vault_file", str(self.vault_path)),
            ("run_id", "r1"),
        ):
            object.__setattr__(config, name, value)
        self.lead.config = config

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def _events(self, kind: str) -> list[dict]:
        rows = self.registry._conn.execute(  # noqa: SLF001 - reading the log is the assertion
            "SELECT payload FROM events WHERE kind=? ORDER BY seq", (kind,)
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def _recorded(self) -> str:
        """Everything the registry and the event log kept."""
        rows = self.registry._conn.execute("SELECT payload FROM events").fetchall()  # noqa: SLF001
        return "\n".join(row["payload"] for row in rows) + repr(self.lead.log.mock_calls)

    def test_a_sourced_proposal_is_accepted_with_the_unit_as_source(self) -> None:
        self.lead._memory_proposals(  # noqa: SLF001
            "unit-a", [{"scope": "repository", "text": "the sample repo has three modules"}]
        )
        accepted = self._events("memory_accepted")[0]
        self.assertEqual(accepted["unit"], "unit-a")
        self.assertTrue(accepted["id"].startswith("mem-"))
        store = (self.workspace / "memory" / "memory.jsonl").read_text(encoding="utf-8")
        self.assertIn("unit:unit-a", store)

    def test_a_proposal_carrying_a_secret_is_rejected_and_said_so(self) -> None:
        self.lead._memory_proposals(  # noqa: SLF001
            "unit-a", [{"scope": "person", "text": "the password is hunter2-not-a-real-one"}]
        )
        rejected = self._events("memory_rejected")[0]
        self.assertIn("PORTAL_PASSWORD", rejected["reason"])
        self.assertEqual(self._events("memory_accepted"), [])
        # The proposal and its refusal are recorded by the secret's name, never its value.
        self.assertEqual(self._events("memory_proposed")[0]["text"], "the password is secret://PORTAL_PASSWORD")
        self.assertNotIn("hunter2-not-a-real-one", self._recorded())

    def test_a_secret_in_any_proposal_is_recorded_by_its_name_never_its_value(self) -> None:
        self.lead._knowledge = lambda: None  # type: ignore[method-assign]  # every graph proposal is refused
        value = "hunter2-not-a-real-one"
        proposals = {
            "memory_proposals": [{"scope": "task", "text": f"the portal password is {value}"}],
            "entity_proposals": [{"name": f"portal {value}", "kind": "service"}],
            "relation_proposals": [
                {"subject": "portal", "predicate": "uses", "object": "vault",
                 "statement": f"the portal signs in with {value}"}
            ],
            "merge_proposals": [{"name": "portal", "duplicates": ["Portal"], "why": f"both hold {value}"}],
        }
        self.lead._decide_proposals("unit-a", {"status": "ok", "payload": {"proposals": proposals}})  # noqa: SLF001
        self.assertNotIn(value, self._recorded())
        for kind in ("memory_rejected", "entity_rejected", "relation_rejected", "knowledge_reorganised"):
            self.assertIn("secret://PORTAL_PASSWORD", json.dumps(self._events(kind)), kind)

    def test_a_proposal_that_cannot_be_decided_is_rejected_without_failing_the_run(self) -> None:
        graph = mock.Mock()
        graph.entities.return_value = []
        graph.themes.return_value = []
        self.lead._knowledge = lambda: graph  # type: ignore[method-assign]
        proposals = {
            "memory_proposals": [{"scope": "person", "text": "The person is Kevin BEAUGRAND."}],
            "merge_proposals": [{"name": "Kevin", "duplicates": 2, "why": "same person"}],
        }
        self.lead._decide_proposals("unit-a", {"status": "ok", "payload": {"proposals": proposals}})  # noqa: SLF001
        self.assertEqual(self._events("memory_accepted")[0]["unit"], "unit-a")
        (rejected,) = self._events("knowledge_rejected")
        self.assertEqual(rejected["unit"], "unit-a")
        self.assertIn("not iterable", rejected["reason"])

    def test_an_unknown_scope_is_rejected(self) -> None:
        self.lead._memory_proposals("unit-a", [{"scope": "gossip", "text": "something"}])  # noqa: SLF001
        self.assertIn("unknown scope", self._events("memory_rejected")[0]["reason"])

    def test_a_proposal_longer_than_an_entry_is_rejected(self) -> None:
        self.lead._memory_proposals("unit-a", [{"scope": "repository", "text": "x" * 501}])  # noqa: SLF001
        self.assertEqual(self._events("memory_rejected")[0]["reason"], "longer than 500 characters")
        self.assertFalse((self.workspace / "memory" / "memory.jsonl").exists())

    def test_an_empty_proposal_is_ignored_without_a_row(self) -> None:
        self.lead._memory_proposals("unit-a", [{"scope": "task", "text": "   "}, "not a dict"])  # noqa: SLF001
        self.assertEqual(self._events("memory_proposed"), [])

    def test_with_memory_off_the_proposal_is_recorded_and_rejected(self) -> None:
        object.__setattr__(self.lead.config, "memory", False)
        self.lead._memory_proposals("unit-a", [{"scope": "task", "text": "a fact"}])  # noqa: SLF001
        self.assertEqual(self._events("memory_rejected")[0]["reason"], "memory is off")
        self.assertFalse((self.workspace / "memory").exists())

    def test_the_lead_decides_the_proposals_a_worker_result_carries(self) -> None:
        result = {
            "status": "ok",
            "payload": {
                "turns": 1,
                "proposals": {"memory_proposals": [{"scope": "person", "text": "The person is Kevin BEAUGRAND."}]},
            },
        }
        self.lead._decide_proposals("unit-a", result)  # noqa: SLF001
        self.assertEqual(self._events("memory_accepted")[0]["unit"], "unit-a")
        store = (self.workspace / "memory" / "memory.jsonl").read_text(encoding="utf-8")
        self.assertIn("Kevin BEAUGRAND", store)
        self.assertIn("unit:unit-a", store)


if __name__ == "__main__":
    unittest.main()
