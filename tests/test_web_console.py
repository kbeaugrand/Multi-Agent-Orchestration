"""The /web page, and a secret that is typed but never recorded."""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from orchestra.registry import Registry
from orchestra.vault import Vault
from orchestra.web import Console
from orchestra.webbrowser import WebBrowser, WebRefused
from orchestra.webproxy import parse_allowlist

PNG = b"\x89PNG\r\n\x1a\n" + b"1" * 16


def _sidecar(seen: list[dict], proxy: str = "webproxy:3128") -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - the stdlib name
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            seen.append({"path": self.path, "payload": payload})
            if self.path == "/fill":
                answer = {"filled": True, "selector": payload.get("selector", ""), "proxy": proxy}
            else:
                answer = {"url": payload.get("url", ""), "title": "t", "status": 200, "proxy": proxy,
                          "png": base64.b64encode(PNG).decode()}
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class FillTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.vault_path = root / "vault.env"
        self.vault_path.write_text("PORTAL_PASSWORD=hunter2-not-a-real-one # portal\n", encoding="utf-8")
        self.seen: list[dict] = []
        self.steps: list[dict] = []
        server = _sidecar(self.seen)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.registry = Registry(root / "registry.sqlite", "r1")
        self.browser = WebBrowser(
            f"http://127.0.0.1:{server.server_address[1]}",
            rules=parse_allowlist("example.com"),
            proxy="webproxy:3128",
            run_dir=root / "runs" / "r1",
            record=self.steps.append,
        )

    def tearDown(self) -> None:
        self.registry.close()
        self.tmp.cleanup()

    def test_the_value_is_typed_and_only_the_name_is_recorded(self) -> None:
        vault = Vault(self.vault_path)
        answer = self.browser.fill("#password", "secret://PORTAL_PASSWORD", vault=vault, host="example.com")
        self.assertEqual(answer["secret"], "PORTAL_PASSWORD")
        self.assertEqual(self.seen[0]["payload"]["value"], "hunter2-not-a-real-one")
        recorded = json.dumps(self.steps)
        self.assertIn("secret://PORTAL_PASSWORD", recorded)
        self.assertNotIn("hunter2-not-a-real-one", recorded)

    def test_a_literal_value_is_refused_before_anything_is_sent(self) -> None:
        vault = Vault(self.vault_path)
        with self.assertRaises(WebRefused):
            self.browser.fill("#password", "hunter2-not-a-real-one", vault=vault)
        self.assertEqual(self.seen, [])

    def test_an_unknown_secret_is_refused(self) -> None:
        vault = Vault(self.vault_path)
        with self.assertRaises(WebRefused):
            self.browser.fill("#password", "secret://NOPE", vault=vault)
        self.assertEqual(self.seen, [])


class WebPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self.tmp.name) / "workspace"
        run = self.workspace / "runs" / "run-7"
        run.mkdir(parents=True)
        registry = Registry(run / "registry.sqlite", "run-7")
        registry.record_web_step(host="example.com", port=443, method="GET", allowed=True, reason="matches example.com")
        registry.record_web_step(host="evil.test", port=443, method="CONNECT", allowed=False,
                                 reason="evil.test:443 is not in ORCH_WEB_ALLOWED_HOSTS")
        registry.record_web_step(host="shop.example.com", port=443, method="webactions", allowed=False,
                                 reason="the API answered 403 and the browser answered 500",
                                 layer="answer", fix="open shop.example.com in a browser")
        registry.close()
        (run / "web").mkdir()
        (run / "web" / "page.png").write_bytes(PNG)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_the_page_shows_allowed_and_refused_steps(self) -> None:
        status, html = Console(self.workspace).render("/web")
        self.assertEqual(status, 200)
        self.assertIn("example.com", html)
        self.assertIn("evil.test", html)
        self.assertIn("allowed", html)
        self.assertIn("refused", html)
        self.assertIn("is not in ORCH_WEB_ALLOWED_HOSTS", html)

    def test_the_page_lists_the_screenshots(self) -> None:
        status, html = Console(self.workspace).render("/web")
        self.assertEqual(status, 200)
        self.assertIn("page.png", html)
        self.assertIn(f"{len(PNG)} B", html)

    def test_the_page_names_the_layer_that_refused_and_the_fix(self) -> None:
        status, html = Console(self.workspace).render("/web")
        self.assertEqual(status, 200)
        self.assertIn("<th>layer</th>", html)
        self.assertIn("answer", html)
        self.assertIn("fix: open shop.example.com in a browser", html)
        self.assertIn("Refused by layer:", html)

    def test_an_empty_page_says_so(self) -> None:
        empty = Path(self.tmp.name) / "empty"
        empty.mkdir()
        status, html = Console(empty).render("/web")
        self.assertEqual(status, 200)
        self.assertIn("no web step yet", html)


if __name__ == "__main__":
    unittest.main()
