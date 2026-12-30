"""The vault client: what it reads, what it refuses, and what it never prints.

The shape tests use a stub opener, so they run everywhere. The tests at the end talk to
a real OpenBao when the environment configures one and skip cleanly when it does not.
"""

import io
import os
import unittest
import urllib.error
from unittest import mock

from orchestra.vault_client import (
    OpenBaoClient,
    OpenBaoVault,
    SecretMissing,
    VaultConfig,
    VaultError_,
    VaultUnavailable,
    config_from_env,
    open_vault,
)

CONFIGURED = bool(os.environ.get("ORCH_VAULT_URL", "").strip())
TOKEN = "test-root-token"  # noqa: S105 - a fixture, not a secret
ROOT = "root-token-value"  # noqa: S105 - a fixture, not a secret


class FakeResponse:
    def __init__(self, body: str):
        self._body = body

    def read(self):
        return self._body.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class StubOpener:
    """Answers a request from a fixed body, or raises the error it was given."""

    def __init__(self, body: str = "{}", error: Exception | None = None):
        self.body = body
        self.error = error
        self.requests: list[tuple[str, str, dict]] = []

    def __call__(self, request, timeout=None):
        self.requests.append((request.get_method(), request.full_url, dict(request.headers)))
        if self.error is not None:
            raise self.error
        return FakeResponse(self.body)


def client(opener, mount="secret"):
    return OpenBaoClient(VaultConfig(url="http://openbao:8200", token=TOKEN, mount=mount), opener=opener)


class ConfigTests(unittest.TestCase):
    def test_no_url_means_no_vault(self):
        self.assertIsNone(config_from_env({}))

    def test_a_url_without_a_token_is_refused_where_the_message_can_name_it(self):
        with self.assertRaises(VaultError_) as caught:
            config_from_env({"ORCH_VAULT_URL": "http://openbao:8200"})
        self.assertIn("ORCH_VAULT_TOKEN", str(caught.exception))

    def test_the_config_never_prints_its_token(self):
        config = config_from_env({"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": TOKEN})
        assert config is not None
        self.assertNotIn(TOKEN, repr(config))
        self.assertIn("<hidden>", repr(config))


class ReadTests(unittest.TestCase):
    def test_a_secret_comes_back_from_the_kv_shape(self):
        opener = StubOpener('{"data": {"data": {"value": "s3cr3t-value"}, "metadata": {}}}')
        self.assertEqual(client(opener).get("neo4j-password"), "s3cr3t-value")
        method, url, headers = opener.requests[0]
        self.assertEqual((method, url), ("GET", "http://openbao:8200/v1/secret/data/neo4j-password"))
        self.assertEqual(headers.get("X-vault-token"), TOKEN)

    def test_a_missing_name_is_an_error_that_names_the_secret(self):
        error = urllib.error.HTTPError("http://openbao:8200/v1/secret/data/x", 404, "not found", {}, io.BytesIO(b""))
        with self.assertRaises(SecretMissing) as caught:
            client(StubOpener(error=error)).get("neo4j-password")
        self.assertIn("neo4j-password", str(caught.exception))

    def test_an_unreachable_vault_is_named_not_a_traceback(self):
        error = urllib.error.URLError("Name or service not known")
        with self.assertRaises(VaultUnavailable) as caught:
            client(StubOpener(error=error)).get("neo4j-password")
        self.assertIn("did not answer", str(caught.exception))
        self.assertIn("http://openbao:8200", str(caught.exception))

    def test_an_answer_that_is_not_json_is_named(self):
        with self.assertRaises(VaultUnavailable):
            client(StubOpener("<html>502</html>")).get("neo4j-password")

    def test_no_error_message_carries_the_token(self):
        for error in (
            urllib.error.URLError("boom"),
            urllib.error.HTTPError("http://openbao:8200", 500, "server error", {}, io.BytesIO(b"")),
        ):
            with self.assertRaises(VaultError_) as caught:
                client(StubOpener(error=error)).get("neo4j-password")
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_names_lists_names_and_never_values(self):
        opener = StubOpener('{"data": {"keys": ["b", "a"]}}')
        self.assertEqual(client(opener).names(), ["a", "b"])
        method, url, _ = opener.requests[0]
        self.assertEqual((method, url), ("LIST", "http://openbao:8200/v1/secret/metadata"))

    def test_writing_sends_the_value_in_the_body(self):
        opener = StubOpener("{}")
        client(opener).put("neo4j-password", "s3cr3t-value")
        method, url, _ = opener.requests[0]
        self.assertEqual((method, url), ("POST", "http://openbao:8200/v1/secret/data/neo4j-password"))


