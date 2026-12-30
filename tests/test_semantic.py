"""Semantic memory: the vector index, the hybrid recall and the way writes keep them in step.

Nothing here needs a model server or a store: each client takes an opener, and the graph is a
table that answers the shapes of query the code asks. The same paths were run against a real
SeaweedFS, Neo4j and LM Studio when the feature was written.
"""

import io
import json
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from orchestra import semantic
from orchestra.knowledge import KnowledgeGraph, Recall, SemanticRecall
from orchestra.memory import MemoryError_, Neo4jLongTerm, open_long_term
from orchestra.semantic import (
    Embedder,
    Hit,
    Item,
    Reranker,
    SemanticConfig,
    SemanticError,
    SemanticIndex,
    VectorStore,
    config_from_env,
)

DIM = 4
ENV = {
    "ORCH_EMBED_MODEL": "embed-model",
    "ORCH_RERANK_MODEL": "rerank-model",
    "ORCH_BASE_URL": "http://models.test:1234/v1",
    "ORCH_VECTOR_URL": "http://store.test:8333",
    "ORCH_VECTOR_ACCESS_KEY": "memory-key",
    "ORCH_VECTOR_SECRET_KEY": "memory-secret",
    "ORCH_EMBED_DIM": str(DIM),
}


def make_config(**changes):
    env = dict(ENV)
    config = config_from_env(env)
    assert config is not None
    return SemanticConfig(**{**config.__dict__, **changes})


class Response:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


class Opener:
    """Answers each request from a function and keeps what was sent."""

    def __init__(self, answer):
        self.answer = answer
        self.requests = []

    def __call__(self, request, timeout=None):
        body = json.loads(request.data.decode("utf-8")) if request.data else None
        self.requests.append((request.full_url, dict(request.header_items()), body))
        result = self.answer(request.full_url, body)
        if isinstance(result, int):
            raise urllib.error.HTTPError(request.full_url, result, "refused", {}, io.BytesIO(b'{"code":"x"}'))
        return Response(result)


class ConfigTests(unittest.TestCase):
    def test_without_a_model_the_feature_is_off(self):
        self.assertIsNone(config_from_env({}))
        self.assertIsNone(config_from_env({"ORCH_EMBED_MODEL": "  "}))

    def test_a_model_without_the_rest_says_what_is_missing(self):
        with self.assertRaisesRegex(SemanticError, "ORCH_VECTOR_URL"):
            config_from_env({"ORCH_EMBED_MODEL": "m", "ORCH_BASE_URL": "http://models.test/v1"})
        with self.assertRaisesRegex(SemanticError, "ORCH_VECTOR_ACCESS_KEY"):
            config_from_env({k: v for k, v in ENV.items() if "KEY" not in k})

    def test_the_embedding_host_must_be_an_allowed_one(self):
        with self.assertRaisesRegex(SemanticError, "ORCH_ALLOWED_HOSTS"):
            config_from_env({**ENV, "ORCH_ALLOWED_HOSTS": "somewhere.else"})
        self.assertIsNotNone(config_from_env({**ENV, "ORCH_ALLOWED_HOSTS": "models.test"}))

    def test_names_and_numbers_are_validated(self):
        with self.assertRaisesRegex(SemanticError, "ORCH_VECTOR_BUCKET"):
            config_from_env({**ENV, "ORCH_VECTOR_BUCKET": "Not Valid"})
        for dim in ("many", "4.5", "nan", "inf"):
            with self.subTest(dim=dim), self.assertRaisesRegex(SemanticError, "ORCH_EMBED_DIM"):
                config_from_env({**ENV, "ORCH_EMBED_DIM": dim})
        self.assertEqual(config_from_env({**ENV, "ORCH_RECALL_CANDIDATES": "5000"}).candidates, 100)

    def test_another_model_or_dimension_is_another_index(self):
        base = config_from_env(ENV).index_name
        self.assertEqual(config_from_env(ENV).index_name, base)
        self.assertNotEqual(config_from_env({**ENV, "ORCH_EMBED_MODEL": "other"}).index_name, base)
        self.assertNotEqual(config_from_env({**ENV, "ORCH_EMBED_DIM": "8"}).index_name, base)


