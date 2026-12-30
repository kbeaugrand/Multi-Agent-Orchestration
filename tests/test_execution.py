"""Code execution: bounded, recorded, and confined to its own directory."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.config import Config
from orchestra.execution import ExecutionError, run_python
from orchestra.registry import Registry
from orchestra.sandbox import Sandbox


class ExecutionTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "workspace" / "runs").mkdir(parents=True)
        (root / "data").mkdir()
        env = {
            "ORCH_WORKSPACE": str(root / "workspace"),
            "ORCH_INPUTS": str(root / "data"),
            "ORCH_RUN_ID": "run-test",
            "ORCH_PROVIDER": "mock",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = Config.from_env()
        self.sandbox = Sandbox(self.config.workspace, self.config.inputs, 8 * 1024 * 1024)
        self.registry = Registry(self.config.workspace / "runs" / "run-test" / "registry.sqlite", "run-test")

    def tearDown(self) -> None:
        self.registry.close()
        self._tmp.cleanup()

    def test_runs_a_script_and_keeps_its_output(self) -> None:
        result = run_python(self.config, self.sandbox, self.registry, "u1", "print(6 * 7)")
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.stdout.strip(), "42")
        self.assertFalse(result.timed_out)
        self.assertEqual(result.cwd, "runs/run-test/exec/u1")
        self.assertTrue((self.config.workspace / result.cwd / "main.py").is_file())
        self.assertTrue((self.config.workspace / result.cwd / "result.json").is_file())

    def test_non_zero_exit_is_reported_not_raised(self) -> None:
        result = run_python(self.config, self.sandbox, self.registry, "u2", "raise SystemExit(3)")
        self.assertEqual(result.exit_code, 3)

    def test_timeout_kills_the_script(self) -> None:
        result = run_python(
            self.config, self.sandbox, self.registry, "u3", "import time; time.sleep(30)", timeout_s=1
        )
        self.assertTrue(result.timed_out)
        self.assertEqual(result.exit_code, 124)

    def test_environment_is_minimal(self) -> None:
        script = "import os; print(sorted(os.environ))"
        result = run_python(self.config, self.sandbox, self.registry, "u4", script)
        keys = set(result.stdout.strip().strip("[]").replace("'", "").split(", "))
        self.assertNotIn("ORCH_API_KEY", keys)
        self.assertNotIn("ORCH_VAULT_FILE", keys)
        self.assertIn("HOME", keys)

    def test_a_crafted_unit_id_is_refused(self) -> None:
        # The unit id becomes a path segment. "../../escape" used to resolve to
        # workspace/runs/escape - still inside the workspace, but outside the run.
        for bad in ("../../escape", "a/b", ".", "", "x" * 65, "u id"):
            with self.assertRaises(ExecutionError):
                run_python(self.config, self.sandbox, self.registry, bad, "print(1)")

    def test_the_script_runs_inside_its_own_directory(self) -> None:
        result = run_python(self.config, self.sandbox, self.registry, "u-ok.1", "import os; print(os.getcwd())")
        self.assertEqual(result.exit_code, 0)
        self.assertIn("runs/run-test/exec/u-ok.1", result.stdout.replace(os.sep, "/"))

    def test_every_execution_leaves_a_registry_row(self) -> None:
        run_python(self.config, self.sandbox, self.registry, "u5", "print('a')")
        run_python(self.config, self.sandbox, self.registry, "u6", "print('b')")
        rows = self.registry.exec_calls()
        self.assertEqual([r["unit_id"] for r in rows], ["u5", "u6"])
        self.assertTrue(all(r["stdout_sha256"] for r in rows))

    def test_without_a_registry_no_row_is_written(self) -> None:
        # The worker must not be a registry writer: it passes None and the lead
        # records the row from the result.json file.
        run_python(self.config, self.sandbox, None, "u8", "print('x')")
        self.assertEqual(self.registry.exec_calls(), [])
        self.assertTrue((self.config.workspace / "runs/run-test/exec/u8/result.json").is_file())

    def test_the_lead_records_what_the_children_ran(self) -> None:
        from orchestra.agents.lead import Lead

        run_python(self.config, self.sandbox, None, "u9", "print('recorded')")
        lead = Lead(self.config, "task")
        try:
            lead._record_execs()
            lead._record_execs()  # idempotent: a second pass must not duplicate
            rows = lead.registry.exec_calls()
            self.assertEqual([row["unit_id"] for row in rows], ["u9"])
            self.assertEqual(rows[0]["exit_code"], 0)
            self.assertTrue(rows[0]["stdout_sha256"])
        finally:
            lead.registry.close()

    def test_the_child_drops_to_the_agent_uid(self) -> None:
        if os.geteuid() != 0:
            self.skipTest("privilege drop needs a root orchestrator; the container job covers it")
        result = run_python(
            self.config, self.sandbox, None, "u10", "import os; print(os.getuid(), os.getgid())"
        )
        uid, gid = (int(part) for part in result.stdout.split())
        self.assertEqual(uid, self.config.agent_uid)
        self.assertEqual(gid, self.config.agent_gid)
        self.assertNotEqual(uid, 0)

    def test_empty_script_is_refused(self) -> None:
        with self.assertRaises(ExecutionError):
            run_python(self.config, self.sandbox, self.registry, "u7", "   ")


if __name__ == "__main__":
    unittest.main()


class StoreNetworkTests(unittest.TestCase):
    """A unit is started on the store network, with a credential minted for it, or not at all."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "workspace" / "runs").mkdir(parents=True)
        (root / "data").mkdir()
        (root / "queue").mkdir()
        env = {
            "ORCH_WORKSPACE": str(root / "workspace"),
            "ORCH_INPUTS": str(root / "data"),
            "ORCH_RUN_ID": "run-test",
            "ORCH_PROVIDER": "mock",
            "ORCH_QUEUE_DIR": str(root / "queue"),
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = Config.from_env()
        self.sandbox = Sandbox(self.config.workspace, self.config.inputs, 8 * 1024 * 1024)
        self.captured: dict[str, object] = {}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, access: tuple[dict[str, str], dict[str, str]]) -> object:
        def fake_submit(queue_dir, request):  # noqa: ANN001 - the shape queue.submit has
            self.captured["request"] = request
            return "req-1"

        def fake_await(queue_dir, request_id, timeout):  # noqa: ANN001
            return {"ok": True, "outcome": {"exit_code": 0, "duration_s": 0.1,
                                            "timed_out": False, "stdout": "", "stderr": ""}}

        with mock.patch("orchestra.queue.submit", fake_submit), \
                mock.patch("orchestra.queue.await_result", fake_await), \
                mock.patch("orchestra.execution.store_access", return_value=access):
            run_python(self.config, self.sandbox, None, "unit-a", "print(1)")
        return self.captured["request"]

    def test_a_unit_is_started_on_the_store_network_with_its_credential(self) -> None:
        request = self._run(({"ORCH_S3_URL": "http://store:8333"}, {"ORCH_S3_ACCESS_KEY": "minted"}))
        self.assertEqual(request.network, "store")  # type: ignore[attr-defined]
        # The unit directory is where a unit records the call it is waiting on (#177).
        self.assertEqual(
            request.env,  # type: ignore[attr-defined]
            {"ORCH_S3_URL": "http://store:8333", "ORCH_UNIT_DIR": "/unit"},
        )
        self.assertEqual(request.secret_env, {"ORCH_S3_ACCESS_KEY": "minted"})  # type: ignore[attr-defined]

    def test_without_a_store_the_unit_keeps_no_network_and_no_credential(self) -> None:
        request = self._run(({}, {}))
        self.assertEqual(request.network, "none")  # type: ignore[attr-defined]
        # Nothing of the store: the only variable is where the unit records its call (#177).
        self.assertEqual(request.env, {"ORCH_UNIT_DIR": "/unit"})  # type: ignore[attr-defined]
        self.assertEqual(request.secret_env, {})  # type: ignore[attr-defined]


