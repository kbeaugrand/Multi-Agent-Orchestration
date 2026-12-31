"""The internal registry: the package is published into it at approval, and only then (#260).

An MCP server that comes from npm is fetched into the internal registry at the moment a person
approves it - not at image build, not when a run starts. Everything after that is served from
inside, so a server nobody approved cannot be installed: it is not there.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from orchestra import mcp as mcpmod

TOKEN = "registry-" + "token-for-the-test"  # not a real credential


def digest(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")

PACKAGE = "@modelcontextprotocol/server-filesystem"
VERSION = "2.6.0"


def manifest(**overrides: object) -> mcpmod.Manifest:
    fields: dict[str, object] = {
        "name": "filesystem-workspace",
        "version": VERSION,
        "description": "Read and write files for the task.",
        "transport": "stdio",
        "command": "mcp-server-filesystem",
        "args": ["/unit"],
        "package": PACKAGE,
    }
    fields.update(overrides)
    return mcpmod.Manifest(**fields)  # type: ignore[arg-type]


def payload(version: str = VERSION, integrity: str = "sha512-abc") -> dict:
    return {
        "name": PACKAGE,
        "version": version,
        "dist": {"integrity": integrity, "tarball": f"http://registry:4873/{PACKAGE}/-/{VERSION}.tgz"},
    }


class FetchIntoRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.install_dir = Path(self._tmp.name) / "mcp"
        self.urls: list[str] = []
        self.calls: list[list[str]] = []
        # The deployment's publish token, which is what lets an approval put a package in the
        # internal registry at all.
        patcher = mock.patch.dict(os.environ, {mcpmod.TOKEN_ENV: TOKEN}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def get_json(self, answer: dict | Exception):
        def fetch(url: str, timeout_s: int):
            self.urls.append(url)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return fetch

    def npm(self, returncode: int = 0, stderr: str = "", tarball: bytes = b"a tarball"):
        """A stand-in for npm that writes the tarball `npm pack` would have written."""
        calls: list[list[str]] = []

        def execute(argv, **kwargs):
            calls.append(list(argv))
            if argv[1] == "pack" and returncode == 0:
                where = Path(argv[argv.index("--pack-destination") + 1])
                (where / "server-filesystem-2.6.0.tgz").write_bytes(tarball)
            return type("Done", (), {"returncode": returncode, "stdout": "", "stderr": stderr})()

        self.calls = calls
        return execute

    def test_the_approved_version_is_fetched_from_outside_and_published_inside(self) -> None:
        record_path = mcpmod.install(
            manifest(),
            install_dir=self.install_dir,
            approved=True,
            approver="user",
            get_json=self.get_json(payload(integrity=digest(b"a tarball"))),
            run=self.npm(),
        )
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["registry"]["version"], VERSION)
        self.assertEqual(record["registry"]["registry"], mcpmod.DEFAULT_REGISTRY)
        # The metadata came from the upstream, at the approved version, with the scope encoded.
        self.assertEqual(self.urls, [f"{mcpmod.DEFAULT_UPSTREAM}/@modelcontextprotocol%2fserver-filesystem/{VERSION}"])
        self.assertEqual(self.calls[0][:3], ["npm", "pack", f"{PACKAGE}@{VERSION}"])
        self.assertEqual(self.calls[1][:2], ["npm", "publish"])
        self.assertTrue(self.calls[1][2].endswith(".tgz"))
        self.assertIn(mcpmod.DEFAULT_REGISTRY, self.calls[1])

    def test_the_tarball_must_match_the_integrity_the_upstream_reported(self) -> None:
        # A tarball that is not what the registry described never reaches a worker.
        expected = digest(b"a tarball")
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.publish_into_registry(
                manifest(), get_json=self.get_json(payload(integrity=expected)),
                run=self.npm(tarball=b"something else"), token=TOKEN,
            )
        self.assertIn("does not match its integrity", str(caught.exception))

    def test_publishing_needs_the_deployment_token(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.publish_into_registry(
                manifest(), get_json=self.get_json(payload()), run=self.npm(), token="",
            )
        self.assertIn(mcpmod.TOKEN_ENV, str(caught.exception))

    def test_an_upstream_that_answers_another_version_refuses_the_install(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.publish_into_registry(
                manifest(), get_json=self.get_json(payload(version="9.9.9")), run=self.npm(), token=TOKEN,
            )
        self.assertIn("answered version 9.9.9", str(caught.exception))

    def test_a_package_without_a_sha512_integrity_is_refused(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.publish_into_registry(
                manifest(), get_json=self.get_json(payload(integrity="")), run=self.npm(), token=TOKEN,
            )
        self.assertIn("sha512", str(caught.exception))

    def test_a_failed_fetch_refuses_the_install_and_leaves_nothing_behind(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.install(
                manifest(), install_dir=self.install_dir, approved=True, approver="user",
                get_json=self.get_json(payload(integrity=digest(b"a tarball"))),
                run=self.npm(returncode=1, stderr="404 Not Found"),
            )
        self.assertIn("404 Not Found", str(caught.exception))
        self.assertFalse((self.install_dir / "filesystem-workspace.json").exists())

    def test_a_failed_publish_refuses_the_install(self) -> None:
        calls: list[list[str]] = []

        def execute(argv, **kwargs):
            calls.append(list(argv))
            if argv[1] == "pack":
                where = Path(argv[argv.index("--pack-destination") + 1])
                (where / "server-filesystem-2.6.0.tgz").write_bytes(b"a tarball")
                return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            return type("Done", (), {"returncode": 1, "stdout": "", "stderr": "401 unauthorized"})()

        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.install(
                manifest(), install_dir=self.install_dir, approved=True, approver="user",
                get_json=self.get_json(payload(integrity=digest(b"a tarball"))), run=execute,
            )
        self.assertIn("401 unauthorized", str(caught.exception))

    def test_a_server_that_ships_in_the_image_is_not_fetched(self) -> None:
        record_path = mcpmod.install(
            manifest(name="echo-local", package="", command="python"),
            install_dir=self.install_dir,
            approved=True,
            approver="user",
            get_json=self.get_json(payload()),
            run=self.npm(),
        )
        self.assertEqual(self.urls, [])
        self.assertEqual(self.calls, [])
        self.assertNotIn("registry", json.loads(record_path.read_text(encoding="utf-8")))

    def test_a_denied_install_never_reaches_the_network(self) -> None:
        with self.assertRaises(mcpmod.McpError):
            mcpmod.install(
                manifest(), install_dir=self.install_dir, approved=False, approver="lead",
                require_approval=True, get_json=self.get_json(payload()), run=self.npm(),
            )
        self.assertEqual(self.urls, [])
        self.assertEqual(self.calls, [])


class RegistryUrlTest(unittest.TestCase):
    def test_it_defaults_to_the_registry_this_stack_ships(self) -> None:
        self.assertEqual(mcpmod.registry_url({}), mcpmod.DEFAULT_REGISTRY)

    def test_the_deployment_can_point_it_somewhere_else(self) -> None:
        self.assertEqual(mcpmod.registry_url({"ORCH_MCP_REGISTRY": "http://mirror:5000/"}), "http://mirror:5000")


class PackageNameTest(unittest.TestCase):
    def test_a_package_name_has_to_look_like_one(self) -> None:
        with self.assertRaises(mcpmod.McpError):
            manifest(package="not a package").validate()

    def test_a_scoped_name_is_accepted(self) -> None:
        manifest().validate()  # @modelcontextprotocol/server-filesystem

    def test_an_unscoped_name_is_accepted(self) -> None:
        manifest(package="some-server").validate()


class RealRegistryTest(unittest.TestCase):
    """The HTTP path itself, against a server that answers like a registry."""

    def setUp(self) -> None:
        self.seen: list[str] = []
        seen = self.seen
        tarball = b"a tarball"
        described = payload(integrity=digest(tarball))

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the stdlib name
                seen.append(self.path)
                body = json.dumps(described).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def test_it_asks_the_upstream_for_the_version_and_reads_the_integrity(self) -> None:
        base = f"http://127.0.0.1:{self.server.server_port}"
        calls: list[list[str]] = []

        def execute(argv, **kwargs):
            calls.append(list(argv))
            if argv[1] == "pack":
                where = Path(argv[argv.index("--pack-destination") + 1])
                (where / "pkg.tgz").write_bytes(b"a tarball")
            return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        with tempfile.TemporaryDirectory() as tmp:
            published = mcpmod.publish_into_registry(
                manifest(), upstream=base, registry="http://registry:4873", token=TOKEN,
                timeout_s=5, run=execute, workdir=Path(tmp),
            )
        self.assertEqual(published["version"], VERSION)
        self.assertEqual(published["integrity"], digest(b"a tarball"))
        self.assertEqual(self.seen, [f"/@modelcontextprotocol%2fserver-filesystem/{VERSION}"])
        # npm is told which registry to talk to, on both sides.
        self.assertIn(base, calls[0])
        self.assertIn("http://registry:4873", calls[1])

    def test_an_upstream_that_is_not_there_is_a_refusal_not_a_crash(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.publish_into_registry(
                manifest(), upstream="http://127.0.0.1:1", token=TOKEN, timeout_s=1,
                run=lambda *a, **k: None,
            )
        self.assertIn("could not be reached", str(caught.exception))


if __name__ == "__main__":
    unittest.main()


class MetadataDiscoveryTest(unittest.TestCase):
    """What the lead may read: the published versions and their integrity, never the bytes."""

    def setUp(self) -> None:
        self.urls: list[str] = []

    def registry(self, versions: dict | None = None, latest: str = VERSION):
        published = versions or {
            VERSION: {"version": VERSION, "dist": {"integrity": "sha512-abc"}},
            "2.5.0": {"version": "2.5.0", "dist": {"integrity": "sha512-old"}},
        }

        def fetch(url: str, timeout_s: int):
            self.urls.append(url)
            return {"name": PACKAGE, "dist-tags": {"latest": latest}, "versions": published}

        return fetch

    def test_it_reads_the_version_the_registry_publishes(self) -> None:
        found = mcpmod.metadata_from_upstream(PACKAGE, get_json=self.registry())
        self.assertEqual(found["version"], VERSION)  # the `latest` tag
        self.assertEqual(found["integrity"], "sha512-abc")
        self.assertIn("2.5.0", found["versions"])
        self.assertEqual(self.urls, [f"{mcpmod.DEFAULT_UPSTREAM}/@modelcontextprotocol%2fserver-filesystem"])

    def test_it_reads_a_named_version(self) -> None:
        found = mcpmod.metadata_from_upstream(PACKAGE, version="2.5.0", get_json=self.registry())
        self.assertEqual(found["version"], "2.5.0")
        self.assertEqual(found["integrity"], "sha512-old")

    def test_a_version_nobody_published_is_refused(self) -> None:
        # The proposal has to be something the registry actually holds, or a person is asked to
        # approve an artifact that does not exist.
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.metadata_from_upstream(PACKAGE, version="9.9.9", get_json=self.registry())
        self.assertIn("not published", str(caught.exception))

    def test_a_version_without_a_sha512_integrity_is_refused(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.metadata_from_upstream(
                PACKAGE, get_json=self.registry(versions={VERSION: {"version": VERSION, "dist": {}}}),
            )
        self.assertIn("sha512", str(caught.exception))

    def test_it_asks_for_no_tarball_at_all(self) -> None:
        # The metadata request is the whole point: the lead may read what exists, and may not
        # pull the package. A URL ending in a tarball here would be the bug this test exists for.
        mcpmod.metadata_from_upstream(PACKAGE, get_json=self.registry())
        for url in self.urls:
            with self.subTest(url=url):
                self.assertNotIn(".tgz", url)
                self.assertNotIn("/-/", url)

    def test_it_returns_no_bytes_to_hand_on(self) -> None:
        found = mcpmod.metadata_from_upstream(PACKAGE, get_json=self.registry())
        self.assertEqual(set(found), {"package", "version", "integrity", "versions", "source"})
