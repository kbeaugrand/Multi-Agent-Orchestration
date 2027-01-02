"""What the run knows about its own workspace (#419).

Two properties matter and both are held here. The listing comes from the filesystem, so a file a
unit forgot to mention is still visible. And it stays honest when there is a lot of it: the count
of what was left out is always there, and the run's own plumbing is never listed as a file anyone
made.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orchestra.agents.lead import Lead
from orchestra.runfiles import (
    MACHINERY,
    Snapshot,
    block,
    snapshot,
)


def workspace(root: Path) -> Path:
    run = root / "runs" / "run-1"
    (run / "inputs").mkdir(parents=True)
    (run / "artifacts").mkdir(parents=True)
    return run


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.run = workspace(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_file_the_run_wrote_is_in_the_listing(self) -> None:
        (self.run / "artifacts" / "report.md").write_text("the report", encoding="utf-8")
        snap = snapshot(self.run)
        (entry,) = snap.entries
        self.assertEqual(entry.path, "artifacts/report.md")
        self.assertEqual(entry.size, len("the report"))
        self.assertFalse(entry.given)
        self.assertEqual(snap.made, (entry,))

    def test_the_person_s_files_are_separated_from_the_run_s_own(self) -> None:
        (self.run / "inputs" / "brief.txt").write_text("brief", encoding="utf-8")
        (self.run / "artifacts" / "report.md").write_text("report", encoding="utf-8")
        snap = snapshot(self.run)
        self.assertEqual([entry.path for entry in snap.given], ["inputs/brief.txt"])
        self.assertEqual([entry.path for entry in snap.made], ["artifacts/report.md"])

    def test_the_run_s_own_plumbing_is_not_a_file_anyone_made(self) -> None:
        for name in MACHINERY:
            (self.run / name).write_text("x", encoding="utf-8")
        (self.run / "broker.sock").write_text("x", encoding="utf-8")
        self.assertEqual(snapshot(self.run).entries, ())

    def test_a_file_that_vanished_is_named_as_gone(self) -> None:
        path = self.run / "artifacts" / "old.md"
        path.write_text("old", encoding="utf-8")
        first = snapshot(self.run)
        path.unlink()
        second = snapshot(self.run, previous=first)
        self.assertEqual(second.gone, ("artifacts/old.md",))
        self.assertEqual(second.entries, ())

    def test_a_file_that_stayed_is_not_called_gone(self) -> None:
        (self.run / "artifacts" / "kept.md").write_text("kept", encoding="utf-8")
        first = snapshot(self.run)
        second = snapshot(self.run, previous=first)
        self.assertEqual(second.gone, ())

    def test_the_cap_holds_and_says_how_many_were_left_out(self) -> None:
        for index in range(12):
            (self.run / "artifacts" / f"f{index}.md").write_text(str(index), encoding="utf-8")
        snap = snapshot(self.run, limit=5)
        self.assertEqual(len(snap.entries), 5)
        self.assertEqual(snap.omitted, 7)

    def test_the_newest_files_are_the_ones_kept_when_it_does_not_fit(self) -> None:
        for index in range(6):
            path = self.run / "artifacts" / f"f{index}.md"
            path.write_text(str(index), encoding="utf-8")
            # Give each file a distinct age, oldest first, so "newest" is not the name order.
            import os

            os.utime(path, (1_000 + index, 1_000 + index))
        snap = snapshot(self.run, limit=2)
        self.assertEqual({entry.path for entry in snap.entries},
                         {"artifacts/f4.md", "artifacts/f5.md"})

    def test_an_empty_workspace_is_a_listing_with_nothing_in_it(self) -> None:
        snap = snapshot(self.run)
        self.assertEqual(snap.entries, ())
        self.assertEqual(block(snap), "")


class BlockTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.run = workspace(Path(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_block_names_what_the_person_gave_and_what_the_run_made(self) -> None:
        (self.run / "inputs" / "brief.txt").write_text("brief", encoding="utf-8")
        (self.run / "artifacts" / "report.md").write_text("report", encoding="utf-8")
        text = block(snapshot(self.run), now=10_000_000)
        self.assertIn("The person gave:", text)
        self.assertIn("inputs/brief.txt", text)
        self.assertIn("The run made:", text)
        self.assertIn("artifacts/report.md", text)

    def test_the_block_says_how_many_were_left_out(self) -> None:
        for index in range(8):
            (self.run / "artifacts" / f"f{index}.md").write_text("x", encoding="utf-8")
        text = block(snapshot(self.run, limit=3), now=10_000_000)
        self.assertIn("5 more file(s) are not listed", text)

    def test_the_block_names_a_file_that_went_away(self) -> None:
        path = self.run / "artifacts" / "old.md"
        path.write_text("old", encoding="utf-8")
        first = snapshot(self.run)
        path.unlink()
        text = block(snapshot(self.run, previous=first), now=10_000_000)
        self.assertIn("Gone since the last look: artifacts/old.md", text)

    def test_a_long_listing_stays_inside_its_budget_and_says_it_is_cut(self) -> None:
        for index in range(200):
            (self.run / "artifacts" / f"file-with-a-long-name-{index:03d}.md").write_text(
                "x" * 100, encoding="utf-8"
            )
        snap = Snapshot(entries=snapshot(self.run).entries)
        text = block(snap, now=10_000_000, limit_bytes=2048)
        self.assertLessEqual(len(text.encode("utf-8")), 2048 + 200)
        self.assertIn("not listed here because the listing is long", text)


class LeadSeesItsWorkspaceTests(unittest.TestCase):
    """The lead's own two methods, which are all the wiring adds (#419)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.run = workspace(self.root)
        from types import SimpleNamespace

        self.lead = object.__new__(Lead)
        self.lead.config = SimpleNamespace(workspace=self.root)
        self.lead.run_dir = "runs/run-1"
        self.lead.files = Snapshot()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_file_a_unit_wrote_is_in_the_next_prompt(self) -> None:
        self.assertEqual(self.lead._files_block(), "")
        (self.run / "artifacts" / "report.md").write_text("report", encoding="utf-8")
        self.lead._refresh_files()
        self.assertIn("artifacts/report.md", self.lead._files_block())

    def test_a_file_that_went_away_is_named_after_the_refresh(self) -> None:
        path = self.run / "artifacts" / "old.md"
        path.write_text("old", encoding="utf-8")
        self.lead._refresh_files()
        path.unlink()
        self.lead._refresh_files()
        self.assertIn("Gone since the last look: artifacts/old.md", self.lead._files_block())

    def test_a_workspace_the_lead_cannot_read_does_not_stop_the_run(self) -> None:
        self.lead.config = type(self.lead.config)(workspace=Path("/nonexistent-workspace"))
        self.lead._refresh_files()
        self.assertEqual(self.lead._files_block(), "")


if __name__ == "__main__":
    unittest.main()
