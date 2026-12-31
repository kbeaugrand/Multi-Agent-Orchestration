"""`orchestra chat`: find the session that is actually running.

`assistant` requires the run id, which means reading the workspace first. `chat`
looks for a live console socket itself, newest first, and skips the stale files that
a dead run leaves behind - a socket file outlives its process, so its presence proves
nothing.
"""

from __future__ import annotations

import io
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from orchestra import cli, console_link
from orchestra.cli import (
    DEMO_TASK,
    _cmd_chat,
    _cmd_demo,
    _cmd_run,
    _cmd_session,
)
from orchestra.console_link import ConsoleServer, _lines, discover, probe
from orchestra.supervisor import hand_back_artifacts as _hand_back_artifacts


class DetachTest(unittest.TestCase):
    def test_a_windows_abort_reads_as_a_detach(self) -> None:
        # WinError 10053 arrives as ConnectionAbortedError where POSIX sends
        # ConnectionResetError. Both mean the person left, and neither may surface as a
        # traceback from the reader thread.
        class Gone:
            def recv(self, size: int) -> bytes:
                raise ConnectionAbortedError(10053, "An established connection was aborted")

        self.assertEqual(list(_lines(Gone())), [])


class DiscoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _socket(self, run_id: str, age: float = 0.0) -> Path:
        path = self.workspace / "runs" / run_id / "console.sock"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        if age:
            stamp = time.time() - age
            os.utime(path, (stamp, stamp))
        return path

    def test_a_stale_socket_file_is_not_live(self) -> None:
        path = self._socket("run-stale")
        self.assertFalse(probe(path))

    def test_a_socket_file_on_a_platform_without_unix_sockets_is_not_live(self) -> None:
        # Windows has no AF_UNIX: a console.sock left in a copied workspace must read as
        # not live, not raise AttributeError out of `orchestra chat`.
        path = self._socket("run-windows")
        fake = mock.Mock(spec=["SOCK_STREAM"])
        fake.SOCK_STREAM = 1
        with mock.patch.object(console_link, "socket", fake):
            self.assertFalse(probe(path))

    def test_a_served_socket_is_live(self) -> None:
        path = self.workspace / "runs" / "run-live" / "console.sock"
        server = ConsoleServer(path, lambda message, session: None).open()
        try:
            self.assertTrue(probe(path))
        finally:
            server.close()

    def test_discovery_is_newest_first_and_marks_what_answers(self) -> None:
        old = self._socket("run-old", age=600)
        new = self._socket("run-new", age=1)
        with mock.patch.object(console_link, "probe", side_effect=lambda path: path == new):
            found = discover(self.workspace)
        self.assertEqual([item.run_id for item in found], ["run-new", "run-old"])
        self.assertTrue(found[0].live)
        self.assertFalse(found[1].live)
        self.assertEqual(found[1].path, old)

    def test_no_runs_directory_is_an_empty_list(self) -> None:
        self.assertEqual(discover(self.workspace), [])


class ChatCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(self.workspace / "data"),
                "ORCH_PROVIDER": "mock",
            },
        )
        self.env.start()
        (self.workspace / "data").mkdir()

    def tearDown(self) -> None:
        self.env.stop()
        self._tmp.cleanup()

    def _socket(self, run_id: str) -> Path:
        path = self.workspace / "runs" / run_id / "console.sock"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        return path

    def test_with_nothing_listening_it_says_what_to_start(self) -> None:
        self._socket("run-dead")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err), mock.patch.object(
            console_link, "probe", return_value=False
        ):
            code = _cmd_chat(_args())
        self.assertEqual(code, 1)
        self.assertIn("no orchestrator is listening", err.getvalue())
        self.assertIn("ORCH_CONSOLE=1", err.getvalue())

    def test_list_shows_each_session_and_its_state(self) -> None:
        self._socket("run-a")
        self._socket("run-b")
        out = io.StringIO()
        with redirect_stdout(out), mock.patch.object(
            console_link, "probe", side_effect=lambda path: path.parent.name == "run-a"
        ):
            code = _cmd_chat(_args(list_only=True))
        self.assertEqual(code, 0)
        text = out.getvalue()
        # Listing does not connect any more: a probe takes the console's one seat, which
        # is how a session came to refuse its own client. Presence and age are listed;
        # the connection decides liveness.
        self.assertIn("run-a\tpresent", text)
        self.assertIn("run-b\tpresent", text)
        self.assertIn("attaching is what decides", text)

    def test_it_attaches_to_the_live_one_and_reports_the_run(self) -> None:
        self._socket("run-stale")
        self._socket("run-live")
        fake = mock.MagicMock()
        fake.connect.return_value = fake
        fake.receive.side_effect = [{"type": "say", "text": "on it"}, None]
        out = io.StringIO()

        def connect(path: object) -> object:
            # The stale socket refuses; the live one accepts. The attach is the check.
            if "stale" in str(path):
                raise console_link.ConsoleLinkError("cannot attach: refused")
            return fake
        with redirect_stdout(out), mock.patch.object(console_link, "ConsoleClient", side_effect=connect):
            code = _cmd_chat(_args())
        self.assertEqual(code, 0)
        self.assertIn("attached to run-live", out.getvalue())

    def test_run_still_wins_when_it_is_given(self) -> None:
        path = self._socket("run-chosen")
        with mock.patch.object(console_link, "probe", return_value=True), mock.patch(
            "orchestra.cli._cmd_assistant", return_value=7
        ) as assistant:
            code = _cmd_chat(_args(run="run-chosen"))
        self.assertEqual(code, 7)
        assistant.assert_called_once()
        self.assertEqual(assistant.call_args.args[0].run, "run-chosen")
        self.assertTrue(path.exists())