class ModelClientTests(unittest.TestCase):
    def test_the_embedder_batches_orders_and_checks_the_dimension(self):
        def answer(_url, body):
            rows = [{"index": position, "embedding": [float(len(text))] * DIM}
                    for position, text in enumerate(body["input"])]
            return {"data": list(reversed(rows))}

        opener = Opener(answer)
        vectors = Embedder(make_config(), opener).embed([("x" * n) for n in range(1, 21)])
        self.assertEqual([vector[0] for vector in vectors], [float(n) for n in range(1, 21)])
        self.assertEqual(len(opener.requests), 2, "20 texts are a batch of 16 and a batch of 4")
        self.assertTrue(opener.requests[0][0].endswith("/embeddings"))
        with self.assertRaisesRegex(SemanticError, "dimensions"):
            Embedder(make_config(dimension=8), opener).embed(["x"])

    def test_a_text_past_the_window_is_clipped_and_the_clip_is_reported(self):
        config = config_from_env({**ENV, "ORCH_EMBED_MAX_CHARS": "600"})
        self.assertEqual(config.max_chars, 600)
        with self.assertRaisesRegex(SemanticError, "ORCH_EMBED_MAX_CHARS"):
            config_from_env({**ENV, "ORCH_EMBED_MAX_CHARS": "10"})
        opener = Opener(lambda _u, body: {"data": [{"index": i, "embedding": [1.0] * DIM}
                                                   for i, _ in enumerate(body["input"])]})
        warnings = []
        index = SemanticIndex(config, embedder=Embedder(config, opener), store=FakeStore(), warn=warnings.append)
        self.assertTrue(index.upsert([Item("mem-long", "memory", "a" * 900), Item("mem-short", "memory", "b")]))
        self.assertEqual([len(text) for text in opener.requests[0][2]["input"]], [600, 1])
        self.assertEqual(len(warnings), 1)
        self.assertIn("mem-long is 900 characters", warnings[0])

    def test_a_long_multilingual_input_keeps_its_tail_and_the_next_nodes_position(self):
        def answer(_url, body):
            return {"data": [{"index": i, "embedding": [float(text.endswith("!"))] * DIM}
                             for i, text in enumerate(body["input"])]}

        opener = Opener(answer)
        text = "\U0001f310" * 3000 + "!"
        vectors = Embedder(make_config(), opener).embed([text, "next"])
        parts = opener.requests[0][2]["input"]
        self.assertTrue(all(len(part.encode()) <= 8190 for part in parts))
        self.assertEqual("".join(parts[:-1]), text)
        self.assertEqual(len(vectors), 2)
        self.assertGreater(vectors[0][0], 0)
        self.assertEqual(vectors[1], [0.0] * DIM)

    def test_duplicate_positions_cannot_attach_a_vector_to_the_wrong_node(self):
        opener = Opener(lambda _u, _b: {"data": [{"index": 0, "embedding": [1.0] * DIM}] * 2})
        with self.assertRaisesRegex(SemanticError, "indexes"):
            Embedder(make_config(), opener).embed(["first", "second"])

    def test_the_reranker_answers_yes_no_or_nothing(self):
        answers = iter(["yes", " no", "maybe"])
        opener = Opener(lambda _u, _b: {"choices": [{"text": next(answers)}]})
        reranker = Reranker(make_config(), opener)
        verdicts = [reranker.judge_one("task", "note", 5) for _ in range(3)]
        self.assertEqual(verdicts, [True, False, None])
        url, _, body = opener.requests[0]
        self.assertTrue(url.endswith("/completions"))
        self.assertEqual(body["max_tokens"], 1)
        self.assertIn("<Query>: task", body["prompt"])
        self.assertIn("<Document>: note", body["prompt"])


