"""The client that talks to the browser sidecar, and the profile that declares it."""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from orchestra.vault import Vault
from orchestra.webbrowser import WebBrowser, WebRefused
from orchestra.webproxy import parse_allowlist

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


def _sidecar(proxy: str) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - the stdlib name
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            answer = {
                "url": payload.get("url", ""),
                "title": "a page",
                "status": 200,
                "proxy": proxy,
            }
            if self.path == "/screenshot":
                answer["png"] = base64.b64encode(PNG).decode("ascii")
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


class LayerTest(unittest.TestCase):
    """The browser refuses with the same vocabulary as the fetch (#237)."""

    def _browser(self, endpoint: str = "http://browser:8000") -> WebBrowser:
        return WebBrowser(
            endpoint, rules=parse_allowlist("example.com"), proxy="proxy:3128",
            run_dir=Path(tempfile.mkdtemp()),
        )

    def test_a_host_outside_the_allowlist_is_the_allowlist_layer(self) -> None:
        with self.assertRaises(WebRefused) as raised:
            self._browser()._decide("https://evil.example/", "GET")
        self.assertEqual(raised.exception.layer, "allowlist")
        self.assertIn("ORCH_WEB_ALLOWED_HOSTS", raised.exception.fix)
        self.assertEqual(raised.exception.target, "evil.example:443")

    def test_no_endpoint_is_the_tool_layer(self) -> None:
        with self.assertRaises(WebRefused) as raised:
            self._browser(endpoint="")._post("/open", {})
        self.assertEqual(raised.exception.layer, "tool")
        self.assertIn("ORCH_WEB_ENDPOINT", raised.exception.fix)


class WebBrowserTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp.name) / "runs" / "r1"
        self.steps: list[dict] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _browser(self, proxy_reported: str = "webproxy:3128", allow: str = "example.com") -> WebBrowser:
        server = _sidecar(proxy_reported)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return WebBrowser(
            f"http://127.0.0.1:{server.server_address[1]}",
            rules=parse_allowlist(allow),
            proxy="webproxy:3128",
            run_dir=self.run_dir,
            record=self.steps.append,
        )

    def test_act_fills_from_the_vault_and_records_names_not_values(self) -> None:
        vault_file = Path(self.tmp.name) / "vault.env"
        vault_file.write_text("SHOP_USER=kevin\nSHOP_PASS=hunter2\n", encoding="utf-8")
        answer = self._browser().act(
            "https://example.com/login",
            {"#user": "secret://SHOP_USER", "#pass": "secret://SHOP_PASS"},
            submit="#go",
            vault=Vault(vault_file),
            host="example.com",
        )
        self.assertEqual(answer["title"], "a page")
        recorded = json.dumps(self.steps)
        self.assertIn("secret://SHOP_PASS into #pass", recorded)
        self.assertIn("then clicked #go", recorded)
        self.assertNotIn("hunter2", recorded)

    def test_act_refuses_a_literal_value_instead_of_a_reference(self) -> None:
        with self.assertRaises(WebRefused):
            self._browser().act("https://example.com/login", {"#pass": "hunter2"},
                                vault=Vault(None))

    def test_act_reports_whether_the_form_is_still_in_front_of_us(self) -> None:
        vault_file = Path(self.tmp.name) / "vault2.env"
        vault_file.write_text("SHOP_PASS=hunter2\n", encoding="utf-8")
        answer = self._browser().act("https://example.com/login",
                                     {"#pass": "secret://SHOP_PASS"},
                                     vault=Vault(vault_file), submit="#go")
        self.assertFalse(answer["login"])

    def test_navigate_returns_the_page_and_records_the_decision(self) -> None:
        page = self._browser().navigate("https://example.com/docs")
        self.assertEqual(page["title"], "a page")
        self.assertEqual(page["host"], "example.com")
        self.assertTrue(self.steps[0]["allowed"])

    def test_a_host_outside_the_allowlist_is_refused_before_the_sidecar(self) -> None:
        browser = self._browser()
        with self.assertRaises(WebRefused):
            browser.navigate("https://elsewhere.test/")
        self.assertFalse(self.steps[-1]["allowed"])
        self.assertEqual(self.steps[-1]["host"], "elsewhere.test")

    def test_a_sidecar_without_the_proxy_is_refused(self) -> None:
        browser = self._browser(proxy_reported="")
        with self.assertRaises(WebRefused):
            browser.navigate("https://example.com/")

    def test_a_sidecar_behind_another_proxy_is_refused(self) -> None:
        browser = self._browser(proxy_reported="other:3128")
        with self.assertRaises(WebRefused):
            browser.navigate("https://example.com/")

    def test_a_screenshot_is_written_under_the_run(self) -> None:
        path = self._browser().screenshot("https://example.com/", "Home page")
        self.assertEqual(path, self.run_dir / "web" / "home-page.png")
        self.assertEqual(path.read_bytes(), PNG)

    def test_a_bare_service_endpoint_gets_its_scheme(self) -> None:
        browser = WebBrowser("browser:8000", rules=parse_allowlist("example.com"), proxy="webproxy:3128",
                             run_dir=self.run_dir, record=self.steps.append)
        self.assertEqual(browser.endpoint, "http://browser:8000")

    def test_only_http_and_https_are_accepted(self) -> None:
        with self.assertRaises(WebRefused):
            self._browser().navigate("file:///etc/passwd")