class SessionCommandTest(unittest.TestCase):
    """`orchestra session` starts a run and attaches to it in one process."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        (self.workspace / "data").mkdir()
        self.env = mock.patch.dict(
            os.environ,
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(self.workspace / "data"),
                "ORCH_PROVIDER": "mock",
            },
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self._tmp.cleanup()

    def test_direct_reply_is_shown_once_even_if_the_child_finishes_before_attach(self) -> None:
        final = {"type": "say", "text": "Bonjour !", "final": True}
        scenarios = {
            "exited before attach": None,
            "answer is the first message": [final],
            "answer after progress": [{"type": "say", "text": "thinking"}, final],
        }
        for name, messages in scenarios.items():
            with self.subTest(name), mock.patch("subprocess.Popen") as popen, mock.patch.object(
                console_link, "ConsoleClient"
            ) as client:
                child = popen.return_value
                child.returncode = 0
                child.stdout = io.StringIO('{"run_id":"chat-01","reply":"Bonjour !"}\n')
                if messages is None:
                    child.poll.return_value = 0
                else:
                    child.poll.return_value = None

                    def connect(child: mock.Mock = child) -> mock.Mock:
                        child.poll.return_value = 0
                        return client.return_value.connect.return_value

                    client.return_value.connect.side_effect = connect
                    client.return_value.connect.return_value.receive.side_effect = list(messages)
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    code = _cmd_session(_session_args(run="chat-01", task="Bonjour"))
                self.assertEqual(code, 0)
                self.assertEqual(out.getvalue().count("Bonjour !"), 1)
                self.assertEqual(err.getvalue(), "")
                self.assertEqual(client.return_value.connect.called, messages is not None)

    def test_it_starts_the_run_attaches_and_stops_it_on_detach(self) -> None:
        client = mock.MagicMock()
        client.connect.return_value = client
        with mock.patch.object(console_link, "probe", return_value=True), mock.patch.object(
            console_link, "ConsoleClient", return_value=client
        ), mock.patch("orchestra.cli._talk", return_value=0) as talk:
            code = _cmd_session(_session_args(command="sleep 30"))
        self.assertEqual(code, 0)
        talk.assert_called_once()

    def test_a_run_that_dies_early_is_reported_with_its_output(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(console_link, "probe", return_value=False):
            code = _cmd_session(
                _session_args(command='python3 -c "print(chr(98)+chr(111)+chr(111)+chr(109)); raise SystemExit(3)"')
            )
        self.assertEqual(code, 1)
        printed = err.getvalue()
        self.assertIn("stopped before its console appeared (exit 3)", printed)
        self.assertIn("boom", printed)

    def test_a_console_that_never_appears_times_out(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), mock.patch.object(console_link, "probe", return_value=False):
            code = _cmd_session(_session_args(command="sleep 30", wait=0.5))
        self.assertEqual(code, 1)
        self.assertIn("no console after 0.5s", err.getvalue())

    def test_start_reuses_a_live_session_instead_of_starting_anything(self) -> None:
        path = self.workspace / "runs" / "run-live" / "console.sock"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"")
        fake = mock.MagicMock()
        fake.connect.return_value = fake
        fake.receive.side_effect = [{"type": "say", "text": "on it"}, None]
        with mock.patch.object(console_link, "ConsoleClient", return_value=fake), mock.patch(
            "orchestra.cli._compose"
        ) as compose:
            code = _cmd_chat(_args(start=True))
        self.assertEqual(code, 0)
        compose.assert_not_called()

    def test_start_brings_up_the_stack_and_runs_the_session_in_a_container(self) -> None:
        with mock.patch.object(console_link, "probe", return_value=False), mock.patch(
            "orchestra.cli._compose", return_value=0
        ) as compose, mock.patch("subprocess.call", return_value=0) as call:
            code = _cmd_chat(_args(start=True, mock=True))
        self.assertEqual(code, 0)
        # build first, in the profile the session runs in: a build without it skips the
        # image that service uses, and the container would run the previous code.
        self.assertEqual(
            compose.call_args_list,
            [
                mock.call(["--profile", "demo", "build"]),
                mock.call(["up", "-d", "neo4j", "openbao", "trigger", "scheduler", "console", "webproxy"]),
            ],
        )
        # `orchestra` carries the demo profile, so `docker compose up` never runs a
        # task nobody asked for; `run` has to name the profile to reach the service.
        self.assertEqual(
            call.call_args.args[0][:8],
            ["docker", "compose", "--profile", "demo", "run", "--rm", "-it", "--name"],
        )
        built = call.call_args.args[0]
        # A one-off run carries the project's labels, so Docker Desktop files it under the
        # stack instead of leaving it beside (#160), and its name carries the run.
        self.assertIn("com.docker.compose.project=multi-agent-orchestration", built)
        self.assertIn("com.docker.compose.service=orchestra", built)
        self.assertIn("multi-agent-orchestration-orchestra-run-adhoc", built)
        # The child is bounded: a command that waits forever leaves a container behind.
        self.assertIn("timeout", call.call_args.kwargs)

    def test_start_uses_the_llm_profile_when_asked(self) -> None:
        with mock.patch.object(console_link, "probe", return_value=False), mock.patch(
            "orchestra.cli._compose", return_value=0
        ) as compose, mock.patch("subprocess.call", return_value=0) as call:
            code = _cmd_chat(_args(start=True, llm=True))
        self.assertEqual(code, 0)
        self.assertEqual(
            compose.call_args_list,
            [
                mock.call(["--profile", "llm", "build"]),
                mock.call(
                    [
                        "--profile", "llm", "up", "-d", "neo4j", "openbao", "trigger",
                        "scheduler", "console", "webproxy",
                    ]
                ),
            ],
        )
        self.assertIn("orchestra-llm", call.call_args.args[0])

    def test_start_reads_the_provider_from_the_env_file(self) -> None:
        (self.workspace / ".env").write_text("ORCH_PROVIDER=lmstudio\nORCH_MODEL_LEAD=x\n", encoding="utf-8")
        cwd = os.getcwd()
        os.chdir(self.workspace)
        try:
            with mock.patch.object(console_link, "probe", return_value=False), mock.patch(
                "orchestra.cli._compose", return_value=0
            ) as compose, mock.patch("subprocess.call", return_value=0) as call:
                code = _cmd_chat(_args(start=True))
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0)
        self.assertEqual(compose.call_args_list[1], mock.call(
            ["--profile", "llm", "up", "-d", "neo4j", "openbao", "trigger", "scheduler", "console", "webproxy"]
        ))
        self.assertIn("orchestra-llm", call.call_args.args[0])

    def test_start_skips_the_build_when_asked(self) -> None:
        with mock.patch.object(console_link, "probe", return_value=False), mock.patch(
            "orchestra.cli._compose", return_value=0
        ) as compose, mock.patch("subprocess.call", return_value=0):
            code = _cmd_chat(_args(start=True, mock=True, no_build=True))
        self.assertEqual(code, 0)
        self.assertEqual(
            compose.call_args_list,
            [mock.call(["up", "-d", "neo4j", "openbao", "trigger", "scheduler", "console", "webproxy"])],
        )

    def test_start_tells_the_trigger_where_the_inputs_are_on_the_host(self) -> None:
        # The workspace is a named volume now, so only the inputs are a host path: the daemon
        # resolves that bind source there, and without it the lead reads an empty /data.
        # `.env` and the shell keep their say.
        (self.workspace / ".env").write_text("ORCH_HOST_INPUTS=/srv/corpus\n", encoding="utf-8")
        cwd = os.getcwd()
        os.chdir(self.workspace)
        try:
            with mock.patch.dict(
                os.environ, {"ORCH_HOST_INPUTS": ""}
            ), mock.patch.object(console_link, "probe", return_value=False), mock.patch(
                "subprocess.call", return_value=0
            ) as call:
                code = _cmd_chat(_args(start=True, mock=True))
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 0)
        # build, up and run: `run` starts the trigger too when it is not up yet.
        self.assertEqual(len(call.call_args_list), 3)
        for each in call.call_args_list:
            env = each.kwargs["env"]
            self.assertNotIn("ORCH_HOST_WORKSPACE", env)
            self.assertNotIn("ORCH_HOST_INPUTS", env)

    def test_start_local_runs_the_session_on_the_host(self) -> None:
        with mock.patch.object(console_link, "probe", return_value=False), mock.patch(
            "orchestra.cli._cmd_session", return_value=0
        ) as session, mock.patch("orchestra.cli._compose") as compose:
            code = _cmd_chat(_args(start=True, local=True))
        self.assertEqual(code, 0)
        session.assert_called_once()
        compose.assert_not_called()


class DemoAndRequestTest(unittest.TestCase):
    """Nothing runs until someone asks: the demo has its own command."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        (self.workspace / "data").mkdir()
        self.env = mock.patch.dict(
            os.environ,
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(self.workspace / "data"),
                "ORCH_PROVIDER": "mock",
            },
        )
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self._tmp.cleanup()

    def test_run_without_a_task_refuses_instead_of_running_the_demo(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err), mock.patch("sys.stdin") as stdin, mock.patch(
            "orchestra.supervisor.supervise"
        ) as supervise:
            stdin.isatty.return_value = True
            code = _cmd_run(type("Args", (), {"task": None})())
        self.assertEqual(code, 2)
        supervise.assert_not_called()
        self.assertIn("orchestra demo", err.getvalue())

    def test_run_takes_the_task_from_stdin(self) -> None:
        # The task reaches the supervisor, which is the process that starts the lead
        # container with it: the lead itself is no longer started here.
        stdin = io.StringIO("summarise the sample repo")
        with mock.patch("sys.stdin", stdin), mock.patch(
            "orchestra.supervisor.supervise", return_value=0
        ) as supervise:
            code = _cmd_run(type("Args", (), {"task": None})())
        self.assertEqual(code, 0)
        self.assertEqual(supervise.call_args.args[1], "summarise the sample repo")

    def test_handing_back_artifacts_does_nothing_where_there_is_no_uid(self) -> None:
        # `os.geteuid` does not exist on Windows, and neither does the ownership this
        # fixes up. A run there must not die in the epilogue.
        config = mock.Mock()
        # An `os` without geteuid is what Windows gives: the guard has to return before
        # anything touches the workspace.
        windows_os = mock.Mock(spec=["environ", "getuid"])
        windows_os.environ = {"ORCH_UID": "1000"}
        with mock.patch.object(cli, "os", windows_os):
            _hand_back_artifacts(config)
        self.assertEqual(config.mock_calls, [])

    def test_demo_is_its_own_command(self) -> None:
        with mock.patch("orchestra.cli._cmd_run", return_value=0) as run:
            code = _cmd_demo(type("Args", (), {})())
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[0].task, DEMO_TASK)

    def test_session_asks_and_runs_nothing_until_asked(self) -> None:
        with mock.patch("orchestra.cli._session_run", return_value=0) as run, mock.patch(
            "builtins.input", side_effect=["", ""]
        ):
            code = _cmd_session(_session_args(task=""))
        self.assertEqual(code, 0)
        run.assert_not_called()

    def test_session_runs_one_request_per_line(self) -> None:
        with mock.patch("orchestra.cli._session_run", return_value=0) as run, mock.patch(
            "builtins.input", side_effect=["audit the sample repo", "now summarise it", ""]
        ):
            code = _cmd_session(_session_args(task=""))
        self.assertEqual(code, 0)
        self.assertEqual(
            [call.args[1] for call in run.call_args_list],
            ["audit the sample repo", "now summarise it"],
        )

    def test_session_runs_the_request_it_is_given_and_exits(self) -> None:
        with mock.patch("orchestra.cli._session_run", return_value=0) as run, mock.patch(
            "builtins.input"
        ) as asked:
            code = _cmd_session(_session_args(task="audit the sample repo"))
        self.assertEqual(code, 0)
        asked.assert_not_called()
        run.assert_called_once()

    def test_the_run_carries_the_request_it_was_given(self) -> None:
        client = mock.MagicMock()
        client.connect.return_value = client
        with mock.patch.object(console_link, "probe", return_value=True), mock.patch.object(
            console_link, "ConsoleClient", return_value=client
        ), mock.patch("orchestra.cli._talk", return_value=0), mock.patch(
            "subprocess.Popen"
        ) as popen:
            popen.return_value.poll.return_value = None
            _cmd_session(_session_args(command="", task="audit the sample repo"))
        argv = popen.call_args.args[0]
        self.assertIn("run", argv)
        self.assertIn("audit the sample repo", argv)

    def test_the_demo_service_is_not_in_the_default_profile(self) -> None:
        text = Path("compose.yaml").read_text(encoding="utf-8")
        lines = text.splitlines()
        start = next(i for i, line in enumerate(lines) if line == "  orchestra:")
        service = [lines[start]]
        for line in lines[start + 1 :]:
            if line.strip() and not line.startswith("    ") and not line.startswith("  #"):
                break
            service.append(line)
        block = "\n".join(service)
        self.assertIn('profiles: ["demo"]', block)
        # The stack `chat --start` brings up stays in the default profile.
        for name in ("console", "trigger", "scheduler"):
            begin = next(i for i, line in enumerate(lines) if line == f"  {name}:")
            other = [lines[begin]]
            for line in lines[begin + 1 :]:
                if line.strip() and not line.startswith("    ") and not line.startswith("  #"):
                    break
                other.append(line)
            self.assertNotIn("profiles:", "\n".join(other))


