"""The queue: data in, validated execution out, and a refusal when it should."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orchestra.launcher import ContainerRequest
from orchestra.queue import QueueError, await_result, handle_one, serve, submit


class FakeRunner:
    def __init__(self, returncode: int = 0, stdout: str = "ok") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: object) -> object:
        self.calls.append(list(args))

        class Completed:
            pass

        completed = Completed()
        completed.returncode = self.returncode  # type: ignore[attr-defined]
        completed.stdout = self.stdout  # type: ignore[attr-defined]
        completed.stderr = ""  # type: ignore[attr-defined]
        return completed


class QueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.queue = root / "queue"
        self.workspace = root / "workspace"
        self.store = self.workspace / "store"
        self.store.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()


    def test_a_queue_directory_that_cannot_be_created_names_itself(self):
        # #334: a path whose parent is a regular file fails the same way for root and for a
        # normal user, so this means the same thing in the container job as on a laptop.
        blocker = Path(self._tmp.name) / "a-file"
        blocker.write_text("not a directory", encoding="utf-8")
        with self.assertRaises(QueueError) as caught:
            submit(blocker / "queue", self.request())
        message = str(caught.exception)
        self.assertIn("cannot be created", message)
        self.assertIn(str(blocker / "queue" / "requests"), message)
        self.assertIn("ORCH_QUEUE_DIR", message)

    def test_reading_a_result_from_an_unusable_queue_names_the_directory(self):
        blocker = Path(self._tmp.name) / "another-file"
        blocker.write_text("not a directory", encoding="utf-8")
        with self.assertRaises(QueueError) as caught:
            await_result(blocker / "queue", "request-1", timeout=0.1)
        self.assertIn("cannot be created", str(caught.exception))

    def test_a_request_that_cannot_be_written_names_the_request(self):
        from unittest import mock

        full = OSError("No space left on device")
        with mock.patch("pathlib.Path.write_text", side_effect=full), self.assertRaises(QueueError) as caught:
            submit(self.queue, self.request())
        message = str(caught.exception)
        self.assertIn("cannot be written", message)
        self.assertIn("No space left on device", message)
    def request(self, **overrides: object) -> ContainerRequest:
        base = {
            "unit_id": "u1",
            "image": "python:3.12-slim",
            "argv": ["python", "-c", "print(1)"],
        }
        base.update(overrides)
        return ContainerRequest(**base)  # type: ignore[arg-type]

    def test_an_idle_queue_does_nothing(self) -> None:
        self.assertIsNone(handle_one(self.queue, workspace=self.workspace, store=self.store))

    def test_a_request_is_answered(self) -> None:
        runner = FakeRunner(stdout="42")
        request_id = submit(self.queue, self.request())
        self.assertEqual(handle_one(self.queue, workspace=self.workspace, store=self.store, runner=runner), request_id)
        answer = await_result(self.queue, request_id, timeout=1)
        self.assertTrue(answer["ok"])
        self.assertEqual(answer["outcome"]["stdout"], "42")
        self.assertEqual(len(runner.calls), 1)
        self.assertEqual(list((self.queue / "requests").glob("*.json")), [])

    def test_an_image_outside_the_allowlist_is_refused_in_the_answer(self) -> None:
        request_id = submit(self.queue, self.request(image="evil:latest"))
        handle_one(self.queue, workspace=self.workspace, store=self.store, runner=FakeRunner())
        answer = await_result(self.queue, request_id, timeout=1)
        self.assertFalse(answer["ok"])
        self.assertIn("allowlist", answer["refused"])

    def test_a_malformed_request_is_refused_without_executing(self) -> None:
        requests, _ = self.queue / "requests", self.queue / "results"
        requests.mkdir(parents=True)
        (requests / "bad.json").write_text('{"unit_id": "u1"}', encoding="utf-8")
        runner = FakeRunner()
        handle_one(self.queue, workspace=self.workspace, store=self.store, runner=runner)
        answer = await_result(self.queue, "bad", timeout=1)
        self.assertFalse(answer["ok"])
        self.assertIn("bad request", answer["error"])
        self.assertEqual(runner.calls, [])

    def test_a_crafted_unit_id_is_refused(self) -> None:
        request_id = submit(self.queue, self.request(unit_id="../../etc"))
        handle_one(self.queue, workspace=self.workspace, store=self.store, runner=FakeRunner())
        answer = await_result(self.queue, request_id, timeout=1)
        self.assertFalse(answer["ok"])

    def test_a_missing_answer_times_out_with_a_reason(self) -> None:
        with self.assertRaises(QueueError):
            await_result(self.queue, "nope", timeout=0.2)

    def test_requests_are_written_atomically(self) -> None:
        request_id = submit(self.queue, self.request())
        self.assertTrue((self.queue / "requests" / f"{request_id}.json").is_file())
        self.assertEqual(list((self.queue / "requests").glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()


class ConcurrencyTest(unittest.TestCase):
    """The trigger runs several requests at once, and that is not a detail.

    The lead is a container now (#166), and its own request holds a worker for the whole
    run. With one worker, the units the lead asks for wait for a trigger that is waiting
    for the lead: a deadlock that looks like a slow demo.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.queue = root / "queue"
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.store = self.workspace / "catalog.sqlite"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_two_requests_are_processed_at_the_same_time(self) -> None:
        import threading

        together = threading.Barrier(2, timeout=10)

        class Completed:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def runner(args: list[str], **kwargs: object) -> object:
            if "run" in args[:2]:
                together.wait()  # both containers are running at once, or this raises
            return Completed()

        first = submit(self.queue, ContainerRequest(
            unit_id="lead-run-1", image="orchestra-demo:local", argv=["python", "-V"], role="unit",
        ))
        second = submit(self.queue, ContainerRequest(
            unit_id="unit-1", image="orchestra-demo:local", argv=["python", "-V"], role="unit",
        ))
        stop = threading.Event()
        self.addCleanup(stop.set)
        thread = threading.Thread(
            target=serve,
            args=(self.queue,),
            kwargs={
                "workspace": self.workspace,
                "store": self.store,
                "runner": runner,
                "stop": stop,
            },
            daemon=True,
        )
        thread.start()
        self.assertTrue(await_result(self.queue, first, timeout=10)["ok"])
        self.assertTrue(await_result(self.queue, second, timeout=10)["ok"])
        stop.set()
        thread.join(timeout=10)
        self.assertFalse(thread.is_alive(), "the trigger loop did not stop")

    def test_the_two_directories_are_writable_by_both_sides(self) -> None:
        # The supervisor writes as root and the lead as the agent uid: a 0755 directory
        # created by the first makes the second unable to ask for a unit at all.
        from orchestra.queue import _dirs

        requests, results = _dirs(self.queue)
        for directory in (requests, results):
            self.assertEqual(directory.stat().st_mode & 0o777, 0o777, directory)

    def test_a_claimed_request_is_not_handled_twice(self) -> None:
        from orchestra.queue import claim

        request_id = submit(self.queue, ContainerRequest(
            unit_id="u9", image="python:3.12-slim", argv=["python", "-c", "print(1)"],
        ))
        requests, _ = self.queue / "requests", self.queue / "results"
        claimed = claim(requests)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.name, f"{request_id}.json.claimed")
        self.assertIsNone(claim(requests))


