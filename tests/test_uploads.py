"""A file shared in a conversation: the request that carries it, and where it goes (#372)."""

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from orchestra.attachments import MAX_BYTES, Attachment, AttachmentRefused
from orchestra.console_link import Transcript
from orchestra.uploads import MultipartError, one_file, parse_multipart, text_field
from orchestra.web import Console, _Handler


def body(boundary: str, fields: list[tuple[str, str, str, bytes]]) -> tuple[bytes, str]:
    """A browser's body: (name, filename, content type, bytes) per part."""
    chunks: list[bytes] = []
    for name, filename, content_type, data in fields:
        disposition = f'form-data; name="{name}"'
        if filename:
            disposition += f'; filename="{filename}"'
        head = f"--{boundary}\r\nContent-Disposition: {disposition}\r\n"
        if content_type:
            head += f"Content-Type: {content_type}\r\n"
        chunks.append(head.encode("latin-1") + b"\r\n" + data + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("latin-1"))
    return b"".join(chunks), f'multipart/form-data; boundary="{boundary}"'


class ParserTests(unittest.TestCase):
    def test_a_file_and_a_field_are_both_read(self):
        raw, content_type = body("BOUND", [
            ("csrf", "", "", b"token-value"),
            ("file", "shot.png", "image/png", b"\x89PNG\r\n\x1a\n\x00\xff"),
        ])
        parts = parse_multipart(raw, content_type)
        self.assertEqual([part.name for part in parts], ["csrf", "file"])
        self.assertEqual(text_field(parts, "csrf"), "token-value")
        found = one_file(parts)
        self.assertIsNotNone(found)
        # Bytes stay bytes: a PNG does not decode, and decoding it would corrupt it.
        self.assertEqual(found.data, b"\x89PNG\r\n\x1a\n\x00\xff")
        self.assertEqual(found.filename, "shot.png")
        self.assertEqual(found.content_type, "image/png")

    def test_a_body_without_a_boundary_is_malformed(self):
        with self.assertRaises(MultipartError):
            parse_multipart(b"whatever", "multipart/form-data")

    def test_a_boundary_the_body_never_uses_is_malformed(self):
        with self.assertRaises(MultipartError):
            parse_multipart(b"no marker here", 'multipart/form-data; boundary="XYZ"')

    def test_a_request_with_no_file_has_no_file(self):
        raw, content_type = body("B", [("csrf", "", "", b"t")])
        self.assertIsNone(one_file(parse_multipart(raw, content_type)))


class FakeStore:
    """An attachments bucket that keeps what it was given, and refuses when told to."""

    def __init__(self, refuse: str = "") -> None:
        self.refuse = refuse
        self.stored: list[tuple[str, str, str, bytes]] = []

    def store(self, run_id: str, name: str, content_type: str, data: bytes) -> Attachment:
        if self.refuse:
            raise AttachmentRefused(self.refuse)
        self.stored.append((run_id, name, content_type, data))
        return Attachment(key=f"{run_id}/id-{name}", name=name, size=len(data),
                          content_type=content_type)


class AttachTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        Transcript(self.run_dir / "console.log").append(
            "person", {"type": "message", "text": "here is a screenshot"}
        )
        self.store = FakeStore()
        self.console = Console(self.workspace, attachments=self.store)

    def attach(self, **kwargs) -> tuple[bool, str]:
        options: dict[str, object] = {
            "run_id": "r1",
            "filename": "shot.png",
            "content_type": "image/png",
            "data": b"\x89PNG",
            "token": self.console.csrf_token,
            "origin": "",
            "host": "127.0.0.1:8080",
        }
        options.update(kwargs)
        return self.console.attach(**options)

    def test_a_file_is_stored_and_recorded_in_the_conversation(self):
        accepted, detail = self.attach()
        self.assertTrue(accepted, detail)
        self.assertEqual(len(self.store.stored), 1)
        self.assertEqual(self.store.stored[0][0], "r1")
        turns = [
            json.loads(line)["message"]
            for line in (self.run_dir / "console.log").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(turns[-1]["type"], "attachment")
        self.assertEqual(turns[-1]["name"], "shot.png")
        self.assertEqual(turns[-1]["size"], 4)

    def test_a_refusal_from_the_store_is_shown_as_it_is(self):
        self.store.refuse = "that file is 12.0 MB; a shared file is at most 10.0 MB"
        accepted, detail = self.attach()
        self.assertFalse(accepted)
        self.assertIn("10.0 MB", detail)
        self.assertEqual(self.store.stored, [])

    def test_a_form_the_console_did_not_issue_is_refused(self):
        accepted, detail = self.attach(token="not-the-token")  # noqa: S106 - a wrong token
        self.assertFalse(accepted)
        self.assertIn("not issued by this console", detail)
        self.assertEqual(self.store.stored, [])

    def test_a_foreign_origin_is_refused(self):
        accepted, detail = self.attach(origin="http://attacker.example")
        self.assertFalse(accepted)
        self.assertIn("not this console", detail)

    def test_a_console_without_a_bucket_says_which_variable_is_missing(self):
        # The environment is emptied on purpose: CI sets the attachments pair for its store jobs,
        # and a test that inherited it would exercise a real bucket instead of the unconfigured
        # case it is about.
        from unittest import mock

        empty = {"ORCH_S3_ATTACHMENTS_ACCESS_KEY": "", "ORCH_S3_ATTACHMENTS_SECRET_KEY": ""}
        with mock.patch.dict(os.environ, empty):
            console = Console(self.workspace, attachments=None)
            accepted, detail = console.attach(
                run_id="r1",
                filename="a.png",
                content_type="image/png",
                data=b"x",
                token=console.csrf_token,
                origin="",
                host="127.0.0.1:8080",
            )
        self.assertFalse(accepted)
        self.assertIn("ORCH_S3_ATTACHMENTS_ACCESS_KEY", detail)


class UploadRouteTest(unittest.TestCase):
    """The route a browser posts to, exercised over HTTP with a real handler."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        Transcript(self.run_dir / "console.log").append(
            "person", {"type": "message", "text": "here is a screenshot"}
        )
        self.store = FakeStore()
        self.console = Console(self.workspace, attachments=self.store)
        handler = type("TestHandler", (_Handler,), {"console": self.console})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def post(self, fields: list[tuple[str, str, str, bytes]]) -> int:
        raw, content_type = body("BOUNDARY-123", fields)
        request = urllib.request.Request(  # noqa: S310 - a loopback URL this test started
            f"{self.base}/chat/r1/attach", data=raw, method="POST",
            headers={"Content-Type": content_type},
        )

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        try:
            return urllib.request.build_opener(NoRedirect).open(request).status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_a_file_posted_by_a_browser_is_kept(self):
        status = self.post([
            ("csrf", "", "", self.console.csrf_token.encode()),
            ("file", "shot.png", "image/png", b"\x89PNG\r\n"),
        ])
        self.assertEqual(status, 303)
        self.assertEqual(len(self.store.stored), 1)
        self.assertEqual(self.store.stored[0][1], "shot.png")

    def test_a_file_larger_than_the_limit_is_refused_before_it_is_read(self):
        # The handler refuses on the declared length: it never buffers what it will not keep.
        status = self.post([
            ("csrf", "", "", self.console.csrf_token.encode()),
            ("file", "huge.png", "image/png", b"x" * (MAX_BYTES + 100_000)),
        ])
        self.assertEqual(status, 413)
        self.assertEqual(self.store.stored, [])


class RenderingTest(unittest.TestCase):
    """What the conversation shows, and what it will serve (#372, slice 4)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        transcript = Transcript(self.run_dir / "console.log")
        transcript.append("person", {"type": "message", "text": "look at these"})
        transcript.append("person", {"type": "attachment", "key": "r1/id-shot.png",
                                     "name": "shot.png", "size": 2048,
                                     "content_type": "image/png"})
        transcript.append("person", {"type": "attachment", "key": "r1/id-notes.pdf",
                                     "name": "notes.pdf", "size": 1048576,
                                     "content_type": "application/pdf"})
        self.store = FakeStore()
        self.console = Console(self.workspace, attachments=self.store)

    def test_an_image_is_an_image_and_a_file_is_a_link_with_its_size(self):
        _, page = self.console.render("/chat/r1")
        self.assertIn('<img src="/chat/r1/attachment/id-shot.png"', page)
        self.assertIn('alt="shot.png"', page)
        self.assertIn('href="/chat/r1/attachment/id-notes.pdf"', page)
        self.assertIn("notes.pdf", page)
        self.assertIn("1.0 MB", page)   # a size a person reads, not a byte count
        self.assertIn("2.0 KB", page)

    def test_the_composer_carries_the_only_way_to_attach_a_file(self):
        """One box, and a + inside it (#389). Kevin: no separate Choose File / Attach form."""
        queue = Path(self.workspace) / "queue"
        queue.mkdir(exist_ok=True)
        console = Console(self.workspace, queue_dir=queue, attachments=self.store)
        _, page = console.render("/chat/r1")
        composer = page.split('class="composer sticky"', 1)[1].split("</form>", 1)[0]
        self.assertIn('class="plus"', composer)
        self.assertIn('type="file"', composer)
        self.assertIn('name="file"', composer)
        # Several files in one gesture: the composer takes a multiple selection (#372).
        self.assertIn("multiple", composer)
        self.assertIn("sendFiles", page)
        # The script sends the file to the attach route, which the form no longer names.
        self.assertIn('getAttribute("action") + "/attach"', page)
        self.assertNotIn('class="attach"', page)

    def test_a_console_with_no_bucket_offers_no_attach_control(self):
        from unittest import mock

        with mock.patch.dict(os.environ, {"ORCH_S3_ATTACHMENTS_ACCESS_KEY": "",
                                          "ORCH_S3_ATTACHMENTS_SECRET_KEY": ""}):
            console = Console(self.workspace)
            _, page = console.render("/chat/r1")
        # The stylesheet mentions file inputs on every page; the control is what must be absent.
        self.assertNotIn('class="attach"', page)
        self.assertNotIn('class="plus"', page)

    def test_only_files_this_conversation_names_are_served(self):
        class Serving(FakeStore):
            def fetch(self, key: str) -> bytes:
                return b"bytes-of-" + key.encode()

        console = Console(self.workspace, attachments=Serving())
        found = console.attachment("r1", "id-shot.png")
        self.assertIsNotNone(found)
        content_type, payload = found
        self.assertEqual(content_type, "image/png")
        self.assertEqual(payload, b"bytes-of-r1/id-shot.png")
        self.assertIsNone(console.attachment("r1", "someone-elses.png"))
        self.assertIsNone(console.attachment("r2", "id-shot.png"))


class DownloadRouteTest(unittest.TestCase):
    """The route that serves a shared file's bytes, over real HTTP (#372)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.run_dir = self.workspace / "runs" / "r1"
        self.run_dir.mkdir(parents=True)
        Transcript(self.run_dir / "console.log").append(
            "person", {"type": "attachment", "key": "r1/id-shot.png", "name": "shot.png",
                       "size": 18, "content_type": "image/png"}
        )

        class Serving(FakeStore):
            def fetch(self, key: str) -> bytes:
                return b"bytes-of-" + key.encode()

        self.console = Console(self.workspace, attachments=Serving())
        handler = type("TestHandler", (_Handler,), {"console": self.console})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(self.server.server_close)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def get(self, path: str) -> tuple[int, bytes, str]:
        try:
            with urllib.request.urlopen(f"{self.base}{path}") as answer:  # noqa: S310
                return answer.status, answer.read(), answer.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get("Content-Type", "")

    def test_a_file_the_conversation_names_is_served_with_its_type(self):
        status, payload, content_type = self.get("/chat/r1/attachment/id-shot.png")
        self.assertEqual(status, 200)
        self.assertEqual(payload, b"bytes-of-r1/id-shot.png")
        self.assertEqual(content_type, "image/png")

    def test_a_file_the_conversation_never_names_is_not_served(self):
        status, _, _ = self.get("/chat/r1/attachment/id-other.png")
        self.assertEqual(status, 404)

    def test_a_name_in_the_url_cannot_write_another_header(self):
        """A URL can carry %0d%0a, and unquoted that is a second header (#402).

        `Content-Disposition: inline; filename="<the name>"` used to take the name from the path
        as it arrived. CodeQL calls it `py/http-response-splitting`, and it is right: whoever
        sends the link chooses the headers. The name is now reduced to characters that cannot end
        a header, so the answer carries the one header this route writes.
        """
        injected = "/chat/r1/attachment/id-shot.png%0d%0aSet-Cookie:%20taken=1"
        request = urllib.request.Request(f"{self.base}{injected}")  # noqa: S310
        try:
            with urllib.request.urlopen(request) as answer:  # noqa: S310
                headers = answer.headers
        except urllib.error.HTTPError as exc:
            headers = exc.headers
        # Whatever the answer, the injected header is not there, and the one header this route
        # writes carries a name that cannot end it.
        self.assertIsNone(headers.get("Set-Cookie"))
        disposition = headers.get("Content-Disposition", "")
        self.assertNotIn("\r", disposition)
        self.assertNotIn("\n", disposition)
