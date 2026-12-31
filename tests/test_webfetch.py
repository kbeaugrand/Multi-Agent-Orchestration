"""Fetching a page from a unit, and only through the allowlisted proxy (#200).

The tool's whole job is to refuse well: no proxy means no route, an empty allowlist means no web,
a host outside the list is refused before anything is dialled, and a page that comes back is
capped and says so. What a real HTTP exchange does is tested against a local server in the CI
step that runs a unit in a container; here the refusals and the wiring are the subject.
"""

from __future__ import annotations

import io
import unittest
import urllib.error
from unittest import mock

from orchestra import webfetch
from orchestra.agents.worker import Toolbox
from orchestra.contracts import KNOWN_TOOLS, TOOL_DOCS
from orchestra.webfetch import FetchRefused, fetch


class RefusalTest(unittest.TestCase):
    def test_the_tool_is_known_and_documented(self) -> None:
        self.assertIn("web.fetch", KNOWN_TOOLS)
        self.assertIn("allowlisted proxy", TOOL_DOCS["web.fetch"])

    def test_no_proxy_means_no_route(self) -> None:
        with self.assertRaises(FetchRefused) as raised:
            fetch("https://example.com/", allowlist="example.com", proxy="")
        self.assertIn("never directly", str(raised.exception))

    def test_an_empty_allowlist_refuses_everything(self) -> None:
        with self.assertRaises(FetchRefused) as raised:
            fetch("https://example.com/", allowlist="", proxy="proxy:3128")
        self.assertIn("empty allowlist", str(raised.exception))

    def test_a_host_outside_the_allowlist_is_refused_before_dialling(self) -> None:
        with (
            mock.patch.object(webfetch.urllib.request, "build_opener") as opener,
            self.assertRaises(FetchRefused) as raised,
        ):
            fetch("https://evil.example/", allowlist="example.com", proxy="proxy:3128")
        self.assertIn("not in ORCH_WEB_ALLOWED_HOSTS", str(raised.exception))
        self.assertFalse(opener.called, "nothing may be dialled for a refused host")

    def test_a_contract_can_narrow_but_not_widen(self) -> None:
        with (
            mock.patch.object(webfetch.urllib.request, "build_opener") as opener,
            self.assertRaises(FetchRefused) as raised,
        ):
            fetch(
                "https://docs.example.com/",
                allowlist=".example.com",
                proxy="proxy:3128",
                hosts="example.com",
            )
        self.assertIn("the contract does not grant this host", str(raised.exception))
        self.assertFalse(opener.called)

    def test_a_url_carrying_credentials_is_refused(self) -> None:
        with self.assertRaises(FetchRefused) as raised:
            fetch("https://user:secret@example.com/", allowlist="example.com", proxy="proxy:3128")
        self.assertIn("credentials", str(raised.exception))

    def test_a_method_outside_the_list_is_refused(self) -> None:
        with self.assertRaises(FetchRefused) as raised:
            fetch("https://example.com/", allowlist="example.com", proxy="proxy:3128", method="TRACE")
        self.assertIn("not a method this tool sends", str(raised.exception))

    def test_a_get_carrying_a_body_is_refused(self) -> None:
        with self.assertRaises(FetchRefused) as raised:
            fetch("https://example.com/", allowlist="example.com", proxy="proxy:3128", body='{"a": 1}')
        self.assertIn("does not take a body", str(raised.exception))

    def test_an_oversized_body_is_refused(self) -> None:
        with self.assertRaises(FetchRefused) as raised:
            fetch(
                "https://example.com/",
                allowlist="example.com",
                proxy="proxy:3128",
                method="POST",
                body="x" * (webfetch.MAX_BODY_BYTES + 1),
            )
        self.assertIn("the limit is", str(raised.exception))

    def test_a_content_type_outside_the_list_is_refused(self) -> None:
        with self.assertRaises(FetchRefused) as raised:
            fetch(
                "https://example.com/",
                allowlist="example.com",
                proxy="proxy:3128",
                method="POST",
                body="x",
                content_type="multipart/form-data",
            )
        self.assertIn("is not sent", str(raised.exception))

    def test_only_http_and_https_are_fetched(self) -> None:
        with self.assertRaises(FetchRefused) as raised:
            fetch("file:///etc/passwd", allowlist="example.com", proxy="proxy:3128")
        self.assertIn("only http and https", str(raised.exception))