class VectorStoreTests(unittest.TestCase):
    def setUp(self):
        VectorStore._ensured.clear()
        self.addCleanup(VectorStore._ensured.clear)
        self.now = lambda: datetime(2026, 12, 29, 10, 0, 0, tzinfo=timezone.utc)

    def store(self, answer=lambda _u, _b: {}):
        opener = Opener(answer)
        return VectorStore(make_config(), opener, self.now), opener

    def test_a_request_is_signed_for_the_vector_service_and_holds_no_text(self):
        store, opener = self.store()
        store.put([(Item("mem-1", "memory", "a secret-looking sentence", "repository"), [0.1] * DIM)])
        url, headers, body = opener.requests[0]
        self.assertEqual(url, "http://store.test:8333/PutVectors")
        authorization = headers["Authorization"]
        self.assertIn("Credential=memory-key/20261229/us-east-1/s3vectors/aws4_request", authorization)
        self.assertIn("X-amz-content-sha256", headers)
        vector = body["vectors"][0]
        self.assertEqual(vector["key"], "mem-1")
        self.assertEqual(vector["metadata"]["kind"], "memory")
        self.assertEqual(vector["metadata"]["scope"], "repository")
        self.assertNotIn("sentence", json.dumps(body), "the index must hold vectors, not words")

    def test_vectors_go_in_small_batches(self):
        store, opener = self.store()
        store.put([(Item(f"mem-{n}", "memory", f"text {n}"), [0.0] * DIM) for n in range(20)])
        self.assertEqual([len(body["vectors"]) for _, _, body in opener.requests], [8, 8, 4])

    def test_creating_what_exists_is_fine_and_done_once(self):
        def answer(url, _body):
            return 409 if url.endswith(("CreateVectorBucket", "CreateIndex")) else {}

        store, opener = self.store(answer)
        store.ensure()
        store.ensure()
        self.assertEqual(
            [url.rsplit("/", 1)[1] for url, _, _ in opener.requests], ["CreateVectorBucket", "CreateIndex"]
        )
        index = opener.requests[1][2]
        self.assertEqual((index["dimension"], index["distanceMetric"]), (DIM, "cosine"))
        self.assertEqual(index["indexName"], make_config().index_name)

    def test_a_missing_index_is_created_again_on_the_next_use(self):
        store, opener = self.store(lambda url, _b: 404 if url.endswith("QueryVectors") else {})
        store.ensure()
        with self.assertRaises(semantic.VectorError):
            store.query([0.0] * DIM, 3)
        store.ensure()
        self.assertEqual(sum(url.endswith("CreateIndex") for url, _, _ in opener.requests), 2)

    def test_a_query_filters_on_kind_only_when_it_narrows(self):
        store, opener = self.store(lambda _u, _b: {"vectors": [
            {"key": "b", "distance": 0.4, "metadata": {"kind": "entity"}},
            {"key": "a", "distance": 0.1, "metadata": {"kind": "memory"}},
        ]})
        hits = store.query([0.0] * DIM, 5, ())
        self.assertEqual([hit.id for hit in hits], ["a", "b"], "closest first")
        store.query([0.0] * DIM, 5, ("memory", "entity", "relation"))
        store.query([0.0] * DIM, 5, ("memory",))
        filters = [body.get("filter") for _, _, body in opener.requests]
        self.assertEqual(filters, [None, None, {"kind": {"$in": ["memory"]}}])

    def test_digests_read_what_each_key_was_made_from(self):
        store, _ = self.store(lambda _u, _b: {"vectors": [{"key": "mem-1", "metadata": {"sha": "abc"}}]})
        self.assertEqual(store.digests(["mem-1", "mem-2"]), {"mem-1": "abc"})

    def test_a_missing_distance_does_not_turn_a_malformed_hit_into_the_best_match(self):
        store, _ = self.store(lambda _u, _b: {"vectors": [{"key": "mem-1", "metadata": {"kind": "memory"}}]})
        index, warnings = make_index(store=store)
        self.assertIsNone(index.search("task"))
        self.assertIn("cosine distance", warnings[0])


class FakeEmbedder:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def embed(self, texts):
        self.calls.append(list(texts))
        if self.fail:
            raise SemanticError("model down")
        return [[1.0] * DIM for _ in texts]


class FakeStore:
    def __init__(self, hits=(), digests=None, fail=False):
        self.hits = list(hits)
        self.known = dict(digests or {})
        self.fail = fail
        self.put_ids = []
        self.deleted = []
        self.queries = []

    def ensure(self):
        if self.fail:
            raise semantic.VectorError("store down")

    def put(self, rows):
        self.put_ids += [item.id for item, _ in rows]

    def delete(self, keys):
        self.deleted += keys

    def digests(self, keys):
        return {key: self.known[key] for key in keys if key in self.known}

    def query(self, vector, top_k, kinds):
        self.queries.append((top_k, tuple(kinds)))
        return list(self.hits)


class FakeReranker:
    def __init__(self, verdicts):
        self.verdicts = verdicts

    def judge_one(self, _query, document, _timeout):
        verdict = self.verdicts.get(document, None)
        if isinstance(verdict, Exception):
            raise verdict
        return verdict


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_index(config=None, *, embedder=None, store=None, reranker=None, clock=None):
    warnings = []
    index = SemanticIndex(
        config or make_config(),
        embedder=embedder or FakeEmbedder(),
        store=store or FakeStore(),
        reranker=reranker,
        warn=warnings.append,
        clock=clock or Clock(),
    )
    return index, warnings