class SessionCiProofTest(unittest.TestCase):
    def test_the_container_job_runs_the_conversation_path(self) -> None:
        # `chat --start` talks to the run from inside a container; without this the
        # path that matters on Windows and macOS is only asserted, never started.
        workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("orchestra session", workflow)
        self.assertIn("--task", workflow)
        self.assertIn('grep -q "attached to chat-"', workflow)


def _session_args(**kwargs: object) -> object:
    defaults: dict[str, object] = {"run": "", "command": "", "wait": 30.0, "task": "audit the sample repo"}
    defaults.update(kwargs)
    return type("Args", (), defaults)()


def _args(**kwargs: object) -> object:
    list_only = bool(kwargs.pop("list_only", False))
    defaults: dict[str, object] = {
        "run": "",
        "socket": "",
        "list": list_only,
        "start": False,
        "local": False,
        "llm": False,
        "mock": False,
        "no_build": False,
        "wait": 30.0,
    }
    defaults.update(kwargs)
    return type("Args", (), defaults)()


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(hasattr(__import__("socket"), "AF_UNIX"), "a real console socket needs AF_UNIX")
class StartupAttachTest(unittest.TestCase):
    """The real socket, no probe: one seat, taken by the person who will use it.

    The incident: the readiness probe connected and closed, which took the console's only
    seat; the real client was then told "someone is already attached", the lead recorded
    `no-console`, and the wrapper killed the run after thirty seconds. These tests use a
    real server and a real client, with the reader's release under control.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.run_dir = Path(self._tmp.name) / "runs" / "chat-test"
        self.run_dir.mkdir(parents=True)
        self.socket = self.run_dir / "console.sock"
        self.accepted: list[object] = []
        self.server = ConsoleServer(self.socket, lambda message, session: None).open()
        self.addCleanup(self.server.close)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _serve(self) -> None:
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def test_one_connection_is_enough_and_the_question_arrives(self) -> None:
        import orchestra.cli as cli

        self._serve()
        status, client, first = cli._attach_console(self.socket, time.time() + 5)
        self.assertEqual(status, cli.ATTACHED)
        assert client is not None
        self.addCleanup(client.close)
        # The lead's question reaches the person who attached, on the first connection.
        self.server.notify({"type": "ask", "id": "q1", "text": "which repository?", "choices": []})
        message = client.receive(timeout=5)
        assert message is not None
        self.assertEqual(message["type"], "ask")
        self.assertEqual(message["text"], "which repository?")

    def test_a_real_second_person_is_still_refused(self) -> None:
        import orchestra.cli as cli

        self._serve()
        status, first_client, _ = cli._attach_console(self.socket, time.time() + 5)
        self.assertEqual(status, cli.ATTACHED)
        assert first_client is not None
        self.addCleanup(first_client.close)
        deadline = time.time() + 5
        while self.server.session is None and time.time() < deadline:
            time.sleep(0.01)
        status, second, _ = cli._attach_console(self.socket, time.time() + 2, peek=2)
        self.assertEqual(status, cli.ATTACH_BUSY)
        self.assertIsNone(second)

    def test_a_stale_socket_is_reported_as_closed_not_attached(self) -> None:
        import orchestra.cli as cli

        # No server: the file exists, nothing answers.
        self.server.close()
        self.socket.write_bytes(b"")
        status, client, _ = cli._attach_console(self.socket, time.time() + 0.5)
        self.assertIn(status, {cli.ATTACH_TIMEOUT, cli.ATTACH_CLOSED})
        self.assertIsNone(client)


class OneOffRunTest(unittest.TestCase):
    """A one-off run belongs to the project and cannot outlive its command (#160)."""

    def test_the_project_name_comes_from_compose_not_from_a_constant(self) -> None:
        from orchestra.cli import _compose_project

        self.assertEqual(_compose_project(), "multi-agent-orchestration")

    def test_the_environment_wins_over_the_file(self) -> None:
        import os

        from orchestra.cli import _compose_project

        with mock.patch.dict(os.environ, {"COMPOSE_PROJECT_NAME": "elsewhere"}):
            self.assertEqual(_compose_project(), "elsewhere")

    def test_a_run_that_hangs_is_stopped_and_says_so(self) -> None:
        import subprocess

        err = io.StringIO()

        # A workspace of its own: without one the default is /workspace, which a CI runner
        # does not let the process create, and this test is about the timeout.
        with tempfile.TemporaryDirectory() as workspace, mock.patch.dict(
            os.environ, {"ORCH_WORKSPACE": workspace}
        ), mock.patch.object(console_link, "probe", return_value=False), mock.patch(
            "orchestra.cli._compose", return_value=0
        ), mock.patch(
            "orchestra.cli._run_child", side_effect=subprocess.TimeoutExpired("docker", 3600)
        ), redirect_stderr(err):
            code = _cmd_chat(_args(start=True, mock=True))
        self.assertEqual(code, 124)
        message = err.getvalue()
        self.assertIn("was still going after 3600s", message)
        self.assertIn("ORCH_CLI_RUN_TIMEOUT_S", message)
        self.assertIn("keeps what was already done", message)


class TerminalSignsApprovalTest(unittest.TestCase):
    """An approval given at the terminal is signed by the terminal (#260).

    The web console signs because it receives the click; `orchestra chat` receives the same answer
    as a keystroke, so it plays the same role. The run never holds the key, which is what keeps "a
    lead cannot approve a server for itself" a capability it lacks rather than a promise.
    """

    KEY = "cli-" + "signing-key-for-the-test"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)
        self.mailbox = self.workspace / "requests"
        self.mailbox.mkdir()
        self.socket_path = self.workspace / "runs" / "r1" / "console.sock"
        self.socket_path.parent.mkdir(parents=True)
        self.sent: list[dict] = []

    def client(self) -> mock.Mock:
        client = mock.Mock()
        client.path = self.socket_path
        client.receive.return_value = None
        client.send.side_effect = self.sent.append
        return client

    def validation(self, **details) -> dict:
        return {
            "type": "validate",
            "id": "mcp-install-filesystem-workspace",
            "what": "install MCP server filesystem-workspace",
            "details": {
                "server": "filesystem-workspace",
                "package": "@modelcontextprotocol/server-filesystem",
                "version": "2.6.0",
                "sha256": "abc123",
                **details,
            },
        }

    def written(self) -> list[dict]:
        import json

        return [json.loads(p.read_text(encoding="utf-8")) for p in self.mailbox.glob("*.json")]

    def answer(self, said: str, first: dict) -> str:
        with mock.patch.dict(os.environ, {"ORCH_MCP_REQUESTS_KEY": self.KEY}, clear=False), \
                mock.patch("builtins.input", return_value=said), \
                redirect_stdout(io.StringIO()):
            return cli._talk(self.client(), "r1", first)

    def test_an_approval_writes_a_request_the_publisher_can_verify(self) -> None:
        from orchestra import mcp as mcpmod

        self.answer("y", self.validation())
        written = self.written()
        self.assertEqual(len(written), 1)
        request = written[0]
        self.assertEqual(request["server"], "filesystem-workspace")
        self.assertEqual(request["package"], "@modelcontextprotocol/server-filesystem")
        self.assertEqual(request["version"], "2.6.0")
        self.assertEqual(request["manifest_sha256"], "abc123")
        self.assertEqual(request["run"], "r1")
        self.assertEqual(request["agent"], "cli")
        self.assertEqual(request["approved_by"], "user")
        self.assertTrue(mcpmod.verify_request(request, self.KEY))
        # And the answer still reaches the run, spelled the way the link protocol spells it.
        self.assertEqual(self.sent, [{"type": "approve", "id": "mcp-install-filesystem-workspace"}])

    def test_a_refusal_writes_nothing(self) -> None:
        self.answer("n", self.validation())
        self.assertEqual(self.written(), [])
        self.assertEqual(self.sent, [{"type": "deny", "id": "mcp-install-filesystem-workspace"}])

    def test_an_approval_of_something_else_writes_nothing(self) -> None:
        self.answer("y", {"type": "validate", "id": "v1", "what": "publish the page", "details": {}})
        self.assertEqual(self.written(), [])
        self.assertEqual(self.sent, [{"type": "approve", "id": "v1"}])

    def test_without_a_key_the_answer_still_goes_through(self) -> None:
        with mock.patch.dict(os.environ, {"ORCH_MCP_REQUESTS_KEY": ""}, clear=False), \
                mock.patch("builtins.input", return_value="yes"), \
                redirect_stdout(io.StringIO()):
            cli._talk(self.client(), "r1", self.validation())
        self.assertEqual(self.written(), [])
        self.assertEqual(self.sent, [{"type": "approve", "id": "mcp-install-filesystem-workspace"}])

    def test_a_mailbox_that_is_not_there_writes_nothing(self) -> None:
        # A host-side run whose workspace has no `requests` directory: better to write nothing than
        # to create a mailbox the publisher will never read.
        self.mailbox.rmdir()
        self.answer("y", self.validation())
        self.assertEqual(self.written(), [])
        self.assertEqual(self.sent, [{"type": "approve", "id": "mcp-install-filesystem-workspace"}])
