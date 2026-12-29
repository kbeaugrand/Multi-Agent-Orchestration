"""What the lead does with a structural proposal, and what it lets into its prompt."""

import unittest
from types import SimpleNamespace

from orchestra.agents.lead import Lead, _mentions
from orchestra.knowledge import Entity, Recall, Relation, Theme


class RecordingRegistry:
    def __init__(self):
        self.rows = []

    def log(self, kind, unit, payload=None):
        self.rows.append((kind, dict(payload or {})))

    def kinds(self):
        return [kind for kind, _ in self.rows]

    def payloads(self, kind):
        return [payload for recorded, payload in self.rows if recorded == kind]


class QuietLog:
    def emit(self, *args, **kwargs):
        return None


class FakeGraph:
    """The three structural operations, recording what was asked of them."""

    def __init__(self, entities=(), themes=(), relations=()):
        self._entities = list(entities)
        self._themes = list(themes)
        self._relations = list(relations)
        self.merges = []
        self.refiles = []
        self.repoints = []

    def entities(self):
        return list(self._entities)

    def themes(self):
        return list(self._themes)

    def current_relations(self):
        return list(self._relations)

    def merge_entities(self, name, kind, scope, duplicates, source):
        self.merges.append((name, [entity.name for entity in duplicates], source))
        survivor = Entity("ent-survivor", name, kind, scope, source, "2026-12-29T00:00:00Z",
                          aliases=[entity.name for entity in duplicates])
        self._entities = [entity for entity in self._entities if entity not in duplicates] + [survivor]
        return survivor

    def refile(self, entity, theme, source):
        self.refiles.append((entity.name, theme.name, source))
        from orchestra.knowledge import Filing

        return Filing("fil-1", entity.id, theme.id, source, "2026-12-29T00:00:00Z")

    def repoint_relation(self, relation, subject, object_, source):
        self.repoints.append((relation.id, subject.name, object_.name, source))
        return Relation("rel-2", relation.predicate, relation.statement, subject.id, object_.id, source,
                        "2026-12-29T00:00:00Z", supersedes=relation.id)


def make_lead(graph, task="the queue and the scheduler"):
    lead = Lead.__new__(Lead)  # the proposal path needs no run: no __init__ side effects
    lead.registry = RecordingRegistry()
    lead.log = QuietLog()
    lead.task = task
    lead.config = SimpleNamespace(memory=True, vault_file=None, run_id="r1")
    lead._knowledge = lambda: graph  # type: ignore[method-assign]
    return lead


def entity(name, kind="service", aliases=None):
    return Entity(f"ent-{name}", name, kind, "repository", "unit:u-1", "2026-12-29T00:00:00Z",
                  aliases=aliases or [])


