"""The lead recalls before it plans, and records what the run established."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.config import Config
from orchestra.contracts import ContractError, TaskContract, parse_plan_or_reply, parse_remember
from orchestra.curation import process
from orchestra.memory import LongTerm
from orchestra.registry import Registry
from tests.test_lead_knowledge import FakeGraph


class LeadMemoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1").mkdir(parents=True)
        self.registry = Registry(self.workspace / "runs" / "r1" / "registry.sqlite", "r1")
        self.lead = Lead.__new__(Lead)
        self.lead.task = "audit the sample repository"
        self.lead.registry = self.registry
        self.lead.log = mock.Mock()
        config = Config.__new__(Config)
        for name, value in (
            ("workspace", self.workspace),
            ("memory", True),
            ("memory_dir", ""),
            ("vault_file", ""),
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

    def _contract(self) -> TaskContract:
        return TaskContract.from_dict(
            {
                "id": "unit-a",
                "objective": "Read the module list and write the finding to the deliverable.",
                "deliverable": "runs/r1/unit-a.json",
                "acceptance": ["the finding names every module it read"],
                "allowed_tools": ["workspace.read"],
                "out_of_scope": ["editing source files"],
            }
        )

    def test_the_retrieval_is_recorded(self) -> None:
        self.lead._memory_record("accepted", [self._contract()])  # noqa: SLF001
        self.lead._memory_retrieve()  # noqa: SLF001
        record = self._events("memory_retrieved")[0]
        self.assertEqual(record["count"], 1)
        self.assertTrue(record["ids"][0].startswith("mem-"))

    def test_the_run_leaves_a_sourced_entry(self) -> None:
        self.lead._memory_record("accepted", [self._contract()])  # noqa: SLF001
        written = self._events("memory_written")[0]
        self.assertEqual(written["source"], "run:r1")
        self.assertEqual(written["scope"], "task")
        store = self.workspace / "memory" / "memory.jsonl"
        self.assertIn("finished accepted", store.read_text(encoding="utf-8"))

    def test_with_memory_off_nothing_is_written(self) -> None:
        object.__setattr__(self.lead.config, "memory", False)
        self.lead._memory_record("accepted", [self._contract()])  # noqa: SLF001
        self.assertEqual(self._events("memory_written"), [])
        self.assertFalse((self.workspace / "memory").exists())

    def test_the_lead_keeps_what_it_was_asked_to_remember(self) -> None:
        self.lead.remember = [{"scope": "person", "text": "The person using the assistant is Kevin BEAUGRAND."}]
        self.assertEqual(self.lead._remember(), [])  # noqa: SLF001
        written = self._events("memory_written")[0]
        self.assertEqual(written["source"], "lead:r1")
        self.assertEqual(written["scope"], "person")
        store = self.workspace / "memory" / "memory.jsonl"
        self.assertIn("Kevin BEAUGRAND", store.read_text(encoding="utf-8"))

    def test_an_entry_that_is_not_written_is_said_not_claimed(self) -> None:
        object.__setattr__(self.lead.config, "memory", False)
        self.lead.remember = [{"scope": "person", "text": "The person using the assistant is Kevin BEAUGRAND."}]
        notices = self.lead._remember()  # noqa: SLF001
        self.assertEqual(len(notices), 1)
        self.assertIn("Memory not written (person)", notices[0])
        self.assertNotIn("Kevin", notices[0])
        self.assertEqual(self._events("memory_refused")[0]["scope"], "person")
        self.assertFalse((self.workspace / "memory").exists())

    def test_run_summaries_are_counted_but_not_recalled(self) -> None:
        self.lead._memory_record("accepted", [self._contract()])  # noqa: SLF001
        self.lead.remember = [{"scope": "person", "text": "The person using the assistant is Kevin BEAUGRAND."}]
        self.lead._remember()  # noqa: SLF001
        recalled = self.lead._memory_retrieve()  # noqa: SLF001
        self.assertEqual([entry.source for entry in recalled], ["lead:r1"])
        record = self._events("memory_retrieved")[0]
        self.assertEqual(record["count"], 2)
        self.assertEqual(record["recalled"], [recalled[0].id])
        block = self.lead._recall_block(recalled)  # noqa: SLF001
        self.assertIn("- [entry] The person using the assistant is Kevin BEAUGRAND. (source: lead:r1)", block)
        self.assertNotIn("finished accepted", block)


class RememberContractTest(unittest.TestCase):
    def test_a_reply_may_carry_what_to_remember(self) -> None:
        raw = json.dumps({"reply": "Noted.", "remember": [{"scope": "person", "text": " The person is Kevin. "}]})
        self.assertEqual(parse_plan_or_reply(raw), "Noted.")
        self.assertEqual(parse_remember(raw), [{"scope": "person", "text": "The person is Kevin."}])
        self.assertEqual(parse_remember(json.dumps({"reply": "Hello."})), [])

    def test_a_malformed_entry_is_an_error_not_a_silent_drop(self) -> None:
        for remember in (
            "The person is Kevin.",
            ["The person is Kevin."],
            [{"scope": "gossip", "text": "The person is Kevin."}],
            [{"scope": ["person"], "text": "The person is Kevin."}],
            [{"scope": "person", "text": "  "}],
            [{"scope": "person", "text": "x" * 501}],
            [{"scope": "person", "text": f"fact {index}"} for index in range(9)],
        ):
            with self.subTest(remember=remember), self.assertRaises(ContractError):
                parse_remember(json.dumps({"reply": "Noted.", "remember": remember}))

    def test_an_entry_may_say_what_it_is_about(self) -> None:
        raw = json.dumps({"reply": "Noted.", "remember": [{
            "scope": "person", "text": "Kevin prefers the console.",
            "about": [{"name": " Kevin ", "kind": "Person"}, "the console", {"name": "kevin", "kind": "person"}],
            "relations": [{"subject": "Kevin", "predicate": "USES", "object": "French"}],
        }]})
        self.assertEqual(parse_remember(raw), [{
            "scope": "person", "text": "Kevin prefers the console.",
            "about": [{"name": "Kevin", "kind": "person"}, {"name": "the console", "kind": "concept"},
                      {"name": "French", "kind": "concept"}],
            "relations": [{"subject": "Kevin", "predicate": "uses", "object": "French"}],
        }])

    def test_a_malformed_link_is_an_error_not_a_silent_drop(self) -> None:
        for links in (
            {"about": "Kevin"},
            {"about": [{"kind": "person"}]},
            {"about": [{"name": "Kevin", "kind": "human"}]},
            {"about": [f"entity {index}" for index in range(5)]},
            {"relations": [{"subject": "Kevin", "predicate": "likes", "object": "French"}]},
            {"relations": [{"subject": "Kevin", "predicate": "uses"}]},
        ):
            with self.subTest(links=links), self.assertRaises(ContractError):
                entry = {"scope": "person", "text": "Kevin.", **links}
                parse_remember(json.dumps({"reply": "Noted.", "remember": [entry]}))


class _Recorder:
    """Answers each plan with the next scripted reply and keeps the prompts it saw."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def complete(self, *, tag: str, system: str, user: str, model: str, metadata: object = None):  # noqa: ANN001, ARG002
        self.prompts.append(user)
        return SimpleNamespace(text=self.replies.pop(0), model=model, tokens_in=1, tokens_out=1)