def _block(text: str, name: str) -> str:
    """The lines of one 2-space-indented top-level key, without a YAML dependency.

    CI installs no YAML parser, and adding one to test a file that `docker compose
    config` already validates would be the tail wagging the dog.
    """
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line == f"  {name}:")
    out = [lines[start]]
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    ") and not line.startswith("  #"):
            break
        out.append(line)
    return "\n".join(out)


class ComposeWebProfileTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")

    def test_the_default_service_reaches_only_the_memory_database(self) -> None:
        # Long-term memory lives in Neo4j, so the default service is no longer on no
        # network at all. The guarantee is narrower and stated: it joins one internal
        # network, and the only other member is the database.
        orchestra = _block(self.text, "orchestra")
        # Two internal networks now, each with one peer: the memory database and the
        # vault. The orchestrator still has no route out.
        self.assertIn("networks: [memory, secrets, storage]", orchestra)
        self.assertNotIn("network_mode: none", orchestra)
        self.assertIn("memory:\n    driver: bridge\n    internal: true", self.text)
        neo4j = _block(self.text, "neo4j")
        self.assertIn("networks: [memory]", neo4j)
        self.assertNotIn("ports:", neo4j)
        # The demo carries its own profile, so `docker compose up` runs no task.
        self.assertIn('profiles: ["demo"]', orchestra)

    def test_the_memory_password_is_never_a_literal(self) -> None:
        self.assertIn("${ORCH_NEO4J_PASSWORD:?set ORCH_NEO4J_PASSWORD in .env}", self.text)
        self.assertNotIn("NEO4J_AUTH: neo4j/neo4j", self.text)

    def test_the_web_profile_declares_a_browser_and_a_proxy(self) -> None:
        # The browser and the browser-facing supervisor stay behind the profile: they are
        # the optional part. The proxy does not, because the web a lead reaches must not
        # need a flag (#210) - the default stack carries it.
        for name in ("browser", "orchestra-web"):
            self.assertIn('profiles: ["web"]', _block(self.text, name))
        self.assertNotIn("profiles:", _block(self.text, "webproxy"))

    def test_the_browser_has_no_route_out_except_the_internal_network(self) -> None:
        browser = _block(self.text, "browser")
        self.assertIn("      - weblan\n", browser + "\n")
        self.assertNotIn("webnet", browser)
        self.assertIn("weblan:\n    driver: bridge\n    internal: true", self.text)
        # the only container on the network with a route out is the proxy
        proxy = _block(self.text, "webproxy")
        self.assertIn("webnet", proxy)

    def test_the_browser_does_not_mount_the_workspace_or_the_store(self) -> None:
        browser = _block(self.text, "browser")
        self.assertIn("- ./docker/web:/web:ro", browser)
        self.assertNotIn("./workspace", browser)


if __name__ == "__main__":
    unittest.main()
