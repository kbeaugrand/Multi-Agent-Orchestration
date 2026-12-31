"""The registry's one identity, and who holds it (#260).

The internal registry authenticates with htpasswd and keeps room for exactly one account. The
publisher owns it: the deployment's secret is the password, the first login registers the account,
and every later one logs in. A bare secret sent as a bearer token is what the registry answers with
a 401 - which is why the exchange exists at all.
"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from orchestra import mcp
from orchestra.entrypoints import mcp_publisher


class LoginTest(unittest.TestCase):
    def test_it_exchanges_the_secret_for_a_token(self) -> None:
        seen: list[tuple[str, dict, int]] = []

        def put(url, body, timeout_s):
            seen.append((url, dict(body), timeout_s))
            return {"token": "a-jwt"}

        token = mcp.registry_login("http://registry:4873", "the-secret", timeout_s=7, put_json=put)
        self.assertEqual(token, "a-jwt")
        url, body, timeout = seen[0]
        self.assertEqual(url, f"http://registry:4873/-/user/org.couchdb.user:{mcp.REGISTRY_USER}")
        self.assertEqual(body, {"name": mcp.REGISTRY_USER, "password": "the-secret"})
        self.assertEqual(timeout, 7)

    def test_an_answer_without_a_token_is_a_refusal_that_says_why(self) -> None:
        with self.assertRaises(mcp.McpError) as caught:
            mcp.registry_login("http://registry:4873", "s", put_json=lambda *a: {"error": "nope"})
        # The second cause is the one an operator meets: someone else registered first.
        self.assertIn("one account already belongs", str(caught.exception))

    def test_no_secret_is_a_refusal(self) -> None:
        with self.assertRaises(mcp.McpError) as caught:
            mcp.registry_login("http://registry:4873", "", put_json=lambda *a: {})
        self.assertIn(mcp.TOKEN_ENV, str(caught.exception))


class PublisherCredentialTest(unittest.TestCase):
    def setUp(self) -> None:
        mcp_publisher._TOKEN = ""
        self.addCleanup(setattr, mcp_publisher, "_TOKEN", "")

    def test_it_logs_in_once_and_reuses_the_token(self) -> None:
        calls: list[tuple[str, str]] = []

        def login(registry, secret):
            calls.append((registry, secret))
            return "a-jwt"

        with mock.patch.dict(os.environ, {mcp.TOKEN_ENV: "the-secret"}, clear=False), \
                mock.patch.object(mcp_publisher.mcpmod, "registry_login", login):
            self.assertEqual(mcp_publisher.credential(), "a-jwt")
            self.assertEqual(mcp_publisher.credential(), "a-jwt")
        self.assertEqual(calls, [("http://registry:4873", "the-secret")])

    def test_a_registry_that_refuses_is_a_refusal_not_a_token(self) -> None:
        def login(registry, secret):
            raise mcp.McpError("the registry answered 401")

        with mock.patch.dict(os.environ, {mcp.TOKEN_ENV: "the-secret"}, clear=False), \
                mock.patch.object(mcp_publisher.mcpmod, "registry_login", login), \
                self.assertRaises(mcp.McpError):
            mcp_publisher.credential()
        # Nothing cached from a failed login: the next request tries again.
        self.assertEqual(mcp_publisher._TOKEN, "")