class RememberAcrossRunsTest(unittest.TestCase):
    """The reported bug: "remember that I am Kevin" answered "noted" and kept nothing."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _chat(self, run_id: str, task: str, *replies: str, **env: str) -> tuple[dict, _Recorder]:
        variables = {
            "ORCH_PROVIDER": "mock",
            "ORCH_WORKSPACE": self.root,
            "ORCH_INPUTS": self.root,
            "ORCH_RUN_ID": run_id,
            **env,
        }
        with mock.patch.dict(os.environ, variables, clear=True):
            lead = Lead(Config.from_env(), task)
            provider = _Recorder(*replies)
            try:
                with mock.patch.object(lead, "provider", provider):
                    result = lead.execute()
            finally:
                lead.registry.close()
                lead.catalog.close()
                if lead._run_lock is not None:  # noqa: SLF001 - Windows keeps a held file open
                    lead._run_lock.release()  # noqa: SLF001
        return result, provider

    def test_only_changes_queue_a_review_and_the_reply_does_not_wait_for_it(self) -> None:
        graph = FakeGraph()
        graph.themes = mock.Mock(return_value=[])
        graph.recall = mock.Mock(return_value=[])
        project = graph.write_entity("Atlas", "concept", "repository", "lead:old")
        team = graph.write_entity("Team", "concept", "repository", "lead:old")
        graph.write_relation(project, "related_to", "Team maintains Atlas.", team, "lead:old")
        queue = Path(self.root) / "queue"
        env = {"ORCH_QUEUE_DIR": str(queue)}
        reply = json.dumps({"reply": "Done.", "remember": [
            {"scope": "repository", "text": f"{name} works on Atlas as a member of Team.",
             "about": ["Atlas", name]} for name in ("A", "B")
        ]})
        with mock.patch.object(Lead, "_knowledge", return_value=graph):
            result, provider = self._chat("chat-01", "Record the team", reply, **env)
            self.assertEqual(result["reply"], "Done.")
            self.assertEqual(len(provider.prompts), 1)
            self.assertEqual(len(graph.current_relations()), 1)
            # The review is a container request, not a process: the trigger starts it and
            # the job it reads is in the run directory, ids only.
            (request_file,) = (queue / "requests").glob("*.json")
            request = json.loads(request_file.read_text())
            self.assertEqual(request["role"], "curator")
            self.assertEqual(request["run_id"], "chat-01")
            self.assertEqual(request["argv"], ["python", "-m", "orchestra", "curation"])
            self.assertNotIn("ORCH_QUEUE_DIR", request["env"])
            job = Path(self.root) / "runs" / "chat-01" / "curation.json"
            self.assertEqual(len(json.loads(job.read_text())["entries"]), 2)
            self.assertNotIn("Atlas", job.read_text())
            self._chat("chat-02", "Nothing to add", '{"reply":"OK"}', **env)
            self._chat("chat-03", "Same facts", reply, **env)
            self.assertEqual(list((queue / "requests").glob("*.json")), [request_file])

            reviewer = _Recorder(json.dumps({"links": [
                {"candidate": i, "predicate": "has_member", "reverse": False, "why": "Named member."}
                for i in range(2)
            ]}))
            with (
                mock.patch.dict(os.environ, {"ORCH_WORKSPACE": self.root, "ORCH_INPUTS": self.root}, clear=True),
                mock.patch("orchestra.agents.lead.build_provider", return_value=reviewer),
            ):
                ok, reason = process(Config.from_env(), job)
            self.assertTrue(ok, reason)
            self.assertEqual(len(reviewer.prompts), 1)
            self.assertEqual([r.source for r in graph.current_relations()[1:]], ["curator:chat-01"] * 2)

    def test_a_fact_kept_in_one_chat_is_recalled_in_the_next(self) -> None:
        kept = "The person using the assistant is Kevin BEAUGRAND."
        result, _ = self._chat(
            "chat-01",
            "note dans ta mémoire que je suis Kevin BEAUGRAND",
            json.dumps({"reply": "C'est noté.", "remember": [{"scope": "person", "text": kept}]}),
        )
        self.assertEqual(result["reply"], "C'est noté.")
        entries = LongTerm(Path(self.root) / "memory").current()
        self.assertEqual([(entry.text, entry.source) for entry in entries], [(kept, "lead:chat-01")])

        _, provider = self._chat("chat-02", "qui suis-je ?", json.dumps({"reply": "Vous êtes Kevin BEAUGRAND."}))
        self.assertIn(f"{kept} (source: lead:chat-01)", provider.prompts[0])

    def test_with_memory_off_the_reply_says_nothing_was_kept(self) -> None:
        result, provider = self._chat(
            "chat-01",
            "note dans ta mémoire que je suis Kevin BEAUGRAND",
            json.dumps({"reply": "C'est noté.", "remember": [{"scope": "person", "text": "The person is Kevin."}]}),
            ORCH_MEMORY="0",
        )
        self.assertIn("Long-term memory is off", provider.prompts[0])
        self.assertTrue(result["reply"].startswith("C'est noté."))
        self.assertIn("Memory not written (person): memory is off", result["reply"])
        self.assertFalse((Path(self.root) / "memory").exists())


if __name__ == "__main__":
    unittest.main()
