"""What the lead does with the entities and relations a unit proposes."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.budget import Budget
from orchestra.contracts import parse_links
from orchestra.knowledge import Entity, Relation, check_entity, check_relation
from orchestra.memory import LongTerm
from orchestra.providers import Completion, ProviderError
from orchestra.vault import Vault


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
    vault = None

    def __init__(self):
        self.entities_written = []
        self.relations_written = []
        self.links = []

    def entities(self):
        return list(self.entities_written)

    def resolve(self, entity_id):
        return entity_id

    def current_relations(self, entity_id=""):
        return [r for r in self.relations_written if entity_id in ("", r.subject, r.object)]

    def link(self, memory_id, entity, source=""):
        return self.link_status(memory_id, entity, source)[0]

    def link_status(self, memory_id, entity, source):
        if any(m == memory_id and e == entity.id for m, e, _ in self.links):
            return True, False
        self.links.append((memory_id, entity.id, source))
        return True, True

    def entities_of(self, memory_id):
        return [e.name for e in self.entities() if any(m == memory_id and key == e.id for m, key, _ in self.links)]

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
    lead._changed_entries = set()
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

    def test_a_name_the_graph_holds_is_reused_not_written_again(self):
        graph = FakeGraph()
        lead = make_lead(graph)
        lead._knowledge_proposals("u-1", {"entity_proposals": [{"name": "the queue", "kind": "service"}]})
        lead._knowledge_proposals(
            "u-2",
            {
                "entity_proposals": [{"name": "The Queue", "kind": "service"}],
                "relation_proposals": [
                    {"subject": "the queue", "predicate": "uses", "statement": "the queue feeds the scheduler",
                     "object": "the scheduler"}
                ],
            },
        )
        self.assertEqual([entity.name for entity in graph.entities_written], ["the queue", "the scheduler"])
        self.assertEqual(graph.relations_written[0].subject, graph.entities_written[0].id)


class LinkTests(unittest.TestCase):
    """The reported bug: entries were kept, but nothing joined them to what they are about."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.store = LongTerm(Path(self._tmp.name))
        self.graph = FakeGraph()
        self.lead = make_lead(self.graph)
        self.lead.config.run_id = "chat-1"
        self.lead.config.model_lead = "test"
        self.lead.provider = mock.Mock()
        # A MagicMock because a model call is now a context manager (#157):
        # the catalog records the prompt in flight before the provider is asked.
        self.lead.catalog = mock.MagicMock()
        self.lead.budget = Budget(10000, 60, 1)
        self.lead._long_term = lambda: self.store  # type: ignore[method-assign]

    def tearDown(self):
        self._tmp.cleanup()

    def _remember(self, *items):
        self.lead.remember = list(items)
        return self.lead._remember()

    def _rows(self, kind):
        return [payload for logged, payload in self.lead.registry.rows if logged == kind]

    def test_review_connects_only_the_group_named_by_the_evidence(self):
        def fact(text, edges):
            links = parse_links({"relations": [
                {"subject": s, "predicate": p, "object": o} for s, p, o in edges
            ]})
            return {"scope": "person", "text": text, **links}

        self._remember(fact("Alex a deux enfants et trois freres.", [
            ("Alex", "owns", "enfants d'Alex"), ("Alex", "owns", "freres d'Alex"),
        ]))
        self.lead.provider.complete.assert_not_called()
        self.lead._changed_entries.clear()
        self.lead.config.run_id = "chat-2"
        names = fact("Les enfants d'Alex s'appellent Lou et Sam.", [
            ("Lou", "related_to", "Alex"), ("Sam", "related_to", "Alex"),
        ])

        def review(**kwargs):
            self.assertEqual(kwargs["tag"], "curate")
            candidates = json.loads(kwargs["user"])["candidates"]
            self.assertEqual({c["subject"] for c in candidates}, {"enfants d'Alex", "freres d'Alex"})
            self.assertTrue(all(c["fact"] == names["text"] for c in candidates))
            return Completion(json.dumps({"links": [
                {"candidate": i, "predicate": "has_member", "reverse": False, "why": "Named in the fact."}
                for i, c in enumerate(candidates) if c["subject"] == "enfants d'Alex"
            ]}), "test", 12, 5)

        self.lead.provider.complete.side_effect = review
        self._remember(names)
        self.lead.provider.complete.assert_not_called()
        self.lead.review_links(self.lead._changed_entries)
        self.assertEqual(self.lead.budget.usage.tokens, 17)
        self.lead._changed_entries.clear()
        self._remember(names)
        self.assertFalse(self.lead._changed_entries)
        entities = {e.id: e.name for e in self.graph.entities()}
        self.assertCountEqual(
            [(entities[r.subject], r.predicate, entities[r.object]) for r in self.graph.current_relations()],
            [("Alex", "owns", "enfants d'Alex"), ("Alex", "owns", "freres d'Alex"),
             ("Lou", "related_to", "Alex"), ("Sam", "related_to", "Alex"),
             ("enfants d'Alex", "has_member", "Lou"), ("enfants d'Alex", "has_member", "Sam")],
        )
        self.assertEqual(len(self.store.current()), 2)
        entry = next(e for e in self.store.current() if e.text == names["text"])
        self.assertEqual({entities[e] for m, e, _ in self.graph.links if m == entry.id},
                         {"Lou", "Sam", "Alex", "enfants d'Alex"})
        self.assertEqual(len(self._rows("knowledge_reorganised")), 2)

    def test_review_of_existing_facts_is_bounded_to_known_ends_and_can_reverse_a_link(self):
        team = self.graph.write_entity("Platform", "concept", "repository", "lead:old")
        app = self.graph.write_entity("App", "service", "repository", "lead:old")
        self.graph.write_relation(team, "owns", "Platform maintains App.", app, "lead:old")
        text = "The cache is part of Platform and serves App."
        self.store.write("repository", text, source="lead:old")
        self.lead.provider.complete.return_value = Completion(json.dumps({"links": [
            {"candidate": 999, "predicate": "uses", "reverse": False, "why": "Not offered."},
            {"candidate": 0, "predicate": "part_of", "reverse": True, "why": "Explicit membership."},
        ]}), "test")
        self._remember({"scope": "repository", "text": text, "about": [
            {"name": "App", "kind": "service"}, {"name": "cache", "kind": "service"},
        ]})
        self.lead.review_links(self.lead._changed_entries)
        self.assertEqual(len(self.store.current()), 1)
        self.assertEqual(len(self.graph.entities()), 3)
        cache = self.graph.entities()[-1]
        link = self.graph.current_relations()[-1]
        self.assertEqual((link.subject, link.predicate, link.object, link.statement),
                         (cache.id, "part_of", team.id, text))
        self.assertEqual([r["accepted"] for r in self._rows("knowledge_reorganised")], [False, True])

    def test_failed_review_does_not_lose_the_worker_fact_or_guess_a_link(self):
        group = self.graph.write_entity("Tools", "concept", "repository", "lead:old")
        app = self.graph.write_entity("App", "service", "repository", "lead:old")
        self.graph.write_relation(app, "uses", "App uses Tools.", group, "lead:old")
        self.lead.provider.complete.side_effect = ProviderError("unavailable")
        self.lead._memory_proposals("worker", [
            {"scope": "repository", "text": "App calls API.", "about": ["App", "API"]},
        ])
        self.lead.provider.complete.assert_not_called()
        self.lead.review_links(self.lead._changed_entries)
        self.assertEqual(len(self.store.current()), 1)
        self.assertEqual(len(self.graph.current_relations()), 1)
        self.assertIn("unavailable", self._rows("knowledge_rejected")[0]["reason"])

    def test_a_correction_while_the_model_is_busy_invalidates_the_candidate(self):
        group = self.graph.write_entity("Tools", "concept", "repository", "lead:old")
        app = self.graph.write_entity("App", "service", "repository", "lead:old")
        self.graph.write_relation(app, "uses", "App uses Tools.", group, "lead:old")
        self._remember({"scope": "repository", "text": "App uses Tools including API.",
                        "about": [{"name": "App"}, {"name": "API"}]})
        (original,) = self.store.current()

        def correct(**kwargs):
            self.store.write("repository", "API is unrelated.", "lead:next", supersedes=original.id)
            return Completion(json.dumps({"links": [
                {"candidate": 0, "predicate": "has_member", "reverse": False, "why": "Previously included."},
            ]}), "test")

        self.lead.provider.complete.side_effect = correct
        self.lead.review_links(self.lead._changed_entries)
        self.assertEqual(len(self.graph.current_relations()), 1)
        self.assertEqual(self._rows("knowledge_reorganised")[0]["detail"], "superseded evidence")

    def test_two_entries_about_one_person_meet_at_one_entity(self):
        notices = self._remember(
            {"scope": "person", "text": "The person's name is Kevin BEAUGRAND.",
             "about": [{"name": "Kevin BEAUGRAND", "kind": "person"}]},
            {"scope": "person", "text": "Kevin BEAUGRAND prefers French.",
             "about": [{"name": "kevin beaugrand", "kind": "person"}, {"name": "French", "kind": "concept"}],
             "relations": [{"subject": "Kevin BEAUGRAND", "predicate": "uses", "object": "French"}]},
        )
        self.assertEqual(notices, [])
        kevin, french = self.graph.entities_written
        self.assertEqual((kevin.name, kevin.kind, kevin.source), ("Kevin BEAUGRAND", "person", "lead:chat-1"))
        ids = {entry.text: entry.id for entry in self.store.current()}
        name, preference = ids["The person's name is Kevin BEAUGRAND."], ids["Kevin BEAUGRAND prefers French."]
        self.assertEqual(
            self.graph.links,
            [(name, kevin.id, "lead:chat-1"), (preference, kevin.id, "lead:chat-1"),
             (preference, french.id, "lead:chat-1")],
        )
        (relation,) = self.graph.relations_written
        self.assertEqual((relation.subject, relation.predicate, relation.object), (kevin.id, "uses", french.id))
        self.assertEqual(relation.statement, "Kevin BEAUGRAND prefers French.")
        self.assertEqual(len(self._rows("memory_linked")), 3)

    def test_a_fact_kept_before_it_had_links_is_linked_not_written_twice(self):
        kept = self.store.write("person", "The person's name is Kevin BEAUGRAND.", source="lead:chat-0")
        # Recall shows the sentence without its scope, so a restatement may not repeat it.
        self._remember(
            {"scope": "task", "text": "the person's name is Kevin BEAUGRAND.",
             "about": [{"name": "Kevin BEAUGRAND", "kind": "person"}]}
        )
        self.assertEqual([entry.id for entry in self.store.current()], [kept.id])
        self.assertEqual(self.graph.links, [(kept.id, self.graph.entities_written[0].id, "lead:chat-1")])
        self.assertEqual(self._rows("memory_exists"), [{"id": kept.id, "scope": "person", "source": "lead:chat-0"}])
        self.assertEqual(self._rows("memory_written"), [])

    def test_without_a_graph_the_entry_is_kept_and_the_missing_link_recorded(self):
        self.lead._knowledge = lambda: None  # type: ignore[method-assign]
        notices = self._remember(
            {"scope": "person", "text": "The person's name is Kevin BEAUGRAND.",
             "about": [{"name": "Kevin BEAUGRAND", "kind": "person"}]}
        )
        self.assertEqual(notices, [])
        self.assertEqual(len(self.store.current()), 1)
        self.assertEqual(self._rows("knowledge_rejected")[0]["reason"], "no knowledge database")

    def test_a_name_holding_a_secret_is_refused_and_never_recorded(self):
        vault_file = Path(self._tmp.name) / "vault.env"
        vault_file.write_text("PORTAL_PASSWORD=hunter2-not-a-real-one # portal\n", encoding="utf-8")
        self.graph.vault = Vault(vault_file)
        self.lead.config.vault_file = str(vault_file)
        self.lead.log = mock.Mock()
        notices = self._remember(
            {"scope": "person", "text": "The person signs in to the portal.",
             "about": [{"name": "portal hunter2-not-a-real-one", "kind": "service"}]}
        )
        self.assertEqual(notices, [])
        self.assertEqual(len(self.store.current()), 1)
        self.assertEqual((self.graph.entities_written, self.graph.links), ([], []))
        (rejected,) = self._rows("knowledge_rejected")
        self.assertEqual(rejected["name"], "portal secret://PORTAL_PASSWORD")
        self.assertIn("secret://PORTAL_PASSWORD", rejected["reason"])
        self.assertNotIn("hunter2-not-a-real-one", repr(self.lead.registry.rows) + repr(self.lead.log.mock_calls))

    def test_a_worker_entry_is_linked_under_its_unit_and_a_bad_link_is_rejected(self):
        self.lead._memory_proposals(
            "u-1",
            [
                {"scope": "repository", "text": "The queue hands work to the scheduler.",
                 "about": [{"name": "the queue", "kind": "service"}]},
                {"scope": "repository", "text": "The scheduler is single-threaded.",
                 "about": [{"name": "the scheduler", "kind": "gadget"}]},
            ],
        )
        (entry,) = self.store.current()
        self.assertEqual(entry.text, "The queue hands work to the scheduler.")
        self.assertEqual(self.graph.links, [(entry.id, self.graph.entities_written[0].id, "unit:u-1")])
        self.assertIn("kind", self._rows("memory_rejected")[0]["reason"])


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