class IndexResilienceTests(unittest.TestCase):
    def test_a_write_that_cannot_reach_the_index_is_a_warning_not_an_error(self):
        index, warnings = make_index(embedder=FakeEmbedder(fail=True))
        self.assertFalse(index.upsert([Item("mem-1", "memory", "text")]))
        self.assertEqual(len(warnings), 1)
        self.assertIn("carries on without it", warnings[0])

    def test_a_failing_backend_is_left_alone_for_a_while_then_tried_again(self):
        clock = Clock()
        embedder = FakeEmbedder(fail=True)
        index, warnings = make_index(embedder=embedder, clock=clock)
        index.upsert([Item("mem-1", "memory", "text")])
        index.upsert([Item("mem-2", "memory", "text")])
        self.assertEqual(len(embedder.calls), 1, "the second write must not wait on a backend known to be down")
        self.assertIsNone(index.search("anything"))
        self.assertEqual(len(warnings), 1, "one gap is one warning")
        clock.now += semantic.COOLDOWN_S + 1
        embedder.fail = False
        self.assertTrue(index.upsert([Item("mem-3", "memory", "text")]))

    def test_empty_is_not_the_same_as_unavailable(self):
        index, _ = make_index(store=FakeStore(hits=[]))
        self.assertEqual(index.search("a task"), [])
        failing, _ = make_index(store=FakeStore(fail=True))
        self.assertIsNone(failing.search("a task"))
        self.assertEqual(index.search("   "), [])

    def test_a_distance_limit_drops_what_is_too_far(self):
        hits = [Hit("a", "memory", 0.2), Hit("b", "memory", 0.9)]
        index, _ = make_index(make_config(max_distance=0.5), store=FakeStore(hits=hits))
        self.assertEqual([hit.id for hit in index.search("task")], ["a"])

    def test_text_without_words_is_not_indexed(self):
        embedder = FakeEmbedder()
        index, _ = make_index(embedder=embedder)
        self.assertTrue(index.upsert([Item("mem-1", "memory", "   ")]))
        self.assertEqual(embedder.calls, [])


class JudgeTests(unittest.TestCase):
    def test_each_candidate_is_judged_and_a_failure_leaves_only_that_one_unjudged(self):
        reranker = FakeReranker({"a": True, "b": False, "c": SemanticError("slow")})
        index, warnings = make_index(reranker=reranker)
        self.assertEqual(index.judge("task", ["a", "b", "c"]), [True, False, None])
        self.assertEqual(warnings, [])

    def test_a_reranker_that_answers_nothing_is_reported_once_and_skipped(self):
        reranker = FakeReranker({"a": SemanticError("down"), "b": SemanticError("down")})
        clock = Clock()
        index, warnings = make_index(reranker=reranker, clock=clock)
        self.assertEqual(index.judge("task", ["a", "b"]), [None, None])
        self.assertEqual(index.judge("task", ["a", "b"]), [None, None])
        self.assertEqual(len(warnings), 1)
        self.assertIn("reranking unavailable", warnings[0])

    def test_without_a_reranker_nothing_is_judged(self):
        index, _ = make_index(make_config(rerank_model=""))
        self.assertFalse(index.reranks)
        self.assertEqual(index.judge("task", ["a"]), [None])


class ReindexTests(unittest.TestCase):
    def test_what_is_in_step_is_not_embedded_again(self):
        keep = Item("mem-1", "memory", "kept")
        changed = Item("mem-2", "memory", "new words")
        store = FakeStore(digests={"mem-1": keep.digest(), "mem-2": "old"})
        embedder = FakeEmbedder()
        index, _ = make_index(embedder=embedder, store=store)
        result = index.reindex([keep, changed, Item("mem-3", "memory", "absent")], ["mem-old"])
        self.assertEqual(result, {"indexed": 2, "unchanged": 1, "removed": 1})
        self.assertEqual(store.put_ids, ["mem-2", "mem-3"])
        self.assertEqual(store.deleted, ["mem-old"])
        index.reindex([keep], [], force=True)
        self.assertEqual(store.put_ids[-1], "mem-1")

    def test_a_reindex_reports_its_failure_to_the_command(self):
        index, _ = make_index(store=FakeStore(fail=True))
        with self.assertRaises(semantic.VectorError):
            index.reindex([Item("mem-1", "memory", "text")], [])


class RecordingIndex(SemanticIndex):
    """Stands in for the index on the write path: it only records what it is told."""

    def __init__(self):
        super().__init__(make_config(rerank_model=""))
        self.upserts = []
        self.drops = []

    def upsert(self, items):
        self.upserts += items
        return True

    def drop(self, ids):
        self.drops += ids
        return True


