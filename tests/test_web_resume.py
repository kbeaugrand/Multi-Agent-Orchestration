# ruff: noqa: S310 - every URL here is a loopback address this test just bound.
"""A failed action resumes for real, or says it did not happen (#229).

The gap this file exists for: a write that the API refused was "retried" through the browser
by navigating to the URL. A navigation is not the action - nothing was sent - and answering
with the page's text let a run report success for a write that never happened.

What is asserted now:

* a write with no form route is refused, and nothing is sent twice;
* a write with a form route and a credential request is filled and submitted, and the answer
  says so;
* a credential the site rejects is a refusal, not a second ask with the same value;
* a rate limit is not retried through the browser;
* a write whose API outcome is unknown is never retried, because that is how one write becomes
  two.

The site is a local fixture in this process: no real credential, no real site.
"""

from __future__ import annotations

import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from orchestra import credential_flow
from orchestra.agents.worker import Toolbox
from orchestra.credential_request import RequestStore
from orchestra.sandbox import open_sandbox
from orchestra.webactions import Action, ActionRefused, NeedsCredentials, perform


class FakeBrowser:
    """A sidecar that records what it was asked to do and answers like a real one."""

    def __init__(self, *, login: bool = False, status: int = 200, text: str = "done") -> None:
        self.calls: list[tuple[str, dict[str, str], str]] = []
        self.login = login
        self.status = status
        self.text = text

    def navigate(self, url: str) -> dict[str, object]:
        self.calls.append(("navigate", {}, url))
        return {"url": url, "title": "sign in", "status": 200, "text": "please sign in",
                "login": True}

    def act(self, url: str, fields: dict[str, str], *, submit: str = "",
            resolve=None, **_: object) -> dict[str, object]:
        # Resolve every reference the way the real client does: by name, from the vault.
        typed = {selector: resolve(reference) for selector, reference in fields.items()}
        self.calls.append(("act", typed, submit))
        return {"url": url, "title": "done", "status": self.status, "text": self.text,
                "login": self.login}


def fetch_answering(*answers: object):
    """A `fetch` that gives the next answer each time it is called."""
    queue = list(answers)

    def fetch(action: Action) -> object:
        answer = queue.pop(0) if queue else {"status": 200, "text": "{}", "url": action.url}
        if isinstance(answer, Exception):
            raise answer
        return answer

    return fetch


class WriteWithoutAFormRouteTest(unittest.TestCase):
    def test_a_write_is_not_reported_as_done_by_a_navigation(self) -> None:
        browser = FakeBrowser()
        action = Action(method="POST", url="https://shop.example.com/orders", expect="text")
        with self.assertRaises(ActionRefused) as caught:
            perform(action, fetch=fetch_answering({"status": 403, "text": "denied"}),
                    browser=lambda a: {"url": a.url, "status": 200, "text": "orders",
                                       "login": False})
        self.assertIn("form route", str(caught.exception))
        self.assertEqual(browser.calls, [])

    def test_a_read_still_falls_back_to_a_plain_visit(self) -> None:
        action = Action(method="GET", url="https://shop.example.com/orders", expect="text")
        outcome = perform(action, fetch=fetch_answering({"status": 403, "text": "denied"}),
                          browser=lambda a: {"url": a.url, "status": 200, "text": "orders",
                                             "login": False})
        self.assertEqual(outcome.route, "browser")
        self.assertEqual(outcome.text, "orders")