class SecretHandoverTests(unittest.TestCase):
    """A queued request is a file on disk: a credential in it would be a copy with no owner."""

    def test_a_credential_is_written_to_its_own_file_and_not_into_the_request(self):
        import json
        import stat
        import tempfile
        from pathlib import Path

        from orchestra.launcher import ContainerRequest
        from orchestra.queue import submit

        with tempfile.TemporaryDirectory() as folder:
            queue_dir = Path(folder)
            request = ContainerRequest(
                unit_id="u1", image="python:3.12-slim", argv=["python", "-c", "print(1)"],
                secret_env={"ORCH_S3_SECRET_KEY": "MINTEDSECRET"},
            )
            request_id = submit(queue_dir, request)
            payload = json.loads((queue_dir / "requests" / f"{request_id}.json").read_text())
            self.assertNotIn("MINTEDSECRET", json.dumps(payload))
            self.assertNotIn("secret_env", payload)
            path = Path(payload["secret_env_files"]["ORCH_S3_SECRET_KEY"])
            self.assertEqual(path.read_text(encoding="utf-8"), "MINTEDSECRET")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_a_credential_is_never_briefly_world_readable(self) -> None:
        """A credential file is created with its final mode (#407).

        `write_text` then `chmod` leaves a window where the file exists with the umask - a
        credential readable by every user of the box for an instant. The file is now created by
        one open() with 0600, so the mode is never wider than it ends up. This test watches the
        open() itself, because a race of that length cannot be caught by looking afterwards.
        """
        from unittest import mock

        import orchestra.queue as queue_module
        from orchestra.queue import submit

        seen: list[int] = []
        real_open = queue_module.os.open

        def watching(path, flags, mode=0o777):
            seen.append(mode)
            return real_open(path, flags, mode)

        with tempfile.TemporaryDirectory() as folder:
            queue_dir = Path(folder)
            request = ContainerRequest(
                unit_id="u1", image="python:3.12-slim", argv=["python", "-c", "print(1)"],
                secret_env={"ORCH_S3_SECRET_KEY": "MINTEDSECRET"},
            )
            with mock.patch.object(queue_module.os, "open", watching):
                submit(queue_dir, request)
        self.assertTrue(seen, "the credential was not written through an explicit open()")
        self.assertEqual(set(seen), {0o600}, "a credential file was opened with a wider mode")

    def test_the_secrets_directory_is_shared_but_not_readable_or_listable(self) -> None:
        """Two uids write to the queue volume; the credentials directory serves both (#211).

        `0700` made the first uid the owner and refused every other one, which is what a run
        crashed on. Write and execute without read lets the other uid create its own file and
        still list nothing; the sticky bit keeps it from removing a file it does not own.
        """
        import stat

        with tempfile.TemporaryDirectory() as folder:
            queue_dir = Path(folder)
            request = ContainerRequest(
                unit_id="u1", image="python:3.12-slim", argv=["python", "-c", "print(1)"],
                secret_env={"ORCH_API_KEY": "MINTEDSECRET"},
            )
            submit(queue_dir, request)
            mode = stat.S_IMODE((queue_dir / "secrets").stat().st_mode)
            self.assertEqual(mode, 0o1733)
            self.assertTrue(mode & stat.S_ISVTX, "the sticky bit is what protects a pending file")

    def test_a_legacy_secrets_directory_is_made_shared_again(self) -> None:
        """A directory an older version created with 0700 is fixed on the next write."""
        import stat

        with tempfile.TemporaryDirectory() as folder:
            queue_dir = Path(folder)
            legacy = queue_dir / "secrets"
            legacy.mkdir(mode=0o700)
            legacy.chmod(0o700)
            submit(
                queue_dir,
                ContainerRequest(
                    unit_id="u1", image="python:3.12-slim", argv=["python", "-c", "print(1)"],
                    secret_env={"ORCH_API_KEY": "MINTEDSECRET"},
                ),
            )
            self.assertEqual(stat.S_IMODE(legacy.stat().st_mode), 0o1733)

    def test_an_unwritable_secrets_directory_says_what_to_do(self) -> None:
        """A write refused by the filesystem fails with a sentence, not a bare PermissionError."""
        from unittest import mock

        with tempfile.TemporaryDirectory() as folder:
            queue_dir = Path(folder)
            (queue_dir / "secrets").mkdir()
            import orchestra.queue as queue_module

            refused = PermissionError(13, "Permission denied")
            with mock.patch.object(queue_module.os, "open", side_effect=refused), \
                    self.assertRaises(QueueError) as caught:
                submit(
                    queue_dir,
                    ContainerRequest(
                        unit_id="u1", image="python:3.12-slim", argv=["python", "-c", "print(1)"],
                        secret_env={"ORCH_API_KEY": "MINTEDSECRET"},
                    ),
                )
            message = str(caught.exception)
            self.assertIn("cannot be written", message)
            self.assertIn("another user", message)
            self.assertIn("removed", message)