class _Answer:
    def __init__(
        self,
        body: bytes,
        status: int = 200,
        url: str = "https://example.com/page",
        content_type: str = "text/html",
    ) -> None:
        self._body = body
        self.status = status
        self._url = url
        self.headers = {"Content-Type": content_type}

    def read(self, size: int = -1) -> bytes:
        return self._body[:size] if size >= 0 else self._body

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> _Answer:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class LayerTest(unittest.TestCase):
    """Every refusal says which layer refused, and what would unblock it (#237).

    The person's trace said `tool=refused` nine times and the answer was "nothing was found":
    none of the five decisions that can say no was named, so none of them could be fixed.
    """

    def _layer(self, url: str = "https://example.com/", **kwargs: object) -> object:
        with self.assertRaises(FetchRefused) as raised:
            fetch(url, **kwargs)  # type: ignore[arg-type]
        return raised.exception

    def test_a_host_outside_the_allowlist_is_the_allowlist_layer(self) -> None:
        refused = self._layer(url="https://evil.example/", allowlist="example.com", proxy="p:1")
        self.assertEqual(refused.layer, "allowlist")
        self.assertIn("ORCH_WEB_ALLOWED_HOSTS", refused.fix)
        self.assertIn("evil.example", refused.fix)

    def test_no_proxy_is_the_proxy_layer(self) -> None:
        refused = self._layer(allowlist="example.com", proxy="")
        self.assertEqual(refused.layer, "proxy")
        self.assertIn("ORCH_WEB_PROXY", refused.fix)

    def test_a_contract_that_did_not_grant_the_host_is_the_contract_layer(self) -> None:
        refused = self._layer(
            url="https://docs.example.com/", allowlist=".example.com", proxy="p:1", hosts="example.com"
        )
        self.assertEqual(refused.layer, "contract")
        self.assertIn("contract", refused.fix)

    def test_a_request_the_tool_does_not_send_is_the_tool_layer(self) -> None:
        refused = self._layer(allowlist="example.com", proxy="p:1", method="TRACE")
        self.assertEqual(refused.layer, "tool")
        self.assertIn("TRACE", str(refused))

    def test_the_line_names_the_layer_the_target_and_the_fix(self) -> None:
        refused = self._layer(url="https://evil.example/", allowlist="example.com", proxy="p:1")
        line = refused.line()
        self.assertIn("layer=allowlist", line)
        self.assertIn("target=evil.example:443", line)
        self.assertIn("fix:", line)

    def test_an_unknown_layer_is_refused_rather_than_recorded(self) -> None:
        # A typo in a layer would make the console group refusals under a name nobody queries.
        with self.assertRaises(ValueError):
            FetchRefused("no", layer="allowlst")