class Table:
    """A graph client that answers the shapes of read the recall and the writes make."""

    def __init__(self, *, memories=(), relations=(), entities=(), mentions=(), neighbours=(), anchored=()):
        self.memories = {row["id"]: row for row in memories}
        self.relations = {row["id"]: row for row in relations}
        self.entities = {row["id"]: row for row in entities}
        self.mentions = list(mentions)
        self.neighbours = list(neighbours)
        self.anchored = list(anchored)
        self.statements = []

    def run(self, statement, parameters=None):
        flat = " ".join(statement.split())
        self.statements.append(flat)
        ids = (parameters or {}).get("ids", [])
        if "MATCH (m:Memory) WHERE m.id IN $ids" in flat:
            return [row for id_, row in self.memories.items() if id_ in ids]
        if "WHERE r.id IN $ids" in flat:
            return [row for id_, row in self.relations.items() if id_ in ids]
        if "anchor.id IN $ids" in flat and "r:Relation" in flat:
            return [row for row in self.neighbours if row["id"] not in parameters["skip"]][:parameters["limit"]]
        if "MATCH (e:Entity) WHERE e.id IN $ids" in flat:
            return [row for id_, row in self.entities.items() if id_ in ids]
        if "MATCH (m:Memory)-[:MENTIONS]->(e:Entity) WHERE m.id IN $ids" in flat:
            return [row for row in self.mentions if row["memory"] in ids]
        if "MATCH (m:Memory)-[:MENTIONS]->(e:Entity) WHERE e.id IN $ids" in flat:
            return [row for row in self.anchored if row["id"] not in parameters["skip"]][:parameters["limit"]]
        if "SUPERSEDES*0.." in flat:
            return [{"id": id_} for id_ in ids]
        if "RETURN m.id AS id, m.scope AS scope, m.text AS text, m.source" in flat:
            return []
        return []


def memory_row(id_, text, source="unit:u-1"):
    return {"id": id_, "text": text, "source": source}


def relation_row(id_, statement, subject="ent-a", object_="ent-b", predicate="uses"):
    return {"id": id_, "predicate": predicate, "statement": statement, "source": "unit:u-2",
            "subject_id": subject, "subject": "A", "object_id": object_, "object": "B"}


