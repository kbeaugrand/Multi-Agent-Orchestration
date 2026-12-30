"""The memory review is a container of its own, asked for through the trigger (#171).

Kevin's decision: the curator must be an ephemeral, triggered container, like a unit. These
tests hold the two halves that are easy to claim and hard to check - that the review is
*asked for* rather than started, and that a job which nobody answers is visible.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from orchestra import curation, roles
from orchestra.agents.lead import Lead
from orchestra.config import Config
from orchestra.registry import Registry

RUN_ID = "run-0000000001"
ENTRY = "mem-0123456789ab"


class EnqueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def _config(self, **env: str) -> Config:
        variables = {
            "ORCH_PROVIDER": "mock",
            "ORCH_WORKSPACE": str(self.root),
            "ORCH_INPUTS": str(self.root),
            "ORCH_RUN_ID": RUN_ID,
            "ORCH_QUEUE_DIR": str(self.root / "queue"),
            **env,
        }
        with mock.patch.dict(os.environ, variables, clear=True):
            return Config.from_env()

    def _request(self, request_id: str) -> dict:
        return json.loads((self.root / "queue" / "requests" / f"{request_id}.json").read_text())

    def test_a_review_is_a_container_request_and_never_a_process(self) -> None:
        source = Path(curation.__file__).read_text(encoding="utf-8")
        for forbidden in ("Popen", "os.system", "subprocess.run"):
            self.assertNotIn(forbidden, source, "the curator is asked for, never started here")
        with mock.patch("subprocess.Popen") as popen:
            request_id = curation.enqueue(self._config(), {ENTRY}, 500)
        popen.assert_not_called()
        request = self._request(request_id)
        self.assertEqual(request["role"], "curator")
        self.assertEqual(request["run_id"], RUN_ID)
        self.assertEqual(request["argv"], ["python", "-m", "orchestra", "curation"])
        # The job, ids only: the graph is re-read by the review, never shipped with it.
        job = json.loads((self.root / "runs" / RUN_ID / "curation.json").read_text())
        self.assertEqual(job, {"run_id": RUN_ID, "entries": [ENTRY], "tokens": 500})
        self.assertGreaterEqual(request["timeout_s"], 1)

    def test_the_curator_is_not_told_to_ask_for_containers_or_talk_to_a_console(self) -> None:
        request = self._request(curation.enqueue(self._config(), {ENTRY}, 500))
        # The queue is not one of its mounts, and the console socket belongs to the lead.
        self.assertNotIn("ORCH_QUEUE_DIR", request["env"])
        self.assertEqual(request["env"]["ORCH_CONSOLE"], "0")

    def test_the_curator_joins_only_the_networks_its_role_allows(self) -> None:
        # The store is one of them: a relation the review writes is embedded like any
        # other write (#173). A network the role does not declare is dropped, not asked for.
        config = self._config(ORCH_LEAD_NETWORKS="memory,secrets,storage,model,weblan")
        request = self._request(curation.enqueue(config, {ENTRY}, 500))
        self.assertEqual(request["network"], "memory")
        self.assertEqual(sorted(request["extra_networks"]), ["model", "secrets", "storage"])
        self.assertNotIn("weblan", [request["network"], *request["extra_networks"]])

    def test_a_deployment_with_no_queue_says_so_instead_of_spawning_a_process(self) -> None:
        without = replace(self._config(), queue_dir="")
        with mock.patch("subprocess.Popen") as popen, self.assertRaises(curation.CurationError) as ctx:
            curation.enqueue(without, {ENTRY}, 500)
        popen.assert_not_called()
        self.assertIn("ORCH_QUEUE_DIR", str(ctx.exception))

    def test_a_role_with_no_network_is_a_refusal_not_a_container(self) -> None:
        config = self._config(ORCH_LEAD_NETWORKS="none")
        with self.assertRaises(curation.CurationError):
            curation.enqueue(config, {ENTRY}, 500)


class _Graph:
    """As much of the knowledge graph as a review with nothing to review touches."""

    def entities(self) -> list:
        return []

    def current_relations(self) -> list:
        return []


class ProcessTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.run_dir = self.root / "runs" / RUN_ID
        self.run_dir.mkdir(parents=True)
        Registry(self.run_dir / "registry.sqlite", RUN_ID).close()
        self.job = self.run_dir / curation.JOB_FILE
        self._env = mock.patch.dict(
            os.environ,
            {
                "ORCH_PROVIDER": "mock",
                "ORCH_WORKSPACE": str(self.root),
                "ORCH_INPUTS": str(self.root),
                "ORCH_RUN_ID": RUN_ID,
            },
            clear=True,
        )
        self._env.start()
        self.addCleanup(self._env.stop)
        self.config = Config.from_env()

    def _write(self, payload: object) -> None:
        self.job.write_text(json.dumps(payload), encoding="utf-8")

    def test_a_malformed_job_is_a_reason_not_a_crash(self) -> None:
        for payload in (
            {"run_id": "../etc", "entries": [ENTRY], "tokens": 10},
            {"run_id": RUN_ID, "entries": ["not-an-id"], "tokens": 10},
            {"run_id": RUN_ID, "entries": [ENTRY], "tokens": 0},
            {"run_id": RUN_ID, "entries": [ENTRY], "tokens": "10"},
        ):
            with self.subTest(payload=payload):
                self._write(payload)
                ok, reason = curation.process(self.config, self.job)
                self.assertFalse(ok)
                self.assertTrue(reason)

    def test_a_job_with_no_memory_entry_reviews_the_skills_instead(self) -> None:
        """Empty entries means "no memory to review", not "nothing to do" (#194)."""
        self._write({"run_id": RUN_ID, "entries": [], "tokens": 500})
        with (
            mock.patch.object(Lead, "review_links") as links,
            mock.patch.object(Lead, "review_skills") as skills,
        ):
            ok, reason = curation.process(self.config, self.job)
        self.assertTrue(ok, reason)
        self.assertFalse(links.called)
        self.assertTrue(skills.called)

    def test_a_job_with_no_entry_left_to_review_succeeds_without_a_model_call(self) -> None:
        self._write({"run_id": RUN_ID, "entries": [ENTRY], "tokens": 500})
        store = mock.Mock()
        store.current.return_value = []
        with (
            mock.patch.object(Lead, "_long_term", return_value=store),
            mock.patch.object(Lead, "_knowledge", return_value=_Graph()),
        ):
            ok, reason = curation.process(self.config, self.job)
        self.assertTrue(ok, reason)

    def test_the_outcome_is_recorded_whichever_way_it_went(self) -> None:
        self._write({"run_id": RUN_ID, "entries": [ENTRY], "tokens": 500})
        with mock.patch.object(Lead, "review_links", side_effect=RuntimeError("the graph is gone")):
            ok, reason = curation.process(self.config, self.job)
        self.assertFalse(ok)
        path = curation.write_status(self.config, ok, reason, started=0.0)
        recorded = json.loads(path.read_text())
        self.assertEqual(recorded["status"], "failed")
        self.assertIn("the graph is gone", recorded["reason"])

    def test_a_job_nobody_answered_is_queued_not_lost(self) -> None:
        self.assertEqual(curation.state(self.run_dir)["status"], "none")
        self._write({"run_id": RUN_ID, "entries": [ENTRY], "tokens": 500})
        self.assertEqual(curation.state(self.run_dir)["status"], "queued")
        curation.write_status(self.config, True, "", started=0.0)
        self.assertEqual(curation.state(self.run_dir)["status"], "done")

    def test_main_records_the_outcome_and_removes_the_job_it_processed(self) -> None:
        self._write({"run_id": RUN_ID, "entries": [ENTRY], "tokens": 500})
        store = mock.Mock()
        store.current.return_value = []
        with (
            mock.patch.object(Lead, "_long_term", return_value=store),
            mock.patch.object(Lead, "_knowledge", return_value=_Graph()),
            mock.patch("builtins.print"),
        ):
            self.assertEqual(curation.main(), 0)
        self.assertFalse(self.job.exists())
        self.assertEqual(curation.state(self.run_dir)["status"], "done")

    def test_main_without_a_job_fails_loudly(self) -> None:
        with mock.patch("builtins.print"):
            self.assertEqual(curation.main(), 1)


class CuratorRoleTest(unittest.TestCase):
    def test_the_curator_mounts_the_run_it_reviews_and_nothing_of_the_rest(self) -> None:
        prepared = roles.mounts("curator", run_id=RUN_ID)
        self.assertEqual(
            [(mount.target, mount.mode) for mount in prepared],
            [
                (f"/workspace/runs/{RUN_ID}", "rw"),
                ("/workspace/state", "rw"),
                ("/workspace/memory", "ro"),
                ("/data", "ro"),
            ],
        )

    def test_the_curator_can_read_the_entries_but_not_rewrite_them(self) -> None:
        # A review that could edit the facts it is checking would be judging its own writing.
        modes = {mount.target: mount.mode for mount in roles.mounts("curator", run_id=RUN_ID)}
        self.assertEqual(modes["/workspace/memory"], "ro")

    def test_the_curator_asks_for_no_container_and_holds_no_socket(self) -> None:
        prepared = roles.mounts("curator", run_id=RUN_ID)
        self.assertFalse(any(mount.queue for mount in prepared))
        self.assertEqual(roles.get("curator").networks, ("memory", "secrets", "model", "storage"))


if __name__ == "__main__":
    unittest.main()
