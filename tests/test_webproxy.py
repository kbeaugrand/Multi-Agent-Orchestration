"""The allowlist is the guarantee, so it is what the tests attack."""

from __future__ import annotations

import http.server
import socket
import tempfile
import threading
import unittest
from pathlib import Path

from orchestra.webproxy import Proxy, Rule, decide, parse_allowlist


class DecideTest(unittest.TestCase):
    def test_an_empty_allowlist_refuses_everything(self) -> None:
        allowed, reason = decide([], "example.com", 80)
        self.assertFalse(allowed)
        self.assertIn("empty allowlist", reason)

    def test_an_exact_host_is_allowed(self) -> None:
        self.assertTrue(decide(parse_allowlist("example.com"), "example.com", 443)[0])

    def test_a_subdomain_is_not_implied_by_the_parent(self) -> None:
        self.assertFalse(decide(parse_allowlist("example.com"), "docs.example.com", 443)[0])

    def test_a_suffix_rule_covers_subdomains(self) -> None:
        rules = parse_allowlist(".example.com")
        self.assertTrue(decide(rules, "docs.example.com", 443)[0])
        self.assertTrue(decide(rules, "example.com", 443)[0])
        self.assertFalse(decide(rules, "notexample.com", 443)[0])

    def test_a_port_rule_only_matches_that_port(self) -> None:
        rules = parse_allowlist("api.internal:8443")
        self.assertTrue(decide(rules, "api.internal", 8443)[0])
        self.assertFalse(decide(rules, "api.internal", 443)[0])

    def test_case_and_trailing_dot_do_not_help(self) -> None:
        rules = parse_allowlist("Example.COM")
        self.assertTrue(decide(rules, "example.com.", 80)[0])

    def test_the_reason_names_the_rule(self) -> None:
        allowed, reason = decide(parse_allowlist(".example.com"), "docs.example.com", 443)
        self.assertTrue(allowed)
        self.assertEqual(reason, "matches .example.com")


class _Upstream(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - the stdlib name
        body = b"hello from upstream"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:  # keep the test output clean
        return


class ProxyTest(unittest.TestCase):
    def setUp(self) -> None:
        self.upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever, daemon=True)
        self.upstream_thread.start()
        self.upstream_port = self.upstream.server_address[1]
        self.decisions: list[dict] = []

    def tearDown(self) -> None:
        self.upstream.shutdown()
        self.upstream.server_close()

    def _proxy(self, allowlist: str) -> Proxy:
        proxy = Proxy(parse_allowlist(allowlist), self.decisions.append).start()
        self.addCleanup(proxy.stop)
        return proxy

    def _get(self, proxy: Proxy, url: str) -> str:
        host, port = proxy.address
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(
                f"GET {url} HTTP/1.1\r\nHost: {url.split('/')[2]}\r\nProxy-Connection: close\r\n\r\n".encode()
            )
            chunks = []
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks).decode("latin-1")

    def test_an_allowed_host_is_forwarded_and_recorded(self) -> None:
        proxy = self._proxy(f"127.0.0.1:{self.upstream_port}")
        response = self._get(proxy, f"http://127.0.0.1:{self.upstream_port}/thing")
        self.assertIn("200", response.splitlines()[0])
        self.assertIn("hello from upstream", response)
        self.assertEqual(self.decisions[0]["host"], "127.0.0.1")
        self.assertTrue(self.decisions[0]["allowed"])

    def test_a_host_outside_the_allowlist_is_refused_and_recorded(self) -> None:
        proxy = self._proxy(f"127.0.0.1:{self.upstream_port}")
        response = self._get(proxy, "http://example.com/secret")
        self.assertIn("403", response.splitlines()[0])
        refused = [d for d in self.decisions if not d["allowed"]]
        self.assertEqual(refused[0]["host"], "example.com")
        self.assertIn("ORCH_WEB_ALLOWED_HOSTS", refused[0]["reason"])

    def test_connect_to_a_refused_host_never_dials(self) -> None:
        proxy = self._proxy(f"127.0.0.1:{self.upstream_port}")
        host, port = proxy.address
        with socket.create_connection((host, port), timeout=5) as sock:
            sock.sendall(b"CONNECT example.com:443 HTTP/1.1\r\nHost: example.com:443\r\n\r\n")
            first = sock.recv(1024).decode("latin-1")
        self.assertIn("403", first.splitlines()[0])
        self.assertEqual(self.decisions[0]["method"], "CONNECT")
        self.assertFalse(self.decisions[0]["allowed"])

    def test_an_empty_allowlist_refuses_a_reachable_host(self) -> None:
        proxy = self._proxy("")
        response = self._get(proxy, f"http://127.0.0.1:{self.upstream_port}/")
        self.assertIn("403", response.splitlines()[0])
        self.assertFalse(self.decisions[0]["allowed"])


class RegistryRowTest(unittest.TestCase):
    def test_a_refusal_is_recorded_with_the_host(self) -> None:
        from orchestra.registry import Registry

        with tempfile.TemporaryDirectory() as tmp:
            registry = Registry(Path(tmp) / "registry.sqlite", "r1")
            try:
                registry.record_web_step(
                    host="example.com", port=443, method="CONNECT", allowed=False,
                    reason="example.com:443 is not in ORCH_WEB_ALLOWED_HOSTS",
                )
                row = registry.web_steps()[0]
            finally:
                registry.close()
        self.assertEqual(row["host"], "example.com")
        self.assertFalse(row["allowed"])
        self.assertEqual(row["method"], "CONNECT")


class ParseTest(unittest.TestCase):
    def test_a_messy_setting_is_still_a_list(self) -> None:
        rules = parse_allowlist(" Example.COM , .docs.example.com ,, api:8443 ;")
        self.assertEqual(
            [(rule.host, rule.port, rule.suffix) for rule in rules],
            [("example.com", None, False), ("docs.example.com", None, True), ("api", 8443, False)],
        )

    def test_rules_round_trip_as_text(self) -> None:
        self.assertEqual(Rule("example.com", 443, True).as_text(), ".example.com:443")


if __name__ == "__main__":
    unittest.main()
