"""A conversation is a chain of runs, and a message on a finished one continues it (#379).

The owner's rule: "pas besoin de bouton relaunch, il faut que ce soit transparent pour
l'utilisateur, comme si rien n'avait changé". So a message on a conversation whose run has ended
starts the next run of that conversation, and the page the person is on keeps growing.
"""

import json
import tempfile
import unittest
from pathlib import Path

from orchestra.console_link import Transcript
from orchestra.web import Console

HOST = "127.0.0.1:8080"


class ChainTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        self.queue = root / "queue"
        self.queue.mkdir()
        self.console = Console(self.workspace, queue_dir=self.queue)
        self.transcript = Transcript(self.run_dir / "console.log")
        self.transcript.append("person", {"type": "message", "text": "audit the sample repo"})
        self.transcript.append("lead", {"type": "say", "text": "I started with the tests"})

    def say(self, text: str) -> tuple[bool, str]:
        return self.console.submit_message(
            run_id="r1", text=text, token=self.console.csrf_token, origin="", host=HOST
        )

    def start_next_run(self, task_id: str, run_id: str, answer: str) -> None:
        """What the supervisor does when it picks the queued task up."""
        done = Path(self.console.tasks_dir) / "done"
        done.mkdir(parents=True, exist_ok=True)
        (done / f"{task_id}.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
        directory = self.workspace / "runs" / run_id
        directory.mkdir(parents=True)
        transcript = Transcript(directory / "console.log")
        transcript.append("lead", {"type": "say", "text": answer})

    def test_a_message_on_a_finished_conversation_starts_the_next_run(self) -> None:
        accepted, detail = self.say("and now summarise it")
        self.assertTrue(accepted, detail)
        queued = list(Path(self.console.tasks_dir).glob("*.json"))
        self.assertEqual(len(queued), 1)
        task = json.loads(queued[0].read_text(encoding="utf-8"))
        self.assertEqual(task["task"], "and now summarise it")
        self.assertEqual(task["continues"], "r1", "the task does not say which run it continues")
        link = json.loads((self.run_dir / "next.json").read_text(encoding="utf-8"))
        self.assertEqual(link["task_id"], queued[0].stem)

    def test_the_person_s_message_is_in_the_conversation_at_once(self) -> None:
        # No writer is left in the finished run, so the console writes the person's own line.
        # Without it the message would be invisible until the next run answered, which is not
        # what a live conversation does.
        self.say("and now summarise it")
        _, page = self.console.render("/chat/r1")
        self.assertIn("and now summarise it", page)
        self.assertIn('<div class="msg me">', page)

    def test_the_page_reads_every_run_of_the_chain(self) -> None:
        accepted, detail = self.say("and now summarise it")
        self.assertTrue(accepted, detail)
        task_id = next(Path(self.console.tasks_dir).glob("*.json")).stem
        self.start_next_run(task_id, "r2", "here is the summary")
        status, page = self.console.render("/chat/r2")
        self.assertEqual(status, 200)
        self.assertIn("audit the sample repo", page)   # the run before
        self.assertIn("and now summarise it", page)    # the message that continued it
        self.assertIn("here is the summary", page)     # the answer

    def test_an_old_run_sends_the_person_to_the_conversation_s_head(self) -> None:
        self.say("and now summarise it")
        task_id = next(Path(self.console.tasks_dir).glob("*.json")).stem
        self.start_next_run(task_id, "r2", "here is the summary")
        self.assertEqual(self.console.redirect_for("/chat/r1"), "/chat/r2")
        # The head itself does not redirect: it is where the conversation is.
        self.assertEqual(self.console.redirect_for("/chat/r2"), "")

    def test_the_list_shows_one_entry_for_one_conversation(self) -> None:
        self.say("and now summarise it")
        task_id = next(Path(self.console.tasks_dir).glob("*.json")).stem
        self.start_next_run(task_id, "r2", "here is the summary")
        _, page = self.console.render("/")
        self.assertEqual(page.count('class="thread"'), 1, "the chain is listed twice")

    def test_a_chain_that_points_at_itself_ends(self) -> None:
        # A half-written link must not hang a page: the walk stops on a repeat.
        (self.run_dir / "next.json").write_text(json.dumps({"task_id": "t"}), encoding="utf-8")
        done = Path(self.console.tasks_dir) / "done"
        done.mkdir(parents=True, exist_ok=True)
        (done / "t.json").write_text(json.dumps({"run_id": "r1"}), encoding="utf-8")
        self.assertEqual(self.console._chain("r1"), ["r1"])

    def test_a_leftover_socket_from_a_finished_run_still_continues(self):
        # A run that ended leaves its socket file behind (#386). The file alone made the console
        # try to talk to nobody, refuse the message, and lose it; the conversation must carry on.
        (self.run_dir / "console.sock").write_text("", encoding="utf-8")
        accepted, detail = self.say("and now summarise it")
        self.assertTrue(accepted, detail)
        queued = list(Path(self.console.tasks_dir).glob("*.json"))
        self.assertEqual(len(queued), 1)
        self.assertEqual(json.loads(queued[0].read_text(encoding="utf-8"))["continues"], "r1")

    def test_a_leftover_socket_does_not_make_the_page_offer_a_live_composer(self):
        # The owner's case (#386): a run from 31/12, ended, whose socket file is still on disk.
        # The catalogue says it is over, so the page offers the box that continues the
        # conversation instead of one that cannot reach anything.
        import sqlite3

        from orchestra.catalog import catalog_path, open_catalog

        open_catalog(self.workspace).close()
        connection = sqlite3.connect(catalog_path(self.workspace))
        connection.execute(
            "INSERT OR REPLACE INTO sessions (id, task, status, provider, model_lead, model_worker,"
            " started_at, ended_at) VALUES (?,?,?,?,?,?,?,?)",
            ("r1", "audit the sample repo", "accepted", "", "", "",
             "2026-12-31T10:46:12+00:00", "2026-12-31T10:50:00+00:00"),
        )
        connection.commit()
        connection.close()
        (self.run_dir / "console.sock").write_text("", encoding="utf-8")
        _, page = self.console.render("/chat/r1")
        self.assertIn('action="/chat/r1"', page)
        self.assertIn("starts the next one in this conversation", page)
        self.assertNotIn("one of them holds it at a", page)
