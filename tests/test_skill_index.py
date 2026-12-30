"""Skills in the vector store: found by what they are for, and honest when there is no index (#194).

Kevin's requirement: a skill that can only be listed by name is a file the agent never opens.
These tests cover the index itself - one vector per version, a match by paraphrase, the
threshold that refuses a near miss, and the offline path that says it did not search - and the
report line that tells a reader which of those happened.
"""

from __future__ import annotations

import unittest

from orchestra.observability import render_report
from orchestra.semantic import Hit
from orchestra.skills.index import SkillIndex, item_for, parse_skill_id, skill_id

GOOD_ROW = {
    "name": "weekly-inventory",
    "version": 2,
    "description": "Use when someone asks for a file inventory of a repository tree",
    "task_kind": "generic",
    "digest": "abc123",
    "gate": "passed",
    "path": "skills/weekly-inventory",
}


class _Store:
    """A vector store that answers with what the test told it to, and remembers what it was given."""

    def __init__(self, hits: list[Hit] | None = None) -> None:
        self.hits = hits if hits is not None else []
        self.written: list = []
        self.dropped: list[str] = []
        self.queries: list[tuple[str, tuple[str, ...], int]] = []

    def upsert(self, items: list) -> bool:
        self.written.extend(items)
        return True

    def drop(self, ids: list[str]) -> bool:
        self.dropped.extend(ids)
        return True

    def search(self, query: str, kinds: object = (), limit: int = 0) -> list[Hit] | None:
        self.queries.append((query, tuple(kinds), limit))  # type: ignore[arg-type]
        return self.hits


class _Broken:
    def upsert(self, items: list) -> bool:  # noqa: ARG002
        return False

    def drop(self, ids: list[str]) -> bool:  # noqa: ARG002
        return False

    def search(self, query: str, kinds: object = (), limit: int = 0) -> None:  # noqa: ARG002
        return None


class IdTest(unittest.TestCase):
    def test_an_id_carries_the_name_and_the_version(self) -> None:
        self.assertEqual(skill_id("weekly-inventory", 3), "skill:weekly-inventory:v3")
        self.assertEqual(parse_skill_id("skill:weekly-inventory:v3"), ("weekly-inventory", 3))

    def test_something_that_is_not_a_skill_id_is_refused(self) -> None:
        self.assertIsNone(parse_skill_id("memory:run-0042"))
        self.assertIsNone(parse_skill_id("skill:weekly-inventory"))


class ItemTest(unittest.TestCase):
    def test_what_is_embedded_is_the_name_the_description_and_the_procedure(self) -> None:
        item = item_for(
            name="weekly-inventory",
            version=2,
            description="Use when someone asks for a file inventory",
            task_kind="generic",
            procedure="1. List the tree two levels deep.",
        )
        self.assertEqual(item.id, "skill:weekly-inventory:v2")
        self.assertEqual(item.kind, "skill")
        self.assertEqual(item.scope, "generic")
        self.assertIn("file inventory", item.text)
        self.assertIn("two levels deep", item.text)


class IndexTest(unittest.TestCase):
    def test_a_registered_version_is_embedded_once_with_its_own_id(self) -> None:
        store = _Store()
        index = SkillIndex(store)  # type: ignore[arg-type]
        self.assertTrue(index.index(name="weekly-inventory", version=2, description="d", task_kind="generic"))
        self.assertEqual([item.id for item in store.written], ["skill:weekly-inventory:v2"])

    def test_registering_the_same_version_again_replaces_its_own_vector(self) -> None:
        store = _Store()
        index = SkillIndex(store)  # type: ignore[arg-type]
        index.index(name="weekly-inventory", version=2, description="first", task_kind="generic")
        index.index(name="weekly-inventory", version=2, description="second", task_kind="generic")
        self.assertEqual([item.id for item in store.written], ["skill:weekly-inventory:v2"] * 2)

    def test_a_paraphrase_still_finds_the_skill_and_records_its_score(self) -> None:
        store = _Store([Hit("skill:weekly-inventory:v2", "skill", 0.12)])
        index = SkillIndex(store)  # type: ignore[arg-type]
        match, why = index.best("list every file in the repo and say what is odd")
        self.assertEqual(why, "")
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual((match.name, match.version), ("weekly-inventory", 2))
        self.assertAlmostEqual(match.score, 0.88, places=4)
        self.assertEqual(store.queries[0][1], ("skill",))

    def test_a_near_miss_below_the_threshold_is_not_offered_and_says_why(self) -> None:
        store = _Store([Hit("skill:weekly-inventory:v2", "skill", 0.80)])
        index = SkillIndex(store, min_score=0.35)  # type: ignore[arg-type]
        match, why = index.best("write the quarterly tax summary")
        self.assertIsNone(match)
        self.assertIn("0.35", why)

    def test_a_vector_that_is_not_a_skill_is_ignored(self) -> None:
        store = _Store([Hit("memory:run-0042", "memory", 0.01)])
        index = SkillIndex(store)  # type: ignore[arg-type]
        match, _ = index.best("anything")
        self.assertIsNone(match)

    def test_without_a_vector_api_the_index_says_it_did_not_search(self) -> None:
        index = SkillIndex(None)
        self.assertFalse(index.available)
        self.assertIsNone(index.search("list the tree"))
        match, why = index.best("list the tree")
        self.assertIsNone(match)
        self.assertEqual(why, "the index was not consulted")
        self.assertFalse(index.index(name="weekly-inventory", version=1))

    def test_a_store_that_cannot_answer_is_not_read_as_nothing_near(self) -> None:
        index = SkillIndex(_Broken())  # type: ignore[arg-type]
        self.assertIsNone(index.search("list the tree"))
        match, why = index.best("list the tree")
        self.assertIsNone(match)
        self.assertIn("could not be reached", why)

    def test_reindexing_embeds_every_validated_version_and_skips_a_rejected_one(self) -> None:
        store = _Store()
        index = SkillIndex(store)  # type: ignore[arg-type]
        rejected = {**GOOD_ROW, "name": "thin", "gate": "rejected"}
        counts = index.reindex([GOOD_ROW, rejected], {"skills/weekly-inventory": "1. List the tree."})
        self.assertEqual(counts["indexed"], 1)
        self.assertEqual([item.id for item in store.written], ["skill:weekly-inventory:v2"])
        self.assertIn("List the tree", store.written[0].text)


class ReportTest(unittest.TestCase):
    def _report(self, search: dict) -> str:
        return render_report(
            run_id="run-0042",
            task="inventory",
            status="accepted",
            plan_markdown="",
            tasks=[],
            verdicts=[],
            metrics={},
            skill=None,
            skill_search=search,
        )

    def test_the_report_says_what_the_index_offered_and_at_what_score(self) -> None:
        body = self._report({"queried": True, "matched": "weekly-inventory", "score": 0.88, "reason": ""})
        self.assertIn("weekly-inventory", body)
        self.assertIn("0.88", body)

    def test_the_report_says_when_the_index_was_not_consulted(self) -> None:
        body = self._report({"queried": False, "matched": "", "score": 0.0, "reason": "the index was not consulted"})
        self.assertIn("not consulted", body)


if __name__ == "__main__":
    unittest.main()
