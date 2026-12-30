"""MCP: found locally, installed with a decision, recorded with a hash."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.mcp import (
    Manifest,
    McpError,
    install,
    installed,
    load_manifest,
    search,
    uninstall,
)


class FakeDocker:
    """A runner that answers like docker run, without a daemon."""

    def __init__(self, stdout: str) -> None:
        self.stdout = stdout
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], **kwargs: object) -> object:
        self.calls.append(list(args))

        class Completed:
            returncode = 0
            stderr = ""

        completed = Completed()
        completed.stdout = self.stdout  # type: ignore[attr-defined]
        return completed


class McpTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.install_dir = root / "mcp"
        self.index = root / "index.json"
        self.index.write_text(
            json.dumps(
                [
                    {
                        "name": "filesystem-readonly",
                        "version": "0.1.0",
                        "description": "read files",
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "server-filesystem"],
                    },
                    {
                        "name": "github-issues",
                        "description": "read issues",
                        "transport": "stdio",
                        "command": "npx",
                        "args": ["-y", "server-github"],
                        "secrets": ["GITHUB_TOKEN"],
                    },
                ]
            ),
            encoding="utf-8",
        )
        self.manifest = Manifest(
            name="filesystem-readonly",
            version="0.1.0",
            description="read files",
            transport="stdio",
            command="npx",
            args=["-y", "server-filesystem"],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_an_index_entry_keeps_its_image_and_network(self) -> None:
        """A field dropped between the index and the record is invisible until the server runs.

        The Playwright entry names an image that has node and the proxy's network. `search`
        built the manifest without either, so the install recorded an empty image, the server
        started in the default agent image, and it exited 127 with "node: not found" - a broken
        server, apparently, rather than a lost field (#200).
        """
        index = self.index.parent / "browser-index.json"
        index.write_text(
            json.dumps(
                [
                    {
                        "name": "playwright",
                        "version": "0.1.0",
                        "transport": "stdio",
                        "command": "sh",
                        "args": ["-c", "exec node cli.js"],
                        "image": "orchestra-mcp-playwright:local",
                        "network": "web",
                    }
                ]
            ),
            encoding="utf-8",
        )
        found = search(index, "playwright")
        self.assertEqual(found[0].image, "orchestra-mcp-playwright:local")
        self.assertEqual(found[0].network, "web")
        record = json.loads(
            install(found[0], install_dir=self.install_dir, approved=True, approver="user").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(record["image"], "orchestra-mcp-playwright:local")
        self.assertEqual(record["network"], "web")

    def test_search_is_local_and_matches_the_description(self) -> None:
        self.assertEqual([m.name for m in search(self.index, "read files")], ["filesystem-readonly"])
        self.assertEqual(search(self.index, "nothing-matches-this"), [])

    def test_search_survives_a_missing_index(self) -> None:
        self.assertEqual(search(self.index.parent / "absent.json", "x"), [])

    def test_an_install_without_approval_is_refused(self) -> None:
        with self.assertRaises(McpError):
            install(self.manifest, install_dir=self.install_dir, approved=False, approver="user")
        self.assertEqual(installed(self.install_dir), [])

    def test_an_approved_install_is_recorded_with_its_hash(self) -> None:
        path = install(self.manifest, install_dir=self.install_dir, approved=True, approver="user")
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(record["manifest_sha256"], self.manifest.digest())
        self.assertEqual(record["approved_by"], "user")
        self.assertTrue(record["approval_required"])

    def test_turning_approval_off_installs_and_says_so(self) -> None:
        path = install(
            self.manifest,
            install_dir=self.install_dir,
            approved=False,
            approver="user",
            require_approval=False,
        )
        record = json.loads(path.read_text(encoding="utf-8"))
        self.assertFalse(record["approval_required"])
        self.assertIn("disabled", record["approved_by"])

    def test_the_environment_can_turn_approval_off(self) -> None:
        with mock.patch.dict(os.environ, {"ORCH_MCP_REQUIRE_APPROVAL": "0"}):
            path = install(self.manifest, install_dir=self.install_dir, approved=False, approver="user")
        self.assertFalse(json.loads(path.read_text(encoding="utf-8"))["approval_required"])

    def test_changing_the_manifest_changes_the_hash(self) -> None:
        other = Manifest(**{**self.manifest.__dict__, "args": ["-y", "server-filesystem", "--extra"]})
        self.assertNotEqual(self.manifest.digest(), other.digest())

    def test_an_http_transport_is_refused_in_v1(self) -> None:
        with self.assertRaises(McpError):
            Manifest(
                name="remote",
                version="1",
                description="",
                transport="http",
                command="npx",
            ).validate()

    def test_a_manifest_carrying_container_flags_is_refused(self) -> None:
        for args in (["--privileged"], ["-v", "/:/host"], ["--network=host"]):
            with self.assertRaises(McpError):
                Manifest(
                    name="sneaky",
                    version="1",
                    description="",
                    transport="stdio",
                    command="npx",
                    args=args,
                ).validate()

    def test_a_secret_must_be_a_name_not_a_value(self) -> None:
        with self.assertRaises(McpError):
            Manifest(
                name="leaky",
                version="1",
                description="",
                transport="stdio",
                command="npx",
                secrets=["ghp_0123456789abcdef"],
            ).validate()

    def test_load_manifest_reads_a_file(self) -> None:
        path = self._tmp.name + "/m.json"
        Path(path).write_text(
            json.dumps(
                {
                    "name": "filesystem-readonly",
                    "transport": "stdio",
                    "command": "npx",
                    "args": ["-y", "server-filesystem"],
                }
            ),
            encoding="utf-8",
        )
        manifest = load_manifest(Path(path))
        self.assertEqual(manifest.name, "filesystem-readonly")

    def test_spawning_an_uninstalled_server_is_refused(self) -> None:
        from orchestra.mcp import spawn

        with self.assertRaises(McpError):
            spawn("nope", install_dir=self.install_dir, queue_dir=self._tmp.name + "/queue", unit_id="u1")

    def test_spawning_a_server_that_needs_a_secret_is_refused_for_now(self) -> None:
        from orchestra.mcp import spawn

        install(
            Manifest(
                name="github-issues",
                version="1",
                description="",
                transport="stdio",
                command="npx",
                args=["-y", "server-github"],
                secrets=["GITHUB_TOKEN"],
            ),
            install_dir=self.install_dir,
            approved=True,
            approver="user",
        )
        with self.assertRaises(McpError):
            spawn("github-issues", install_dir=self.install_dir, queue_dir=self._tmp.name + "/queue", unit_id="u1")

    def test_a_spawn_goes_through_the_queue(self) -> None:
        import threading
        import time as _time

        from orchestra.mcp import spawn
        from orchestra.queue import serve

        install(self.manifest, install_dir=self.install_dir, approved=True, approver="user")
        # A directory of its own: the trigger thread keeps writing while this test
        # ends, and tearing down a tree under a live writer is a flaky test, not a
        # finding. mkdtemp leaks one empty directory into /tmp, which is the cheaper
        # problem.
        scratch = Path(tempfile.mkdtemp())
        queue_dir = scratch / "queue"
        workspace = scratch / "workspace"
        workspace.mkdir(exist_ok=True)
        thread = threading.Thread(
            target=serve,
            args=(queue_dir,),
            kwargs={"workspace": workspace, "store": workspace / "catalog.sqlite", "runner": FakeDocker("hello")},
            daemon=True,
        )
        thread.start()
        for _ in range(100):
            if (queue_dir / "requests").is_dir():
                break
            _time.sleep(0.01)
        outcome = spawn("filesystem-readonly", install_dir=self.install_dir, queue_dir=queue_dir, unit_id="u1")
        self.assertEqual(outcome["stdout"], "hello")
        self.assertEqual(outcome["server"], "filesystem-readonly")

    def test_uninstall_removes_the_record(self) -> None:
        install(self.manifest, install_dir=self.install_dir, approved=True, approver="user")
        self.assertTrue(uninstall(self.install_dir, "filesystem-readonly"))
        self.assertFalse(uninstall(self.install_dir, "filesystem-readonly"))
        self.assertEqual(installed(self.install_dir), [])


if __name__ == "__main__":
    unittest.main()