class FetchTest(unittest.TestCase):
    def _fetch(self, answer: _Answer, **kwargs: object) -> dict:
        opener = mock.Mock()
        opener.open.return_value = answer
        with mock.patch.object(webfetch.urllib.request, "build_opener", return_value=opener):
            page = fetch("https://example.com/page", allowlist="example.com", proxy="proxy:3128", **kwargs)  # type: ignore[arg-type]
        self.opener = opener
        return page

    def test_an_allowed_page_comes_back_with_the_rule_that_allowed_it(self) -> None:
        page = self._fetch(_Answer(b"<html>hello</html>"))
        self.assertEqual(page["status"], 200)
        self.assertIn("hello", page["text"])
        self.assertEqual(page["host"], "example.com")
        self.assertIn("matches example.com", page["rule"])
        self.assertFalse(page["truncated"])

    def test_a_post_carries_its_body_and_its_method(self) -> None:
        page = self._fetch(_Answer(b'{"ok": true}'), method="POST", body='{"q": "x"}')
        request = self.opener.open.call_args[0][0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b'{"q": "x"}')
        self.assertEqual(page["method"], "POST")

    def test_a_page_on_any_port_the_allowlist_names_is_still_reachable(self) -> None:
        """The web's port is not part of the protocol: the allowlist names it (#236).

        The CI web profile found this: routing the fetch through the protocol layer narrowed
        HTTP to port 80 and refused the fixture served on 8080, which the proxy has always
        allowed.
        """
        opener = mock.Mock()
        opener.open.return_value = _Answer(b"<html>ok</html>")
        with mock.patch.object(webfetch.urllib.request, "build_opener", return_value=opener):
            page = fetch("http://pages:8080/", allowlist="pages:8080", proxy="proxy:3128")
        self.assertEqual(page["status"], 200)
        self.assertIn("matches pages:8080", page["rule"])

    def test_a_refusal_with_no_body_is_the_proxy_and_says_so(self) -> None:
        """Nine "refusals" that read as pages are how a run reports "nothing was found" (#237)."""
        for code in (403, 407):
            with self.subTest(code=code):
                error = urllib.error.HTTPError(
                    "http://example.com/", code, "refused", {}, io.BytesIO(b"")
                )
                opener = mock.Mock()
                opener.open.side_effect = error
                with (
                    mock.patch.object(webfetch.urllib.request, "build_opener", return_value=opener),
                    self.assertRaises(FetchRefused) as caught,
                ):
                    fetch("http://example.com/", allowlist="example.com", proxy="proxy:3128")
                self.assertEqual(caught.exception.layer, "proxy")
                self.assertIn(str(code), str(caught.exception))
                self.assertIn("proxy", caught.exception.fix)

    def test_a_server_that_answers_403_with_a_body_is_still_an_answer(self) -> None:
        error = urllib.error.HTTPError(
            "http://example.com/", 403, "forbidden", {}, io.BytesIO(b"<html>no</html>")
        )
        opener = mock.Mock()
        opener.open.side_effect = error
        with mock.patch.object(webfetch.urllib.request, "build_opener", return_value=opener):
            page = fetch("http://example.com/", allowlist="example.com", proxy="proxy:3128")
        self.assertEqual(page["status"], 403)
        self.assertIn("no", page["text"])

    def test_a_page_says_what_the_server_sent(self) -> None:
        page = self._fetch(_Answer(b"<html>hello</html>", content_type="text/html"))
        self.assertEqual(page["content_type"], "text/html")

    def test_a_mailbox_entry_does_not_open_the_web(self) -> None:
        """One allowlist, one meaning: an entry for a protocol is not an entry for the web (#236)."""
        with self.assertRaises(FetchRefused) as caught:
            fetch(
                "https://imap.example.com/", allowlist="imap://imap.example.com:993",
                proxy="proxy:3128",
            )
        self.assertEqual(caught.exception.layer, "allowlist")
        self.assertIn("ORCH_WEB_ALLOWED_HOSTS", caught.exception.fix)

    def test_a_big_page_is_capped_and_says_so(self) -> None:
        page = self._fetch(_Answer(b"x" * 500), max_bytes=100)
        self.assertEqual(len(page["text"]), 100)
        self.assertTrue(page["truncated"])

    def test_the_request_goes_through_the_configured_proxy(self) -> None:
        self._fetch(_Answer(b"ok"))
        handler = self.opener.open.call_args
        self.assertIsNotNone(handler)
        self.assertEqual(handler[0][0].get_method(), "GET")


class ToolboxTest(unittest.TestCase):
    def _toolbox(self, allowlist: str, proxy: str, web_hosts: str = "") -> Toolbox:
        from orchestra.config import Config

        config = Config.__new__(Config)
        for name, value in (("web_allowed_hosts", allowlist), ("web_proxy", proxy), ("mcp_dir", "")):
            object.__setattr__(config, name, value)
        sandbox = mock.Mock()
        return Toolbox(("web.fetch",), sandbox, mock.Mock(), config=config, web_hosts=web_hosts)

    def test_a_refusal_reaches_the_unit_as_an_observation_not_a_crash(self) -> None:
        toolbox = self._toolbox("example.com", "proxy:3128")
        answer = toolbox.call("web.fetch", url="https://elsewhere.example/")
        self.assertIn("not in ORCH_WEB_ALLOWED_HOSTS", answer["refused"])
        self.assertEqual(answer["text"], "")

    def test_a_unit_without_the_tool_cannot_call_it(self) -> None:
        from orchestra.agents.worker import ToolDenied

        toolbox = Toolbox((), mock.Mock(), mock.Mock())
        with self.assertRaises(ToolDenied):
            toolbox.call("web.fetch", url="https://example.com/")


if __name__ == "__main__":
    unittest.main()
