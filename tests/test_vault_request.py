# ruff: noqa: S310 - every URL here is a loopback address this test just bound.
"""The one page that writes the vault (#229).

Two properties are asserted here: the template is the file in the repository, read from the
store, and never generated; and the value a person types goes to the vault and nowhere else -
not into the page, not into the answer, not into the request directory.
"""

from __future__ import annotations

import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from orchestra.credential_request import RequestStore
from orchestra.vaultrequest import (
    MARKERS,
    REFUSAL_PAGE,
    TEMPLATE_KEY,
    RequestError,
    Service,
    Template,
    Writer,
    make_handler,
)

TEMPLATE_FILE = Path(__file__).resolve().parent.parent / "docker" / "vault-request" / "request.html"


class TemplateTest(unittest.TestCase):
    def test_the_template_comes_from_the_store_when_the_store_has_it(self) -> None:
        asked: list[str] = []

        def fetch(key: str) -> bytes:
            asked.append(key)
            return TEMPLATE_FILE.read_bytes()

        template = Template.load(fetch)
        self.assertEqual(asked, [TEMPLATE_KEY])
        self.assertEqual(template.source, f"store:{TEMPLATE_KEY}")
        self.assertEqual(template.text, TEMPLATE_FILE.read_text(encoding="utf-8"))

    def test_a_store_without_the_object_falls_back_to_the_copy_in_the_image(self) -> None:
        def fetch(key: str) -> bytes:
            raise OSError("no such key")

        template = Template.load(fetch, TEMPLATE_FILE)
        self.assertEqual(template.source, f"file:{TEMPLATE_FILE}")
        self.assertEqual(template.text, TEMPLATE_FILE.read_text(encoding="utf-8"))

    def test_a_template_that_lost_a_marker_is_refused(self) -> None:
        broken = TEMPLATE_FILE.read_text(encoding="utf-8").replace(MARKERS[0], "")
        with self.assertRaises(RequestError):
            Template(broken, "test")

    def test_the_file_in_the_repository_carries_every_marker(self) -> None:
        text = TEMPLATE_FILE.read_text(encoding="utf-8")
        for marker in MARKERS:
            with self.subTest(marker=marker):
                self.assertIn(marker, text)


class ServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = RequestStore(self.root / "vault-requests")
        self.written: list[tuple[str, dict[str, str]]] = []

        def put(name: str, values: dict[str, str]) -> None:
            self.written.append((name, values))

        self.template = Template.load(None, TEMPLATE_FILE)
        self.service = Service(self.store, Writer(put), self.template)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _request(self, **overrides: object):
        fields = {
            "site": "example.com",
            "fields": ("username", "password"),
            "run_id": "run-1",
            "unit": "synthese-fr",
            "reason": "this site needs your password",
        }
        fields.update(overrides)
        return self.store.create(**fields)  # type: ignore[arg-type]

    def test_the_form_is_served_with_the_request_escaped_into_it(self) -> None:
        request = self._request(reason="<script>alert(1)</script>")
        status, page = self.service.page(request.id)
        self.assertEqual(status, 200)
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn(f'action="/r/{request.id}"', page)
        self.assertIn('name="password" type="password"', page)
        self.assertIn("run-1", page)

    def test_an_unknown_request_gets_the_same_page_as_an_expired_one(self) -> None:
        unknown_status, unknown_page = self.service.page("nothinghere")
        expired = self._request(ttl_s=-1)
        expired_status, expired_page = self.service.page(expired.id)
        self.assertEqual(unknown_status, 404)
        self.assertEqual(expired_status, 404)
        self.assertEqual(unknown_page, REFUSAL_PAGE)
        self.assertEqual(expired_page, REFUSAL_PAGE)

    def test_an_answer_is_written_to_the_vault_and_the_page_says_done(self) -> None:
        request = self._request()
        status, page = self.service.submit(
            request.id, {"username": ["kevin"], "password": ["hunter2"]}
        )
        self.assertEqual(status, 200)
        self.assertNotIn("hunter2", page)
        self.assertEqual(len(self.written), 1)
        name, values = self.written[0]
        self.assertEqual(name, f"ORCH_CREDENTIAL_{request.id}")
        self.assertEqual(values["password"], "hunter2")
        self.assertEqual(values["site"], "example.com")
        self.assertTrue(self.store.fulfilled(request.id))

    def test_the_value_is_never_written_into_the_request_directory(self) -> None:
        request = self._request()
        self.service.submit(request.id, {"username": ["kevin"], "password": ["hunter2"]})
        for path in self.root.rglob("*"):
            if path.is_file():
                with self.subTest(path=str(path)):
                    self.assertNotIn("hunter2", path.read_text(errors="replace"))

    def test_a_second_answer_is_refused_and_does_not_reach_the_vault_again(self) -> None:
        request = self._request()
        self.service.submit(request.id, {"username": ["kevin"], "password": ["hunter2"]})
        status, page = self.service.submit(
            request.id, {"username": ["kevin"], "password": ["other"]}
        )
        self.assertEqual(status, 404)
        self.assertEqual(page, REFUSAL_PAGE)
        self.assertEqual(len(self.written), 1)

    def test_a_used_link_is_dead_whatever_is_posted_to_it(self) -> None:
        request = self._request()
        self.service.submit(request.id, {"username": ["kevin"], "password": ["hunter2"]})
        # An incomplete body must not get "you left one empty" from a link that no longer
        # exists: the answer is the same refusal as an expired one.
        status, page = self.service.submit(request.id, {"password": ["again"]})
        self.assertEqual(status, 404)
        self.assertEqual(page, REFUSAL_PAGE)
        self.assertEqual(len(self.written), 1)

    def test_a_missing_field_is_refused_before_anything_is_written(self) -> None:
        request = self._request()
        status, _ = self.service.submit(request.id, {"username": ["kevin"], "password": [""]})
        self.assertEqual(status, 400)
        self.assertEqual(self.written, [])
        self.assertFalse(self.store.fulfilled(request.id))

    def test_a_field_the_request_did_not_ask_for_is_ignored(self) -> None:
        request = self._request(fields=("password",))
        self.service.submit(request.id, {"password": ["hunter2"], "username": ["kevin"]})
        _, values = self.written[0]
        self.assertNotIn("username", values)

    def test_a_vault_that_refuses_leaves_the_request_unanswered(self) -> None:
        def put(name: str, values: dict[str, str]) -> None:
            raise RuntimeError("the vault said no")

        service = Service(self.store, Writer(put), self.template)
        request = self._request()
        status, page = service.submit(request.id, {"username": ["kevin"], "password": ["hunter2"]})
        self.assertEqual(status, 502)
        self.assertNotIn("hunter2", page)
        self.assertFalse(self.store.fulfilled(request.id))

    def test_an_answer_that_cannot_be_recorded_says_so_and_keeps_the_link(self) -> None:
        """The marker is unwritable: the person gets a page, not a dropped connection (#348).

        `done` as a regular file is the same failure for root and for a normal user, so the
        container job proves what a laptop proves.
        """
        request = self._request()
        done = self.store.root / "done"
        done.rmdir()  # `create` made it a directory; the failure needs it to be a file
        done.write_text("not a directory", encoding="utf-8")
        status, page = self.service.submit(
            request.id, {"username": ["kevin"], "password": ["hunter2"]}
        )
        self.assertEqual(status, 503)
        self.assertIn("could not be recorded", page)
        self.assertIn("Nothing was saved", page)
        self.assertIn("this link still works", page)
        self.assertNotIn("hunter2", page)
        self.assertEqual(self.written, [], "nothing may reach the vault when nothing was recorded")

        # The link is not dead: once the directory is usable, the same request answers.
        done.unlink()
        status, _ = self.service.submit(
            request.id, {"username": ["kevin"], "password": ["hunter2"]}
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(self.written), 1)


