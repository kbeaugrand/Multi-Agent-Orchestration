"""The CLI owns the stack lifecycle (#277).

The person asked for it in four sentences: `serve` starts what `chat` starts and detaches,
`chat` attaches or starts the stack without a rebuild, and one command rebuilds everything.
Every test here replaces the compose call, so what is asserted is the decision - which command,
in which order - rather than docker's behaviour.
"""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest import mock

from orchestra import cli, stack


class FakeCompose:
    """A `docker compose` that records what it was asked and answers like the real one."""

    def __init__(self, services: tuple[str, ...] = (), fail: tuple[str, ...] = ()) -> None:
        self.calls: list[list[str]] = []
        self.services = list(services)
        self.fail = fail

    def __call__(self, arguments: list[str], *, run: object = None, capture: bool = False) -> object:
        self.calls.append(list(arguments))
        if arguments[:1] == ["ps"]:
            body = "\n".join(
                json.dumps({"Service": name, "State": "running"}) for name in self.services
            )
            return SimpleNamespace(returncode=0, stdout=body, stderr="")
        joined = " ".join(arguments)
        broken = any(word in joined for word in self.fail)
        return SimpleNamespace(returncode=1 if broken else 0, stdout="", stderr="")

    def verbs(self) -> list[str]:
        """The compose subcommand of each call, which is what the order assertions read."""
        verbs = []
        for call in self.calls:
            words: list[str] = []
            skip = False
            for word in call:
                if skip:
                    skip = False  # the value of `--profile`, not a subcommand
                    continue
                if word == "--profile":
                    skip = True
                    continue
                if word.startswith("--"):
                    continue
                words.append(word)
            verbs.append(words[0] if words else "")
        return verbs


class ComposeAgreementTest(unittest.TestCase):
    """The stack this module names is the stack the compose file defines (#277).

    A required service that no longer exists would read as "down" for ever, and every chat would
    start the stack again; a profile missing from the rebuild list would leave an image stale.
    """

    def setUp(self) -> None:
        from pathlib import Path

        self.text = (Path(__file__).resolve().parents[1] / "compose.yaml").read_text(encoding="utf-8")

    def _service_names(self) -> set[str]:
        section = self.text.split("\nservices:\n", 1)[1].split("\nvolumes:", 1)[0]
        names = set()
        for line in section.splitlines():
            if not line.startswith("  ") or line.startswith("   "):
                continue
            stripped = line.strip()
            if stripped.endswith(":") and not stripped.startswith("#"):
                names.add(stripped[:-1])
        return names

    def test_every_required_service_is_defined(self) -> None:
        defined = self._service_names()
        self.assertTrue(defined)
        for name in stack.REQUIRED:
            self.assertIn(name, defined)

    def test_every_profile_a_rebuild_names_is_declared(self) -> None:
        declared = set()
        for line in self.text.splitlines():
            stripped = line.strip()
            if stripped.startswith("profiles:"):
                declared.update(
                    part.strip().strip('"\'') for part in stripped.split("[", 1)[1].rstrip("]").split(",")
                )
        self.assertTrue(declared)
        for profile in stack.PROFILES:
            self.assertIn(profile, declared)


class RunningTest(unittest.TestCase):
    def test_one_object_per_line_is_read(self) -> None:
        fake = FakeCompose(services=("neo4j", "console"))
        with mock.patch("orchestra.stack.compose", fake):
            self.assertEqual(stack.running(), {"neo4j", "console"})

    def test_a_single_json_array_is_read(self) -> None:
        # Older Compose answers one array; a parser that only reads lines would report an empty
        # stack and make every command start it again.
        body = json.dumps([{"Service": "neo4j", "State": "running"}, {"Service": "console", "State": "exited"}])
        with mock.patch(
            "orchestra.stack.compose",
            return_value=SimpleNamespace(returncode=0, stdout=body, stderr=""),
        ):
            self.assertEqual(stack.running(), {"neo4j"})

    def test_a_compose_that_fails_is_an_empty_stack_not_a_crash(self) -> None:
        with mock.patch(
            "orchestra.stack.compose",
            return_value=SimpleNamespace(returncode=1, stdout="", stderr="no daemon"),
        ):
            self.assertEqual(stack.running(), set())

    def test_what_a_chat_needs_and_what_is_missing(self) -> None:
        fake = FakeCompose(services=("neo4j", "console"))
        with mock.patch("orchestra.stack.compose", fake):
            absent = stack.missing()
        self.assertIn("openbao", absent)
        self.assertNotIn("neo4j", absent)


class StartTest(unittest.TestCase):
    def test_starting_the_stack_names_no_service(self) -> None:
        # The stack is what `docker compose up -d` starts: naming a subset would drift from the
        # compose file the moment a service is added.
        fake = FakeCompose()
        with mock.patch("orchestra.stack.compose", fake):
            self.assertEqual(stack.up(), 0)
        self.assertEqual(fake.calls, [["up", "-d"]])

    def test_a_build_comes_first_and_a_failed_build_starts_nothing(self) -> None:
        fake = FakeCompose(fail=("build",))
        with mock.patch("orchestra.stack.compose", fake):
            self.assertNotEqual(stack.up(build=True), 0)
        self.assertEqual(fake.verbs(), ["build"])

    def test_a_rebuild_names_every_profile(self) -> None:
        # `docker compose build` skips the images behind a profile, and a stale image runs the
        # previous code - the quiet failure this command exists to prevent.
        fake = FakeCompose()
        with mock.patch("orchestra.stack.compose", fake):
            self.assertEqual(stack.rebuild(), 0)
        build = fake.calls[0]
        for profile in stack.PROFILES:
            self.assertIn(profile, build)
        self.assertIn("build", build)
        self.assertEqual(fake.calls[-1], ["up", "-d"])

    def test_no_cache_is_passed_through(self) -> None:
        fake = FakeCompose()
        with mock.patch("orchestra.stack.compose", fake):
            stack.rebuild(no_cache=True)
        self.assertIn("--no-cache", fake.calls[0])


