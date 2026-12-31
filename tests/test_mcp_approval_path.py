"""Who approves, and who only waits for the answer (#260).

The front-end that received the person's answer signs the publish request: the web console on a
click, `orchestra chat` on a `y`, `orchestra mcp install` when the operator runs it. Everything
else - the lead, a run, a worker - only ever reads the outcome, and can never write a request. This
file covers the two paths a terminal opens, and the refusal that protects the boundary when the key
is present.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra import cli, mcp
from orchestra.mcp import Manifest, McpError

KEY = "approval-path-" + "signing-key-for-the-test"


class FakePublisher:
    """The publisher, reduced to what the caller can observe: it answers every request it sees."""

    def __init__(self, requests: Path, outcomes: Path, *, published: bool = True, detail: str = "") -> None:
        self.requests = requests
        self.outcomes = outcomes
        self.published = published
        self.detail = detail
        self.seen: list[dict] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self) -> FakePublisher:
        self.requests.mkdir(parents=True, exist_ok=True)
        self.outcomes.mkdir(parents=True, exist_ok=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=5)

    def _serve(self) -> None:
        while not self._stop.is_set():
            for path in sorted(self.requests.glob("*.json")):
                if path.name.endswith(".tmp"):
                    continue
                try:
                    request = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if request.get("request_id") in {row.get("request_id") for row in self.seen}:
                    continue
                self.seen.append(request)
                mcp.record_publish_outcome(
                    str(request["request_id"]),
                    published=self.published,
                    detail=self.detail,
                    registry="http://registry:4873",
                    integrity="sha512-test",
                    directory=self.outcomes,
                )
            time.sleep(0.01)


def packaged(name: str = "filesystem-workspace") -> Manifest:
    return Manifest(
        name=name,
        version="0.1.0",
        description="Read files from a working directory.",
        transport="stdio",
        command="npx",
        args=["-y", "@modelcontextprotocol/server-filesystem", "/unit"],
        package="@modelcontextprotocol/server-filesystem",
    )


class InstallWaitsForTheSignedRequestTest(unittest.TestCase):
    """`install` correlates on an id; it does not invent an approval of its own."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.requests = self.root / "requests"
        self.outcomes = self.root / "outcomes"
        self.install_dir = self.root / "mcp"

    def test_it_waits_for_the_request_the_front_end_signed(self) -> None:
        manifest = packaged()
        details = {
            "server": manifest.name,
            "package": manifest.package,
            "version": manifest.version,
            "sha256": manifest.digest(),
            "request_id": "filesystem-workspace-request-1",
        }
        with FakePublisher(self.requests, self.outcomes) as publisher:
            signed = mcp.record_approval(details, key=KEY, directory=self.requests, agent="console")
            path = mcp.install(
                manifest,
                install_dir=self.install_dir,
                approved=True,
                approver="user",
                require_approval=False,
                outcomes=self.outcomes,
                request_id=signed,
            )
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["registry"]["request_id"], "filesystem-workspace-request-1")
        # One request, the signed one: the install added nothing of its own.
        self.assertEqual(len(publisher.seen), 1)
        self.assertTrue(mcp.verify_request(publisher.seen[0], KEY))

    def test_a_refusal_from_the_publisher_refuses_the_install(self) -> None:
        manifest = packaged()
        details = {"server": manifest.name, "package": manifest.package, "version": manifest.version}
        with FakePublisher(
            self.requests, self.outcomes, published=False, detail="not signed by the approval path"
        ) as publisher:
            signed = mcp.record_approval(details, key=KEY, directory=self.requests, agent="console")
            with self.assertRaises(McpError):
                mcp.install(
                    manifest,
                    install_dir=self.install_dir,
                    approved=True,
                    approver="user",
                    require_approval=False,
                    outcomes=self.outcomes,
                    request_id=signed,
                )
        self.assertEqual(publisher.seen[0]["request_id"], signed)
        self.assertEqual(mcp.installed(self.install_dir), [])

    def test_with_the_key_present_it_refuses_to_write_its_own_request(self) -> None:
        # A process holding the key and writing a request would be approving on its own behalf,
        # which is exactly what the boundary forbids.
        with mock.patch.dict(os.environ, {mcp.SIGNING_KEY_ENV: KEY}, clear=False), \
                self.assertRaises(McpError) as caught:
            mcp.install(
                packaged(),
                install_dir=self.install_dir,
                approved=True,
                approver="user",
                require_approval=False,
                outcomes=self.outcomes,
            )
        self.assertIn("front-end", str(caught.exception))
        self.assertEqual(mcp.installed(self.install_dir), [])

    def test_without_a_key_a_local_run_still_publishes_through_the_mailbox(self) -> None:
        # A deployment with no publisher key is a local run: nothing is signed, nothing is
        # verified, and the old behaviour is still what a person expects there.
        manifest = packaged()
        with mock.patch.dict(os.environ, {mcp.SIGNING_KEY_ENV: ""}, clear=False), \
                FakePublisher(self.requests, self.outcomes) as publisher:
            path = mcp.install(
                manifest,
                install_dir=self.install_dir,
                approved=True,
                approver="user",
                require_approval=False,
                requests=self.requests,
                outcomes=self.outcomes,
            )
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(len(publisher.seen), 1)
        self.assertEqual(record["registry"]["request_id"], publisher.seen[0]["request_id"])