class ContainerOnlyTests(unittest.TestCase):
    """A unit runs in a container, or the run does not happen.

    The suite stands in a local runtime (tests/support), which is why the rest of this file can
    run scripts at all. These tests switch the stand-in off and assert what a deployment sees.
    """

    def setUp(self) -> None:
        from orchestra import execution

        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        (root / "workspace" / "runs").mkdir(parents=True)
        (root / "data").mkdir()
        self.env = {
            "ORCH_WORKSPACE": str(root / "workspace"),
            "ORCH_INPUTS": str(root / "data"),
            "ORCH_RUN_ID": "run-test",
            "ORCH_PROVIDER": "mock",
        }
        self.execution = execution
        self._harness = execution._HARNESS
        execution._HARNESS = False
        patcher = mock.patch.dict(os.environ, self.env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = Config.from_env()
        self.sandbox = Sandbox(self.config.workspace, self.config.inputs, 8 * 1024 * 1024)

    def tearDown(self) -> None:
        self.execution._HARNESS = self._harness
        self._tmp.cleanup()

    def test_without_a_container_runtime_the_run_fails_and_names_both_ways(self) -> None:
        with self.assertRaises(ExecutionError) as caught:
            run_python(self.config, self.sandbox, None, "unit-a", "print(1)")
        message = str(caught.exception)
        self.assertIn("ORCH_QUEUE_DIR", message)
        self.assertIn("ORCH_LAUNCHER_SOCKET", message)
        self.assertIn("never runs inside", message)

    def test_no_environment_variable_brings_the_in_process_path_back(self) -> None:
        # The path a person could select is what made the isolation invisible. Nothing in the
        # environment may select it: it is the test harness's, and only the harness's.
        plausible = {
            "ORCH_IN_PROCESS": "1",
            "ORCH_LOCAL": "1",
            "ORCH_NO_CONTAINER": "1",
            "ORCH_RUNNER": "local",
            "ORCH_LAUNCHER": "local",
            "ORCH_HARNESS": "1",
        }
        with mock.patch.dict(os.environ, plausible, clear=False), self.assertRaises(ExecutionError):
            run_python(self.config, self.sandbox, None, "unit-b", "print(1)")
