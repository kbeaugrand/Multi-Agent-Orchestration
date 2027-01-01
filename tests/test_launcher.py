"""The launcher refuses what would undo the isolation, before anything runs."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra import roles
from orchestra.launcher import (
    ContainerRequest,
    LaunchRefused,
    docker_args,
    execute,
    handle,
    validate,
)


class LauncherTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.store = self.workspace / "store"
        self.store.mkdir(parents=True)
        self.unit = self.workspace / "runs" / "exec" / "u1"
        self.unit.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def request(self, **overrides: object) -> ContainerRequest:
        base = {
            "unit_id": "u1",
            "image": "python:3.12-slim",
            "argv": ["python", "-I", "-S", "main.py"],
        }
        base.update(overrides)
        return ContainerRequest(**base)  # type: ignore[arg-type]

    def credential_file(self, value: str = "MINTEDSECRET", mode: int = 0o600) -> Path:
        path = Path(self._tmp.name) / "credential"
        path.write_text(value, encoding="utf-8")
        path.chmod(mode)
        return path

    def test_a_credential_file_hands_its_value_over_without_putting_it_in_argv(self) -> None:
        path = self.credential_file()
        request = self.request(secret_env_files={"ORCH_S3_SECRET_KEY": str(path)})
        validate(request, workspace=self.workspace, store=self.store)
        args = docker_args(
            request, workspace=self.workspace, name="n",
            mounts=roles.mounts("unit", unit_id="u1"),
        )
        self.assertIn("ORCH_S3_SECRET_KEY", args)
        self.assertNotIn("MINTEDSECRET", " ".join(args))

    def test_a_credential_file_readable_by_others_is_refused(self) -> None:
        path = self.credential_file(mode=0o644)
        with self.assertRaises(LaunchRefused) as caught:
            validate(self.request(secret_env_files={"ORCH_S3_SECRET_KEY": str(path)}),
                     workspace=self.workspace, store=self.store)
        self.assertIn("readable by others", str(caught.exception))

    def test_a_missing_credential_file_is_refused_by_name(self) -> None:
        with self.assertRaises(LaunchRefused) as caught:
            validate(self.request(secret_env_files={"ORCH_S3_SECRET_KEY": "/nonexistent/cred"}),
                     workspace=self.workspace, store=self.store)
        self.assertIn("ORCH_S3_SECRET_KEY", str(caught.exception))

    def test_the_credential_file_is_deleted_once_the_container_is_gone(self) -> None:
        path = self.credential_file()
        seen: dict[str, object] = {}

        class Result:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def runner(args, **kwargs):
            seen.update(kwargs)
            return Result()

        execute(self.request(secret_env_files={"ORCH_S3_SECRET_KEY": str(path)}),
                workspace=self.workspace, store=self.store, runner=runner)
        self.assertEqual(seen["env"]["ORCH_S3_SECRET_KEY"], "MINTEDSECRET")
        self.assertFalse(path.exists(), "a credential outlived the container it was for")

    def test_a_unit_may_join_the_store_network_and_nothing_else(self) -> None:
        validate(self.request(network="store"), workspace=self.workspace, store=self.store)
        with self.assertRaises(LaunchRefused):
            validate(self.request(network="bridge"), workspace=self.workspace, store=self.store)

    def test_a_plain_request_is_accepted(self) -> None:
        validate(self.request(), workspace=self.workspace, store=self.store)

    def test_an_image_outside_the_allowlist_is_refused(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(self.request(image="alpine:latest"), workspace=self.workspace, store=self.store)

    def test_a_crafted_unit_id_is_refused(self) -> None:
        for bad in ("../../etc", "a/b", "", "x" * 65):
            with self.assertRaises(LaunchRefused):
                validate(self.request(unit_id=bad), workspace=self.workspace, store=self.store)

    def test_flags_in_argv_are_refused(self) -> None:
        for argv in (
            ["python", "--privileged"],
            ["python", "-v", "/:/host"],
            ["python", "--network=host"],
            ["python", "--mount=type=bind,src=/"],
        ):
            with self.assertRaises(LaunchRefused):
                validate(self.request(argv=argv), workspace=self.workspace, store=self.store)

    def test_a_network_outside_the_allowlist_is_refused(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(self.request(network="host"), workspace=self.workspace, store=self.store)

    def test_an_out_of_range_timeout_is_refused(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(self.request(timeout_s=0), workspace=self.workspace, store=self.store)
        with self.assertRaises(LaunchRefused):
            validate(self.request(timeout_s=10_000), workspace=self.workspace, store=self.store)

    def test_a_bad_environment_name_is_refused(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(
                self.request(env={"lowercase": "x"}), workspace=self.workspace, store=self.store
            )

    def test_the_built_args_keep_every_restriction(self) -> None:
        args = docker_args(
            self.request(), workspace=self.workspace, name="c1",
            mounts=roles.mounts("unit", unit_id="u1"),
        )
        joined = " ".join(args)
        for expected in ("--rm", "--read-only", "--cap-drop ALL", "--network none", "--pids-limit"):
            self.assertIn(expected, joined)
        self.assertNotIn("--privileged", joined)
        self.assertNotIn("/var/run/docker.sock", joined)
        image_at = args.index("python:3.12-slim")
        self.assertEqual(args[args.index("--entrypoint") + 1], "python")
        self.assertEqual(args[image_at + 1 : image_at + 3], ["-I", "-S"])
        self.assertIn(f"{self.unit}:/unit:rw", joined)

    def test_the_store_is_never_mounted(self) -> None:
        args = docker_args(
            self.request(), workspace=self.workspace, name="c1",
            mounts=roles.mounts("unit", unit_id="u1"),
        )
        self.assertNotIn(str(self.store), " ".join(args))


class FakeRunner:
    """Stands in for subprocess.run: records the argv, returns what it was told to."""

    def __init__(self, returncode: int = 0, stdout: str = "ok", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: object) -> object:
        self.calls.append(list(args))

        class Completed:
            pass

        completed = Completed()
        completed.returncode = self.returncode  # type: ignore[attr-defined]
        completed.stdout = self.stdout  # type: ignore[attr-defined]
        completed.stderr = self.stderr  # type: ignore[attr-defined]
        return completed


class LauncherExecuteTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.store = self.workspace / "store"
        self.store.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def request(self, **overrides: object) -> ContainerRequest:
        base = {
            "unit_id": "u1",
            "image": "python:3.12-slim",
            "argv": ["python", "-I", "-S", "main.py"],
        }
        base.update(overrides)
        return ContainerRequest(**base)  # type: ignore[arg-type]

    def test_one_container_is_created_and_its_output_returned(self) -> None:
        runner = FakeRunner(returncode=0, stdout="42")
        outcome = execute(self.request(), workspace=self.workspace, store=self.store, runner=runner)
        self.assertEqual(outcome.exit_code, 0)
        self.assertEqual(outcome.stdout, "42")
        self.assertFalse(outcome.timed_out)
        argv = runner.calls[0]
        self.assertEqual(argv[0], "docker")
        self.assertIn("--rm", argv)
        self.assertEqual(outcome.container, argv[argv.index("--name") + 1])

    def test_a_refused_request_never_reaches_docker(self) -> None:
        runner = FakeRunner()
        with self.assertRaises(LaunchRefused):
            execute(
                self.request(image="alpine:latest"),
                workspace=self.workspace,
                store=self.store,
                runner=runner,
            )
        self.assertEqual(runner.calls, [])

    def lead_request(self, **overrides: object) -> ContainerRequest:
        base = {
            "unit_id": "run-lead-0001",
            "image": "orchestra-demo:local",
            "argv": ["python", "-m", "orchestra", "lead"],
            "role": "lead",
            "run_id": "run-lead-0001",
            "network": "memory",
            "extra_networks": ("secrets", "storage"),
            "inputs": "/data",
        }
        base.update(overrides)
        return ContainerRequest(**base)  # type: ignore[arg-type]

    def test_a_container_that_needs_several_networks_is_created_then_attached(self) -> None:
        # A container joins one network when it is created. Merging the lead's four networks
        # into one would make the vault and the database reachable from each other, which is
        # the isolation the split exists for.
        runner = FakeRunner(returncode=0, stdout="done")
        roles.prepare("lead", workspace=self.workspace, run_id="run-lead-0001")
        with mock.patch.dict(
            os.environ,
            {"ORCH_QUEUE_VOLUME": "proj_queue", "ORCH_NETWORK_PREFIX": "proj"},
        ):
            outcome = execute(
                self.lead_request(), workspace=self.workspace, store=self.store, runner=runner
            )
        self.assertEqual(outcome.exit_code, 0)
        verbs = [call[:2] for call in runner.calls]
        self.assertEqual(verbs[0], ["docker", "create"])
        self.assertEqual(verbs[1], ["docker", "network"])
        self.assertEqual(verbs[2], ["docker", "network"])
        self.assertEqual(verbs[3], ["docker", "start"])
        self.assertIn("proj_memory", runner.calls[0])
        self.assertEqual(runner.calls[1][-2:], ["proj_secrets", outcome.container])
        self.assertEqual(runner.calls[2][-2:], ["proj_storage", outcome.container])

    def test_the_lead_mounts_its_run_and_never_the_workspace_root(self) -> None:
        runner = FakeRunner(returncode=0)
        roles.prepare("lead", workspace=self.workspace, run_id="run-lead-0001")
        with mock.patch.dict(
            os.environ,
            {"ORCH_QUEUE_VOLUME": "proj_queue", "ORCH_NETWORK_PREFIX": "proj"},
        ):
            execute(self.lead_request(), workspace=self.workspace, store=self.store, runner=runner)
        joined = " ".join(runner.calls[0])
        self.assertIn(f"{self.workspace / 'runs' / 'run-lead-0001'}:/workspace/runs/run-lead-0001:rw", joined)
        self.assertIn("proj_queue:/queue:rw", joined)
        self.assertNotIn(f"{self.workspace}:/workspace", joined)
        self.assertIn("--workdir /workspace", joined)

    def test_a_lead_whose_run_directory_is_missing_is_refused_by_path(self) -> None:
        # The trigger does not create the lead's directories: they belong to the supervisor,
        # and a bind source the daemon creates instead is an empty root-owned directory.
        runner = FakeRunner()
        with mock.patch.dict(
            os.environ,
            {"ORCH_QUEUE_VOLUME": "proj_queue", "ORCH_NETWORK_PREFIX": "proj"},
        ), self.assertRaises(LaunchRefused) as caught:
            execute(self.lead_request(), workspace=self.workspace, store=self.store, runner=runner)
        self.assertIn("runs/run-lead-0001", str(caught.exception))
        self.assertEqual(runner.calls, [])

    def test_the_inputs_are_mounted_from_the_host_path_the_deployment_names(self) -> None:
        # The daemon resolves a bind source on the host: /data inside the supervisor is
        # not the directory the lead container has to mount.
        runner = FakeRunner(returncode=0)
        roles.prepare("lead", workspace=self.workspace, run_id="run-lead-0001")
        with mock.patch.dict(
            os.environ,
            {
                "ORCH_QUEUE_VOLUME": "proj_queue",
                "ORCH_NETWORK_PREFIX": "proj",
                "ORCH_HOST_INPUTS": "/host/data",
            },
        ):
            execute(self.lead_request(), workspace=self.workspace, store=self.store, runner=runner)
        self.assertIn("/host/data:/data:ro", " ".join(runner.calls[0]))

    def test_inputs_with_no_path_at_all_are_refused_rather_than_mounted_empty(self) -> None:
        runner = FakeRunner()
        roles.prepare("lead", workspace=self.workspace, run_id="run-lead-0001")
        with mock.patch.dict(
            os.environ,
            {"ORCH_QUEUE_VOLUME": "proj_queue", "ORCH_HOST_INPUTS": ""},
            clear=False,
        ), self.assertRaises(LaunchRefused):
            execute(
                self.lead_request(inputs=""), workspace=self.workspace, store=self.store, runner=runner
            )
        self.assertEqual(runner.calls, [])

    def test_a_trigger_in_a_container_without_the_volume_refuses(self) -> None:
        # A directory workspace is resolved by the daemon on the host, and a launcher in a
        # container cannot know that path: without the volume name the sibling gets an empty
        # directory and fails much later (#184).
        runner = FakeRunner()
        with mock.patch.dict(os.environ, {"ORCH_WORKSPACE_VOLUME": ""}, clear=False), mock.patch(
            "orchestra.launcher.Path.exists", return_value=True
        ), self.assertRaises(LaunchRefused) as caught:
            execute(self.request(), workspace=self.workspace, store=self.store, runner=runner)
        self.assertIn("ORCH_WORKSPACE_VOLUME", str(caught.exception))
        self.assertEqual(runner.calls, [])

    def test_the_workspace_volume_is_mounted_by_name_with_a_subpath_per_role(self) -> None:
        # The isolation is the point of the role table, and it has to survive the workspace
        # becoming a volume: a named volume cannot be narrowed with -v, so each role's
        # directory is a volume-subpath (#184).
        runner = FakeRunner()
        roles.prepare("lead", workspace=self.workspace, run_id="run-lead-0001")
        with mock.patch.dict(
            os.environ,
            {
                "ORCH_QUEUE_VOLUME": "proj_queue",
                "ORCH_WORKSPACE_VOLUME": "proj_workspace",
                "ORCH_HOST_INPUTS": "/host/data",
            },
            clear=False,
        ):
            execute(self.lead_request(), workspace=self.workspace, store=self.store, runner=runner)
        argv = runner.calls[0]
        mounted = [argv[i + 1] for i, value in enumerate(argv) if value == "--mount"]
        self.assertIn(
            "type=volume,src=proj_workspace,dst=/workspace/runs/run-lead-0001,"
            "volume-subpath=runs/run-lead-0001",
            mounted,
        )
        self.assertIn(
            "type=volume,src=proj_workspace,dst=/workspace/state,volume-subpath=state",
            mounted,
        )
        # A directory workspace path never reaches the argv in volume mode.
        self.assertNotIn(str(self.workspace), " ".join(argv))

    def test_a_trigger_in_a_container_without_the_host_inputs_refuses_the_lead(self) -> None:
        # The fallback is the trigger's own /data, which the daemon creates on the host as an
        # empty directory: the lead would read an empty corpus and nothing would say so.
        runner = FakeRunner()
        roles.prepare("lead", workspace=self.workspace, run_id="run-lead-0001")
        with mock.patch.dict(
            os.environ,
            {"ORCH_QUEUE_VOLUME": "proj_queue", "ORCH_WORKSPACE_VOLUME": "proj_workspace", "ORCH_HOST_INPUTS": ""},
        ), mock.patch("orchestra.launcher.Path.exists", return_value=True), self.assertRaises(
            LaunchRefused
        ) as caught:
            execute(self.lead_request(), workspace=self.workspace, store=self.store, runner=runner)
        self.assertIn("ORCH_HOST_INPUTS", str(caught.exception))
        self.assertEqual(runner.calls, [])

    def test_a_unit_may_not_ask_for_a_network_the_lead_uses(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(
                self.request(network="memory"), workspace=self.workspace, store=self.store
            )

    def test_a_role_that_is_not_a_unit_needs_the_run_it_belongs_to(self) -> None:
        with self.assertRaises(LaunchRefused) as caught:
            validate(
                self.lead_request(run_id=""), workspace=self.workspace, store=self.store
            )
        self.assertIn("run", str(caught.exception))

    def test_the_container_is_named_after_its_role(self) -> None:
        runner = FakeRunner(returncode=0)
        roles.prepare("lead", workspace=self.workspace, run_id="run-lead-0001")
        with mock.patch.dict(
            os.environ,
            {"ORCH_QUEUE_VOLUME": "proj_queue", "ORCH_NETWORK_PREFIX": "proj"},
        ):
            outcome = execute(
                self.lead_request(), workspace=self.workspace, store=self.store, runner=runner
            )
        self.assertTrue(outcome.container.startswith("orchestra-lead-run-lead-0001-"))

    def test_a_queue_volume_the_deployment_never_named_is_refused_by_name(self) -> None:
        runner = FakeRunner()
        roles.prepare("lead", workspace=self.workspace, run_id="run-lead-0001")
        with mock.patch.dict(os.environ, {"ORCH_QUEUE_VOLUME": ""}, clear=False), self.assertRaises(
            LaunchRefused
        ) as caught:
            execute(
                self.lead_request(), workspace=self.workspace, store=self.store, runner=runner
            )
        self.assertIn("ORCH_QUEUE_VOLUME", str(caught.exception))
        self.assertEqual(runner.calls, [])

    def test_a_timeout_removes_the_container(self) -> None:
        import subprocess

        class Completed:
            returncode = 0
            stdout = ""
            stderr = ""

        def runner(args: list[str], **kwargs: object) -> object:
            if args[:2] == ["docker", "rm"]:
                runner.removed.append(args)  # type: ignore[attr-defined]
                return Completed()
            raise subprocess.TimeoutExpired(args, 1)

        runner.removed = []  # type: ignore[attr-defined]
        outcome = execute(
            self.request(timeout_s=1), workspace=self.workspace, store=self.store, runner=runner
        )
        self.assertTrue(outcome.timed_out)
        self.assertEqual(outcome.exit_code, 124)
        self.assertEqual(len(runner.removed), 1)  # type: ignore[attr-defined]

    def test_secret_references_are_refused_rather_than_dropped(self) -> None:
        with self.assertRaises(LaunchRefused):
            execute(
                self.request(mount_refs=("GITHUB_TOKEN",)),
                workspace=self.workspace,
                store=self.store,
                runner=FakeRunner(),
            )

    def test_the_old_field_name_still_parses(self) -> None:
        # A queue volume outlives a rebuild (#338): a request written before the rename must
        # still be understood, references included, or a container would silently lose them.
        import json

        line = json.dumps(
            {
                "unit_id": "u2",
                "image": "python:3.12-slim",
                "argv": ["python", "-c", "print(1)"],
                "secrets": ["GITHUB_TOKEN"],
            }
        )
        # `handle` is the parser: it refuses a request that carries references, which is only
        # reachable if the old key was read into `mount_refs`.
        response = json.loads(
            handle(line, workspace=self.workspace, store=self.store, runner=FakeRunner())
        )
        self.assertFalse(response["ok"])
        self.assertIn("secret references", response["refused"])

    def test_handle_round_trip(self) -> None:
        import json

        line = json.dumps(
            {"unit_id": "u2", "image": "python:3.12-slim", "argv": ["python", "-c", "print(1)"]}
        )
        response = json.loads(handle(line, workspace=self.workspace, store=self.store, runner=FakeRunner()))
        self.assertTrue(response["ok"])
        self.assertEqual(response["outcome"]["unit_id"], "u2")

    def test_handle_refuses_a_bad_request_without_raising(self) -> None:
        import json

        for line in ("not json", "[]", '{"unit_id": "u1"}'):
            response = json.loads(handle(line, workspace=self.workspace, store=self.store, runner=FakeRunner()))
            self.assertFalse(response["ok"])

    def test_handle_reports_a_refusal(self) -> None:
        import json

        line = json.dumps({"unit_id": "u1", "image": "evil:latest", "argv": ["sh"]})
        response = json.loads(handle(line, workspace=self.workspace, store=self.store, runner=FakeRunner()))
        self.assertFalse(response["ok"])
        self.assertIn("allowlist", response["refused"])


class LauncherSocketTest(unittest.TestCase):
    """The orchestrator never touches the Docker socket: it calls this instead."""

    def setUp(self) -> None:
        import threading

        from orchestra.launcher import serve

        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.store = self.workspace / "store"
        self.store.mkdir(parents=True)
        self.socket_path = root / "run" / "launcher.sock"
        self.thread = threading.Thread(
            target=serve,
            args=(self.socket_path,),
            kwargs={"workspace": self.workspace, "store": self.store, "runner": FakeRunner(stdout="7")},
            daemon=True,
        )
        self.thread.start()
        self._wait_until_listening()

    def _wait_until_listening(self) -> None:
        """Wait for the socket to accept, not for the file to exist.

        `bind()` creates the socket file before `listen()` is called, so a test that
        waits for the file can connect into the gap and get ECONNREFUSED - which is
        exactly what failed on a loaded CI runner.
        """
        import socket
        import time

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(self.socket_path))
                return
            except OSError:
                time.sleep(0.01)
            finally:
                probe.close()
        self.fail("the launcher socket never started listening")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_request_round_trips_over_the_socket(self) -> None:
        from orchestra.launcher import call

        response = call(
            self.socket_path,
            ContainerRequest(unit_id="u3", image="python:3.12-slim", argv=["python", "-c", "print(7)"]),
        )
        self.assertTrue(response["ok"])
        self.assertEqual(response["outcome"]["stdout"], "7")

    def test_a_refusal_comes_back_as_a_refusal(self) -> None:
        from orchestra.launcher import call

        response = call(
            self.socket_path,
            ContainerRequest(unit_id="u4", image="evil:latest", argv=["sh"]),
        )
        self.assertFalse(response["ok"])
        self.assertIn("allowlist", response["refused"])


if __name__ == "__main__":
    unittest.main()


class ForbiddenFlagTest(unittest.TestCase):
    """A flag is refused when it *is* the docker flag, not when it merely starts with it (#200)."""

    def test_a_docker_flag_is_refused_alone_or_with_a_value(self) -> None:
        from orchestra.launcher import _carries_container_flag

        for token in ("--privileged", "--user", "--user=0", "-v", "-v=/:/host", "--network=host"):
            self.assertTrue(_carries_container_flag(token), token)

    def test_a_programs_own_flag_that_starts_the_same_way_is_not(self) -> None:
        from orchestra.launcher import _carries_container_flag

        # `--user-data-dir` is Chromium's own profile flag; refusing it made a browser
        # server impossible to start for a reason that had nothing to do with security.
        self.assertFalse(_carries_container_flag("--user-data-dir=/tmp/pw-profile"))
        self.assertFalse(_carries_container_flag("--version"))


class LingeringStdinTest(unittest.TestCase):
    """A server that launches a browser needs its stream open while it works (#200).

    `subprocess.run(input=...)` writes everything and closes in the same breath. The
    Playwright server read end-of-input while Chromium was starting, shut down cleanly, and
    the session saw exit 0 with no answer for its call - which looks like a broken server.
    """

    def _fake_popen(self, answers: list[str], *, exit_early: bool = False) -> mock.Mock:
        import io

        process = mock.Mock()
        process.stdin = mock.Mock()
        process.stdout = io.StringIO("".join(line + "\n" for line in answers))
        process.stderr = io.StringIO("")
        process.returncode = 0
        # The reader thread drains stdout, so `communicate` has nothing left: the poll answers
        # what the caller waits for.
        process.poll = mock.Mock(return_value=0 if exit_early else None)
        process.wait = mock.Mock(return_value=0)
        spawn = mock.Mock(return_value=process)
        return spawn

    def test_the_stream_closes_once_the_answers_arrive(self) -> None:
        from orchestra.launcher import _run_lingering

        spawn = self._fake_popen(['{"id": 1}', '{"id": 2}', '{"id": 3}'])
        completed = _run_lingering(
            ["docker", "run"], stdin_text="{}\n", linger_s=30, expect_lines=3,
            timeout_s=5, env={}, popen=spawn,
        )
        self.assertEqual(completed.returncode, 0)
        self.assertIn('{"id": 3}', completed.stdout)
        # Closed on the third answer, not on the linger: the container is not left idling.
        spawn.return_value.stdin.close.assert_called_once()
        self.assertLess(spawn.return_value.wait.call_args[1]["timeout"], 6)

    def test_a_linger_bounds_the_wait_when_the_caller_does_not_say(self) -> None:
        import time

        from orchestra.launcher import _run_lingering

        spawn = self._fake_popen([])
        started = time.monotonic()
        _run_lingering(
            ["docker", "run"], stdin_text="{}\n", linger_s=0.3, expect_lines=0,
            timeout_s=5, env={}, popen=spawn,
        )
        self.assertGreaterEqual(time.monotonic() - started, 0.25)

    def test_a_request_without_a_linger_closes_at_once(self) -> None:
        request = ContainerRequest(unit_id="u1", image="img", argv=["sh"], stdin="{}\n")
        self.assertEqual(request.stdin_linger_s, 0.0)
        self.assertEqual(request.stdin_expect_lines, 0)

    def test_the_session_asks_for_both(self) -> None:
        """The MCP session is the caller that needs it; the fields are not set by accident."""
        import inspect

        from orchestra import mcp

        source = inspect.getsource(mcp.session)
        self.assertIn("stdin_linger_s=", source)
        self.assertIn("stdin_expect_lines=", source)


class SharedMemoryTest(unittest.TestCase):
    """A browser needs more than the 64 MB default /dev/shm (#200)."""

    def test_shm_size_is_only_passed_when_asked_for(self) -> None:
        plain = ContainerRequest(unit_id="u1", image="img", argv=["sh"])
        args = docker_args(plain, workspace=Path("/w"), name="c", mounts=())
        self.assertNotIn("--shm-size", args)

        browser = ContainerRequest(unit_id="u1", image="img", argv=["sh"], shm_size="256m")
        args = docker_args(browser, workspace=Path("/w"), name="c", mounts=())
        self.assertIn("--shm-size", args)
        self.assertIn("256m", args)
