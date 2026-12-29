"""What the lead does with the entities and relations a unit proposes."""

import unittest
from pathlib import Path
from types import SimpleNamespace

from orchestra.agents.lead import Lead
from orchestra.knowledge import Entity, Relation, check_entity, check_relation


class RecordingRegistry:
    def __init__(self):
        self.rows = []

    def log(self, kind, unit, payload=None):
        self.rows.append((kind, dict(payload or {})))

    def kinds(self):
        return [kind for kind, _ in self.rows]


class QuietLog:
    def emit(self, *args, **kwargs):
        return None


class FakeGraph:
    def __init__(self):
        self.entities_written = []
        self.relations_written = []

    def entities(self):
        return list(self.entities_written)

    def write_entity(self, name, kind, scope, source):
        # The real graph refuses an unknown kind before it writes anything; the fake
        # has to do the same or the lead's rejection path is never exercised.
        check_entity(name, kind, source, None)
        entity = Entity(f"ent-{len(self.entities_written)}", name, kind, scope, source, "2026-12-29T00:00:00Z")
        self.entities_written.append(entity)
        return entity

    def write_relation(self, subject, predicate, statement, object_, source, supersedes=""):
        check_relation(predicate, statement, source, None)
        relation = Relation(
            f"rel-{len(self.relations_written)}", predicate, statement, subject.id, object_.id, source,
            "2026-12-29T00:00:00Z",
        )
        self.relations_written.append(relation)
        return relation


def make_lead(graph):
    lead = Lead.__new__(Lead)  # the proposal path needs no run: no __init__ side effects
    lead.registry = RecordingRegistry()
    lead.log = QuietLog()
    lead.config = SimpleNamespace(memory=True, vault_file=None)
    lead._knowledge = lambda: graph  # type: ignore[method-assign]
    return lead


class ProposalTests(unittest.TestCase):
    def test_an_entity_proposal_is_recorded_then_written(self):
        graph = FakeGraph()
        lead = make_lead(graph)
        lead._knowledge_proposals("u-1", {"entity_proposals": [{"name": "the queue", "kind": "service"}]})
        self.assertEqual(lead.registry.kinds(), ["entity_proposed", "entity_accepted"])
        self.assertEqual([entity.name for entity in graph.entities_written], ["the queue"])
        self.assertEqual(graph.entities_written[0].source, "unit:u-1")

    def test_a_relation_proposal_creates_the_entities_it_names(self):
        graph = FakeGraph()
        lead = make_lead(graph)
        lead._knowledge_proposals(
            "u-1",
            {
                "relation_proposals": [
                    {
                        "subject": "the queue",
                        "predicate": "uses",
                        "statement": "the queue hands work to the scheduler",
                        "object": "the scheduler",
                    }
                ]
            },
        )
        self.assertEqual(sorted(entity.name for entity in graph.entities_written), ["the queue", "the scheduler"])
        self.assertEqual(len(graph.relations_written), 1)
        self.assertEqual(graph.relations_written[0].predicate, "uses")
        self.assertIn("relation_accepted", lead.registry.kinds())

    def test_an_unknown_kind_is_rejected_and_recorded(self):
        graph = FakeGraph()
        lead = make_lead(graph)
        lead._knowledge_proposals("u-1", {"entity_proposals": [{"name": "the queue", "kind": "thingamajig"}]})
        self.assertEqual(graph.entities_written, [])
        self.assertIn("entity_rejected", lead.registry.kinds())

    def test_an_unknown_predicate_is_rejected(self):
        graph = FakeGraph()
        lead = make_lead(graph)
        lead._knowledge_proposals(
            "u-1",
            {"relation_proposals": [{"subject": "a", "predicate": "likes", "statement": "a likes b", "object": "b"}]},
        )
        self.assertEqual(graph.relations_written, [])
        self.assertIn("relation_rejected", lead.registry.kinds())

    def test_without_a_database_nothing_is_written_and_the_reason_is_recorded(self):
        lead = make_lead(None)
        lead._knowledge_proposals("u-1", {"entity_proposals": [{"name": "the queue", "kind": "service"}]})
        kinds = lead.registry.kinds()
        self.assertIn("entity_proposed", kinds)
        self.assertIn("entity_rejected", kinds)
        rejected = [payload for kind, payload in lead.registry.rows if kind == "entity_rejected"]
        self.assertEqual(rejected[0]["reason"], "no knowledge database")

    def test_a_proposal_without_a_name_is_ignored(self):
        graph = FakeGraph()
        lead = make_lead(graph)
        lead._knowledge_proposals("u-1", {"entity_proposals": [{"kind": "service"}]})
        self.assertEqual(lead.registry.kinds(), [])


class LongTermBackendTests(unittest.TestCase):
    def test_the_graph_is_used_when_the_environment_configures_one(self):
        import os

        from orchestra.memory import Neo4jLongTerm

        lead = Lead.__new__(Lead)
        lead.config = SimpleNamespace(memory=True, vault_file=None, memory_dir="", workspace=Path("."))
        previous = {key: os.environ.get(key) for key in ("ORCH_NEO4J_URL", "ORCH_NEO4J_PASSWORD")}
        os.environ["ORCH_NEO4J_URL"] = "http://127.0.0.1:1"
        os.environ["ORCH_NEO4J_PASSWORD"] = "stub-pass"  # noqa: S105 - a fixture, not a secret
        try:
            self.assertIsInstance(lead._long_term(), Neo4jLongTerm)
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_the_file_store_is_used_without_one(self):
        import os

        from orchestra.memory import LongTerm

        lead = Lead.__new__(Lead)
        lead.config = SimpleNamespace(memory=True, vault_file=None, memory_dir="", workspace=Path("."))
        previous = {key: os.environ.get(key) for key in ("ORCH_NEO4J_URL", "ORCH_NEO4J_PASSWORD")}
        for key in previous:
            os.environ.pop(key, None)
        try:
            self.assertIsInstance(lead._long_term(), LongTerm)
        finally:
            for key, value in previous.items():
                if value is not None:
                    os.environ[key] = value

    def test_memory_off_means_no_store_at_all(self):
        lead = Lead.__new__(Lead)
        lead.config = SimpleNamespace(memory=False, vault_file=None, memory_dir="", workspace=Path("."))
        self.assertIsNone(lead._long_term())


if __name__ == "__main__":
    unittest.main()
