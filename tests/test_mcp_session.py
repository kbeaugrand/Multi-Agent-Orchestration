"""A real stdio session: the requests go in, the answers come back, silence fails."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra import mcp as mcpmod
from orchestra import roles
from orchestra.launcher import ContainerRequest, LaunchRefused, docker_args, execute, validate


def _install(tmp: Path) -> Path:
    install_dir = tmp / "mcp"
    install_dir.mkdir()
    (install_dir / "echo-local.json").write_text(
        json.dumps(
            {
                "name": "echo-local",
                "version": "0.1.0",
                "transport": "stdio",
                "command": "python",
                "args": ["/app/docker/mcp/echo_server.py"],
                "secrets": [],
                "manifest_sha256": "abc123",
            }
        ),
        encoding="utf-8",
    )
    return install_dir


def _outcome(stdout: str) -> dict:
    return {
        "ok": True,
        "outcome": {
            "unit_id": "u1",
            "exit_code": 0,
            "stdout": stdout,
            "stderr": "",
            "duration_s": 0.2,
            "timed_out": False,
            "container": "c",
        },
    }


ANSWERS = "\n".join(
    [
        json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2024-11-05"}}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "echo"}]}}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "result": {"content": [{"type": "text", "text": "hello from the sibling"}]},
            }
        ),
    ]
)


class SessionTest(unittest.TestCase):
    def test_a_session_asks_initialize_then_list_then_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = _install(Path(tmp))
            with mock.patch("orchestra.queue.submit", return_value="r1") as submit, mock.patch(
                "orchestra.queue.await_result", return_value=_outcome(ANSWERS)
            ):
                result = mcpmod.session(
                    "echo-local",
                    install_dir=install_dir,
                    queue_dir=Path(tmp) / "queue",
                    unit_id="u1",
                    agent="worker:u1",
                    tool="echo",
                    arguments={"text": "hello from the sibling"},
                )
            sent = submit.call_args[0][1]
            self.assertEqual(
                [json.loads(line)["method"] for line in sent.stdin.splitlines()],
                ["initialize", "tools/list", "tools/call"],
            )
            self.assertIn(
                "-i",
                docker_args(sent, workspace=Path(tmp), name="c",
                            mounts=roles.mounts("unit", unit_id="u1")),
            )
            self.assertEqual(result["tool"], "echo")
            self.assertEqual(result["requests"], 3)
            self.assertEqual(result["result"]["content"][0]["text"], "hello from the sibling")

    def test_a_silent_server_fails_the_call(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = _install(Path(tmp))
            with mock.patch("orchestra.queue.submit", return_value="r1"), mock.patch(
                "orchestra.queue.await_result", return_value=_outcome("")
            ), self.assertRaises(mcpmod.McpSessionError):
                mcpmod.session(
                    "echo-local", install_dir=install_dir, queue_dir=Path(tmp), unit_id="u1"
                )

    def test_a_server_that_cannot_start_says_why(self) -> None:
        """Exit 127 alone is a code nobody can act on: the container's stderr comes with it (#200).

        The Playwright server exited 127 through the trigger while the same command worked by
        hand, and the error carried only the number. Whatever the container printed is the
        evidence, so it belongs in the message.
        """
        refusal = _outcome("")
        refusal["outcome"]["exit_code"] = 127
        refusal["outcome"]["stderr"] = "sh: 1: exec: node: not found\n"
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = _install(Path(tmp))
            with mock.patch("orchestra.queue.submit", return_value="r1"), mock.patch(
                "orchestra.queue.await_result", return_value=refusal
            ), self.assertRaises(mcpmod.McpSessionError) as caught:
                mcpmod.session("echo-local", install_dir=install_dir, queue_dir=Path(tmp), unit_id="u1")
        message = str(caught.exception)
        self.assertIn("127", message)
        self.assertIn("node: not found", message)

    def test_an_unanswered_tool_call_says_what_the_server_listed(self) -> None:
        """A tool name the server does not know is the likeliest reason a call goes unanswered.

        The session answers `initialize` and `tools/list` and then nothing; the message now
        names the tools it did list and repeats the container's stderr (#200).
        """
        listed = "\n".join(ANSWERS.splitlines()[:2])
        outcome = _outcome(listed)
        outcome["outcome"]["stderr"] = "chromium: cannot open display"
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = _install(Path(tmp))
            with mock.patch("orchestra.queue.submit", return_value="r1"), mock.patch(
                "orchestra.queue.await_result", return_value=outcome
            ), self.assertRaises(mcpmod.McpSessionError) as caught:
                mcpmod.session(
                    "echo-local", install_dir=install_dir, queue_dir=Path(tmp), unit_id="u1",
                    tool="browser_navigate",
                )
        message = str(caught.exception)
        self.assertIn("echo", message)
        self.assertIn("cannot open display", message)

    def test_a_refused_tool_call_is_an_error(self) -> None:
        refusal = json.dumps({"jsonrpc": "2.0", "id": 3, "error": {"code": -32601, "message": "no"}})
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = _install(Path(tmp))
            with mock.patch("orchestra.queue.submit", return_value="r1"), mock.patch(
                "orchestra.queue.await_result", return_value=_outcome(ANSWERS + "\n" + refusal)
            ), self.assertRaises(mcpmod.McpSessionError):
                mcpmod.session(
                    "echo-local",
                    install_dir=install_dir,
                    queue_dir=Path(tmp),
                    unit_id="u1",
                    tool="ghost",
                )

    def test_an_uninstalled_server_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            install_dir = _install(Path(tmp))
            with self.assertRaises(mcpmod.McpError):
                mcpmod.session("ghost", install_dir=install_dir, queue_dir=Path(tmp), unit_id="u1")


class StdinTest(unittest.TestCase):
    def test_no_stdin_means_no_i_flag(self) -> None:
        request = ContainerRequest(unit_id="u1", image="orchestra-demo:local", argv=["python", "-V"])
        args = docker_args(request, workspace=Path("/w"), name="c",
                           mounts=roles.mounts("unit", unit_id="u1"))
        self.assertNotIn("-i", args)

    def test_stdin_is_handed_to_the_runner(self) -> None:
        request = ContainerRequest(
            unit_id="u1", image="orchestra-demo:local", argv=["python", "-V"], stdin='{"a": 1}\n'
        )
        seen: dict = {}

        def runner(args: list[str], **kwargs: object) -> subprocess.CompletedProcess:
            seen.update(kwargs)
            return subprocess.CompletedProcess(args, 0, stdout="ok", stderr="")

        with tempfile.TemporaryDirectory() as tmp:
            execute(request, workspace=Path(tmp), store=Path(tmp) / "catalog.sqlite", runner=runner)
        self.assertEqual(seen["input"], '{"a": 1}\n')

    def test_oversized_stdin_is_refused(self) -> None:
        request = ContainerRequest(
            unit_id="u1", image="orchestra-demo:local", argv=["python"], stdin="x" * 64_001
        )
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(LaunchRefused):
            validate(request, workspace=Path(tmp), store=Path(tmp) / "catalog.sqlite")


class SessionRegistryTest(unittest.TestCase):
    def test_the_row_names_the_tool_and_the_request_count(self) -> None:
        from orchestra.registry import Registry

        with tempfile.TemporaryDirectory() as tmp:
            registry = Registry(Path(tmp) / "registry.sqlite", "r1")
            try:
                registry.record_mcp_call(
                    server="echo-local",
                    unit_id="u1",
                    exit_code=0,
                    duration_ms=5,
                    manifest_sha256="abc",
                    agent="worker:u1",
                    tool="echo",
                    requests=3,
                )
                row = registry.mcp_calls()[0]
            finally:
                registry.close()
            self.assertEqual(row["tool"], "echo")
            self.assertEqual(row["requests"], 3)


if __name__ == "__main__":
    unittest.main()
