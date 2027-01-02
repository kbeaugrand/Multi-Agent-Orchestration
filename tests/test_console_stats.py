"""The numbers the console shows, held against a fixture catalog (#232).

Every KPI is asserted against a catalog this test built, so a page cannot show a number the
data does not support.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from orchestra import catalog as catalog_module
from orchestra.catalog import catalog_path, open_catalog, read_uri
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
        from unittest import mock

        from orchestra.catalog import catalog_path

        path = catalog_path(self.workspace)
        with mock.patch("orchestra.catalog._uid", return_value=os.geteuid() + 1):
            self.assertEqual(read_uri(path), "mode=ro&immutable=1")
        with mock.patch("orchestra.catalog._uid", return_value=os.geteuid()):
            self.assertEqual(read_uri(path), "mode=ro")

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


class NoUidPlatformTest(unittest.TestCase):
    """A platform with no uid reads the catalogue instead of failing every page (#273).

    Windows has no `os.geteuid`: the reader that decides between a live open and a snapshot has
    to work without it. Reproduced here by removing the function, which is what the platform
    does, rather than by patching it to raise.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)
        writer = open_catalog(self.workspace)
        writer.append(session_id="run-1", actor="lead", kind="session_started", model="m")
        writer.close()

    @contextlib.contextmanager
    def without_geteuid(self):
        saved = getattr(os, "geteuid", None)
        if saved is None:
            self.skipTest("this platform has no os.geteuid")
        del os.geteuid
        try:
            yield
        finally:
            os.geteuid = saved  # type: ignore[attr-defined]

    def test_the_numbers_are_read_without_a_uid(self) -> None:
        with self.without_geteuid():
            stats = overview(self.workspace)
        self.assertEqual(stats.sessions_total, 1)
        self.assertEqual(stats.window("24h").sessions, 1)

    def test_the_catalogue_is_opened_read_only_without_a_uid(self) -> None:
        with self.without_geteuid():
            uri = read_uri(catalog_path(self.workspace))
            reader = open_catalog(self.workspace, readonly=True)
        try:
            self.assertEqual(uri, "mode=ro")
            self.assertEqual(reader.counts()["sessions"], 1)
        finally:
            reader.close()

    def test_a_message_about_the_catalogue_names_the_uid_it_has(self) -> None:
        # The failure path must not raise while explaining itself: it is the message a person
        # reads instead of a traceback.
        with self.without_geteuid():
            text = catalog_module._unreadable(catalog_path(self.workspace), OSError("nope"))
        self.assertIn("no uid", text)
        self.assertNotIn("uid -1", text)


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


