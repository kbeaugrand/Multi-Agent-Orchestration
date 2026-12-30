"""A run a killed process left `running` is closed, and a live one never is."""

import os
import socket
import tempfile
import time
import unittest
from pathlib import Path

from orchestra.catalog import Catalog, catalog_path
from orchestra.reconcile import DEAD, LIVE, LOCK_NAME, UNKNOWN, RunLock, liveness, reconcile_runs


class LivenessTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.runs = Path(self._tmp.name) / "runs"
        self.run_dir = self.runs / "run-1"
        self.run_dir.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _age(self, seconds: float) -> None:
        stamp = time.time() - seconds
        os.utime(self.run_dir, (stamp, stamp))

    def test_a_lock_nobody_holds_is_dead(self):
        (self.run_dir / LOCK_NAME).write_text("12345", encoding="utf-8")
        self.assertEqual(liveness(self.run_dir), DEAD)

    def test_a_lock_a_live_process_holds_is_live(self):
        lock = RunLock(self.run_dir / LOCK_NAME)
        lock.acquire()
        try:
            self.assertEqual(liveness(self.run_dir), LIVE)
        finally:
            lock.release()
        # The kernel dropped it with the handle: the run is now a leftover.
        self.assertEqual(liveness(self.run_dir), DEAD)

    def test_a_second_owner_cannot_take_a_held_lock(self):
        first = RunLock(self.run_dir / LOCK_NAME)
        first.acquire()
        try:
            with self.assertRaises(RuntimeError):
                RunLock(self.run_dir / LOCK_NAME).acquire()
        finally:
            first.release()

    def test_a_console_socket_that_answers_is_live(self):
        if not hasattr(socket, "AF_UNIX"):
            self.skipTest("no AF_UNIX on this platform")
        path = self.run_dir / "console.sock"
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(path))
        server.listen(1)
        try:
            self.assertEqual(liveness(self.run_dir), LIVE)
        finally:
            server.close()
        # The file stays behind when the listener goes: that is the stale case.
        self.assertTrue(path.exists())
        self.assertEqual(liveness(self.run_dir), DEAD)

    def test_nothing_to_go_on_and_a_fresh_run_is_unknown(self):
        self.assertEqual(liveness(self.run_dir, age_s=900), UNKNOWN)

    def test_nothing_to_go_on_and_an_old_run_is_dead(self):
        self._age(3600)
        self.assertEqual(liveness(self.run_dir, age_s=900), DEAD)

    def test_a_missing_run_directory_is_unknown(self):
        self.assertEqual(liveness(self.runs / "never-started"), UNKNOWN)


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.workspace = Path(self._tmp.name)
        self.runs = self.workspace / "runs"
        self.catalog = Catalog(catalog_path(self.workspace))

    def tearDown(self):
        self.catalog.close()
        self._tmp.cleanup()

    def _session(self, run_id: str, *, finished: bool = False) -> None:
        (self.runs / run_id).mkdir(parents=True, exist_ok=True)
        self.catalog.append(
            session_id=run_id,
            actor="orchestrator",
            kind="session_started",
            data={"task": "t", "provider": "mock"},
        )
        if finished:
            self.catalog.append(
                session_id=run_id,
                actor="orchestrator",
                kind="session_finished",
                data={"status": "ok"},
            )

    def test_a_run_left_running_is_closed(self):
        self._session("run-1")
        (self.runs / "run-1" / LOCK_NAME).write_text("4242", encoding="utf-8")
        closed = reconcile_runs(self.catalog, self.runs)
        self.assertEqual(closed, ["run-1"])
        row = self.catalog.session("run-1")
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "failed")

    def test_a_live_run_is_never_closed(self):
        self._session("run-1")
        lock = RunLock(self.runs / "run-1" / LOCK_NAME)
        lock.acquire()
        try:
            self.assertEqual(reconcile_runs(self.catalog, self.runs), [])
            row = self.catalog.session("run-1")
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "running")
        finally:
            lock.release()

    def test_a_finished_session_is_left_alone(self):
        self._session("run-1", finished=True)
        (self.runs / "run-1" / LOCK_NAME).write_text("4242", encoding="utf-8")
        self.assertEqual(reconcile_runs(self.catalog, self.runs), [])
        row = self.catalog.session("run-1")
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "ok")

    def test_a_fresh_run_without_evidence_is_left_alone(self):
        self._session("run-1")
        self.assertEqual(reconcile_runs(self.catalog, self.runs), [])
        row = self.catalog.session("run-1")
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "running")

    def test_an_old_run_without_evidence_is_closed(self):
        self._session("run-1")
        stamp = time.time() - 7200
        os.utime(self.runs / "run-1", (stamp, stamp))
        closed = reconcile_runs(self.catalog, self.runs, age_s=900)
        self.assertEqual(closed, ["run-1"])

    def test_the_catalog_chain_stays_intact(self):
        self._session("run-1")
        (self.runs / "run-1" / LOCK_NAME).write_text("4242", encoding="utf-8")
        reconcile_runs(self.catalog, self.runs)
        status = self.catalog.verify()
        self.assertTrue(status.intact)


if __name__ == "__main__":
    unittest.main()