class HybridRecallTests(unittest.TestCase):
    def graph(self, table, hits, verdicts=None, **config):
        reranker = FakeReranker(verdicts) if verdicts is not None else None
        if reranker is None:
            config["rerank_model"] = ""
        index, warnings = make_index(make_config(**config), store=FakeStore(hits=hits), reranker=reranker)
        self.warnings = warnings
        return KnowledgeGraph(table, None, index)

    def test_without_an_index_there_is_nothing_to_ask(self):
        self.assertIsNone(KnowledgeGraph(Table()).recall_semantic("task"))

    def test_an_index_that_cannot_answer_is_none_and_one_that_finds_nothing_is_empty(self):
        down, _ = make_index(store=FakeStore(fail=True))
        self.assertIsNone(KnowledgeGraph(Table(), None, down).recall_semantic("task"))
        found = self.graph(Table(), []).recall_semantic("task")
        self.assertEqual(found.lines, [])

    def test_a_superseded_node_is_dropped_even_if_its_vector_survived(self):
        table = Table(memories=[memory_row("mem-new", "the current fact")])
        hits = [Hit("mem-old", "memory", 0.1), Hit("mem-new", "memory", 0.2)]
        found = self.graph(table, hits).recall_semantic("task")
        self.assertEqual([line.id for line in found.lines], ["mem-new"])
        self.assertEqual(found.lines[0].line(), "- [entry] the current fact (source: unit:u-1)")

    def test_the_reranker_confirms_first_refuses_and_leaves_the_nearest_alone(self):
        table = Table(memories=[memory_row(f"mem-{n}", f"fact {n}") for n in range(5)])
        hits = [Hit(f"mem-{n}", "memory", 0.1 * (n + 1)) for n in range(5)]
        verdicts = {"fact 0": False, "fact 1": None, "fact 2": True, "fact 3": False, "fact 4": True}
        found = self.graph(table, hits, verdicts).recall_semantic("task")
        # fact 0 is the nearest, so a refusal cannot remove it; fact 3 is refused and goes.
        self.assertEqual([line.id for line in found.lines], ["mem-2", "mem-4", "mem-0", "mem-1"])
        self.assertEqual((found.candidates, found.judged, found.dropped), (5, 4, 1))

    def test_with_the_protection_off_the_reranker_only_filters(self):
        table = Table(memories=[memory_row("mem-0", "fact 0"), memory_row("mem-1", "fact 1")])
        hits = [Hit("mem-0", "memory", 0.1), Hit("mem-1", "memory", 0.2)]
        found = self.graph(table, hits, {"fact 0": False, "fact 1": True}, rerank_keep=0).recall_semantic("task")
        self.assertEqual([line.id for line in found.lines], ["mem-1"])

    def test_bookkeeping_and_rejected_neighbours_cannot_return_through_another_path(self):
        kept = memory_row("mem-keep", "relevant")
        rejected = memory_row("mem-no", "unrelated")
        table = Table(
            memories=[memory_row("mem-log", "bookkeeping", "run:01"), kept, rejected],
            mentions=[{"memory": "mem-keep", "entity": "ent-queue"}],
            anchored=[kept, rejected, memory_row("mem-other", "related")],
        )
        hits = [Hit(key, "memory", i / 10) for i, key in enumerate(table.memories)]
        found = self.graph(table, hits, {"relevant": True, "unrelated": False}).recall_semantic("task")
        self.assertEqual([line.id for line in found.lines], ["mem-keep", "mem-other"])
        self.assertEqual((found.dropped, found.expanded), (1, 1))

    def test_a_hit_is_walked_one_hop_through_the_graph(self):
        table = Table(
            entities=[{"id": "ent-queue", "name": "the queue", "kind": "service", "aliases": []}],
            neighbours=[relation_row("rel-9", "the queue feeds the scheduler")],
            anchored=[{"id": "mem-7", "text": "the queue is bounded", "source": "unit:u-3", "ts": "t"}],
        )
        hits = [Hit("ent-queue", "entity", 0.1)]
        found = self.graph(table, hits).recall_semantic("task")
        self.assertEqual(sorted(line.id for line in found.lines), ["mem-7", "rel-9"])
        self.assertEqual(found.expanded, 2)
        self.assertTrue(all(line.line().endswith(")") and "source:" in line.line() for line in found.lines))

    def test_what_comes_back_is_capped(self):
        table = Table(memories=[memory_row(f"mem-{n}", f"fact {n}") for n in range(10)],
                      relations=[relation_row(f"rel-{n}", f"statement {n}") for n in range(10)])
        hits = [Hit(f"mem-{n}", "memory", 0.01 * n) for n in range(10)] + [
            Hit(f"rel-{n}", "relation", 0.5 + 0.01 * n) for n in range(10)
        ]
        found = self.graph(table, hits).recall_semantic("task", entries_limit=3, relations_limit=2)
        self.assertEqual(len([line for line in found.lines if line.kind == "entry"]), 3)
        self.assertEqual(len([line for line in found.lines if line.kind == "relation"]), 2)

    def test_an_entry_names_the_entities_it_is_about_and_they_anchor_the_walk(self):
        table = Table(
            memories=[memory_row("mem-1", "queue notes")],
            mentions=[{"memory": "mem-1", "entity": "ent-queue"}],
            neighbours=[relation_row("rel-3", "the queue feeds the scheduler")],
        )
        found = self.graph(table, [Hit("mem-1", "memory", 0.1)]).recall_semantic("task")
        self.assertEqual(sorted(line.id for line in found.lines), ["mem-1", "rel-3"])
        self.assertEqual(found.expanded, 1)


