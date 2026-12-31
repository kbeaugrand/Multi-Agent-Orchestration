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
import time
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

    def test_the_install_asks_the_publisher_and_records_its_answer(self) -> None:
        # The lead asks; the publisher acts. What lands in the record is what the publisher said
        # it did, not what the lead hoped (#260).
        outcomes = Path(self._tmp.name) / "outcomes"
        requests = Path(self._tmp.name) / "requests"
        result: dict = {}

        def lead() -> None:
            try:
                result["path"] = mcpmod.install(
                    manifest(), install_dir=self.install_dir, approved=True, approver="user",
                    requests=requests, outcomes=outcomes, publish_timeout_s=5,
                )
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc

        thread = threading.Thread(target=lead, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not list(requests.glob("*.json")):
            time.sleep(0.01)
        written = json.loads(next(iter(requests.glob("*.json"))).read_text(encoding="utf-8"))
        mcpmod.record_publish_outcome(
            written["request_id"], published=True, registry=mcpmod.DEFAULT_REGISTRY,
            integrity="sha512-abc", directory=outcomes,
        )
        thread.join(5)
        self.assertNotIn("error", result)
        record = json.loads(Path(result["path"]).read_text(encoding="utf-8"))
        self.assertEqual(record["registry"]["integrity"], "sha512-abc")
        self.assertEqual(record["registry"]["version"], VERSION)
        self.assertEqual(written["package"], PACKAGE)
        self.assertEqual(written["version"], VERSION)
        self.assertEqual(written["approved_by"], "user")
        self.assertNotIn("token", json.dumps(written).lower())

    def test_a_refusal_from_the_publisher_refuses_the_install(self) -> None:
        outcomes = Path(self._tmp.name) / "outcomes"
        requests = Path(self._tmp.name) / "requests"
        result: dict = {}

        def lead() -> None:
            try:
                result["path"] = mcpmod.install(
                    manifest(), install_dir=self.install_dir, approved=True, approver="user",
                    requests=requests, outcomes=outcomes, publish_timeout_s=5,
                )
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc

        thread = threading.Thread(target=lead, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not list(requests.glob("*.json")):
            time.sleep(0.01)
        written = json.loads(next(iter(requests.glob("*.json"))).read_text(encoding="utf-8"))
        mcpmod.record_publish_outcome(
            written["request_id"], published=False,
            detail="the tarball does not match its integrity", directory=outcomes,
        )
        thread.join(5)
        self.assertIn("does not match its integrity", str(result.get("error")))
        self.assertFalse((self.install_dir / "filesystem-workspace.json").exists())

    def test_silence_from_the_publisher_refuses_the_install(self) -> None:
        # Nobody answered: nothing was published, so nothing is installed. A timeout that
        # installed anyway would be the exact failure this design removes.
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.install(
                manifest(), install_dir=self.install_dir, approved=True, approver="user",
                requests=Path(self._tmp.name) / "requests",
                outcomes=Path(self._tmp.name) / "outcomes",
                publish_timeout_s=0.2,
            )
        self.assertIn("did not answer", str(caught.exception))
        self.assertFalse((self.install_dir / "filesystem-workspace.json").exists())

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


class NpmErrorTextTest(unittest.TestCase):
    """A failure says what npm said went wrong, not what it packed (#260)."""

    def test_the_tarball_listing_is_not_the_error(self) -> None:
        stderr = (
            "npm notice 📦  @hono/node-server@2.2.0\n"
            "npm notice Tarball Contents\n"
            "npm notice 1.1kB LICENSE\n"
            "npm error code E403\n"
            "npm error 403 Forbidden - PUT http://registry:4873/@hono%2fnode-server\n"
            "npm error 403 you are not allowed to publish this package\n"
        )
        text = mcpmod._npm_error(stderr)
        self.assertNotIn("Tarball Contents", text)
        self.assertIn("E403", text)
        self.assertIn("not allowed to publish", text)

    def test_a_failure_with_no_error_lines_still_says_something(self) -> None:
        self.assertIn("npm notice 1.1kB", mcpmod._npm_error("npm notice 1.1kB LICENSE"))


class DependencyClosureTest(unittest.TestCase):
    """The registry has no uplink, so an approval has to bring the dependencies too (#260)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.where = Path(self._tmp.name) / "publish"
        self.published: list[str] = []

    def run_npm(self, lock: dict | None, *, pack_rc: int = 0, pack_bytes: dict | None = None):
        published = self.published
        tarballs = pack_bytes or {}
        packed: dict[str, str] = {}

        def execute(argv, **kwargs):
            if argv[1] == "pack":
                if pack_rc != 0:
                    return type("Done", (), {"returncode": pack_rc, "stdout": "", "stderr": "no such version"})()
                target = argv[2]
                where = Path(argv[argv.index("--pack-destination") + 1])
                path = where / f"{target.replace('/', '-').replace('@', '')}.tgz"
                path.write_bytes(tarballs.get(target, b"a tarball"))
                packed[str(path)] = target
                return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            if argv[1] == "install":
                if lock is not None:
                    (Path(kwargs["cwd"]) / "package-lock.json").write_text(
                        json.dumps({"packages": lock}), encoding="utf-8"
                    )
                return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            published.append(packed.get(argv[2], argv[2]))
            return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        return execute

    def upstream(self, integrities: dict[str, str]):
        def fetch(url: str, timeout_s: int):
            name = url.rsplit("/", 2)[-2].replace("%2f", "/")
            version = url.rsplit("/", 1)[-1]
            return {"name": name, "version": version, "dist": {"integrity": integrities[name]}}

        return fetch

    def test_a_dependency_the_package_needs_is_published_with_it(self) -> None:
        root = digest(b"a tarball")
        lock = {
            "": {"name": "closure", "version": "0.0.0"},
            # The lockfile names the package itself: it is published once, as the approval, and
            # is not a dependency of itself.
            f"node_modules/{PACKAGE}": {"version": VERSION, "integrity": root},
            "node_modules/zod": {"version": "4.2.0", "integrity": root},
            # A second copy of the same version further down: published once, not twice.
            "node_modules/mcp/node_modules/zod": {"version": "4.2.0", "integrity": root},
            "node_modules/link": {"link": True, "resolved": "./local"},
        }
        published = mcpmod.publish_into_registry(
            manifest(), upstream="http://registry:4873", registry="http://registry:4873",
            token=TOKEN, timeout_s=5,
            get_json=self.upstream({PACKAGE: root, "zod": root}),
            run=self.run_npm(lock), workdir=self.where,
        )
        self.assertEqual(published["dependencies"], 1)
        self.assertEqual(self.published, [f"{PACKAGE}@{VERSION}", "zod@4.2.0"])

    def test_a_dependency_that_is_not_the_bytes_it_claims_is_refused(self) -> None:
        root = digest(b"a tarball")
        lock = {"node_modules/zod": {"version": "4.2.0", "integrity": digest(b"something else")}}
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.publish_into_registry(
                manifest(), upstream="http://registry:4873", registry="http://registry:4873",
                token=TOKEN, timeout_s=5,
                get_json=self.upstream({PACKAGE: root, "zod": digest(b"something else")}),
                run=self.run_npm(lock, pack_bytes={"zod@4.2.0": b"tampered"}),
                workdir=self.where,
            )
        self.assertIn("does not match its integrity", str(caught.exception))
        self.assertEqual(self.published, [f"{PACKAGE}@{VERSION}"])

    def test_a_closure_that_cannot_be_resolved_stops_the_approval(self) -> None:
        root = digest(b"a tarball")
        with self.assertRaises(mcpmod.McpError) as caught:
            mcpmod.publish_into_registry(
                manifest(), upstream="http://registry:4873", registry="http://registry:4873",
                token=TOKEN, timeout_s=5,
                get_json=self.upstream({PACKAGE: root}), run=self.run_npm(None),
                workdir=self.where,
            )
        self.assertIn("no usable lockfile", str(caught.exception))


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
                # A name of its own per package: the closure publishes more than one.
                (where / f"{argv[2].replace('/', '-').replace('@', '')}.tgz").write_bytes(b"a tarball")
            if argv[1] == "install":
                # npm resolves the closure into a lockfile; here it says the server needs one
                # package, so the publish has to bring it too.
                (Path(kwargs["cwd"]) / "package-lock.json").write_text(
                    json.dumps(
                        {
                            "packages": {
                                "": {"name": "closure", "version": "0.0.0"},
                                "node_modules/zod": {
                                    "version": "4.2.0",
                                    "integrity": digest(b"a tarball"),
                                },
                            }
                        }
                    ),
                    encoding="utf-8",
                )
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
        # And it publishes the tarball as it is: a package that asks for provenance in its own
        # publishConfig would otherwise make npm refuse outside a CI provider (#260).
        self.assertIn("--no-provenance", calls[1])
        # The closure is resolved against the public registry, named on the command line: an
        # image whose environment points npm at the internal one must not be asked what the
        # package needs, because the answer is "not here" (#260).
        install = [call for call in calls if call[1] == "install"][0]
        self.assertIn(base, install)
        self.assertIn("--userconfig", install)
        # And the closure travels with it: the registry has no uplink, so a package whose
        # dependencies were not published is one no worker can install.
        self.assertEqual(published["dependencies"], 1)
        self.assertIn("zod", " ".join(" ".join(call) for call in calls))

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


class PublishMailboxTest(unittest.TestCase):
    """The request and the outcome: what the lead may write, and what it may read (#260)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.requests = Path(self._tmp.name) / "requests"
        self.outcomes = Path(self._tmp.name) / "outcomes"

    def test_the_request_carries_what_the_lead_read_and_who_approved(self) -> None:
        request = mcpmod.request_publish(
            manifest(), directory=self.requests, run_id="r1", approved_by="user",
        )
        written = json.loads((self.requests / f"{request['request_id']}.json").read_text(encoding="utf-8"))
        self.assertEqual(written["package"], PACKAGE)
        self.assertEqual(written["version"], VERSION)
        self.assertEqual(written["run"], "r1")
        self.assertEqual(written["approved_by"], "user")
        self.assertEqual(written["manifest_sha256"], manifest().digest())

    def test_a_server_with_no_package_has_nothing_to_publish(self) -> None:
        with self.assertRaises(mcpmod.McpError):
            mcpmod.request_publish(manifest(package=""), directory=self.requests)

    def test_an_outcome_is_none_until_the_publisher_decides(self) -> None:
        request = mcpmod.request_publish(manifest(), directory=self.requests)
        self.assertIsNone(mcpmod.publish_outcome(request["request_id"], directory=self.outcomes))

    def test_a_published_outcome_is_read_back(self) -> None:
        request = mcpmod.request_publish(manifest(), directory=self.requests)
        mcpmod.record_publish_outcome(
            request["request_id"], published=True, registry="http://registry:4873",
            integrity="sha512-abc", directory=self.outcomes,
        )
        outcome = mcpmod.await_publish(request["request_id"], directory=self.outcomes, timeout_s=1)
        self.assertEqual(outcome["integrity"], "sha512-abc")

    def test_the_publisher_refuses_a_request_whose_integrity_does_not_match(self) -> None:
        # What the publisher does with a request: fetch, compare, publish or refuse. The lead
        # cannot get past this by claiming a hash.
        request = mcpmod.request_publish(manifest(), directory=self.requests)
        with self.assertRaises(mcpmod.McpError):
            mcpmod.publish_into_registry(
                manifest(), get_json=lambda url, timeout_s: {
                    "version": VERSION, "dist": {"integrity": digest(b"the real tarball")},
                },
                run=self._npm(tarball=b"something else"), token=TOKEN,
            )
        self.assertIsNone(mcpmod.publish_outcome(request["request_id"], directory=self.outcomes))

    def _npm(self, tarball: bytes = b"a tarball"):
        def execute(argv, **kwargs):
            if argv[1] == "pack":
                where = Path(argv[argv.index("--pack-destination") + 1])
                (where / "pkg.tgz").write_bytes(tarball)
            return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        return execute


class RequestSignatureTest(unittest.TestCase):
    """A signature is what tells the publisher a person approved, not a lead deciding alone (#260)."""

    KEY = "console-" + "signing-key-for-the-test"

    def request(self) -> dict:
        return {
            "request_id": "r-1",
            "server": "filesystem-workspace",
            "package": PACKAGE,
            "version": VERSION,
            "manifest_sha256": "abc",
            "approved_by": "user",
        }

    def test_a_signed_request_verifies(self) -> None:
        payload = self.request()
        payload["signature"] = mcpmod.sign_request(payload, self.KEY)
        self.assertTrue(mcpmod.verify_request(payload, self.KEY))

    def test_a_request_without_a_signature_does_not(self) -> None:
        self.assertFalse(mcpmod.verify_request(self.request(), self.KEY))

    def test_editing_a_signed_field_breaks_the_signature(self) -> None:
        # The whole point: a lead cannot take a signed approval for one package and change it.
        payload = self.request()
        payload["signature"] = mcpmod.sign_request(payload, self.KEY)
        payload["version"] = "9.9.9"
        self.assertFalse(mcpmod.verify_request(payload, self.KEY))

    def test_another_key_does_not_verify(self) -> None:
        payload = self.request()
        payload["signature"] = mcpmod.sign_request(payload, self.KEY)
        self.assertFalse(mcpmod.verify_request(payload, "another-" + "key"))

    def test_an_empty_key_cannot_sign_or_verify(self) -> None:
        with self.assertRaises(mcpmod.McpError):
            mcpmod.sign_request(self.request(), "")
        payload = self.request()
        payload["signature"] = "anything"
        self.assertFalse(mcpmod.verify_request(payload, ""))
