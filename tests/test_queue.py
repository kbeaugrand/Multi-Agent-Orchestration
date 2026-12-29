"""The queue: data in, validated execution out, and a refusal when it should."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orchestra.launcher import ContainerRequest
from orchestra.queue import QueueError, await_result, handle_one, submit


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
