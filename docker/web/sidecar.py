"""The browser sidecar: Playwright, behind the proxy, with two endpoints.

It answers `/navigate` and `/screenshot` and nothing else. Every answer carries the
proxy it was configured with, so the client can refuse a sidecar that is not behind
the allowlist proxy. The Playwright call itself is thin on purpose: the decisions
live in the proxy, and this file must not become a second place where a host is
allowed.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any


class Sidecar:
    def __init__(self, proxy: str) -> None:
        self.proxy = proxy
        self._browser: Any = None
        self._playwright: Any = None

    def _ensure(self) -> Any:
        if self._browser is None:
            from playwright.sync_api import sync_playwright

            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(
                proxy={"server": f"http://{self.proxy}"} if self.proxy else None,
                # No setuid sandbox: the container already drops every capability and
                # runs with a read-only root, and Chromium refuses to start otherwise.
                args=["--disable-dev-shm-usage", "--no-sandbox"],
            )
        return self._browser

    def handle(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """The protocol, without a browser in the way: testable on its own."""
        if path not in {"/navigate", "/screenshot", "/fill", "/act"}:
            raise ValueError(f"unknown endpoint {path}")
        if path == "/fill":
            return self._fill(payload)
        if path == "/act":
            return self._act(payload)
        url = str(payload.get("url", ""))
        if not url.startswith(("http://", "https://")):
            raise ValueError("only http and https are accepted")
        if not self.proxy:
            raise ValueError("the sidecar was started without a proxy")
        page = self._ensure().new_page()
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            status = response.status if response is not None else 0
            answer: dict[str, Any] = {
                "url": page.url,
                "title": page.title(),
                "status": status,
                "proxy": self.proxy,
                # What the page says, and whether a form is standing in front of it (#229):
                # a run that fell back to the browser needs both to decide whether it got
                # its answer or has to ask the person for a credential.
                "text": page.inner_text("body")[:4000],
                "login": bool(page.query_selector("input[type=password]")),
            }
            if path == "/screenshot":
                answer["png"] = base64.b64encode(page.screenshot(full_page=True)).decode("ascii")
            return answer
        finally:
            page.close()


    def _fill(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Type a value into one field. The answer never echoes it back."""
        selector = str(payload.get("selector", ""))
        value = payload.get("value")
        if not selector:
            raise ValueError("fill needs a selector")
        if not isinstance(value, str) or not value:
            raise ValueError("fill needs a value")
        if not self.proxy:
            raise ValueError("the sidecar was started without a proxy")
        page = self._ensure().new_page()
        try:
            page.fill(selector, value)
            return {"filled": True, "selector": selector, "proxy": self.proxy}
        finally:
            page.close()


    def _act(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Fill a form and submit it, in one session (#229).

        `/fill` types one value into one selector and closes the page, which is enough to
        prove a field is reachable and not enough to sign in: a login is a sequence, and the
        page has to stay open from the first keystroke to the click. This does the sequence,
        and it answers with where it landed and what the page says - never with the values.

        The values arrive already resolved: the client reads them from the vault by name and
        hands them over here, on the internal network. Nothing about them is logged, and the
        answer carries the page's own words, not the form's contents.
        """
        url = str(payload.get("url", ""))
        fields = payload.get("fields")
        submit = str(payload.get("submit", ""))
        if not url.startswith(("http://", "https://")):
            raise ValueError("only http and https are accepted")
        if not isinstance(fields, dict) or not fields:
            raise ValueError("act needs fields")
        if not all(isinstance(name, str) and name for name in fields):
            raise ValueError("act needs a selector per field")
        if not self.proxy:
            raise ValueError("the sidecar was started without a proxy")
        page = self._ensure().new_page()
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=60_000)
            status = response.status if response is not None else 0
            for selector, value in fields.items():
                page.fill(selector, str(value))
            if submit:
                page.click(submit, timeout=30_000)
                page.wait_for_load_state("domcontentloaded", timeout=60_000)
            return {
                "url": page.url,
                "title": page.title(),
                "status": status,
                "text": page.inner_text("body")[:4000],
                # The form that is still in front of us is the answer that matters: a site
                # that rejected the password shows it again, and the caller must ask the
                # person rather than retry the same value.
                "login": bool(page.query_selector("input[type=password]")),
                "proxy": self.proxy,
            }
        finally:
            page.close()


def make_handler(sidecar: Sidecar) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802 - the stdlib name
            length = int(self.headers.get("Content-Length", "0"))
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
                answer = sidecar.handle(self.path, payload)
                body = json.dumps(answer).encode("utf-8")
                code = 200
            except Exception as exc:  # the client turns this into a WebRefused
                body = json.dumps({"error": str(exc)}).encode("utf-8")
                code = 400
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:
            sys.stderr.write("sidecar: " + (fmt % args) + "\n")

    return Handler


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="browser sidecar")
    parser.add_argument("--listen", default="0.0.0.0:8000")
    parser.add_argument("--proxy", default="")
    args = parser.parse_args(argv)
    host, _, port = args.listen.rpartition(":")
    # Binding all interfaces is the point inside the container: the orchestrator
    # reaches this port over the internal network, and nothing else can.
    # One request at a time, on purpose: Playwright's sync API is bound to the thread
    # that created the browser, and a threaded server would hand each request a new
    # one ("cannot switch to a different thread"). The client is a single caller.
    server = HTTPServer((host or "0.0.0.0", int(port)), make_handler(Sidecar(args.proxy)))  # noqa: S104
    print(f"sidecar listening on {args.listen}, proxy={args.proxy or 'none'}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