class ServeStartsTheStackTest(unittest.TestCase):
    """`orchestra serve` starts the stack and returns; the services stay up (#277)."""

    def _run(self, **kwargs: object) -> tuple[int, str, str]:
        args = SimpleNamespace(
            host="127.0.0.1", port=8080, open=False, workspace="", local=False, no_build=False
        )
        for key, value in kwargs.items():
            setattr(args, key, value)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli._cmd_serve(args)
        return code, out.getvalue(), err.getvalue()

    def test_it_starts_the_stack_builds_and_returns(self) -> None:
        fake = FakeCompose()
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ), mock.patch("orchestra.web.serve") as host_server:
            code, out, _ = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(fake.verbs(), ["build", "up"])
        self.assertIn("Orchestra on http://127.0.0.1:8080", out)
        self.assertIn("the services keep running", out)
        # The point of "detach": this command serves nothing itself and blocks on nothing.
        host_server.assert_not_called()

    def test_no_build_starts_what_is_there(self) -> None:
        fake = FakeCompose()
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ):
            code, _, _ = self._run(no_build=True)
        self.assertEqual(code, 0)
        self.assertEqual(fake.verbs(), ["up"])

    def test_without_docker_it_says_what_to_do_instead(self) -> None:
        with mock.patch("orchestra.stack.docker_available", return_value=False):
            code, _, err = self._run()
        self.assertEqual(code, 1)
        self.assertIn("docker is not on this machine", err)
        self.assertIn("orchestra serve --local", err)

    def test_a_stack_that_does_not_start_is_not_reported_as_up(self) -> None:
        fake = FakeCompose(fail=("up",))
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ):
            code, out, err = self._run(no_build=True)
        self.assertNotEqual(code, 0)
        self.assertNotIn("Orchestra on", out)
        self.assertIn("did not start", err)


class StackCommandTest(unittest.TestCase):
    def _run(self, **kwargs: object) -> tuple[int, str, str]:
        args = SimpleNamespace(stack_command="status", no_cache=False, build=False)
        for key, value in kwargs.items():
            setattr(args, key, value)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = args.func(args) if hasattr(args, "func") else cli._cmd_stack(args)
        return code, out.getvalue(), err.getvalue()

    def test_status_names_each_service_and_its_state(self) -> None:
        fake = FakeCompose(services=stack.REQUIRED)
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ):
            code, out, _ = self._run()
        self.assertEqual(code, 0)
        for name in stack.REQUIRED:
            self.assertIn(f"{name}\tup", out)

    def test_status_fails_when_something_is_down_and_says_what_to_run(self) -> None:
        fake = FakeCompose(services=("neo4j",))
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ):
            code, out, err = self._run()
        self.assertEqual(code, 1)
        self.assertIn("openbao\tdown", out)
        self.assertIn("orchestra stack rebuild", err)

    def test_rebuild_builds_every_profile_then_starts(self) -> None:
        fake = FakeCompose()
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ):
            code, out, _ = self._run(stack_command="rebuild")
        self.assertEqual(code, 0)
        self.assertEqual(fake.verbs(), ["build", "up"])
        self.assertIn("Orchestra on", out)

    def test_up_starts_without_building(self) -> None:
        fake = FakeCompose()
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ):
            out = io.StringIO()
            with redirect_stdout(out):
                code = cli._cmd_stack_up(SimpleNamespace(build=False))
        self.assertEqual(code, 0)
        self.assertEqual(fake.verbs(), ["up"])


class ChatStartsTheStackTest(unittest.TestCase):
    """`orchestra chat` looks at the stack instead of telling the person to run make (#277)."""

    def setUp(self) -> None:
        self._tmp = __import__("tempfile").TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        env = mock.patch.dict(
            __import__("os").environ,
            {"ORCH_WORKSPACE": self._tmp.name, "ORCH_PROVIDER": "mock"},
        )
        env.start()
        self.addCleanup(env.stop)

    def _args(self) -> object:
        return SimpleNamespace(
            list=False, run="", socket="", start=False, local=False, wait=0, no_build=False
        )

    def test_a_down_stack_is_started_without_a_rebuild(self) -> None:
        fake = FakeCompose(services=())
        err = io.StringIO()
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ), redirect_stderr(err):
            code = cli._cmd_chat(self._args())
        self.assertEqual(code, 1)  # the stack came up, no run is listening yet
        self.assertEqual(fake.verbs(), ["ps", "up"])
        self.assertIn("starting it without a rebuild", err.getvalue())
        self.assertIn("the stack is up, but no run is listening yet", err.getvalue())

    def test_a_stack_that_is_up_is_not_started_again(self) -> None:
        fake = FakeCompose(services=stack.REQUIRED)
        with mock.patch("orchestra.stack.compose", fake), mock.patch(
            "orchestra.stack.docker_available", return_value=True
        ), redirect_stderr(io.StringIO()):
            code = cli._cmd_chat(self._args())
        self.assertEqual(code, 1)
        self.assertEqual(fake.verbs(), ["ps"])


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