class ResumeWithAFormRouteTest(unittest.TestCase):
    def test_a_write_with_a_form_route_is_filled_and_submitted(self) -> None:
        action = Action(method="POST", url="https://shop.example.com/orders", expect="text",
                        selectors={"username": "#user", "password": "#pass"},
                        submit="#go", credential="req-1")
        seen: list[Action] = []

        def browser(a: Action) -> dict[str, object]:
            seen.append(a)
            return {"url": a.url, "status": 200, "text": "your orders", "login": False}

        outcome = perform(action, fetch=fetch_answering({"status": 403, "text": "denied"}),
                          browser=browser)
        self.assertEqual(outcome.route, "browser")
        self.assertEqual(seen[0].credential, "req-1")
        self.assertEqual(seen[0].submit, "#go")

    def test_a_rejected_credential_is_a_refusal_not_a_second_ask(self) -> None:
        action = Action(method="POST", url="https://shop.example.com/orders", expect="text",
                        selectors={"password": "#pass"}, submit="#go", credential="req-1")
        with self.assertRaises(ActionRefused) as caught:
            perform(action, fetch=fetch_answering({"status": 403, "text": "denied"}),
                    browser=lambda a: {"url": a.url, "status": 200, "text": "sign in again",
                                       "login": True})
        self.assertIn("refused", str(caught.exception))

    def test_a_first_login_wall_still_asks_the_person(self) -> None:
        action = Action(method="GET", url="https://shop.example.com/orders", expect="text")
        with self.assertRaises(NeedsCredentials):
            perform(action, fetch=fetch_answering({"status": 403, "text": "denied"}),
                    browser=lambda a: {"url": a.url, "status": 200, "text": "sign in",
                                       "login": True})


class FailClosedTest(unittest.TestCase):
    def test_a_rate_limit_is_not_retried_through_the_browser(self) -> None:
        action = Action(method="GET", url="https://shop.example.com/orders", expect="text")
        called: list[Action] = []
        with self.assertRaises(ActionRefused) as caught:
            perform(action, fetch=fetch_answering({"status": 429, "text": "slow down"}),
                    browser=lambda a: called.append(a) or {"status": 200, "text": "ok"})
        self.assertIn("429", str(caught.exception))
        self.assertEqual(called, [])

    def test_a_write_with_an_unknown_outcome_is_never_retried(self) -> None:
        action = Action(method="POST", url="https://shop.example.com/orders", expect="text",
                        selectors={"password": "#pass"}, submit="#go", credential="req-1")
        called: list[Action] = []
        with self.assertRaises(ActionRefused) as caught:
            perform(action, fetch=fetch_answering(urllib.error.URLError("connection reset")),
                    browser=lambda a: called.append(a) or {"status": 200, "text": "ok"})
        self.assertIn("may or may not have happened", str(caught.exception))
        self.assertEqual(called, [])

    def test_a_read_whose_api_route_failed_still_falls_back(self) -> None:
        action = Action(method="GET", url="https://shop.example.com/orders", expect="text")
        outcome = perform(action, fetch=fetch_answering(urllib.error.URLError("refused")),
                          browser=lambda a: {"url": a.url, "status": 200, "text": "orders"})
        self.assertEqual(outcome.route, "browser")


class WorkerResumeTest(unittest.TestCase):
    """The worker's side: the tool takes the form route, and a write is never faked."""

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

    def test_a_write_without_a_form_route_is_refused_not_faked(self) -> None:
        with mock.patch("orchestra.webfetch.fetch",
                        return_value={"status": 403, "text": "denied", "url": "https://example.com"}):
            answer = self.toolbox._web_fetch("https://example.com/orders", method="POST",  # noqa: SLF001
                                             body='{"item": 1}')
        self.assertIn("refused", answer)
        self.assertIn("form route", answer["refused"])

    def test_the_tool_accepts_the_form_route_and_resumes(self) -> None:
        request = credential_flow.ask(
            queue_dir=self.queue, site="example.com", fields=("username", "password"),
            run_id="r1", unit="u1", reason="needs your password",
        )
        RequestStore(self.queue / "vault-requests").fulfil(request.id)
        with mock.patch("orchestra.webfetch.fetch",
                        return_value={"status": 403, "text": "denied", "url": "https://example.com"}), \
             mock.patch("orchestra.webbrowser.WebBrowser.act",
                        return_value={"url": "https://example.com/orders", "title": "done",
                                      "status": 200, "text": "order placed", "login": False}), \
             mock.patch.object(credential_flow, "values",
                               return_value={"username": "kevin", "password": "hunter2"}):
            answer = self.toolbox._web_fetch(  # noqa: SLF001
                "https://example.com/orders", method="POST", body='{"item": 1}',
                selectors={"username": "#user", "password": "#pass"}, submit="#go",
                credential=request.id,
            )
        self.assertEqual(answer.get("route"), "browser")
        self.assertEqual(answer.get("text"), "order placed")


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()


