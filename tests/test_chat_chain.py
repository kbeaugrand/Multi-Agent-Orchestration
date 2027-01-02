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
        link = json.loads(self.console._continues("r1").read_text(encoding="utf-8"))
        self.assertEqual(link["task_id"], queued[0].stem)

    def test_the_person_s_message_is_in_the_conversation_at_once(self) -> None:
        # No writer is left in the finished run, and the console cannot append to that run's log
        # at all (the deployment mounts it read-only, #391). The message is shown from the link
        # the console recorded instead, so it is visible until the next run answers.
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
        link = self.console._continues("r1")
        link.parent.mkdir(parents=True, exist_ok=True)
        link.write_text(json.dumps({"task_id": "t"}), encoding="utf-8")
        done = Path(self.console.tasks_dir) / "done"
        done.mkdir(parents=True, exist_ok=True)
        (done / "t.json").write_text(json.dumps({"run_id": "r1"}), encoding="utf-8")
        self.assertEqual(self.console._chain("r1"), ["r1"])

    def test_continuing_writes_nothing_into_the_run_tree(self) -> None:
        """The deployment mounts `runs/` read-only in the console (#391).

        The first version of the continuation wrote `runs/<run>/next.json` and appended to the
        run's transcript, which passed locally and failed in the stack with "Read-only file
        system" - a person typed a message and lost it. This test states the rule that the
        mount states: the console may read the run tree and must not write it, so the check is
        on what changed, not on whether a permission error happened to be raised.
        """
        before = sorted(p.relative_to(self.workspace) for p in (self.workspace / "runs").rglob("*"))
        sizes = {p: p.stat().st_size for p in (self.workspace / "runs").rglob("*") if p.is_file()}
        accepted, detail = self.say("and now summarise it")
        self.assertTrue(accepted, detail)
        after = sorted(p.relative_to(self.workspace) for p in (self.workspace / "runs").rglob("*"))
        self.assertEqual(before, after, "the console wrote into the run tree")
        self.assertEqual(
            sizes,
            {p: p.stat().st_size for p in (self.workspace / "runs").rglob("*") if p.is_file()},
            "the console changed a file in the run tree",
        )
        # And the link it needs is in the inbox it may write, which is what the page reads.
        self.assertTrue(self.console._continues("r1").is_file())
        self.assertTrue(self.console._continuation_pending("r1"))
        _, page = self.console.render("/chat/r1")
        self.assertIn("and now summarise it", page)

    def test_the_page_says_the_run_is_starting_and_drops_the_explanation(self) -> None:
        """#395: a spinner while the next run is picked up, and no sentence under the box."""
        self.say("and now summarise it")
        _, page = self.console.render("/chat/r1")
        self.assertIn('class="starting"', page)
        self.assertIn('class="spinner"', page)
        self.assertIn("Starting the run", page)
        self.assertNotIn("This run has finished: what you send here starts the next one", page)

    def test_the_box_at_the_top_searches_conversations(self) -> None:
        """#393: the header used to send the person to the run list."""
        _, page = self.console.render("/")
        self.assertIn('placeholder="search conversations"', page)
        self.assertIn('action="/"', page)
        # A word said in the middle of a conversation finds it; a word nobody said does not.
        self.say("and now summarise it")
        _, found = self.console.render("/?q=summarise")
        self.assertIn('class="thread"', found)
        _, missing = self.console.render("/?q=nothing-like-this")
        self.assertNotIn('class="thread"', missing)
        # A pasted run id still finds its conversation.
        _, by_id = self.console.render("/?q=r1")
        self.assertIn('class="thread"', by_id)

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