class WriteHookTests(unittest.TestCase):
    def test_session_bookkeeping_is_not_a_search_candidate(self):
        index = RecordingIndex()
        memory = Neo4jLongTerm(Table(), None, index)
        memory.write("task", "Run finished", "run:1")
        self.assertEqual(index.upserts, [])

    def test_a_graph_write_is_indexed_and_a_correction_removes_the_old_vector(self):
        index = RecordingIndex()
        graph = KnowledgeGraph(Table(), None, index)
        queue = graph.write_entity("the queue", "service", "repository", "unit:u-1")
        scheduler = graph.write_entity("the scheduler", "service", "repository", "unit:u-1")
        graph.write_relation(queue, "depends_on", "the queue feeds it", scheduler, "unit:u-1", supersedes="rel-old")
        kinds = [(item.kind, item.id.split("-")[0]) for item in index.upserts]
        self.assertEqual(kinds, [("entity", "ent"), ("entity", "ent"), ("relation", "rel")])
        self.assertEqual(index.upserts[0].text, "the queue (service)")
        self.assertEqual(index.upserts[2].text, "the queue depends on the scheduler: the queue feeds it")
        self.assertEqual(index.drops, ["rel-old"])

    def test_a_merge_indexes_the_survivor_and_drops_the_duplicates(self):
        index = RecordingIndex()
        graph = KnowledgeGraph(Table(), None, index)
        first = graph.write_entity("queue", "service", "repository", "unit:u-1")
        second = graph.write_entity("the queue", "service", "repository", "unit:u-1")
        index.upserts.clear()
        survivor = graph.merge_entities("task queue", "service", "repository", [first, second], "unit:u-2")
        self.assertEqual([item.id for item in index.upserts], [survivor.id])
        self.assertIn("also known as queue, the queue", index.upserts[0].text)
        self.assertEqual(index.drops, [first.id, second.id])

    def test_an_entry_is_indexed_after_it_is_written_and_its_predecessor_dropped(self):
        class Previous(Table):
            def run(self, statement, parameters=None):
                if "MATCH (m:Memory {id: $id})" in statement and parameters["id"] == "mem-old":
                    return [{"id": "mem-old"}]
                return []

        index = RecordingIndex()
        memory = Neo4jLongTerm(Previous(), None, index)
        entry = memory.write("repository", "a new fact", "unit:u-1", supersedes="mem-old")
        self.assertEqual([(item.id, item.kind, item.scope) for item in index.upserts],
                         [(entry.id, "memory", "repository")])
        self.assertEqual(index.drops, ["mem-old"])

    def test_a_refused_entry_never_reaches_the_index(self):
        index = RecordingIndex()
        memory = Neo4jLongTerm(Table(), None, index)
        with self.assertRaises(MemoryError_):
            memory.write("not-a-scope", "text", "unit:u-1")
        self.assertEqual(index.upserts, [])

    def test_index_items_lists_what_is_current_and_what_is_stale(self):
        class Rows(Table):
            def run(self, statement, parameters=None):
                flat = " ".join(statement.split())
                if "WHERE (e)<-[:SUPERSEDES]-(:Entity) RETURN" in flat:
                    return [{"id": "ent-gone"}]
                if "WHERE NOT (e)<-[:SUPERSEDES]-(:Entity)" in flat:
                    return [{"id": "ent-1", "name": "the queue", "kind": "service", "scope": "repository",
                             "aliases": ["queue"]}]
                if "WHERE (r)<-[:SUPERSEDES]-(:Relation) RETURN" in flat:
                    return [{"id": "rel-gone"}]
                if "r.id AS id" in flat:
                    return [relation_row("rel-1", "feeds", "ent-1", "ent-2", "depends_on")]
                return []

        items, stale = KnowledgeGraph(Rows()).index_items()
        self.assertEqual([(item.id, item.kind) for item in items], [("ent-1", "entity"), ("rel-1", "relation")])
        self.assertEqual(items[0].text, "the queue (service), also known as queue")
        self.assertEqual(items[1].text, "A depends on B: feeds")
        self.assertEqual(stale, ["ent-gone", "rel-gone"])