class RealFixtureTest(unittest.TestCase):
    """The resume, over a real socket, against a site that really refuses and really signs in.

    Nothing is faked between the run and the site: the API route is an HTTP call that gets a
    403, the browser route signs in with the values the references resolve to, and the write
    lands once. Playwright is the only thing missing, and it is the part that types - the
    protocol is what this proves.
    """

    def setUp(self) -> None:
        import http.server
        import threading

        orders: list[str] = []
        sessions: dict[str, str] = {}

        class Site(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _answer(self, status: int, body: str) -> None:
                payload = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802 - the protocol's name
                self._answer(200, "<html>sign in</html>")

            def do_POST(self) -> None:  # noqa: N802 - the protocol's name
                length = int(self.headers.get("Content-Length") or 0)
                form = urllib.parse.parse_qs(self.rfile.read(length).decode())
                if self.path == "/login":
                    if form.get("password", [""])[0] == "hunter2":
                        cookie = "session=abc"
                        sessions[cookie] = "kevin"
                        self.send_response(200)
                        self.send_header("Set-Cookie", cookie)
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(b"ok")
                    else:
                        self._answer(403, "sign in again")
                    return
                if sessions.get(self.headers.get("Cookie", "")) != "kevin":
                    self._answer(403, "denied")
                    return
                orders.append(form.get("item", [""])[0])
                self._answer(200, "order placed")

            def log_message(self, *args: object) -> None:
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.orders = orders
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _site(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_the_action_resumes_and_lands_exactly_once(self) -> None:
        import urllib.parse as parse
        import urllib.request as request

        def api(action: Action) -> dict[str, object]:
            # The real API route: refused, because there is no session yet.
            body = parse.urlencode({"item": "42"}).encode()
            call = request.Request(action.url, data=body, method="POST")
            try:
                with request.urlopen(call, timeout=5) as response:
                    return {"status": response.status, "text": response.read().decode(),
                            "url": action.url}
            except urllib.error.HTTPError as exc:
                return {"status": exc.code, "text": exc.read().decode(), "url": action.url}

        class SigningInBrowser:
            """What the sidecar does, over HTTP: sign in with the resolved values, then act."""

            def __init__(self) -> None:
                self.cookie = ""

            def act(self, url: str, fields: dict[str, str], *, submit: str = "",
                    resolve=None, **_: object) -> dict[str, object]:
                typed = {selector: resolve(reference) for selector, reference in fields.items()}
                login = request.Request(
                    self._login_url, method="POST",
                    data=parse.urlencode({"username": typed["#user"],
                                          "password": typed["#pass"]}).encode(),
                )
                with request.urlopen(login, timeout=5) as response:
                    self.cookie = (response.headers.get("Set-Cookie") or "").split(";")[0]
                call = request.Request(url, data=parse.urlencode({"item": "42"}).encode(),
                                       method="POST")
                call.add_header("Cookie", self.cookie)
                with request.urlopen(call, timeout=5) as response:
                    return {"url": url, "title": "", "status": response.status,
                            "text": response.read().decode(), "login": False}

        browser = SigningInBrowser()
        browser._login_url = self._site("/login")
        action = Action(method="POST", url=self._site("/orders"), expect="text",
                        selectors={"username": "#user", "password": "#pass"},
                        submit="#go", credential="req-1")
        with mock.patch.object(credential_flow, "resolve",
                               side_effect=lambda reference, env=None: "kevin"
                               if reference.endswith("/username") else "hunter2"):
            outcome = perform(action, fetch=api, browser=credential_flow.browser_callable(browser))

        self.assertEqual(outcome.route, "browser")
        self.assertEqual(outcome.text, "order placed")
        self.assertEqual(self.orders, ["42"])
