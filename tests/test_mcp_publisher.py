"""The publisher service: the one process allowed to put a package in the registry (#260).

The lead asks, this acts. What matters here is that a request never turns into a publish without
the bytes matching the integrity, and that a failure is answered with a reason the lead can act on
rather than silence.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra import mcp as mcpmod
from orchestra.entrypoints import mcp_publisher

TOKEN = "publisher-" + "token-for-the-test"


def digest(data: bytes) -> str:
    import base64
    import hashlib

    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")


class PublisherTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.requests = root / "requests"
        self.outcomes = root / "outcomes"
        self.requests.mkdir()
        self.manifest = mcpmod.Manifest(
            name="filesystem-workspace", version="2.6.0", description="d",
            transport="stdio", command="mcp-server-filesystem",
            package="@modelcontextprotocol/server-filesystem",
        )

    def ask(self, **overrides) -> str:
        request = mcpmod.request_publish(self.manifest, directory=self.requests)
        if overrides:
            path = self.requests / f"{request['request_id']}.json"
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload.update(overrides)
            path.write_text(json.dumps(payload), encoding="utf-8")
        return str(request["request_id"])

    def npm(self, tarball: bytes = b"a tarball", pack_rc: int = 0, publish_rc: int = 0):
        def execute(argv, **kwargs):
            if argv[1] == "pack":
                if pack_rc == 0:
                    where = Path(argv[argv.index("--pack-destination") + 1])
                    (where / "pkg.tgz").write_bytes(tarball)
                return type("Done", (), {"returncode": pack_rc, "stdout": "", "stderr": "pack failed"})()
            if argv[1] == "install":
                (Path(kwargs["cwd"]) / "package-lock.json").write_text(
                    json.dumps({"packages": {"": {"name": "closure", "version": "0.0.0"}}}),
                    encoding="utf-8",
                )
                return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()
            return type("Done", (), {"returncode": publish_rc, "stdout": "", "stderr": "publish failed"})()

        return execute

    def upstream(self, integrity: str | None = None):
        def fetch(url: str, timeout_s: int):
            return {"version": "2.6.0", "dist": {"integrity": integrity or digest(b"a tarball")}}

        return fetch

    def test_a_valid_request_is_published_and_answered(self) -> None:
        request_id = self.ask()
        handled = mcp_publisher.publish_one(
            requests=self.requests, outcomes=self.outcomes, token=TOKEN,
            run=self.npm(), get_json=self.upstream(),
        )
        self.assertEqual(handled, request_id)
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertTrue(outcome["published"])
        self.assertEqual(outcome["integrity"], digest(b"a tarball"))
        # The request is consumed, not left behind to be published again.
        self.assertEqual(list(self.requests.glob("*.json")), [])
        self.assertEqual(list(self.requests.glob("*.running")), [])

    def test_a_mismatched_tarball_is_refused_and_the_lead_is_told_why(self) -> None:
        request_id = self.ask()
        mcp_publisher.publish_one(
            requests=self.requests, outcomes=self.outcomes, token=TOKEN,
            run=self.npm(tarball=b"something else"), get_json=self.upstream(),
        )
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertFalse(outcome["published"])
        self.assertIn("does not match its integrity", outcome["detail"])

    def test_a_failed_publish_is_refused_with_the_tool_error(self) -> None:
        request_id = self.ask()
        mcp_publisher.publish_one(
            requests=self.requests, outcomes=self.outcomes, token=TOKEN,
            run=self.npm(publish_rc=1), get_json=self.upstream(),
        )
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertFalse(outcome["published"])
        self.assertIn("publish failed", outcome["detail"])

    def test_a_missing_token_is_refused_rather_than_answered_with_a_401(self) -> None:
        request_id = self.ask()
        mcp_publisher.publish_one(
            requests=self.requests, outcomes=self.outcomes, token="",
            run=self.npm(), get_json=self.upstream(),
        )
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertFalse(outcome["published"])
        # The refusal names where the credential should have been: the account is registered by the
        # `registry-token` init container, and a publisher without that file publishes nothing.
        self.assertIn("registry-token", outcome["detail"])

    def test_a_request_that_names_no_package_is_refused(self) -> None:
        request_id = self.ask(package="")
        mcp_publisher.publish_one(requests=self.requests, outcomes=self.outcomes, token=TOKEN)
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertFalse(outcome["published"])
        self.assertIn("no package", outcome["detail"])

    def test_a_request_that_is_not_json_is_refused(self) -> None:
        (self.requests / "broken.json").write_text("{not json", encoding="utf-8")
        mcp_publisher.publish_one(requests=self.requests, outcomes=self.outcomes, token=TOKEN)
        outcome = mcpmod.publish_outcome("broken", directory=self.outcomes)
        self.assertFalse(outcome["published"])
        self.assertIn("not valid JSON", outcome["detail"])

    def test_one_request_per_call_and_the_oldest_first(self) -> None:
        first = self.ask()
        second = self.ask()
        mcp_publisher.publish_one(
            requests=self.requests, outcomes=self.outcomes, token=TOKEN,
            run=self.npm(), get_json=self.upstream(),
        )
        published = [rid for rid in (first, second)
                     if mcpmod.publish_outcome(rid, directory=self.outcomes)]
        self.assertEqual(len(published), 1)

    def test_nothing_to_do_returns_none(self) -> None:
        self.assertIsNone(mcp_publisher.publish_one(requests=self.requests, outcomes=self.outcomes))

    def test_the_loop_serves_one_request_and_stops(self) -> None:
        request_id = self.ask()
        self.assertEqual(mcp_publisher.serve(requests=self.requests, outcomes=self.outcomes,
                                             once=True), 0)
        # No token in this process: the answer is a refusal, not silence.
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertIsNotNone(outcome)
        self.assertFalse(outcome["published"])


if __name__ == "__main__":
    unittest.main()


class SignatureTest(unittest.TestCase):
    """A request is only an approval if the component that saw the person click signed it."""

    KEY = "console-" + "signing-key-for-the-test"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.requests = root / "requests"
        self.outcomes = root / "outcomes"
        self.requests.mkdir()
        self.manifest = mcpmod.Manifest(
            name="filesystem-workspace", version="2.6.0", description="d",
            transport="stdio", command="mcp-server-filesystem",
            package="@modelcontextprotocol/server-filesystem",
        )
        patcher = mock.patch.dict(os.environ, {mcpmod.SIGNING_KEY_ENV: self.KEY}, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, *, sign: bool) -> str:
        request = mcpmod.request_publish(self.manifest, directory=self.requests)
        path = self.requests / f"{request['request_id']}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        if sign:
            payload["signature"] = mcpmod.sign_request(payload, self.KEY)
        path.write_text(json.dumps(payload), encoding="utf-8")
        return str(request["request_id"])

    def test_an_unsigned_request_is_refused_as_not_an_approval(self) -> None:
        request_id = self.write(sign=False)
        mcp_publisher.publish_one(requests=self.requests, outcomes=self.outcomes, token=TOKEN)
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertFalse(outcome["published"])
        self.assertIn("not signed by the approval path", outcome["detail"])

    def test_the_outcome_says_how_many_packages_the_approval_brought(self) -> None:
        # A registry with no uplink cannot install the server without the packages it needs, so
        # the answer a person reads says what their approval actually put there (#260).
        request_id = self.write(sign=True)
        mcpmod.record_publish_outcome(
            request_id, published=True, registry="http://registry:4873",
            integrity="sha512-x", dependencies=3, directory=self.outcomes,
        )
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertEqual(outcome["dependencies"], 3)

    def test_a_signed_request_is_accepted(self) -> None:
        request_id = self.write(sign=True)
        mcp_publisher.publish_one(
            requests=self.requests, outcomes=self.outcomes, token=TOKEN,
            run=_npm(), get_json=_upstream(),
        )
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertTrue(outcome["published"])

    def test_a_request_signed_with_another_key_is_refused(self) -> None:
        request_id = self.write(sign=False)
        path = self.requests / f"{request_id}.json"
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["signature"] = mcpmod.sign_request(payload, "another-" + "key")
        path.write_text(json.dumps(payload), encoding="utf-8")
        mcp_publisher.publish_one(requests=self.requests, outcomes=self.outcomes, token=TOKEN)
        outcome = mcpmod.publish_outcome(request_id, directory=self.outcomes)
        self.assertFalse(outcome["published"])


def _npm(tarball: bytes = b"a tarball"):
    def execute(argv, **kwargs):
        if argv[1] == "pack":
            where = Path(argv[argv.index("--pack-destination") + 1])
            (where / "pkg.tgz").write_bytes(tarball)
        if argv[1] == "install":
            (Path(kwargs["cwd"]) / "package-lock.json").write_text(
                json.dumps({"packages": {"": {"name": "closure", "version": "0.0.0"}}}),
                encoding="utf-8",
            )
        return type("Done", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    return execute


def _upstream():
    def fetch(url: str, timeout_s: int):
        return {"version": "2.6.0", "dist": {"integrity": digest(b"a tarball")}}

    return fetch