class AdminInstallSignsItsOwnRequestTest(unittest.TestCase):
    """`orchestra mcp install`: the operator at the keyboard is the approval, so the command signs.

    It records in the system - the package goes into the internal registry through the publisher -
    instead of installing into a directory of its own that no run would ever see.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name)
        self.requests = self.workspace / "requests"
        self.outcomes = self.workspace / "outcomes"
        self.install_dir = self.workspace / "mcp"
        self.index = self.workspace / "index.json"
        manifest = packaged()
        self.index.write_text(json.dumps([manifest.as_dict()]), encoding="utf-8")
        self.env = {
            "ORCH_WORKSPACE": str(self.workspace),
            "ORCH_INPUTS": str(self.workspace / "inputs"),
            "ORCH_MCP_REQUESTS_KEY": KEY,
        }
        (self.workspace / "inputs").mkdir()

    def args(self) -> SimpleNamespace:
        return SimpleNamespace(
            action="install",
            name="filesystem-workspace",
            query="",
            unit="mcp",
            agent="user",
            tool="",
            arguments="{}",
            timeout=60,
            dir=str(self.install_dir),
            queue=str(self.workspace / "queue"),
            index=str(self.index),
        )

    def test_it_signs_its_own_request_and_records_the_install(self) -> None:
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=False), \
                FakePublisher(self.requests, self.outcomes) as publisher, \
                redirect_stdout(out):
            code = cli._cmd_mcp(self.args())
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("operator approval", out.getvalue())
        self.assertEqual(len(publisher.seen), 1)
        request = publisher.seen[0]
        self.assertEqual(request["package"], "@modelcontextprotocol/server-filesystem")
        self.assertEqual(request["agent"], "cli-admin")
        self.assertEqual(request["approved_by"], "user")
        self.assertTrue(mcp.verify_request(request, KEY))
        record = json.loads((self.install_dir / "filesystem-workspace.json").read_text(encoding="utf-8"))
        self.assertEqual(record["registry"]["request_id"], request["request_id"])
        self.assertEqual(record["approved_by"], "user")

    def test_without_a_key_it_refuses_instead_of_installing_unsigned(self) -> None:
        env = {**self.env, "ORCH_MCP_REQUESTS_KEY": ""}
        err = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cli._cmd_mcp(self.args())
        self.assertEqual(code, 1)
        self.assertIn(mcp.SIGNING_KEY_ENV, err.getvalue())
        self.assertEqual(mcp.installed(self.install_dir), [])

    def test_a_publisher_refusal_is_reported_and_nothing_is_recorded(self) -> None:
        err = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=False), \
                FakePublisher(self.requests, self.outcomes, published=False, detail="version mismatch") as publisher, \
                redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cli._cmd_mcp(self.args())
        self.assertEqual(code, 1)
        self.assertIn("refused", err.getvalue())
        self.assertEqual(len(publisher.seen), 1)
        self.assertEqual(mcp.installed(self.install_dir), [])