class FallbackTests(unittest.TestCase):
    def test_a_name_the_service_does_not_hold_falls_back_to_the_file(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from orchestra.vault import Vault

        with TemporaryDirectory() as folder:
            path = Path(folder) / "secrets.env"
            path.write_text("ORCH_NEO4J_PASSWORD=from-the-file # local fallback\n", encoding="utf-8")
            error = urllib.error.HTTPError("http://openbao:8200", 404, "not found", {}, io.BytesIO(b""))
            vault = OpenBaoVault(client(StubOpener(error=error)), Vault(path))
            self.assertEqual(vault.get("ORCH_NEO4J_PASSWORD"), "from-the-file")
            self.assertEqual(vault.read, ["ORCH_NEO4J_PASSWORD"])

    def test_a_missing_name_still_raises_when_neither_holds_it(self):
        error = urllib.error.HTTPError("http://openbao:8200", 404, "not found", {}, io.BytesIO(b""))
        with self.assertRaises(SecretMissing):
            OpenBaoVault(client(StubOpener(error=error))).get("nothing-here")

    def test_open_vault_without_configuration_returns_the_file_vault(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as folder:
            path = Path(folder) / "secrets.env"
            path.write_text("A=1\n", encoding="utf-8")
            vault = open_vault({}, path)
            self.assertEqual(vault.get("A"), "1")
            self.assertIsNone(open_vault({}, None))


class UnreachableVaultTests(unittest.TestCase):
    def test_an_unreachable_vault_falls_back_to_the_environment_and_says_so(self):
        import io
        from contextlib import redirect_stderr

        from orchestra.neo4j_store import client_from_env

        err = io.StringIO()
        env = {
            "ORCH_NEO4J_URL": "http://neo4j:7474",
            "ORCH_NEO4J_PASSWORD": "from-the-environment",
            # A name that cannot resolve, the same failure the offline container has.
            "ORCH_VAULT_URL": "http://openbao.invalid:8200",
            "ORCH_VAULT_TOKEN": TOKEN,
        }
        with redirect_stderr(err):
            client = client_from_env(env)
        assert client is not None
        self.assertEqual(client.config.password, "from-the-environment")
        self.assertIn("vault: could not read ORCH_NEO4J_PASSWORD", err.getvalue())
        self.assertNotIn(TOKEN, err.getvalue())

    def test_a_vault_that_answers_with_the_name_is_the_one_used(self):
        import io
        import json
        import threading
        from contextlib import redirect_stderr
        from http.server import BaseHTTPRequestHandler, HTTPServer

        from orchestra.neo4j_store import client_from_env

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802 - the base class names it
                body = json.dumps({"data": {"data": {"value": "from-the-vault"}}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return None

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            err = io.StringIO()
            with redirect_stderr(err):
                client = client_from_env(
                    {
                        "ORCH_NEO4J_URL": "http://neo4j:7474",
                        "ORCH_NEO4J_PASSWORD": "from-the-environment",
                        "ORCH_VAULT_URL": f"http://127.0.0.1:{server.server_port}",
                        "ORCH_VAULT_TOKEN": TOKEN,
                    }
                )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert client is not None
        self.assertEqual(client.config.password, "from-the-vault")
        self.assertEqual(err.getvalue(), "")


class RedactionTests(unittest.TestCase):
    def test_a_value_the_vault_handed_out_is_redacted_in_any_sink(self):
        opener = StubOpener('{"data": {"data": {"value": "s3cr3t-value"}}}')
        vault = OpenBaoVault(client(opener))
        value = vault.get("neo4j-password")
        self.assertEqual(vault.redact(f"connecting with {value}"), "connecting with secret://neo4j-password")
        self.assertEqual(vault.first_leak(f"connecting with {value}"), "neo4j-password")

    def test_a_value_nobody_fetched_is_not_known_and_not_redacted(self):
        vault = OpenBaoVault(client(StubOpener("{}")))
        self.assertIsNone(vault.first_leak("s3cr3t-value"))

    def test_a_short_value_is_left_alone_because_redacting_it_would_break_the_text(self):
        opener = StubOpener('{"data": {"data": {"value": "abc"}}}')
        vault = OpenBaoVault(client(opener))
        vault.get("tiny")
        self.assertEqual(vault.redact("abc and abc"), "abc and abc")


class NoLiteralTokenTests(unittest.TestCase):
    def test_compose_never_carries_a_literal_token(self):
        from pathlib import Path

        compose = Path(__file__).resolve().parent.parent / "compose.yaml"
        text = compose.read_text(encoding="utf-8")
        self.assertNotIn("ci-vault-token", text)
        # Every reference to the token is an interpolation, so compose refuses to start
        # without it instead of falling back to a value in the file.
        # The page that writes the vault (#229) carries its own token, write-only on one
        # prefix, so a second name is expected here. What the guard is about does not change:
        # every one of them is an interpolation, and a literal is a failure.
        allowed = ("${ORCH_VAULT_TOKEN", "${ORCH_VAULT_REQUEST_TOKEN")
        for line in text.splitlines():
            if "ORCH_VAULT_TOKEN" in line or "BAO_DEV_ROOT_TOKEN_ID" in line:
                self.assertTrue(
                    any(marker in line for marker in allowed),
                    f"compose carries a token that is not an interpolation: {line.strip()}",
                )


class SealedTests(unittest.TestCase):
    """The vault on file storage starts sealed, and the stack has to say so."""

    def test_a_sealed_answer_is_read_from_the_status_code(self):
        import io as _io

        error = urllib.error.HTTPError("http://openbao:8200/v1/sys/health", 503, "sealed",
                                       {}, _io.BytesIO(b'{"sealed": true}'))
        self.assertTrue(client(StubOpener(error=error)).sealed())

    def test_an_unsealed_answer_is_not_sealed(self):
        opener = StubOpener('{"sealed": false, "initialized": true}')
        self.assertFalse(client(opener).sealed())

    def test_a_vault_that_does_not_answer_is_not_reported_as_sealed(self):
        store = StubOpener(error=urllib.error.URLError("Name or service not known"))
        self.assertFalse(client(store).sealed())

    def test_the_health_probe_needs_no_token(self):
        opener = StubOpener('{"sealed": false}')
        client(opener).sealed()
        self.assertNotIn("X-vault-token", opener.requests[0][2])

    def test_chat_start_says_the_vault_is_sealed(self):
        import io as _io
        from contextlib import redirect_stderr
        from unittest import mock

        from orchestra.cli import _report_vault_state

        err = _io.StringIO()
        saved = {key: os.environ.get(key) for key in ("ORCH_VAULT_URL", "ORCH_VAULT_TOKEN")}
        os.environ.update({"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": TOKEN})
        try:
            with redirect_stderr(err), mock.patch(
                "orchestra.vault_client.OpenBaoClient.sealed", return_value=True
            ):
                _report_vault_state()
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertIn("the vault is sealed", err.getvalue())
        self.assertIn("bao operator unseal", err.getvalue())
        self.assertNotIn(TOKEN, err.getvalue())

    def test_chat_start_is_quiet_when_the_vault_is_unsealed(self):
        import io as _io
        from contextlib import redirect_stderr
        from unittest import mock

        from orchestra.cli import _report_vault_state

        err = _io.StringIO()
        saved = {key: os.environ.get(key) for key in ("ORCH_VAULT_URL", "ORCH_VAULT_TOKEN")}
        os.environ.update({"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": TOKEN})
        try:
            with redirect_stderr(err), mock.patch(
                "orchestra.vault_client.OpenBaoClient.sealed", return_value=False
            ):
                _report_vault_state()
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        self.assertEqual(err.getvalue(), "")


class WindowsSeedTests(unittest.TestCase):
    """Seeding must work on Windows: no pipe required, and no CRLF in the value."""

    def run_put(self, argv, stdin_text, env):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock

        from orchestra.cli import main

        calls = []

        class Recorder:
            def __init__(self, config):
                self.config = config

            def put(self, name, value):
                calls.append((name, value))

        out, err = io.StringIO(), io.StringIO()
        saved = {key: os.environ.get(key) for key in
                 ("ORCH_VAULT_URL", "ORCH_VAULT_TOKEN", "ORCH_NEO4J_PASSWORD")}
        # Start from nothing: the CI workflow sets ORCH_NEO4J_PASSWORD for compose, and a
        # test that means "the variable is missing" has to be able to make it missing.
        for key in saved:
            os.environ.pop(key, None)
        os.environ.update(env)
        try:
            with redirect_stdout(out), redirect_stderr(err), mock.patch(
                "orchestra.vault_client.OpenBaoClient", Recorder
            ), mock.patch("sys.stdin", io.StringIO(stdin_text)):
                code = main(["vault", "put", *argv])
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return code, out.getvalue(), err.getvalue(), calls

    def test_a_crlf_pipe_stores_the_value_without_the_carriage_return(self):
        code, out, err, calls = self.run_put(
            ["ORCH_NEO4J_PASSWORD"], "s3cr3t-value\r\n",
            {"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": TOKEN},
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, [("ORCH_NEO4J_PASSWORD", "s3cr3t-value")])
        self.assertNotIn("s3cr3t-value", out + err)

    def test_from_env_reads_the_named_variable_and_prints_only_the_name(self):
        code, out, err, calls = self.run_put(
            ["ORCH_NEO4J_PASSWORD", "--from-env"], "",
            {"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": TOKEN,
             "ORCH_NEO4J_PASSWORD": "  s3cr3t-value \r\n"},
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls, [("ORCH_NEO4J_PASSWORD", "s3cr3t-value")])
        self.assertEqual(out.strip(), "stored ORCH_NEO4J_PASSWORD")
        self.assertNotIn("s3cr3t-value", out + err)

    def test_from_env_without_the_variable_says_which_one_is_missing(self):
        code, out, err, calls = self.run_put(
            ["ORCH_NEO4J_PASSWORD", "--from-env"], "",
            {"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": TOKEN},
        )
        self.assertEqual(code, 2)
        self.assertIn("ORCH_NEO4J_PASSWORD", err)
        self.assertEqual(calls, [])


class SetupTests(unittest.TestCase):
    """Setup registers the token that is already in .env, with the policy, once."""

    def run_setup(self, env):
        import io
        import tempfile
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock

        from orchestra.cli import main

        calls = []

        class Recorder:
            def __init__(self, config):
                self.config = config

            def write_policy(self, name, rules, token=""):
                calls.append(("policy", name, token, rules))

            def create_token(self, token_id, policies, token="", display_name="orchestra"):
                calls.append(("token", token_id, policies, token))
                return token_id

        with tempfile.TemporaryDirectory() as folder:
            policy = os.path.join(folder, "policy.hcl")
            with open(policy, "w", encoding="utf-8") as handle:
                handle.write('path "secret/data/ORCH_*" {\n  capabilities = ["create", "update", "read"]\n}\n')
            saved = {key: os.environ.get(key) for key in
                     ("ORCH_VAULT_URL", "ORCH_VAULT_TOKEN", "ORCH_VAULT_ROOT_TOKEN", "ORCH_VAULT_POLICY")}
            for key in saved:
                os.environ.pop(key, None)
            os.environ.update({**env, "ORCH_VAULT_POLICY": policy})
            out, err = io.StringIO(), io.StringIO()
            try:
                with redirect_stdout(out), redirect_stderr(err), mock.patch(
                    "orchestra.vault_client.OpenBaoClient", Recorder
                ):
                    code = main(["vault", "setup"])
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
        return code, out.getvalue(), err.getvalue(), calls

    def test_without_a_root_token_it_says_which_variable_to_set(self):
        code, out, err, calls = self.run_setup(
            {"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": TOKEN}
        )
        self.assertEqual(code, 2)
        self.assertIn("ORCH_VAULT_ROOT_TOKEN", err)
        self.assertEqual(calls, [])
        self.assertNotIn(TOKEN, out + err)

    def test_it_writes_the_policy_then_registers_the_token_from_env(self):
        code, out, err, calls = self.run_setup(
            {"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": "the-token-in-env",
             "ORCH_VAULT_ROOT_TOKEN": ROOT},
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(calls[0][0], "policy")
        self.assertEqual(calls[0][2], ROOT)
        self.assertEqual(calls[1][0], "token")
        self.assertEqual(calls[1][1], "the-token-in-env")   # the value from .env, not a new one
        self.assertEqual(calls[1][2], ["orchestra"])
        self.assertEqual(calls[1][3], ROOT)
        # Neither the root token nor the app token is printed.
        self.assertNotIn(ROOT, out + err)
        self.assertNotIn("the-token-in-env", out + err)

    def test_the_client_registers_a_chosen_token_value(self):
        opener = StubOpener("{}")
        client(opener).create_token("the-chosen-token", ["orchestra"], token=ROOT)
        method, url, headers = opener.requests[0]
        self.assertEqual((method, url), ("POST", "http://openbao:8200/v1/auth/token/create"))
        self.assertEqual(headers.get("X-vault-token"), "root-token-value")

    def test_the_policy_write_uses_the_root_token_and_the_acl_path(self):
        opener = StubOpener("{}")
        client(opener).write_policy("orchestra", 'path "x" {}', token=ROOT)
        method, url, headers = opener.requests[0]
        self.assertEqual((method, url), ("PUT", "http://openbao:8200/v1/sys/policies/acl/orchestra"))
        self.assertEqual(headers.get("X-vault-token"), "root-token-value")


class PutCommandTests(unittest.TestCase):
    """`orchestra vault put` reads from stdin and never puts the value in argv."""

    def run_put(self, name, stdin_text, env):
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from orchestra.cli import main

        out, err = io.StringIO(), io.StringIO()
        saved = {key: os.environ.get(key) for key in ("ORCH_VAULT_URL", "ORCH_VAULT_TOKEN")}
        os.environ.update(env)
        try:
            with redirect_stdout(out), redirect_stderr(err), mock.patch(
                "sys.stdin", io.StringIO(stdin_text)
            ):
                code = main(["vault", "put", name])
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        return code, out.getvalue(), err.getvalue()

    def test_the_value_is_never_accepted_as_an_argument(self):
        import io
        from contextlib import redirect_stderr

        from orchestra.cli import main

        err = io.StringIO()
        # The argument is refused by name, before any vault is touched, and argparse
        # never gets to echo the value back in its own error message.
        with redirect_stderr(err):
            code = main(["vault", "put", "neo4j-password", "--value", "s3cr3t-value"])
        self.assertEqual(code, 2)
        self.assertIn("never as an argument", err.getvalue())
        self.assertNotIn("s3cr3t-value", err.getvalue())

    def test_an_empty_value_is_refused(self):
        code, out, err = self.run_put("neo4j-password", "\n", {"ORCH_VAULT_URL": "http://127.0.0.1:1",
                                                              "ORCH_VAULT_TOKEN": TOKEN})
        self.assertEqual(code, 2)
        self.assertIn("empty value", err)
        self.assertEqual(out, "")

    def test_an_unconfigured_vault_says_what_to_set(self):
        code, out, err = self.run_put("neo4j-password", "s3cr3t-value\n", {"ORCH_VAULT_URL": ""})
        self.assertEqual(code, 2)
        self.assertIn("ORCH_VAULT_URL", err)
        self.assertNotIn("s3cr3t-value", out + err)

    def test_an_unreachable_vault_exits_non_zero_without_a_traceback(self):
        code, out, err = self.run_put(
            "neo4j-password", "s3cr3t-value\n",
            {"ORCH_VAULT_URL": "http://127.0.0.1:1", "ORCH_VAULT_TOKEN": TOKEN},
        )
        self.assertEqual(code, 1)
        self.assertIn("vault:", err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("s3cr3t-value", out + err)


@unittest.skipUnless(CONFIGURED, "no OpenBao configured (ORCH_VAULT_URL / ORCH_VAULT_TOKEN)")
class RealVaultTests(unittest.TestCase):
    def setUp(self):
        config = config_from_env(dict(os.environ))
        assert config is not None
        self.client = OpenBaoClient(config)

    def test_a_secret_written_by_name_can_be_read_back_by_name(self):
        self.client.put("ORCH_TEST_VALUE", "s3cr3t-value")
        self.assertEqual(self.client.get("ORCH_TEST_VALUE"), "s3cr3t-value")

    def test_the_written_name_appears_in_the_list(self):
        self.client.put("ORCH_TEST_LISTED", "s3cr3t-value")
        self.assertIn("ORCH_TEST_LISTED", self.client.names())

    def test_a_name_nobody_wrote_is_a_missing_secret(self):
        with self.assertRaises(SecretMissing):
            self.client.get("ORCH_TEST_ABSENT")


if __name__ == "__main__":
    unittest.main()
