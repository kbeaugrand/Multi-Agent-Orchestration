"""A chat session remembers what it was already asked.

`orchestra chat` sends each line as its own run. Without a record, "now summarise it"
reached a lead that had never heard of the thing being summarised. The record is a file
per session, and the lead reads it into its planning prompt - so these tests are about
what the lead is shown, and about the record never being the reason a run fails.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents.lead import Lead
from orchestra.session_history import Entry, SessionHistory

PLAN = json.dumps(
    {
        "units": [
            {
                "id": "audit-mod_01",
                "objective": "Audit mod_01_config.py against the six static rules and report every defect.",
                "deliverable": "runs/r1/artifacts/findings/mod_01.json",
                "acceptance": ["every finding names a rule and a line that exists"],
                "allowed_tools": ["inputs.read", "audit.scan"],
                "out_of_scope": ["editing the audited module"],
            }
        ]
    }
)


class HistoryFileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "chats" / "chat-1.jsonl"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_an_entry_round_trips(self) -> None:
        history = SessionHistory(self.path)
        history.append(
            Entry(at=1.0, run_id="chat-1", task="audit the repo", status="accepted", report="runs/chat-1/report.md")
        )
        entries = history.entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].task, "audit the repo")
        self.assertEqual(entries[0].status, "accepted")
        self.assertEqual(entries[0].report, "runs/chat-1/report.md")

    def test_an_entry_without_a_task_is_ignored(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"at": 1, "task": "", "status": "accepted"}\n', encoding="utf-8")
        self.assertEqual(SessionHistory(self.path).entries(), [])

    def test_a_half_written_line_is_skipped(self) -> None:
        history = SessionHistory(self.path)
        history.append(Entry(at=1.0, run_id="chat-1", task="first", status="accepted"))
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write('{"at": 2, "task": "sec')
        self.assertEqual([entry.task for entry in history.entries()], ["first"])

    def test_an_unwritable_history_is_not_an_error(self) -> None:
        SessionHistory(Path(self._tmp.name) / "gone" / "deep" / "x.jsonl").append(
            Entry(at=1.0, run_id="chat-1", task="audit", status="accepted")
        )  # must not raise

    def test_a_first_request_has_no_context(self) -> None:
        self.assertEqual(SessionHistory(self.path).context(), "")

    def test_the_context_lists_what_came_before(self) -> None:
        history = SessionHistory(self.path)
        history.append(
            Entry(
                at=time.time(),
                run_id="chat-1",
                task="audit the sample repo",
                status="accepted",
                report="runs/chat-1/report.md",
            )
        )
        context = history.context()
        self.assertIn("Earlier in this chat session", context)
        self.assertIn("audit the sample repo", context)
        self.assertIn("accepted", context)
        self.assertIn("runs/chat-1/report.md", context)
        self.assertIn("Do not repeat work already accepted", context)

    def test_the_context_keeps_the_most_recent_requests(self) -> None:
        history = SessionHistory(self.path)
        for index in range(12):
            history.append(
                Entry(at=float(index), run_id=f"chat-{index}", task=f"request {index}", status="accepted")
            )
        context = history.context(limit=3)
        self.assertIn("request 11", context)
        self.assertIn("request 9", context)
        self.assertNotIn("request 8", context)

    def test_the_context_is_bounded(self) -> None:
        history = SessionHistory(self.path)
        history.append(Entry(at=1.0, run_id="chat-1", task="x" * 500, status="accepted"))
        context = history.context(max_chars=200)
        self.assertLessEqual(len(context), 260)
        self.assertIn("truncated", context)


class LeadReadsTheHistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "workspace" / "runs" / "r1").mkdir(parents=True)
        self.history = self.root / "workspace" / "chats" / "chat-1.jsonl"
        self.history.parent.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _lead(self, chat_session: str) -> tuple[Lead, list[str]]:
        prompts: list[str] = []

        class _Provider:
            def complete(self, *, tag: str, system: str, user: str, model: str, metadata: object = None):  # noqa: ANN001, ARG002
                prompts.append(user)
                return SimpleNamespace(text=PLAN, model=model, tokens_in=1, tokens_out=1)

        lead = Lead.__new__(Lead)
        lead.task = "now summarise it"
        lead.log = mock.Mock()
        # MagicMock: a model call is a context manager now, so the catalog records the
        # prompt in flight (#157).
        lead.catalog = mock.MagicMock()
        lead.budget = mock.Mock()
        lead.sandbox = mock.Mock()
        lead.sandbox.listdir.return_value = ["mod_01_config.py"]
        lead.run_dir = "runs/r1"
        lead.console = None
        lead.responder = None
        lead.registry = mock.Mock()
        lead.provider = _Provider()
        lead.config = SimpleNamespace(
            max_units=4,
            max_workers=2,
            run_id="r1",
            model_lead="lead-model",
            console_timeout_s=2,
            mcp_dir=None,
            mcp_index=None,
            chat_session=chat_session,
            chat_history_path=self.history if chat_session else None,
        )
        return lead, prompts

    def test_the_earlier_request_reaches_the_planning_prompt(self) -> None:
        SessionHistory(self.history).append(
            Entry(
                at=time.time(),
                run_id="chat-1",
                task="audit the sample repo",
                status="accepted",
                report="runs/chat-1/report.md",
            )
        )
        lead, prompts = self._lead("chat-1")

        lead.plan()

        self.assertIn("audit the sample repo", prompts[0])
        self.assertIn("now summarise it", prompts[0])
        self.assertIn("runs/chat-1/report.md", prompts[0])
        self.assertNotIn("- audit:", prompts[0])
        self.assertNotIn("- synthesis:", prompts[0])

    def test_a_run_outside_a_chat_plans_as_before(self) -> None:
        SessionHistory(self.history).append(
            Entry(at=time.time(), run_id="chat-1", task="audit the sample repo", status="accepted")
        )
        lead, prompts = self._lead("")

        lead.plan()

        self.assertNotIn("Earlier in this chat session", prompts[0])
        # The prompt opens with the person's files (#179); what this test is about is that no
        # chat history is carried into a run that has no chat.
        self.assertIn("Task: now summarise it", prompts[0])
        self.assertNotIn("audit the sample repo", prompts[0])


class ChatRecordsItsRequestsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        (self.workspace / "data").mkdir()
        self.env = mock.patch.dict(
            os.environ,
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(self.workspace / "data"),
                "ORCH_PROVIDER": "mock",
                "ORCH_CHAT_SESSION": "chat-20261229-160000",
                "ORCH_RUN_ID": "chat-20261229-160000",
            },
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self._tmp.cleanup()

    def test_a_run_in_a_chat_records_its_request(self) -> None:
        from orchestra.cli import _cmd_run

        with mock.patch("orchestra.agents.lead.Lead") as lead:
            lead.return_value.execute.return_value = {
                "run_id": "chat-20261229-160000",
                "status": "accepted",
                "report": "runs/chat-20261229-160000/report.md",
            }
            self.assertEqual(_cmd_run(type("Args", (), {"task": "audit the sample repo"})()), 0)

        entries = SessionHistory(self.workspace / "chats" / "chat-20261229-160000.jsonl").entries()
        self.assertEqual([entry.task for entry in entries], ["audit the sample repo"])
        self.assertEqual(entries[0].status, "accepted")

    def test_a_run_outside_a_chat_records_nothing(self) -> None:
        from orchestra.cli import _cmd_run

        with mock.patch.dict(os.environ, {"ORCH_CHAT_SESSION": ""}), mock.patch(
            "orchestra.agents.lead.Lead"
        ) as lead:
            lead.return_value.execute.return_value = {"run_id": "r1", "status": "accepted"}
            _cmd_run(type("Args", (), {"task": "audit the sample repo"})())
        self.assertFalse((self.workspace / "chats").exists())

    def test_the_session_command_hands_one_session_to_every_request(self) -> None:
        from orchestra.cli import _cmd_session

        args = type("Args", (), {"run": "", "command": "", "wait": 1.0, "task": "", "session": ""})
        with mock.patch("orchestra.cli._session_run", return_value=0) as run, mock.patch(
            "builtins.input", side_effect=["first", "second", ""]
        ):
            _cmd_session(args)
        sessions = {call.kwargs.get("session") for call in run.call_args_list}
        self.assertEqual(len(sessions), 1)
        self.assertTrue(next(iter(sessions)).startswith("chat-"))


if __name__ == "__main__":
    unittest.main()


class ContinuityIsReachableTest(unittest.TestCase):
    """A follow-up run has to be able to *read* what the previous one produced.

    The history block gives the lead the previous report's path. That is only worth
    something if a worker can open it with the tools it is granted: `workspace.read`
    resolves against the workspace root, so a path under `runs/<other>/` is inside it.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.workspace = self.root / "workspace"
        (self.workspace / "runs" / "chat-1").mkdir(parents=True)
        (self.workspace / "runs" / "chat-1" / "report.md").write_text("# previous report\n", encoding="utf-8")
        (self.root / "data").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _toolbox(self):
        from orchestra.agents.worker import Toolbox
        from orchestra.sandbox import Sandbox

        sandbox = Sandbox(self.workspace, self.root / "data", 8 * 1024 * 1024)
        return Toolbox(("workspace.read",), sandbox, provider=None)

    def test_a_worker_reads_the_previous_runs_report(self) -> None:
        toolbox = self._toolbox()
        self.assertEqual(toolbox.call("workspace.read", relative="runs/chat-1/report.md"), "# previous report\n")

    def test_the_recorded_path_is_the_one_workspace_read_takes(self) -> None:
        # The history stores `runs/<id>/report.md`, which is what `workspace.read` wants:
        # a path relative to the workspace, not to the run.
        history = SessionHistory(self.root / "workspace" / "chats" / "chat-1.jsonl")
        history.append(
            Entry(at=1.0, run_id="chat-1", task="audit", status="accepted", report="runs/chat-1/report.md")
        )
        recorded = history.entries()[0].report
        toolbox = self._toolbox()
        self.assertIn("previous report", toolbox.call("workspace.read", relative=recorded))

    def test_another_runs_directory_is_not_out_of_bounds(self) -> None:
        # Reading across runs must stay possible; escaping the workspace must not.
        from orchestra.sandbox import PathEscape

        toolbox = self._toolbox()
        with self.assertRaises(PathEscape):
            toolbox.call("workspace.read", relative="../../etc/passwd")