class OverHttpTest(unittest.TestCase):
    """The same routes over a real socket: what the person's browser actually does."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = RequestStore(Path(self._tmp.name) / "vault-requests")
        self.written: list[tuple[str, dict[str, str]]] = []

        def put(name: str, values: dict[str, str]) -> None:
            self.written.append((name, values))

        service = Service(self.store, Writer(put), Template.load(None, TEMPLATE_FILE))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self._tmp.cleanup()

    def test_health_answers(self) -> None:
        with urllib.request.urlopen(f"{self.base}/healthz", timeout=5) as response:
            self.assertEqual(response.read(), b"ok")

    def test_the_form_is_served_and_the_post_writes_the_vault(self) -> None:
        request = self.store.create(
            site="example.com", fields=("username", "password"), run_id="run-1",
            unit="unit-1", reason="needs your password",
        )
        with urllib.request.urlopen(f"{self.base}/r/{request.id}", timeout=5) as response:
            body = response.read().decode()
        self.assertIn(f'action="/r/{request.id}"', body)

        data = urllib.parse.urlencode({"username": "kevin", "password": "hunter2"}).encode()
        post = urllib.request.Request(f"{self.base}/r/{request.id}", data=data, method="POST")
        with urllib.request.urlopen(post, timeout=5) as response:
            self.assertEqual(response.status, 200)
            self.assertNotIn("hunter2", response.read().decode())
        self.assertEqual(self.written[0][1]["password"], "hunter2")
        self.assertTrue(self.store.fulfilled(request.id))

    def test_the_second_post_over_http_is_refused(self) -> None:
        request = self.store.create(
            site="example.com", fields=("password",), run_id="run-1", unit="unit-1",
            reason="needs your password",
        )
        data = urllib.parse.urlencode({"password": "hunter2"}).encode()
        first = urllib.request.Request(f"{self.base}/r/{request.id}", data=data, method="POST")
        urllib.request.urlopen(first, timeout=5).read()
        second = urllib.request.Request(f"{self.base}/r/{request.id}", data=data, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(second, timeout=5)
        self.assertEqual(caught.exception.code, 404)

    def test_the_answer_carries_no_store_headers(self) -> None:
        request = self.store.create(
            site="example.com", fields=("password",), run_id="run-1", unit="unit-1",
            reason="needs your password",
        )
        with urllib.request.urlopen(f"{self.base}/r/{request.id}", timeout=5) as response:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.headers["X-Frame-Options"], "DENY")
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
