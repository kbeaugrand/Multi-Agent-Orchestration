"""An action tries the API, then the browser, and stops at a login form (#229).

The decisions asserted here are the ones that keep a run honest: the browser is never started
for an action the API answered, the fallback happens once, a refusal says what each route said,
and a login form becomes a request for the person rather than a guess.
"""

from __future__ import annotations

import unittest
from dataclasses import dataclass
from typing import Any

from orchestra.webactions import (
    Action,
    ActionRefused,
    NeedsCredentials,
    Outcome,
    perform,
)


@dataclass
class StubPage:
    status: int
    text: str = ""


def fetch_returning(page: Any, calls: list[Any] | None = None):
    def fetch(action: Action) -> Any:
        if calls is not None:
            calls.append(action)
        if isinstance(page, Exception):
            raise page
        return page

    return fetch


def browser_returning(answer: Any, calls: list[Any] | None = None):
    def browser(action: Action) -> Any:
        if calls is not None:
            calls.append(action)
        if isinstance(answer, Exception):
            raise answer
        return answer

    return browser


class ApiRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.action = Action(method="POST", url="https://api.example.com/orders",
                             fields={"item": "42"}, expect="json")

    def test_a_good_api_answer_never_starts_a_browser(self) -> None:
        seen: list[Action] = []
        outcome = perform(self.action,
                          fetch=fetch_returning(StubPage(200, '{"ok": true}')),
                          browser=browser_returning({"status": 200}, seen))
        self.assertEqual(outcome.route, "api")
        self.assertEqual(seen, [])
        self.assertEqual(outcome.record()["api_reason"], "")

    def test_a_json_expectation_rejects_an_html_login_page(self) -> None:
        # A read, because a write now needs its form route before the browser may be used
        # (#229): the point here is what counts as an answer, not which method is sent.
        seen: list[Action] = []
        outcome = perform(
            Action(method="GET", url="https://api.example.com/orders", expect="json"),
            fetch=fetch_returning(StubPage(200, "<html>sign in</html>")),
            browser=browser_returning({"status": 200, "url": "https://api.example.com/orders",
                                       "text": "done"}, seen),
        )
        self.assertEqual(outcome.route, "browser")
        self.assertEqual(len(seen), 1)
        self.assertIn("not json", outcome.api_reason)

    def test_an_action_that_expects_any_text_is_answered_by_a_200(self) -> None:
        action = Action(method="GET", url="https://example.com/page", expect="text")
        outcome = perform(action, fetch=fetch_returning(StubPage(200, "hello")))
        self.assertEqual(outcome.route, "api")


class BrowserFallbackTest(unittest.TestCase):
    def setUp(self) -> None:
        self.action = Action(method="GET", url="https://shop.example.com/orders",
                             expect="text")

    def test_a_refused_api_call_falls_back_to_the_browser(self) -> None:
        outcome = perform(
            self.action,
            fetch=fetch_returning(StubPage(403, "denied")),
            browser=browser_returning({"status": 200, "url": "https://shop.example.com/orders",
                                       "text": "your orders"}),
        )
        self.assertEqual(outcome.route, "browser")
        self.assertEqual(outcome.text, "your orders")
        self.assertIn("403", outcome.api_reason)

    def test_an_api_that_cannot_even_be_called_still_falls_back(self) -> None:
        outcome = perform(
            self.action,
            fetch=fetch_returning(RuntimeError("host not on the allowlist")),
            browser=browser_returning({"status": 200, "url": "https://shop.example.com/orders",
                                       "text": "ok"}),
        )
        self.assertEqual(outcome.route, "browser")
        self.assertIn("allowlist", outcome.api_reason)

    def test_the_fallback_is_off_when_the_deployment_says_so(self) -> None:
        seen: list[Action] = []
        with self.assertRaises(ActionRefused):
            perform(self.action,
                    fetch=fetch_returning(StubPage(403, "denied")),
                    browser=browser_returning({"status": 200}, seen),
                    allow_browser=False)
        self.assertEqual(seen, [])

    def test_no_browser_available_is_a_named_refusal(self) -> None:
        with self.assertRaises(ActionRefused) as caught:
            perform(self.action, fetch=fetch_returning(StubPage(405, "no")))
        self.assertIn("no browser", str(caught.exception))

    def test_both_routes_refused_says_what_each_answered(self) -> None:
        with self.assertRaises(ActionRefused) as caught:
            perform(self.action,
                    fetch=fetch_returning(StubPage(403, "denied")),
                    browser=browser_returning({"status": 500, "url": "https://shop.example.com"}))
        message = str(caught.exception)
        self.assertIn("403", message)
        self.assertIn("500", message)


class LoginWallTest(unittest.TestCase):
    def setUp(self) -> None:
        self.action = Action(method="GET", url="https://shop.example.com/orders", expect="text")

    def test_a_login_form_becomes_a_request_for_the_person(self) -> None:
        with self.assertRaises(NeedsCredentials) as caught:
            perform(self.action,
                    fetch=fetch_returning(StubPage(403, "denied")),
                    browser=browser_returning({"status": 200, "login": True,
                                               "url": "https://shop.example.com/login"}))
        self.assertEqual(caught.exception.site, "shop.example.com")
        self.assertEqual(caught.exception.fields, ("username", "password"))

    def test_a_redirect_to_a_login_url_is_read_as_a_login_form(self) -> None:
        with self.assertRaises(NeedsCredentials):
            perform(self.action,
                    fetch=fetch_returning(StubPage(401, "denied")),
                    browser=browser_returning({"status": 200,
                                               "url": "https://shop.example.com/signin?next=/orders"}))


class ShapeTest(unittest.TestCase):
    def test_an_unknown_expectation_is_refused_at_construction(self) -> None:
        with self.assertRaises(ActionRefused):
            Action(method="GET", url="https://example.com", expect="xml")

    def test_a_non_http_url_is_refused(self) -> None:
        with self.assertRaises(ActionRefused):
            Action(method="GET", url="file:///etc/passwd")

    def test_the_record_carries_no_body(self) -> None:
        outcome = Outcome("browser", 200, "secret page body", "https://example.com",
                          api_reason="the API answered 403")
        record = outcome.record()
        self.assertNotIn("secret page body", str(record))
        self.assertEqual(record["route"], "browser")


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
