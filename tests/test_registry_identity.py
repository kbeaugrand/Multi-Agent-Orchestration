"""The registry's one identity, and who holds it (#260).

The internal registry authenticates with htpasswd and keeps room for exactly one account. The
publisher owns it: the deployment's secret is the password, the first login registers the account,
and every later one logs in. A bare secret sent as a bearer token is what the registry answers with
a 401 - which is why the exchange exists at all.
"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from orchestra import mcp
from orchestra.entrypoints import mcp_publisher, registry_token


class RegistryTokenTest(unittest.TestCase):
    """Registering the publisher's account once, and storing the token (#260).

    Verdaccio 7 has no login: the registration endpoint answers 409 once the account exists, so the
    token is obtained once and kept. The registry refuses a second account, and only the account
    named `publisher` may publish.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.out = self.root / "publish-token"

    def main(self, register, *, secret: str = "the-secret") -> int:  # noqa: S107 - a test value
        with mock.patch.dict(os.environ, {"VERDACCIO_PUBLISH_TOKEN": secret}, clear=False), \
                mock.patch.object(registry_token, "_wait_for", lambda *a, **k: None), \
                mock.patch.object(registry_token, "_register", register), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            code = registry_token.main(["--registry", "http://registry:4873", "--out", str(self.out)])
        self.err = err.getvalue()
        return code

    def test_it_stores_the_token_the_registry_answered_with(self) -> None:
        self.assertEqual(self.main(lambda registry, secret: "a-jwt"), 0)
        self.assertEqual(self.out.read_text(encoding="utf-8"), "a-jwt")

    def test_an_existing_token_is_left_alone(self) -> None:
        self.out.write_text("already-there", encoding="utf-8")

        def register(*a, **k):
            raise AssertionError("it registered again")

        self.assertEqual(self.main(register), 0)
        self.assertEqual(self.out.read_text(encoding="utf-8"), "already-there")

    def test_an_account_with_no_stored_token_says_how_to_recover(self) -> None:
        def register(registry, secret):
            raise urllib.error.HTTPError(registry, 409, "Conflict", {}, None)

        self.assertEqual(self.main(register), 1)
        self.assertIn("Remove the 'publisher:' line", self.err)
        self.assertFalse(self.out.exists())

    def test_no_secret_leaves_the_registry_alone(self) -> None:
        # Not a failure: the registry starts, nobody can publish, and the publisher says why. A
        # container that refuses to start keeps the registry from starting too, which reads as a
        # broken stack rather than as a missing variable.
        self.assertEqual(self.main(lambda *a: "a-jwt", secret=""), 0)
        self.assertFalse(self.out.exists())
        self.assertIn("ORCH_REGISTRY_TOKEN is empty", self.err)


class PublisherCredentialTest(unittest.TestCase):
    def setUp(self) -> None:
        mcp_publisher._TOKEN = ""
        self.addCleanup(setattr, mcp_publisher, "_TOKEN", "")
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.token = self.root / "publish-token"

    def credential(self) -> str:
        with mock.patch.dict(
            os.environ, {mcp_publisher.TOKEN_FILE_ENV: str(self.token)}, clear=False
        ):
            return mcp_publisher.credential()

    def test_it_reads_the_stored_token_once(self) -> None:
        self.token.write_text("a-jwt\n", encoding="utf-8")
        self.assertEqual(self.credential(), "a-jwt")
        self.token.write_text("another", encoding="utf-8")
        self.assertEqual(self.credential(), "a-jwt")

    def test_no_token_file_is_a_refusal_that_names_the_init_container(self) -> None:
        with self.assertRaises(mcp.McpError) as caught:
            self.credential()
        self.assertIn("registry-token", str(caught.exception))
        # Nothing cached from a failed read: the next request tries again.
        self.assertEqual(mcp_publisher._TOKEN, "")

    def test_an_empty_token_file_is_a_refusal(self) -> None:
        self.token.write_text("   \n", encoding="utf-8")
        with self.assertRaises(mcp.McpError) as caught:
            self.credential()
        self.assertIn("empty", str(caught.exception))