class LeadRecallTests(unittest.TestCase):
    """How the lead puts the semantic lines in front of the plan."""

    def lead(self, graph, task="Fix the invoice export"):
        from orchestra.agents.lead import Lead

        events = []
        lead = Lead.__new__(Lead)  # no run directory: the recall needs only these attributes
        lead.config = SimpleNamespace(memory=True)
        lead.task = task
        lead.registry = SimpleNamespace(log=lambda kind, unit, payload: events.append((kind, payload)))
        lead.log = SimpleNamespace(emit=lambda level, message: events.append((level, message)))
        lead._knowledge = lambda: graph  # type: ignore[method-assign]
        return lead, events

    class Graph:
        def __init__(self, found=None, with_index=True, named=(), error=None):
            self.found = found
            self.semantic = object() if with_index else None
            self.named = list(named)
            self.error = error
            self.asked = []

        def themes(self):
            return []

        def entities(self):
            return []

        def recall(self, **_):
            return list(self.named)

        def recall_named(self, query, semantic):
            return list(self.named)

        def recall_semantic(self, query, **limits):
            self.asked.append((query, limits))
            if self.error:
                raise self.error
            return self.found

    def remembered(self, count):
        return [SimpleNamespace(text=f"recent {n}", source="unit:u-0", id=f"mem-r{n}") for n in range(count)]

    def test_meaning_goes_first_then_what_is_named_then_a_floor_of_recent_entries(self):
        found = SemanticRecall(
            [Recall("entry", "about invoices", "unit:u-1", "mem-s")], candidates=3, judged=3,
            rejected_ids=frozenset({"mem-a", "mem-b"}),
        )
        named = [Recall("relation", "the queue feeds it", "unit:u-2", "rel-n")]
        lead, events = self.lead(self.Graph(found, named=named))
        block = lead._recall_block(self.remembered(6))
        lines = block.splitlines()[1:]
        self.assertEqual(
            [line.split("] ")[1].split(" (")[0] for line in lines],
            ["about invoices", "the queue feeds it", "recent 0", "recent 1", "recent 2"],
        )
        recorded = [payload for kind, payload in events if kind == "semantic_recalled"]
        self.assertEqual(recorded[0]["count"], 1)
        self.assertEqual((recorded[0]["candidates"], recorded[0]["dropped"]), (3, 2))

    def test_the_prompt_shares_caps_and_refusals_across_all_sources(self):
        entries = [Recall("entry", "long" * 1000, "unit:1", f"mem-{i}") for i in range(7)]
        relations = [Recall("relation", "linked", "unit:2", f"rel-{i}") for i in range(6)]
        found = SemanticRecall(entries + relations, rejected_ids=frozenset({"mem-r0"}))
        lead, _ = self.lead(self.Graph(found, named=[Recall("relation", "excess", "unit:2", "rel-other")]))
        block = lead._recall_block(self.remembered(6))
        self.assertEqual((block.count("[entry]"), block.count("[relation]")), (8, 6))
        self.assertNotIn("recent 0", block)
        self.assertIn("recent 1", block)
        self.assertNotIn("excess", block)
        self.assertIn("... (source: unit:1)", block)
        self.assertNotIn("long" * 251, block)

    def test_an_index_that_could_not_answer_leaves_the_recall_as_it_was(self):
        lead, events = self.lead(self.Graph(found=None))
        block = lead._recall_block(self.remembered(6))
        self.assertEqual(len(block.splitlines()) - 1, 6, "all the recent entries stay when nothing replaced them")
        self.assertFalse([kind for kind, _ in events if kind == "semantic_recalled"])

    def test_a_graph_without_an_index_or_a_task_without_words_asks_nothing(self):
        graph = self.Graph(with_index=False)
        lead, _ = self.lead(graph)
        lead._recall_block(self.remembered(2))
        self.assertEqual(graph.asked, [])
        graph = self.Graph(found=None)
        lead, _ = self.lead(graph, task="  ")
        lead._recall_block(self.remembered(2))
        self.assertEqual(graph.asked, [], "the curator has no task: it must keep its recent entries")

    def test_a_semantic_failure_is_a_warning_never_a_failed_run(self):
        lead, events = self.lead(self.Graph(error=RuntimeError("boom")))
        block = lead._recall_block(self.remembered(3))
        self.assertEqual(len(block.splitlines()) - 1, 3)
        self.assertTrue([1 for level, message in events if level == "warn" and "boom" in str(message)])

    def test_the_same_line_is_not_given_twice(self):
        found = SemanticRecall([Recall("entry", "recent 0", "unit:u-0", "mem-r0")])
        lead, _ = self.lead(self.Graph(found))
        block = lead._recall_block(self.remembered(2))
        self.assertEqual(block.count("recent 0"), 1)


class OpenSemanticTests(unittest.TestCase):
    def test_off_without_a_model_and_warned_when_misconfigured(self):
        self.assertIsNone(semantic.open_semantic({}))
        warnings = []
        self.assertIsNone(semantic.open_semantic({"ORCH_EMBED_MODEL": "m"}, warn=warnings.append))
        self.assertIn("semantic memory is off", warnings[0])

    def test_the_graph_backend_carries_the_index_the_environment_asks_for(self):
        env = {**ENV, "ORCH_NEO4J_URL": "http://127.0.0.1:1", "ORCH_NEO4J_PASSWORD": "fixture"}
        here = Path(".")
        store = open_long_term(here, None, env)
        self.assertIsInstance(store, Neo4jLongTerm)
        self.assertIsNotNone(store.semantic)
        self.assertIsNone(open_long_term(here, None, {**env, "ORCH_EMBED_MODEL": ""}).semantic)
        self.assertIsNone(open_long_term(here, None, env, semantic=None).semantic)


if __name__ == "__main__":
    unittest.main()
