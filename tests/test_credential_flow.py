"""The glue a run uses to ask for a credential, and the fallback that leads to it (#229).

What is asserted: the request is written where the page service reads it, the model is handed
the link and never a value, a run reads the credential back from the vault by name, and a
worker's `web.fetch` tries the API first and only falls back when the API was refused.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra import credential_flow
from orchestra.agents.worker import Toolbox
from orchestra.credential_request import RequestStore
from orchestra.sandbox import open_sandbox


class RequestDirectoryFailureTest(unittest.TestCase):
    """A directory the run cannot write is a sentence, not a traceback (#344)."""

    def test_ask_reports_the_directory_it_cannot_write(self) -> None:
        import tempfile
        from pathlib import Path as _Path

        from orchestra.credential_flow import FlowError, ask

        with tempfile.TemporaryDirectory() as tmp:
            blocker = _Path(tmp) / "a-file"
            blocker.write_text("not a directory", encoding="utf-8")
            with self.assertRaises(FlowError) as caught:
                ask(
                    queue_dir=blocker / "queue",
                    site="gmail.com",
                    fields=("username", "password"),
                    run_id="run-1",
                    unit="lead",
                    reason="to read the mailbox",
                )
        message = str(caught.exception)
        self.assertIn("cannot be created", message)
        self.assertIn("ORCH_QUEUE_DIR", message)



class FlowTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.queue = self.root / "queue"
        self.queue.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_asking_writes_the_request_and_returns_a_clickable_link(self) -> None:
        request = credential_flow.ask(
            queue_dir=self.queue, site="shop.example.com", fields=("username", "password"),
            run_id="run-1", unit="synthese", reason="this site needs your password",
            env={"ORCH_VAULT_REQUEST_URL": "http://127.0.0.1:8099"},
        )
        self.assertTrue((self.queue / "vault-requests" / f"{request.id}.json").is_file())
        self.assertEqual(credential_flow.link(request, {"ORCH_VAULT_REQUEST_URL": "http://127.0.0.1:8099"}),
                         f"http://127.0.0.1:8099/r/{request.id}")

    def test_the_model_is_given_the_link_and_never_a_value(self) -> None:
        request = credential_flow.ask(
            queue_dir=self.queue, site="shop.example.com", fields=("password",),
            run_id="run-1", unit="synthese", reason="needs your password",
        )
        note = credential_flow.note_for_the_model(request, {"ORCH_VAULT_REQUEST_URL": "http://127.0.0.1:8099"})
        self.assertTrue(note["needs_credentials"])
        self.assertEqual(note["request_id"], request.id)
        self.assertIn("/r/", note["link"])
        self.assertNotIn("password=", str(note))

    def test_answered_follows_the_page(self) -> None:
        request = credential_flow.ask(
            queue_dir=self.queue, site="shop.example.com", fields=("password",),
            run_id="run-1", unit="u", reason="why",
        )
        self.assertFalse(credential_flow.answered(self.queue, request.id))
        RequestStore(self.queue / "vault-requests").fulfil(request.id)
        self.assertTrue(credential_flow.answered(self.queue, request.id))

    def test_a_deployment_with_no_queue_refuses_instead_of_hanging(self) -> None:
        with self.assertRaises(credential_flow.FlowError):
            credential_flow.ask(queue_dir="", site="x.example", fields=("password",),
                                run_id="r", unit="u", reason="why")

    def test_the_credential_is_read_from_the_vault_by_name(self) -> None:
        class Client:
            def __init__(self, config: object) -> None:
                pass

            def get_fields(self, name: str) -> dict[str, str]:
                assert name == "ORCH_CREDENTIAL_abc"
                return {"username": "kevin", "password": "hunter2", "site": "shop.example.com"}

        env = {"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": "t"}
        with mock.patch("orchestra.vault_client.OpenBaoClient", Client):
            self.assertEqual(credential_flow.values("abc", env)["password"], "hunter2")

    def test_a_reference_resolves_to_its_field_and_nothing_else(self) -> None:
        env = {"ORCH_VAULT_URL": "http://openbao:8200", "ORCH_VAULT_TOKEN": "t"}
        with mock.patch.object(credential_flow, "values", return_value={"password": "hunter2"}):
            self.assertEqual(
                credential_flow.resolve("secret://ORCH_CREDENTIAL_abc/password", env), "hunter2"
            )
            with self.assertRaises(credential_flow.FlowError):
                credential_flow.resolve("secret://ORCH_CREDENTIAL_abc/username", env)
            with self.assertRaises(credential_flow.FlowError):
                credential_flow.resolve("hunter2", env)


class WorkerFallbackTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1" / "artifacts").mkdir(parents=True)
        (root / "data").mkdir()
        self.queue = root / "queue"
        self.queue.mkdir()
        self.config = mock.Mock(mcp_dir="")
        self.config.web_allowed_hosts = "example.com"
        self.config.web_proxy = "webproxy:3128"
        self.config.web_endpoint = "browser:8000"
        self.config.queue_dir = str(self.queue)
        self.config.run_id = "r1"
        self.config.workspace = self.workspace
        self.toolbox = Toolbox(
            allowed=("web.fetch",),
            sandbox=open_sandbox(self.workspace, root / "data", 8 * 1024 * 1024),
            provider=mock.Mock(),
            unit_id="u1",
            config=self.config,
            run_dir="runs/r1",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_an_api_answer_is_returned_without_starting_a_browser(self) -> None:
        with mock.patch("orchestra.webfetch.fetch",
                        return_value={"status": 200, "text": '{"ok": true}', "url": "https://example.com"}):
            answer = self.toolbox._web_fetch("https://example.com/api")  # noqa: SLF001
        self.assertEqual(answer["route"], "api")
        self.assertEqual(answer["text"], '{"ok": true}')

    def test_a_refused_api_call_falls_back_to_the_browser(self) -> None:
        page = {"url": "https://example.com/api", "title": "orders", "status": 200,
                "text": "your orders", "login": False}
        with mock.patch("orchestra.webfetch.fetch",
                        return_value={"status": 403, "text": "denied", "url": "https://example.com"}), \
             mock.patch("orchestra.webbrowser.WebBrowser.navigate", return_value=page):
            answer = self.toolbox._web_fetch("https://example.com/api")  # noqa: SLF001
        self.assertEqual(answer["route"], "browser")
        self.assertEqual(answer["text"], "your orders")
        self.assertIn("403", answer["api_reason"])

    def test_a_login_wall_becomes_a_request_for_the_person(self) -> None:
        page = {"url": "https://example.com/login", "title": "sign in", "status": 200,
                "text": "please sign in", "login": True}
        with mock.patch("orchestra.webfetch.fetch",
                        return_value={"status": 403, "text": "denied", "url": "https://example.com"}), \
             mock.patch("orchestra.webbrowser.WebBrowser.navigate", return_value=page):
            answer = self.toolbox._web_fetch("https://example.com/api")  # noqa: SLF001
        self.assertTrue(answer["needs_credentials"])
        self.assertIn("/r/", answer["link"])
        request_id = answer["request_id"]
        self.assertTrue((self.queue / "vault-requests" / f"{request_id}.json").is_file())
        # The model was handed the ask, never a value.
        self.assertEqual(answer["fields"], ["username", "password"])
        self.assertNotIn("password=", str(answer))

    def test_the_fallback_can_be_turned_off(self) -> None:
        with mock.patch("orchestra.webfetch.fetch",
                        return_value={"status": 403, "text": "denied", "url": "https://example.com"}), \
             mock.patch.dict("os.environ", {"ORCH_WEB_FALLBACK": "off"}):
            answer = self.toolbox._web_fetch("https://example.com/api")  # noqa: SLF001
        self.assertIn("refused", answer)
        self.assertIn("fallback is off", answer["refused"])

    def test_a_trace_line_is_written_for_each_action(self) -> None:
        with mock.patch("orchestra.webfetch.fetch",
                        return_value={"status": 200, "text": "ok", "url": "https://example.com"}):
            self.toolbox._web_fetch("https://example.com/page", content_type="text/plain")  # noqa: SLF001
        steps = (self.workspace / "runs" / "r1" / "artifacts" / "web" / "steps.jsonl").read_text()
        self.assertIn("webactions", steps)
        self.assertIn("https://example.com/page", steps)


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
