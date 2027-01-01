"""The schedules page: read-only, and honest about an empty directory."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra.web import Console


class SchedulesPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.schedule_dir = root / "schedule"
        self.fired_dir = root / "fired"
        self.schedule_dir.mkdir()
        self.fired_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_schedule(self, schedule_id: str = "nightly") -> None:
        payload = {
            "id": schedule_id,
            "every_s": 300,
            "unit_id": "audit",
            "image": "orchestra-demo:local",
            "argv": ["python", "-I", "-S", "main.py"],
            "created_at": 1.0,
            "enabled": True,
        }
        (self.schedule_dir / f"{schedule_id}.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_an_empty_page_says_so(self) -> None:
        console = Console(self.workspace, schedule_dir=self.schedule_dir, fired_dir=self.fired_dir)
        status, html = console.render("/schedules")
        self.assertEqual(status, 200)
        self.assertIn("no schedules", html)

    def test_a_schedule_is_listed_with_its_last_firing(self) -> None:
        self.write_schedule()
        (self.fired_dir / "nightly.json").write_text(
            json.dumps({"last_fired_at": 1000.0, "last_request_id": "r1", "last_error": ""}), encoding="utf-8"
        )
        console = Console(self.workspace, schedule_dir=self.schedule_dir, fired_dir=self.fired_dir)
        status, html = console.render("/schedules")
        self.assertEqual(status, 200)
        self.assertIn("nightly", html)
        self.assertIn("300s", html)
        self.assertIn("audit", html)

    def test_an_error_is_shown_rather_than_hidden(self) -> None:
        self.write_schedule()
        (self.fired_dir / "nightly.json").write_text(
            json.dumps({"last_fired_at": 0, "last_error": "image not in the allowlist"}), encoding="utf-8"
        )
        console = Console(self.workspace, schedule_dir=self.schedule_dir, fired_dir=self.fired_dir)
        _, html = console.render("/schedules")
        self.assertIn("allowlist", html)

    def test_a_console_without_a_directory_does_not_claim_zero_schedules(self) -> None:
        # #340: no directory is not "0 schedule(s)" - the console never looked.
        console = Console(self.workspace)
        page = console.page_schedules()
        self.assertIn("ORCH_SCHEDULE_DIR", page.body)
        self.assertNotIn("0 schedule(s)", page.body)
        self.assertNotIn("no schedules", page.body)

    def test_a_file_that_cannot_be_read_is_named_not_hidden(self) -> None:
        self.write_schedule("nightly")
        (self.schedule_dir / "broken.json").write_text("{not json", encoding="utf-8")
        console = Console(self.workspace, schedule_dir=self.schedule_dir, fired_dir=self.fired_dir)
        page = console.page_schedules()
        self.assertIn("could not be read", page.body)
        self.assertIn("broken.json", page.body)
        # The count is still the number of schedules that will fire, and the broken file says so.
        self.assertIn("1 schedule(s)", page.body)

    def test_the_real_empty_directory_still_says_no_schedules(self) -> None:
        console = Console(self.workspace, schedule_dir=self.schedule_dir, fired_dir=self.fired_dir)
        page = console.page_schedules()
        self.assertIn("0 schedule(s)", page.body)
        self.assertIn("no schedules", page.body)
        self.assertNotIn("could not be read", page.body)

    def test_rendering_writes_nothing(self) -> None:
        self.write_schedule()
        before = sorted(p.name for p in self.schedule_dir.iterdir())
        console = Console(self.workspace, schedule_dir=self.schedule_dir, fired_dir=self.fired_dir)
        console.render("/schedules")
        console.render("/api/schedules")
        self.assertEqual(sorted(p.name for p in self.schedule_dir.iterdir()), before)

    def test_the_api_lists_schedules(self) -> None:
        self.write_schedule()
        console = Console(self.workspace, schedule_dir=self.schedule_dir, fired_dir=self.fired_dir)
        rows = console.api("/api/schedules")
        self.assertEqual([row["id"] for row in rows], ["nightly"])


if __name__ == "__main__":
    unittest.main()