class RunsQueryTest(unittest.TestCase):
    """The runs table: filters, sorting, paging, and the numbers behind them (#232)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        catalog = open_catalog(self.workspace)
        for index in range(6):
            status = "failed" if index == 2 else "accepted"
            catalog.append(session_id=f"run-{index}", actor="lead", kind="session_started",
                           model="gpt-lead" if index % 2 else "other-model",
                           data={"model_lead": "gpt-lead" if index % 2 else "other-model"})
            catalog.append(session_id=f"run-{index}", actor="lead", kind="session_finished",
                           data={"status": status, "units_total": index + 1,
                                 "units_accepted": index, "attempts": index, "tokens": index * 100})
        catalog.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_text_filter_matches_the_task_or_the_id(self) -> None:
        from orchestra.console_stats import RunsQuery, runs

        rows, total = runs(self.workspace, RunsQuery(text="run-3"), now=NOW)
        self.assertEqual(total, 1)
        self.assertEqual(rows[0].id, "run-3")

    def test_the_errors_filter_keeps_only_runs_that_failed(self) -> None:
        from orchestra.console_stats import RunsQuery, runs

        rows, total = runs(self.workspace, RunsQuery(errors_only=True), now=NOW)
        self.assertEqual(total, 1)
        self.assertEqual(rows[0].id, "run-2")

    def test_a_model_filter_matches_either_model_column(self) -> None:
        from orchestra.console_stats import RunsQuery, runs

        _, total = runs(self.workspace, RunsQuery(model="other-model"), now=NOW)
        self.assertEqual(total, 3)

    def test_sorting_and_paging(self) -> None:
        from orchestra.console_stats import RunsQuery, runs

        rows, total = runs(self.workspace, RunsQuery(sort="tokens", limit=2, offset=0), now=NOW)
        self.assertEqual(total, 6)
        self.assertEqual([row.id for row in rows], ["run-5", "run-4"])
        rows, _ = runs(self.workspace, RunsQuery(sort="tokens", limit=2, offset=2), now=NOW)
        self.assertEqual([row.id for row in rows], ["run-3", "run-2"])

    def test_a_minimum_token_filter(self) -> None:
        from orchestra.console_stats import RunsQuery, runs

        _, total = runs(self.workspace, RunsQuery(min_tokens=400), now=NOW)
        self.assertEqual(total, 2)

    def test_the_page_and_the_api_agree(self) -> None:
        import json as _json

        from orchestra.web import Console

        console = Console(self.workspace)
        status, body = console.render("/api/runs?sort=tokens&limit=3")
        self.assertEqual(status, 200)
        payload = _json.loads(body)
        self.assertEqual(payload["total"], 6)
        self.assertEqual([row["id"] for row in payload["runs"]], ["run-5", "run-4", "run-3"])
        status, page = console.render("/runs?sort=tokens&limit=3")
        self.assertEqual(status, 200)
        self.assertIn("run-5", page)
        self.assertIn("1-3 of 6 run(s)", page)

    def test_a_run_link_drills_down_to_the_run_page(self) -> None:
        from orchestra.web import Console

        status, page = Console(self.workspace).render("/runs/run-1")
        self.assertEqual(status, 200)
        self.assertIn("run-1", page)

    def test_an_unknown_run_is_a_404_not_a_crash(self) -> None:
        from orchestra.web import Console

        status, _ = Console(self.workspace).render("/runs/nope")
        self.assertEqual(status, 404)


class PerformanceTest(unittest.TestCase):
    """The criterion in #232: 200 runs and 20 000 exchanges under a second."""

    def test_the_home_page_and_the_runs_table_stay_under_a_second(self) -> None:
        import time as _time

        from orchestra.web import Console

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            catalog = open_catalog(workspace)
            for index in range(200):
                catalog.append(session_id=f"run-{index}", actor="lead", kind="session_started",
                               model="gpt-lead")
                catalog.append(session_id=f"run-{index}", actor="lead", kind="session_finished",
                               data={"status": "accepted", "units_total": 4, "units_accepted": 4,
                                     "attempts": 4, "tokens": 1000})
            catalog.close()
            connection = sqlite3.connect(catalog_path(workspace))
            try:
                rows = []
                for index in range(20_000):
                    rows.append((f"run-{index % 200}", f"2026-12-30T10:00:{index % 60:02d}+00:00",
                                 "lead", "answer", "gpt-lead", "", "", "{}", 10, 10, "x", f"h{index}"))
                connection.executemany(
                    "INSERT INTO exchanges (session_id, ts, actor, kind, model, prompt, response,"
                    " data, tokens_in, tokens_out, prev_hash, hash) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                connection.commit()
            finally:
                connection.close()

            console = Console(workspace)
            started = _time.monotonic()
            status, _ = console.render("/")
            home = _time.monotonic() - started
            started = _time.monotonic()
            status_runs, _ = console.render("/runs?limit=25")
            table = _time.monotonic() - started
            started = _time.monotonic()
            status_chart, _ = console.render("/analytics")
            chart = _time.monotonic() - started
        self.assertEqual((status, status_runs, status_chart), (200, 200, 200))
        self.assertLess(home, 1.0, f"the home page took {home:.2f}s")
        self.assertLess(table, 1.0, f"the runs table took {table:.2f}s")
        self.assertLess(chart, 1.0, f"the analytics page took {chart:.2f}s")


class AnalyticsTest(unittest.TestCase):
    """Tokens, models, cost and errors over a window, held against a fixture (#232, slice 3)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        catalog = open_catalog(self.workspace)
        for index in range(4):
            catalog.append(session_id=f"run-{index}", actor="lead", kind="session_started",
                           model="gpt-lead")
            catalog.append(session_id=f"run-{index}", actor="lead", kind="session_finished",
                           data={"status": "failed" if index == 1 else "accepted",
                                 "units_total": 2, "units_accepted": 2, "attempts": 2,
                                 "tokens": 1000})
        catalog.close()
        connection = sqlite3.connect(catalog_path(self.workspace))
        try:
            # Two days of traffic: run-0 and run-1 yesterday, run-2 and run-3 today.
            for index in range(4):
                started = NOW - timedelta(days=1 if index < 2 else 0, hours=1)
                connection.execute(
                    "UPDATE sessions SET started_at=?, ended_at=? WHERE id=?",
                    (_iso(started), _iso(started + timedelta(minutes=2)), f"run-{index}"),
                )
            rows = [
                ("run-0", "2026-12-30T09:00:00+00:00", "gpt-lead", 600, 400),
                ("run-1", "2026-12-30T10:00:00+00:00", "gpt-lead", 200, 100),
                ("run-2", "2026-12-31T09:00:00+00:00", "cheap-model", 1000, 500),
                ("run-3", "2026-12-31T09:30:00+00:00", "cheap-model", 300, 200),
            ]
            connection.executemany(
                "INSERT INTO exchanges (session_id, ts, actor, kind, model, prompt, response, data,"
                " tokens_in, tokens_out, prev_hash, hash) VALUES (?,?, 'lead','answer',?,'','','{}',"
                " ?,?, 'x', ?)",
                [(run, ts, model, tokens_in, tokens_out, f"h{index}")
                 for index, (run, ts, model, tokens_in, tokens_out) in enumerate(rows)],
            )
            connection.commit()
        finally:
            connection.close()
        # A failed unit with a message that carries an id and a path: two runs, one bug.
        run_dir = self.workspace / "runs" / "run-1"
        run_dir.mkdir(parents=True)
        registry = sqlite3.connect(run_dir / "registry.sqlite")
        try:
            registry.execute("CREATE TABLE tasks (id TEXT, last_error TEXT, updated_at TEXT)")
            registry.executemany(
                "INSERT INTO tasks VALUES (?,?,?)",
                [("t1", "ProviderError: HTTP 500 from /v1/chat at 09:41", "2026-12-30T10:00:00+00:00"),
                 ("t2", "ProviderError: HTTP 500 from /v1/chat at 10:03", "2026-12-30T10:05:00+00:00")],
            )
            registry.commit()
        finally:
            registry.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_days_sum_to_the_total(self) -> None:
        from orchestra.console_stats import analytics

        stats = analytics(self.workspace, now=NOW, prices=None)
        self.assertEqual(stats.tokens, 3300)
        self.assertEqual(sum(day.tokens for day in stats.days), 3300)
        self.assertEqual(len(stats.days), 30)
        self.assertEqual(stats.days[-1].day, "2026-12-31")
        self.assertEqual(stats.days[-1].tokens, 2000)  # run-2 and run-3
        self.assertEqual(stats.days[-2].tokens, 1300)  # run-0 and run-1

    def test_the_models_sum_to_the_total_and_their_shares_to_one(self) -> None:
        from orchestra.console_stats import analytics

        stats = analytics(self.workspace, now=NOW, prices=None)
        self.assertEqual(sum(use.tokens for use in stats.per_model), stats.tokens)
        self.assertAlmostEqual(sum(use.share for use in stats.per_model), 1.0)
        lead = next(use for use in stats.per_model if use.model == "gpt-lead")
        self.assertEqual(lead.tokens, 1300)
        # The catalog records one exchange per appended event, so the four session events
        # attributed to gpt-lead count here as well as the two answers.
        self.assertEqual(lead.exchanges, 6)
        self.assertAlmostEqual(lead.share, 1300 / 3300, places=4)

    def test_failed_runs_are_counted_per_day(self) -> None:
        from orchestra.console_stats import analytics

        stats = analytics(self.workspace, now=NOW, prices=None)
        self.assertEqual(stats.errors_total, 1)
        self.assertEqual(stats.days[-2].errors, 1)
        self.assertEqual(stats.days[-2].sessions, 2)
        self.assertEqual(stats.days[-1].errors, 0)

    def test_cost_is_computed_from_the_price_table(self) -> None:
        from orchestra.console_stats import PriceTable, analytics

        prices = PriceTable({"gpt-lead": (3.0, 15.0), "cheap-model": (1.0, 2.0)})
        stats = analytics(self.workspace, now=NOW, prices=prices)
        lead = next(cost for cost in stats.costs if cost.model == "gpt-lead")
        # 800 in at $3/M + 500 out at $15/M
        self.assertAlmostEqual(lead.amount or 0, 800 / 1_000_000 * 3 + 500 / 1_000_000 * 15)
        cheap = next(cost for cost in stats.costs if cost.model == "cheap-model")
        self.assertAlmostEqual(cheap.amount or 0, 1300 / 1_000_000 * 1 + 700 / 1_000_000 * 2)
        self.assertAlmostEqual(stats.total_cost or 0,
                               (lead.amount or 0) + (cheap.amount or 0))

    def test_a_model_without_a_price_is_not_counted_as_free(self) -> None:
        from orchestra.console_stats import PriceTable, analytics

        stats = analytics(self.workspace, now=NOW,
                          prices=PriceTable({"gpt-lead": (3.0, 15.0)}))
        self.assertEqual(stats.unpriced, ("cheap-model",))
        self.assertAlmostEqual(stats.total_cost or 0, 800 / 1_000_000 * 3 + 500 / 1_000_000 * 15)

    def test_no_price_table_means_no_cost_at_all(self) -> None:
        from orchestra.console_stats import analytics, price_table

        stats = analytics(self.workspace, now=NOW, prices=price_table(""))
        self.assertFalse(stats.prices.configured)
        self.assertIsNone(stats.total_cost)
        self.assertTrue(all(cost.amount is None for cost in stats.costs))
        self.assertIsNone(stats.as_dict()["cost"]["total"])

    def test_a_price_table_that_cannot_be_read_says_why(self) -> None:
        from orchestra.console_stats import price_table

        broken = price_table("{not json")
        self.assertFalse(broken.configured)
        self.assertIn("not valid JSON", broken.error)
        wrong_shape = price_table('["gpt-lead"]')
        self.assertIn("JSON object", wrong_shape.error)
        bad_entry = price_table('{"gpt-lead": {"in": "free"}}')
        self.assertIn("gpt-lead", bad_entry.error)
        # One number for both directions is a legitimate table.
        flat = price_table('{"gpt-lead": 2.5}')
        self.assertEqual(flat.prices["gpt-lead"], (2.5, 2.5))

    def test_errors_group_by_shape_not_by_timestamp(self) -> None:
        from orchestra.console_stats import analytics, error_signature

        self.assertEqual(error_signature("HTTP 500 from /v1/chat at 09:41"),
                         error_signature("HTTP 500 from /v1/chat at 10:03"))
        self.assertNotEqual(error_signature("HTTP 500 from /v1/chat"),
                            error_signature("HTTP 401 from /v1/chat"))
        self.assertEqual(error_signature("run id 9f8e7d6c-1234-5678-9abc-def012345678 lost"),
                         "run id <id> lost")
        stats = analytics(self.workspace, now=NOW, prices=None)
        signature = next(sig for sig in stats.signatures
                         if sig.signature.startswith("ProviderError"))
        self.assertEqual(signature.count, 2)
        # The failed run itself is a signature too: a run that dies before its units report
        # anything is exactly the failure a person must still see.
        self.assertTrue(any(sig.signature == "session status: failed" for sig in stats.signatures))

    def test_the_page_and_the_api_agree(self) -> None:
        import json as _json

        from orchestra.web import Console

        console = Console(self.workspace)
        status, body = console.render("/api/analytics")
        self.assertEqual(status, 200)
        payload = _json.loads(body)
        self.assertEqual(payload["tokens"], 3300)
        self.assertEqual(sum(day["tokens"] for day in payload["days"]), 3300)
        self.assertFalse(payload["cost"]["configured"])
        self.assertIsNone(payload["cost"]["total"])
        status, page = console.render("/analytics")
        self.assertEqual(status, 200)
        self.assertIn("Tokens per day", page)
        self.assertIn("bar-in", page)
        self.assertIn("2026-12-31", page)
        self.assertIn("Cost is not shown", page)

    def test_an_empty_workspace_is_zeroes_not_an_error(self) -> None:
        from orchestra.console_stats import analytics

        empty = analytics(self.workspace / "nothing-here", now=NOW, prices=None)
        self.assertEqual(empty.tokens, 0)
        self.assertEqual(empty.sessions_total, 0)
        self.assertEqual(empty.per_model, ())
        self.assertEqual(len(empty.days), 30)


class CatalogViewTest(unittest.TestCase):
    """Agents and skills in one place: versions, gates, and the use the stack records (#232)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        catalog = open_catalog(self.workspace)
        catalog.append(session_id="run-a", actor="lead", kind="session_started", model="gpt-lead")
        catalog.append(session_id="run-b", actor="lead", kind="session_started", model="gpt-lead")
        catalog.append(session_id="run-a", actor="orchestrator", kind="agent_registered", data={
            "role": "auditor", "version": 1, "prompt_path": "agents/auditor/v1/AGENT.md",
            "prompt_sha": "a" * 64, "model": "gpt-lead", "tools": [],
        })
        catalog.append(session_id="run-a", actor="orchestrator", kind="agent_registered", data={
            "role": "auditor", "version": 2, "prompt_path": "agents/auditor/v2/AGENT.md",
            "prompt_sha": "b" * 64, "model": "gpt-lead", "tools": [],
        })
        catalog.append(session_id="run-b", actor="curator", kind="agent_retired",
                       data={"role": "auditor", "version": 1})
        catalog.append(session_id="run-a", actor="skill-writer", kind="skill_registered", data={
            "name": "repo-audit", "version": 1, "task_kind": "audit", "description": "d",
            "path": "skills/repo-audit/v1/SKILL.md", "digest": "c" * 64, "gate": "passed",
        })
        catalog.append(session_id="run-b", actor="skill-writer", kind="skill_registered", data={
            "name": "repo-audit", "version": 2, "task_kind": "audit", "description": "d",
            "path": "skills/repo-audit/v2/SKILL.md", "digest": "d" * 64, "gate": "passed",
        })
        catalog.append(session_id="run-b", actor="curator", kind="skill_retired",
                       data={"name": "repo-audit", "version": 1})
        # run-b reused version 2 of the skill.
        catalog.append(session_id="run-b", actor="orchestrator", kind="skill_reused",
                       data={"name": "repo-audit", "version": 2, "path": "p", "digest": "d" * 64})
        catalog.close()

        # run-a picked auditor v2 for two units; run-b never picked a stored agent.
        run_dir = self.workspace / "runs" / "run-a"
        run_dir.mkdir(parents=True)
        registry = sqlite3.connect(run_dir / "registry.sqlite")
        try:
            registry.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY AUTOINCREMENT,"
                             " ts TEXT NOT NULL, task_id TEXT, kind TEXT NOT NULL, payload TEXT NOT NULL)")
            registry.executemany(
                "INSERT INTO events (ts, task_id, kind, payload) VALUES (?,?,?,?)",
                [("2026-12-30T09:00:00+00:00", "u1", "unit_agent_selected",
                  '{"name": "auditor", "version": 2}'),
                 ("2026-12-30T09:05:00+00:00", "u2", "unit_agent_selected",
                  '{"name": "auditor", "version": 2}'),
                 ("2026-12-30T09:06:00+00:00", "u2", "unit_started", '{"unit": "u2"}')],
            )
            registry.commit()
        finally:
            registry.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_versions_gates_and_counts(self) -> None:
        from orchestra.console_stats import catalog_view

        view = catalog_view(self.workspace, now=NOW)
        self.assertEqual([(agent.role, agent.version) for agent in view.agents],
                         [("auditor", 1), ("auditor", 2)])
        self.assertEqual((view.agents_active, view.agents_retired), (1, 1))
        self.assertEqual((view.skills_active, view.skills_retired), (1, 1))
        self.assertEqual(view.skills_other, 0)

    def test_use_comes_from_the_record_not_from_a_guess(self) -> None:
        from orchestra.console_stats import catalog_view

        view = catalog_view(self.workspace, now=NOW)
        v1, v2 = view.agents
        self.assertEqual(v1.selected, 0)  # retired, and never picked
        self.assertEqual(v2.selected, 2)  # two units in run-a
        self.assertEqual(v2.last_selected, "2026-12-30T09:05:00+00:00")
        skill_v1, skill_v2 = view.skills
        self.assertEqual(skill_v1.reused, 0)
        self.assertEqual(skill_v2.reused, 1)
        # The reuse happened in run-b, and the timestamp is the one the catalogue recorded.
        self.assertTrue(skill_v2.last_reused.startswith("20"))

    def test_a_use_outside_the_window_is_not_counted(self) -> None:
        from orchestra.console_stats import catalog_view

        # A year later, the same catalogue has no use inside the window: the page says zero
        # rather than reporting a number from a run nobody remembers.
        view = catalog_view(self.workspace, now=NOW + timedelta(days=400))
        self.assertEqual(sum(agent.selected for agent in view.agents), 0)
        self.assertEqual(sum(skill.reused for skill in view.skills), 0)

    def test_the_page_and_the_api_agree(self) -> None:
        import json as _json

        from orchestra.web import Console

        console = Console(self.workspace)
        status, body = console.render("/api/catalog")
        self.assertEqual(status, 200)
        payload = _json.loads(body)
        self.assertEqual(payload["counts"]["agents_active"], 1)
        self.assertEqual(payload["counts"]["skills_retired"], 1)
        status, page = console.render("/catalog")
        self.assertEqual(status, 200)
        self.assertIn("auditor", page)
        self.assertIn("repo-audit", page)
        self.assertIn("selected", page)

    def test_an_empty_workspace_is_zeroes_not_an_error(self) -> None:
        from orchestra.console_stats import catalog_view

        empty = catalog_view(self.workspace / "nothing-here", now=NOW)
        self.assertEqual(empty.agents, ())
        self.assertEqual(empty.skills, ())
        self.assertEqual(empty.as_dict()["counts"]["agents"], 0)


class NavigationTest(unittest.TestCase):
    """Four groups, one search box, and the route that moved (#232)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        open_catalog(self.workspace).close()
        from orchestra.web import Console

        self.console = Console(self.workspace)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_nav_groups_pages_and_keeps_no_flat_list(self) -> None:
        # Five groups now: the chat has one of its own, and the flight deck moved into the
        # technical pages as the internal diagnostics view (#358).
        _, page = self.console.render("/")
        for group in ("Chat", "Monitor", "Runs", "Catalog", "System"):
            self.assertIn(f'<span class="group">{group}</span>', page)
        self.assertEqual(page.count('<div class="navgroup">'), 5)
        # The pages that merged into the catalog are still routed, they just lost their own
        # nav entry: two links to the same table is the clutter the grouping exists to remove.
        self.assertNotIn('href="/agents"', page)
        self.assertIn('href="/catalog"', page)

    def test_the_header_searches_conversations(self) -> None:
        # The chat is the front door, so the box at the top searches what that page lists (#393).
        # The runs table keeps its own search, in its own filters.
        _, page = self.console.render("/")
        self.assertIn('<form class="search" method="get" action="/">', page)
        self.assertIn('placeholder="search conversations"', page)
        _, runs = self.console.render("/runs")
        self.assertIn('<form method="get" action="/runs" class="filters">', runs)

    def test_sessions_redirects_and_keeps_the_query(self) -> None:
        from orchestra.web import REDIRECTS

        # The chat is the front door (#354), so the old home path joins the moved routes.
        self.assertEqual(REDIRECTS, {"/sessions": "/runs", "/home": "/"})
        status, body = self.console.render("/sessions")
        self.assertEqual((status, body), (308, ""))

    def test_every_group_target_renders(self) -> None:
        from orchestra.web import NAV_GROUPS

        for _name, links in NAV_GROUPS:
            for href, _label, _key in links:
                status, _page = self.console.render(href)
                self.assertEqual(status, 200, f"{href} did not render")


class ChatViewTest(unittest.TestCase):
    """The conversation a run had, as the console can show it (#232)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        open_catalog(self.workspace).close()
        # Real epochs, an hour apart: the list is ordered by when a conversation last spoke,
        # and a fixture with 1970 timestamps could not tell two of them apart.
        base = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc).timestamp()
        self._conversation("run-chat", [
            (base, "person", {"type": "message", "text": "what is this repo about?"}),
            (base + 1, "orchestrator", {"type": "say", "text": "a multi-agent orchestration demo"}),
            (base + 2, "orchestrator", {"type": "ask", "id": "q1", "text": "shall I go deeper?",
                                        "choices": ["yes", "no"]}),
            (base + 3, "person", {"type": "answer", "id": "q1", "text": "yes"}),
        ])
        self._conversation("run-waiting", [
            (base + 3600, "person", {"type": "message", "text": "run the audit"}),
            (base + 3601, "orchestrator", {"type": "ask", "id": "q2", "text": "which repository?"}),
        ])

    def _conversation(self, run_id: str, records: list[tuple[float, str, dict]]) -> None:
        import json as _json

        directory = self.workspace / "runs" / run_id
        directory.mkdir(parents=True)
        lines = [
            _json.dumps({"at": at, "from": speaker, "message": message}) for at, speaker, message in records
        ]
        (directory / "console.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_conversation_is_read_in_order(self) -> None:
        from orchestra.console_stats import conversation

        found = conversation(self.workspace, "run-chat")
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual([turn.kind for turn in found.turns],
                         ["message", "say", "ask", "answer"])
        self.assertEqual(found.turns[0].speaker, "person")
        self.assertEqual(found.turns[2].choices, ("yes", "no"))
        self.assertIsNone(found.pending_question)  # the question was answered

    def test_a_question_nobody_answered_is_the_one_thing_to_show(self) -> None:
        from orchestra.console_stats import conversations

        found = {item.run_id: item for item in conversations(self.workspace)}
        waiting = found["run-waiting"].pending_question
        self.assertIsNotNone(waiting)
        assert waiting is not None
        self.assertEqual(waiting.text, "which repository?")
        self.assertIsNone(found["run-chat"].pending_question)
        # Newest activity first: run-waiting spoke last.
        self.assertEqual(list(found), ["run-waiting", "run-chat"])

    def test_a_run_without_a_console_has_no_conversation(self) -> None:
        from orchestra.console_stats import conversation

        self.assertIsNone(conversation(self.workspace, "run-nothing"))

    def test_a_half_written_last_line_is_not_an_error(self) -> None:
        from orchestra.console_stats import conversation

        path = self.workspace / "runs" / "run-chat" / "console.log"
        with path.open("a", encoding="utf-8") as handle:
            handle.write('{"at": 1004.0, "from": "person", "mess')  # a killed run
        found = conversation(self.workspace, "run-chat")
        assert found is not None
        self.assertEqual(len(found.turns), 4)

    def test_the_page_lists_conversations_and_shows_one(self) -> None:
        import json as _json

        from orchestra.web import Console

        console = Console(self.workspace)
        status, page = console.render("/chat")
        self.assertEqual(status, 200)
        self.assertIn("run-waiting", page)
        self.assertIn("waiting for you", page)
        status, page = console.render("/chat/run-chat")
        self.assertEqual(status, 200)
        self.assertIn("what is this repo about?", page)
        self.assertIn("shall I go deeper?", page)
        status, page = console.render("/chat/run-waiting")
        self.assertIn("Answer with", page)
        self.assertIn("orchestra chat", page)
        status, _ = console.render("/chat/run-nothing")
        self.assertEqual(status, 404)
        payload = _json.loads(console.render("/api/chat")[1])
        self.assertEqual([item["run_id"] for item in payload], ["run-waiting", "run-chat"])
        payload = _json.loads(console.render("/api/chat/run-waiting")[1])
        self.assertEqual(payload["pending_question"]["text"], "which repository?")
        self.assertEqual(console.render("/api/chat/run-nothing")[0], 404)

    def test_the_console_still_cannot_write_into_a_conversation(self) -> None:
        from orchestra.web import Console

        console = Console(self.workspace)
        # There is no POST handler and no route that accepts one: the console renders pages and
        # answers reads. A test that said "no write route exists" is worth having because the
        # chat view is the first page where a person will want one.
        self.assertFalse(hasattr(console, "post"))
        self.assertFalse(hasattr(console, "send"))


class ReadOnlyCatalogTest(unittest.TestCase):
    """A viewer opens the catalogue without the right to change it (#245)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        (self.workspace / "state").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reading_does_not_create_the_file(self) -> None:
        from orchestra.catalog import CatalogUnavailable, catalog_path, open_catalog

        with self.assertRaises(CatalogUnavailable) as caught:
            open_catalog(self.workspace, readonly=True)
        self.assertIn("no catalogue", str(caught.exception))
        self.assertFalse(catalog_path(self.workspace).exists())
        self.assertEqual(list((self.workspace / "state").iterdir()), [])

    def test_reading_does_not_change_the_mode(self) -> None:
        from orchestra.catalog import catalog_path, open_catalog

        writer = open_catalog(self.workspace)
        writer.append(session_id="run-1", actor="lead", kind="session_started", model="m")
        writer.close()
        path = catalog_path(self.workspace)
        path.chmod(0o640)
        reader = open_catalog(self.workspace, readonly=True)
        try:
            self.assertEqual(reader.counts()["sessions"], 1)
        finally:
            reader.close()
        self.assertEqual(path.stat().st_mode & 0o777, 0o640)

    def test_a_read_only_file_can_be_read(self) -> None:
        from orchestra.catalog import catalog_path, open_catalog

        writer = open_catalog(self.workspace)
        writer.append(session_id="run-1", actor="lead", kind="session_started", model="m")
        writer.close()
        catalog_path(self.workspace).chmod(0o444)
        reader = open_catalog(self.workspace, readonly=True)
        try:
            self.assertEqual(len(reader.sessions()), 1)
        finally:
            reader.close()


class LiveWalTest(unittest.TestCase):
    """A running session is visible while it runs (#249).

    The console used to open a snapshot of the catalogue (`immutable=1`) because it ran as root
    and the lead as the agent uid, and a read-only open of a WAL database creates the `-shm` as
    the reader's uid. A snapshot is what is on disk, though: during a run every row is in the
    `-wal`, so the running session was invisible until the run ended and the WAL was checkpointed.
    A reader that owns the file opens it read-only *with* the WAL and sees the run as it happens.
    """

    def test_a_committed_row_still_in_the_wal_is_visible(self) -> None:
        import sqlite3

        from orchestra.catalog import Catalog, catalog_path

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            writer = Catalog(catalog_path(workspace))
            writer.append(session_id="run-live", actor="lead", kind="session_started",
                          model="gpt-lead")
            # No checkpoint: everything above lives in the `-wal` file, which is exactly the
            # state a run is in while it works.
            path = catalog_path(workspace)
            self.assertTrue(Path(f"{path}-wal").exists(), "the fixture is not in WAL mode")
            reader = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
            try:
                reader.row_factory = sqlite3.Row
                ids = [row["id"] for row in reader.execute("SELECT id FROM sessions")]
            finally:
                reader.close()
            writer.close()
        self.assertEqual(ids, ["run-live"])

    def test_a_snapshot_reader_does_not_see_it(self) -> None:
        # The other half of the same fact, asserted so the reason for the uid change is in the
        # suite and not only in a commit message: `immutable=1` reads the main file and misses
        # the WAL, which is why a non-owner reader is the wrong reader for live monitoring.
        import sqlite3

        from orchestra.catalog import Catalog, catalog_path

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            writer = Catalog(catalog_path(workspace))
            writer.append(session_id="run-live", actor="lead", kind="session_started",
                          model="gpt-lead")
            path = catalog_path(workspace)
            reader = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=2)
            try:
                # Not even the schema: while a run is going, the main file is an empty database
                # and everything - tables included - lives in the `-wal`. A snapshot reader sees
                # a catalogue with no tables at all, which is what "I only see finished runs"
                # looked like from the page.
                with self.assertRaises(sqlite3.OperationalError):
                    reader.execute("SELECT COUNT(*) FROM sessions").fetchone()
            finally:
                reader.close()
            writer.close()
