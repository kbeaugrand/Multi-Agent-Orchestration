"""The internal registry: the package is pulled at approval, and only then (#260).

An MCP server that comes from npm is fetched into the internal registry at the moment a person
approves it - not at image build, not when a run starts. Everything after that is served from
inside, so a server nobody approved cannot be installed: it is not there.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from orchestra import mcp as mcpmod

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

    def get_json(self, answer: dict | Exception):
        def fetch(url: str, timeout_s: int):
            self.urls.append(url)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return fetch

    def test_an_approved_package_is_pulled_at_the_approved_version(self) -> None:
        record_path = mcpmod.install(
            manifest(),
            install_dir=self.install_dir,
            approved=True,
            approver="user",
            get_json=self.get_json(payload()),
        )
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["registry"]["version"], VERSION)
        self.assertEqual(record["registry"]["integrity"], "sha512-abc")
        # The scope is percent-encoded, which is how a registry resolves a scoped name.
        self.assertEqual(self.urls, [f"{mcpmod.DEFAULT_REGISTRY}/@modelcontextprotocol%2fserver-filesystem/{VERSION}"])

    def test_a_registry_that_answers_another_version_refuses_the_install(self) -> None:
        # An approval names a version. Serving another one is a different server than the
        # person chose, and it must not end up installed.
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.install(
                manifest(),
                install_dir=self.install_dir,
                approved=True,
                approver="user",
                get_json=self.get_json(payload(version="9.9.9")),
            )
        self.assertIn("answered version 9.9.9", str(caught.exception))
        self.assertFalse((self.install_dir / "filesystem-workspace.json").exists())

    def test_a_package_without_integrity_refuses_the_install(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.install(
                manifest(),
                install_dir=self.install_dir,
                approved=True,
                approver="user",
                get_json=self.get_json(payload(integrity="")),
            )
        self.assertIn("no integrity", str(caught.exception))

    def test_an_unreachable_registry_refuses_the_install(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.install(
                manifest(),
                install_dir=self.install_dir,
                approved=True,
                approver="user",
                get_json=self.get_json(mcpmod.McpError("the registry could not be reached")),
            )
        self.assertIn("could not be reached", str(caught.exception))
        self.assertFalse((self.install_dir / "filesystem-workspace.json").exists())

    def test_a_server_that_ships_in_the_image_is_not_fetched(self) -> None:
        record_path = mcpmod.install(
            manifest(name="echo-local", package="", command="python"),
            install_dir=self.install_dir,
            approved=True,
            approver="user",
            get_json=self.get_json(payload()),
        )
        self.assertEqual(self.urls, [])
        self.assertNotIn("registry", json.loads(record_path.read_text(encoding="utf-8")))

    def test_a_denied_install_never_reaches_the_registry(self) -> None:
        with self.assertRaises(mcpmod.McpError):
            mcpmod.install(
                manifest(),
                install_dir=self.install_dir,
                approved=False,
                approver="lead",
                require_approval=True,
                get_json=self.get_json(payload()),
            )
        self.assertEqual(self.urls, [])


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

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the stdlib name
                seen.append(self.path)
                body = json.dumps(payload()).encode()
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

    def test_it_asks_the_registry_for_the_version_and_reads_the_integrity(self) -> None:
        base = f"http://127.0.0.1:{self.server.server_port}"
        fetched = mcpmod.fetch_into_registry(manifest(), registry=base, timeout_s=5)
        self.assertEqual(fetched["version"], VERSION)
        self.assertEqual(fetched["integrity"], "sha512-abc")
        self.assertEqual(self.seen, [f"/@modelcontextprotocol%2fserver-filesystem/{VERSION}"])

    def test_a_registry_that_is_not_there_is_a_refusal_not_a_crash(self) -> None:
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.fetch_into_registry(manifest(), registry="http://127.0.0.1:1", timeout_s=1)
        self.assertIn("could not be reached", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
