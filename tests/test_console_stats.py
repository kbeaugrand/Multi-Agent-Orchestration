"""The numbers the console shows, held against a fixture catalog (#232).

Every KPI is asserted against a catalog this test built, so a page cannot show a number the
data does not support.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orchestra.catalog import catalog_path, open_catalog
from orchestra.console_stats import human_duration, human_tokens, overview

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


class OverviewTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        catalog = open_catalog(self.workspace)
        # Three finished runs and one that is still going.
        self.tokens = {}
        for index, (status, _age_h, _duration_s, units, accepted, tokens) in enumerate(
            [
                ("accepted", 2, 120, 3, 3, 900),
                ("failed", 30, 60, 2, 1, 300),
                ("accepted", 24 * 10, 600, 4, 4, 5000),
                ("running", 0, 0, 2, 1, 100),
            ]
        ):
            session_id = f"run-{index}"
            self.tokens[index] = tokens
            catalog.append(session_id=session_id, actor="lead", kind="session_started",
                           model="gpt-lead")
            if status != "running":
                # A run that is still going has no session_finished row: that is what makes it
                # running, and the fixture has to say the same thing the runtime does.
                catalog.append(
                    session_id=session_id, actor="lead", kind="session_finished",
                    data={"status": status, "units_total": units, "units_accepted": accepted,
                          "attempts": accepted, "tokens": tokens},
                )
        catalog.close()
        # Backdate: the projection is a plain table, so the fixture can move it in time.
        connection = sqlite3.connect(catalog_path(self.workspace))
        try:
            for index, age_h, duration_s in ((0, 2, 120), (1, 30, 60), (2, 24 * 10, 600)):
                started = NOW - timedelta(hours=age_h)
                connection.execute(
                    "UPDATE sessions SET started_at=?, ended_at=? WHERE id=?",
                    (_iso(started), _iso(started + timedelta(seconds=duration_s)), f"run-{index}"),
                )
                connection.execute(
                    "INSERT INTO exchanges (session_id, ts, actor, kind, model, prompt, response,"
                    " data, tokens_in, tokens_out, prev_hash, hash)"
                    " VALUES (?,?,'lead','answer','gpt-lead','','','{}',?,?,?,?)",
                    (f"run-{index}", _iso(started), self.tokens[index] // 2,
                     self.tokens[index] // 2, "x", f"h{index}"),
                )
            connection.execute(
                "UPDATE sessions SET started_at=?, units_total=2, units_accepted=1, attempts=1,"
                " tokens=100 WHERE id='run-3'",
                (_iso(NOW - timedelta(minutes=5)),),
            )
            connection.execute(
                "INSERT INTO exchanges (session_id, ts, actor, kind, model, prompt, response,"
                " data, tokens_in, tokens_out, prev_hash, hash)"
                " VALUES ('run-3',?,'lead','answer','gpt-lead','','','{}',50,50,'x','h3')",
                (_iso(NOW - timedelta(minutes=5)),),
            )
            connection.commit()
        finally:
            connection.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_counts_and_windows(self) -> None:
        stats = overview(self.workspace, now=NOW)
        self.assertEqual(stats.sessions_total, 4)
        self.assertEqual(stats.sessions_active, 1)
        # 24h: run-0 (accepted) and run-3 (running, no end time) started inside it.
        self.assertEqual(stats.window("24h").sessions, 2)
        self.assertEqual(stats.window("24h").errors, 0)
        # 7d adds the failed run at 30 hours.
        self.assertEqual(stats.window("7d").sessions, 3)
        self.assertEqual(stats.window("7d").errors, 1)
        self.assertEqual(stats.window("30d").sessions, 4)

    def test_tokens_are_summed_per_window_and_per_model(self) -> None:
        stats = overview(self.workspace, now=NOW)
        self.assertEqual(stats.window("24h").tokens, 1000)  # 900 + 100
        self.assertEqual(stats.window("30d").tokens, 6300)
        self.assertEqual(sum(slice_.tokens for slice_ in stats.per_model), 6300)
        lead = next(slice_ for slice_ in stats.per_model if slice_.model == "gpt-lead")
        self.assertEqual(lead.tokens, 6300)

    def test_units_and_durations(self) -> None:
        stats = overview(self.workspace, now=NOW)
        self.assertEqual(stats.units_accepted, 9)
        self.assertEqual(stats.units_attempted, 11)
        # Durations: 120s, 60s, 600s, and the running one at 300s.
        self.assertEqual(stats.median_duration_s, 210.0)
        self.assertGreaterEqual(stats.p95_duration_s, 300.0)

    def test_recent_runs_are_newest_first(self) -> None:
        stats = overview(self.workspace, now=NOW)
        self.assertEqual(stats.recent[0].id, "run-3")
        self.assertTrue(stats.recent[0].running)
        self.assertEqual([row.id for row in stats.recent], ["run-3", "run-0", "run-1", "run-2"])

    def test_the_json_matches_the_object(self) -> None:
        stats = overview(self.workspace, now=NOW)
        payload = stats.as_dict()
        self.assertEqual(payload["sessions_total"], 4)
        self.assertEqual(payload["tokens"], 6300)
        self.assertEqual(payload["windows"][1]["label"], "7d")
        self.assertEqual(payload["recent"][0]["id"], "run-3")

    def test_a_viewer_that_does_not_own_the_catalogue_reads_a_snapshot(self) -> None:
        # The console runs as root and the lead as the agent uid. A read-only open that creates
        # the WAL index leaves a root-owned `-shm` the lead cannot use, which is how a run
        # failed to start its own catalogue. A viewer that does not own the file asks for a
        # snapshot instead, and creates no locking state.
        from orchestra.catalog import catalog_path
        from orchestra.console_stats import _uri_for

        path = catalog_path(self.workspace)
        self.assertEqual(_uri_for(path, os.geteuid() + 1), "mode=ro&immutable=1")
        self.assertEqual(_uri_for(path, os.geteuid()), "mode=ro")

    def test_a_catalogue_a_run_is_writing_answers_zeroes_instead_of_raising(self) -> None:
        # A run holds the catalogue while it works; a console page must not turn that into an
        # exception, and a page render must never be able to fail a session.
        import sqlite3

        from orchestra import console_stats

        def broken(_path: object) -> sqlite3.Connection:
            raise sqlite3.OperationalError("database is locked")

        original = console_stats._connect
        console_stats._connect = broken  # type: ignore[assignment]
        try:
            stats = overview(self.workspace, now=NOW)
        finally:
            console_stats._connect = original
        self.assertEqual(stats.sessions_total, 0)
        self.assertEqual(stats.window("7d").tokens, 0)

    def test_an_empty_workspace_is_zeroes_not_an_error(self) -> None:
        empty = overview(Path(self._tmp.name) / "nothing-here", now=NOW)
        self.assertEqual(empty.sessions_total, 0)
        self.assertEqual(empty.window("30d").tokens, 0)
        self.assertEqual(empty.per_model, ())


class FormatTest(unittest.TestCase):
    def test_durations_read_like_a_person_wrote_them(self) -> None:
        self.assertEqual(human_duration(8), "8s")
        self.assertEqual(human_duration(252), "4m12s")
        self.assertEqual(human_duration(7500), "2h05m")

    def test_tokens_are_shortened(self) -> None:
        self.assertEqual(human_tokens(999), "999")
        self.assertEqual(human_tokens(1234), "1.2k")
        self.assertEqual(human_tokens(1_234_567), "1.2M")


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
