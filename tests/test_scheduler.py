"""Schedules: written by the orchestrator, fired by a scheduler that cannot plan."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from orchestra import scheduler as sched
from orchestra.scheduler import (
    Schedule,
    ScheduleError,
    add,
    due,
    last_fired,
    load_all,
    remove,
    tick,
)


class SchedulerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.schedule_dir = root / "schedule"
        self.fired_dir = root / "fired"
        self.queue_dir = root / "queue"
        self.workspace = root / "workspace"
        self.store = self.workspace / "catalog.sqlite"
        self.workspace.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def tick(self, *, now: float) -> list[str]:
        return tick(
            self.schedule_dir,
            self.fired_dir,
            self.queue_dir,
            workspace=self.workspace,
            store=self.store,
            now=now,
        )

    def schedule(self, **overrides: object) -> Schedule:
        base = {
            "id": "nightly",
            "every_s": 60,
            "unit_id": "u1",
            "image": "python:3.12-slim",
            "argv": ["python", "-c", "print(1)"],
        }
        base.update(overrides)
        return Schedule(**base)  # type: ignore[arg-type]

    def test_a_schedule_round_trips(self) -> None:
        add(self.schedule_dir, self.schedule(), workspace=self.workspace, store=self.store)
        loaded = load_all(self.schedule_dir)
        self.assertEqual([s.id for s in loaded], ["nightly"])
        self.assertEqual(loaded[0].argv, ["python", "-c", "print(1)"])

    def test_an_image_outside_the_allowlist_is_refused_at_creation(self) -> None:
        with self.assertRaises(ScheduleError):
            add(self.schedule_dir, self.schedule(image="evil:latest"), workspace=self.workspace, store=self.store)

    def test_a_crafted_unit_id_is_refused_at_creation(self) -> None:
        with self.assertRaises(ScheduleError):
            add(self.schedule_dir, self.schedule(unit_id="../../etc"), workspace=self.workspace, store=self.store)

    def test_an_interval_below_the_floor_is_refused(self) -> None:
        with self.assertRaises(ScheduleError):
            add(self.schedule_dir, self.schedule(every_s=1), workspace=self.workspace, store=self.store)

    def test_a_due_schedule_fires_once_and_records_it(self) -> None:
        add(self.schedule_dir, self.schedule(every_s=60), workspace=self.workspace, store=self.store)
        fired = self.tick(now=1000.0)
        self.assertEqual(fired, ["nightly"])
        self.assertEqual(len(list((self.queue_dir / "requests").glob("*.json"))), 1)
        self.assertEqual(last_fired(self.fired_dir, "nightly"), 1000.0)
        again = self.tick(now=1010.0)
        self.assertEqual(again, [])

    def test_it_fires_again_after_the_interval(self) -> None:
        add(self.schedule_dir, self.schedule(every_s=60), workspace=self.workspace, store=self.store)
        self.tick(now=1000.0)
        fired = self.tick(now=1061.0)
        self.assertEqual(fired, ["nightly"])

    def test_a_disabled_schedule_does_not_fire(self) -> None:
        add(self.schedule_dir, self.schedule(enabled=False), workspace=self.workspace, store=self.store)
        self.assertEqual(self.tick(now=10_000.0), [])

    def test_remove_deletes_the_file(self) -> None:
        add(self.schedule_dir, self.schedule(), workspace=self.workspace, store=self.store)
        self.assertTrue(remove(self.schedule_dir, "nightly"))
        self.assertFalse(remove(self.schedule_dir, "nightly"))
        self.assertEqual(load_all(self.schedule_dir), [])

    def test_a_read_only_schedule_directory_refuses_the_write(self) -> None:
        # This is the barrier the scheduler runs into: EROFS, not a validation message.
        import os

        if os.geteuid() == 0:
            self.skipTest("root ignores the mode bits; the container job covers this")
        self.schedule_dir.mkdir(parents=True)
        self.schedule_dir.chmod(0o500)
        self.addCleanup(self.schedule_dir.chmod, 0o700)
        self.addCleanup(self.schedule_dir.mkdir, parents=True, exist_ok=True)
        with self.assertRaises(PermissionError):
            add(self.schedule_dir, self.schedule(), workspace=self.workspace, store=self.store)

    def test_due_respects_the_interval(self) -> None:
        schedule = self.schedule(every_s=60)
        self.assertFalse(due(schedule, now=1000.0, fired_at=990.0))
        self.assertTrue(due(schedule, now=1000.0, fired_at=900.0))

    def test_a_firing_that_cannot_be_validated_is_recorded_with_its_reason(self) -> None:
        # The image is allowed at creation; simulate a schedule that became invalid.
        add(self.schedule_dir, self.schedule(), workspace=self.workspace, store=self.store)
        path = self.schedule_dir / "nightly.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["image"] = "evil:latest"
        path.write_text(json.dumps(payload), encoding="utf-8")
        fired = self.tick(now=10_000.0)
        self.assertEqual(fired, [])
        marker = json.loads((self.fired_dir / "nightly.json").read_text(encoding="utf-8"))
        self.assertIn("allowlist", marker["last_error"])


if __name__ == "__main__":
    unittest.main()


class SchedulerVoiceTest(unittest.TestCase):
    """The scheduler says what it fires (#160).

    On a machine where a person watches Docker Desktop, the scheduler was the one component
    with no voice: it fired and logged nothing, so silence meant either "nothing was due" or
    "the process is dead", and the two are not the same.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.schedule_dir = root / "schedule"
        self.fired_dir = root / "fired"
        self.queue_dir = root / "queue"
        self.workspace = root / "workspace"
        (self.workspace / "runs").mkdir(parents=True)
        for directory in (self.schedule_dir, self.fired_dir, self.queue_dir):
            directory.mkdir()
        self.schedule = Schedule(
            id="nightly",
            every_s=60,
            unit_id="collect",
            image="python:3.12-slim",
            argv=["python", "-c", "print(1)"],
        )
        self.schedule_dir.joinpath("nightly.json").write_text(json.dumps(self.schedule.as_dict()))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_fire_is_a_line_with_the_request_and_the_unit(self) -> None:
        with self.assertLogs("orchestra.scheduler", level="INFO") as caught:
            sched.tick(
                self.schedule_dir,
                self.fired_dir,
                self.queue_dir,
                workspace=self.workspace,
                store=self.workspace / "store",
                now=1_000.0,
            )
        lines = "\n".join(caught.output)
        self.assertIn("fired nightly", lines)
        self.assertIn("request ", lines)
        self.assertIn("unit collect", lines)

    def test_an_empty_tick_says_nothing_at_info_and_something_at_debug(self) -> None:
        sched.tick(
            self.schedule_dir, self.fired_dir, self.queue_dir,
            workspace=self.workspace, store=self.workspace / "store", now=1_000.0,
        )
        with self.assertLogs("orchestra.scheduler", level="DEBUG") as caught:
            sched.tick(
                self.schedule_dir, self.fired_dir, self.queue_dir,
                workspace=self.workspace, store=self.workspace / "store", now=1_001.0,
            )
        self.assertIn("nothing due", "\n".join(caught.output))

    def test_a_refused_schedule_says_why(self) -> None:
        bad = {**self.schedule.as_dict(), "network": "webnet"}
        self.schedule_dir.joinpath("nightly.json").write_text(json.dumps(bad))
        with self.assertLogs("orchestra.scheduler", level="WARNING") as caught:
            sched.tick(
                self.schedule_dir, self.fired_dir, self.queue_dir,
                workspace=self.workspace, store=self.workspace / "store", now=1_000.0,
            )
        self.assertIn("not fired", "\n".join(caught.output))