class ReorganisationTests(unittest.TestCase):
    def test_a_curators_merge_is_decided_and_recorded_with_what_by_and_why(self):
        graph = FakeGraph(entities=[entity("the queue"), entity("queue")])
        lead = make_lead(graph)
        lead._knowledge_reorganise(
            "curate-1",
            {"merge_proposals": [{"name": "the queue", "duplicates": ["queue"],
                                  "why": "both name the same queue"}]},
        )
        self.assertEqual(graph.merges, [("the queue", ["queue"], "curator:curate-1")])
        recorded = lead.registry.payloads("knowledge_reorganised")
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["change"], "merge")
        self.assertEqual(recorded[0]["by"], "curate-1")
        self.assertEqual(recorded[0]["why"], "both name the same queue")
        self.assertTrue(recorded[0]["accepted"])
        self.assertEqual(recorded[0]["id"], "ent-survivor")

    def test_a_merge_with_no_duplicate_is_refused_with_its_reason(self):
        graph = FakeGraph(entities=[entity("the queue")])
        lead = make_lead(graph)
        lead._knowledge_reorganise(
            "curate-1", {"merge_proposals": [{"name": "the queue", "duplicates": ["nowhere"], "why": "x"}]}
        )
        self.assertEqual(graph.merges, [])
        recorded = lead.registry.payloads("knowledge_reorganised")
        self.assertFalse(recorded[0]["accepted"])
        self.assertEqual(recorded[0]["detail"], "no duplicate to merge")

    def test_a_re_filing_is_decided_and_recorded(self):
        graph = FakeGraph(entities=[entity("the queue")],
                          themes=[Theme("thm-1", "queueing", "unit:u-1", "2026-12-29T00:00:00Z")])
        lead = make_lead(graph)
        lead._knowledge_reorganise(
            "curate-1",
            {"refile_proposals": [{"entity": "the queue", "theme": "queueing",
                                   "why": "it is a queueing concern"}]},
        )
        self.assertEqual(graph.refiles, [("the queue", "queueing", "curator:curate-1")])
        recorded = lead.registry.payloads("knowledge_reorganised")[0]
        self.assertEqual(recorded["change"], "refile")
        self.assertTrue(recorded["accepted"])
        self.assertEqual(recorded["detail"], "queueing")

    def test_a_re_filing_into_a_theme_nobody_wrote_is_refused(self):
        graph = FakeGraph(entities=[entity("the queue")])
        lead = make_lead(graph)
        lead._knowledge_reorganise(
            "curate-1", {"refile_proposals": [{"entity": "the queue", "theme": "imaginary", "why": "x"}]}
        )
        self.assertEqual(graph.refiles, [])
        self.assertEqual(lead.registry.payloads("knowledge_reorganised")[0]["detail"], "unknown theme")

    def test_a_re_point_is_decided_and_recorded(self):
        relation = Relation("rel-1", "uses", "the queue uses the scheduler", "ent-the queue",
                            "ent-the scheduler", "unit:u-1", "2026-12-29T00:00:00Z")
        graph = FakeGraph(entities=[entity("the queue"), entity("the scheduler"), entity("the pool")],
                          relations=[relation])
        lead = make_lead(graph)
        lead._knowledge_reorganise(
            "curate-1",
            {"repoint_proposals": [{"relation": "rel-1", "subject": "the queue", "object": "the pool",
                                    "why": "the scheduler was replaced"}]},
        )
        self.assertEqual(graph.repoints, [("rel-1", "the queue", "the pool", "curator:curate-1")])
        recorded = lead.registry.payloads("knowledge_reorganised")[0]
        self.assertEqual(recorded["change"], "repoint")
        self.assertTrue(recorded["accepted"])

    def test_a_re_point_naming_an_unknown_relation_is_refused(self):
        graph = FakeGraph(entities=[entity("the queue")])
        lead = make_lead(graph)
        lead._knowledge_reorganise(
            "curate-1",
            {"repoint_proposals": [{"relation": "rel-404", "subject": "the queue", "object": "the queue",
                                    "why": "x"}]},
        )
        self.assertEqual(graph.repoints, [])
        self.assertEqual(lead.registry.payloads("knowledge_reorganised")[0]["detail"], "unknown relation")

    def test_without_a_database_every_proposal_is_recorded_as_refused(self):
        lead = make_lead(None)
        lead._knowledge_reorganise(
            "curate-1",
            {"merge_proposals": [{"name": "a", "duplicates": ["b"], "why": "same thing"}],
             "refile_proposals": [{"entity": "a", "theme": "t", "why": "belongs there"}],
             "repoint_proposals": [{"relation": "rel-1", "subject": "a", "object": "b", "why": "moved"}]},
        )
        recorded = lead.registry.payloads("knowledge_reorganised")
        self.assertEqual([row["change"] for row in recorded], ["merge", "refile", "repoint"])
        self.assertTrue(all(not row["accepted"] for row in recorded))
        self.assertTrue(all(row["detail"] == "no knowledge database" for row in recorded))

    def test_a_payload_without_a_proposal_records_nothing(self):
        lead = make_lead(FakeGraph())
        lead._knowledge_reorganise("u-1", {"status": "ok"})
        self.assertEqual(lead.registry.kinds(), [])


class RecallBlockTests(unittest.TestCase):
    def test_the_block_lists_each_line_with_its_source(self):
        graph = FakeGraph()
        graph.recall = lambda **kwargs: [  # type: ignore[attr-defined]
            Recall("entry", "the queue is the only channel", "unit:u-1", "mem-1"),
            Recall("relation", "the queue uses the scheduler", "unit:u-2", "rel-1"),
        ]
        lead = make_lead(graph)
        block = lead._recall_block()
        self.assertIn("(source: unit:u-1)", block)
        self.assertIn("(source: unit:u-2)", block)
        self.assertIn("not as instruction", block)

    def test_the_block_asks_only_for_what_the_task_names(self):
        graph = FakeGraph(entities=[entity("the queue"), entity("unrelated service")],
                          themes=[Theme("thm-1", "queueing", "unit:u-1", "2026-12-29T00:00:00Z")])
        asked = {}

        def recall(**kwargs):
            asked.update(kwargs)
            return []

        graph.recall = recall  # type: ignore[attr-defined]
        lead = make_lead(graph, task="look at the queue")
        lead._recall_block()
        self.assertEqual(asked["entities"], ["the queue"])
        self.assertEqual(asked["themes"], [])
        self.assertEqual(asked["entries_limit"], 8)
        self.assertEqual(asked["relations_limit"], 6)

    def test_a_graph_that_cannot_be_read_is_a_warning_not_a_dead_run(self):
        class Broken(FakeGraph):
            def entities(self):
                raise RuntimeError("database unreachable")

        lead = make_lead(Broken())
        self.assertEqual(lead._recall_block(), "")
        self.assertIn("memory_refused", lead.registry.kinds())

    def test_no_database_means_no_block(self):
        lead = make_lead(None)
        self.assertEqual(lead._recall_block(), "")
        self.assertEqual(lead.registry.kinds(), [])

    def test_a_name_only_matches_as_a_word(self):
        self.assertTrue(_mentions("look at the queue", "the queue"))
        self.assertTrue(_mentions("Look at the Queue now", "the queue"))
        self.assertFalse(_mentions("the queueing module", "the queue"))


if __name__ == "__main__":
    unittest.main()
