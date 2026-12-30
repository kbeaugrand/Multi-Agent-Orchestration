"""Curation over skills: duplicates and superseded versions, decided and recorded (#194).

The catalogue can list what exists. It cannot say that two skills are the same procedure
written twice, or that an older version is superseded - that is a judgement, so the curator
makes it, the decision is recorded with its reason, and a retired skill keeps its row and its
words while leaving the reusable set and the index.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.budget import Budget
from orchestra.catalog import open_catalog
from orchestra.config import Config
from orchestra.registry import Registry
from orchestra.skills.index import SkillIndex


class _Provider:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls: list[str] = []

    def complete(self, *, tag: str, system: str, user: str, model: str = "", metadata: object = None):  # noqa: ANN001, ARG002
        self.calls.append(tag)
        return SimpleNamespace(text=self.text, model="mock-lead", tokens_in=5, tokens_out=6)


class _Store:
    def __init__(self) -> None:
        self.dropped: list[str] = []
        self.written: list = []

    def upsert(self, items: list) -> bool:
        self.written.extend(items)
        return True

    def drop(self, ids: list[str]) -> bool:
        self.dropped.extend(ids)
        return True

    def search(self, query: str, kinds: object = (), limit: int = 0):  # noqa: ANN001, ARG002
        return []


def _row(name: str, version: int, gate: str = "passed", kind: str = "generic") -> dict:
    return {
        "name": name,
        "version": version,
        "task_kind": kind,
        "description": f"Use when {name} work is needed",
        "path": f"skills/{name}",
        "digest": f"sha-{name}-{version}",
        "gate": gate,
    }


class SkillReviewTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(self.workspace / "runs" / "r1" / "registry.sqlite", "r1")
        self.catalog = open_catalog(self.workspace)
        self.store = _Store()
        self.lead = Lead.__new__(Lead)
        self.lead.task = ""
        self.lead.registry = self.registry
        self.lead.catalog = self.catalog
        self.lead.log = mock.Mock()
        self.lead.budget = Budget(token_limit=100_000, wallclock_limit_s=600, unit_limit=4)
        config = Config.__new__(Config)
        for name, value in (("workspace", self.workspace), ("vault_file", ""), ("run_id", "r1"),
                            ("model_lead", "mock-lead"), ("token_budget", 100_000)):
            object.__setattr__(config, name, value)
        self.lead.config = config
        self.lead._skill_index_obj = SkillIndex(self.store)  # type: ignore[arg-type]

    def tearDown(self) -> None:
        self.catalog.close()
        self.registry.close()
        self._tmp.cleanup()

    def _register(self, *rows: dict) -> None:
        for row in rows:
            self.catalog.append(
                session_id="r1",
                actor="skill-writer",
                kind="skill_registered",
                data=dict(row),
            )

    def _answer(self, text: str) -> None:
        self.lead.provider = _Provider(text)

    def _reviews(self) -> list[dict]:
        rows = self.registry._conn.execute(  # noqa: SLF001 - reading the log is the assertion
            "SELECT payload FROM events WHERE kind='knowledge_reorganised' ORDER BY seq"
        ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def _gates(self) -> dict[tuple[str, int], str]:
        return {(row["name"], row["version"]): row["gate"] for row in self.catalog.skills()}

    def test_one_skill_is_not_worth_a_model_call(self) -> None:
        self._register(_row("weekly-inventory", 1))
        self._answer(json.dumps({"skill_proposals": []}))
        self.lead.review_skills()
        self.assertEqual(self.lead.provider.calls, [])

    def test_a_superseded_version_is_retired_with_its_reason_and_leaves_the_index(self) -> None:
        self._register(_row("weekly-inventory", 1), _row("weekly-inventory", 2))
        self._answer(json.dumps({"skill_proposals": [
            {"action": "retire", "name": "weekly-inventory", "version": 1,
             "why": "version 2 keeps every step and adds the symlink trap"},
        ]}))
        self.lead.review_skills()
        self.assertEqual(self._gates()[("weekly-inventory", 1)], "retired")
        self.assertEqual(self._gates()[("weekly-inventory", 2)], "passed")
        self.assertEqual(self.store.dropped, ["skill:weekly-inventory:v1"])
        self.assertIn("adds the symlink trap", self._reviews()[0]["why"])
        self.assertTrue(self._reviews()[0]["accepted"])

    def test_a_duplicate_is_merged_by_retiring_the_copy_and_keeping_the_one_named(self) -> None:
        self._register(_row("weekly-inventory", 1), _row("repo-inventory", 1))
        self._answer(json.dumps({"skill_proposals": [
            {"action": "merge", "keep": {"name": "weekly-inventory", "version": 1},
             "drop": [{"name": "repo-inventory", "version": 1}],
             "why": "both list a repository tree by extension and report the outliers"},
        ]}))
        self.lead.review_skills()
        self.assertEqual(self._gates()[("repo-inventory", 1)], "retired")
        self.assertEqual(self._gates()[("weekly-inventory", 1)], "passed")
        self.assertEqual(self.store.dropped, ["skill:repo-inventory:v1"])

    def test_a_merge_cannot_drop_the_version_it_keeps(self) -> None:
        self._register(_row("weekly-inventory", 1), _row("repo-inventory", 1))
        self._answer(json.dumps({"skill_proposals": [
            {"action": "merge", "keep": {"name": "weekly-inventory", "version": 1},
             "drop": [{"name": "weekly-inventory", "version": 1}], "why": "same thing"},
        ]}))
        self.lead.review_skills()
        self.assertEqual(self._gates()[("weekly-inventory", 1)], "passed")
        self.assertFalse(self._reviews()[0]["accepted"])

    def test_a_proposal_without_a_reason_is_refused_and_recorded(self) -> None:
        self._register(_row("weekly-inventory", 1), _row("weekly-inventory", 2))
        self._answer(json.dumps({"skill_proposals": [
            {"action": "retire", "name": "weekly-inventory", "version": 1, "why": "  "},
        ]}))
        self.lead.review_skills()
        self.assertEqual(self._gates()[("weekly-inventory", 1)], "passed")
        self.assertFalse(self._reviews()[0]["accepted"])

    def test_a_skill_the_catalogue_does_not_hold_is_refused(self) -> None:
        self._register(_row("weekly-inventory", 1), _row("repo-inventory", 1))
        self._answer(json.dumps({"skill_proposals": [
            {"action": "retire", "name": "ghost-skill", "version": 3, "why": "it duplicates nothing here"},
        ]}))
        self.lead.review_skills()
        self.assertEqual(self._gates()[("weekly-inventory", 1)], "passed")
        self.assertFalse(self._reviews()[0]["accepted"])

    def test_an_answer_that_is_not_a_bounded_list_warns_instead_of_retiring_anything(self) -> None:
        self._register(_row("weekly-inventory", 1), _row("repo-inventory", 1))
        self._answer(json.dumps({"skill_proposals": {"retire": "everything"}}))
        self.lead.review_skills()
        self.assertEqual(self._gates()[("weekly-inventory", 1)], "passed")
        self.assertEqual(self.store.dropped, [])
        self.lead.log.emit.assert_called()  # the warning is the run's only trace


if __name__ == "__main__":
    unittest.main()
