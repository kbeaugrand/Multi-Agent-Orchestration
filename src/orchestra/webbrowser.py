"""The orchestrator's only way to the web: a client for the browser sidecar.

The browser runs in its own container, on an internal network, and can only reach
the allowlist proxy. This client is the orchestrator's side of that: it decides
locally first (defence in depth, and it gives a recorded reason), then asks the
sidecar to navigate or to take a screenshot.

It refuses to talk to a sidecar that does not report itself behind the proxy. A
browser without the proxy is a browser outside the guarantee, and using it would
make the allowlist a decoration.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .vault import Vault, VaultError
from .webproxy import Rule, decide, parse_allowlist
from .webrefusal import LayerRefused

URL = re.compile(r"^https?://[^/\s]+", re.IGNORECASE)


class WebRefused(LayerRefused):
    """The browser could not do what was asked, and the layer that refused it says why (#237)."""


class WebBrowser:
    def __init__(
        self,
        endpoint: str,
        *,
        rules: list[Rule],
        proxy: str,
        run_dir: Path,
        record: Callable[[dict[str, Any]], None] | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        # A compose service name comes as `browser:8000`, with no scheme: urllib
        # needs one, and the sidecar only speaks HTTP.
        bare = endpoint.rstrip("/")
        self.endpoint = bare if bare.startswith(("http://", "https://")) else f"http://{bare}"
        self.rules = rules
        self.proxy = proxy
        self.run_dir = run_dir
        self.record = record or (lambda _step: None)
        self.timeout_s = timeout_s

    @classmethod
    def from_env(
        cls,
        *,
        endpoint: str,
        proxy: str,
        allowed_hosts: str,
        run_dir: Path,
        record: Callable[[dict[str, Any]], None] | None = None,
    ) -> WebBrowser:
        return cls(
            endpoint,
            rules=parse_allowlist(allowed_hosts),
            proxy=proxy,
            run_dir=run_dir,
            record=record,
        )

    # -- the two things a caller may do ------------------------------------
    def navigate(self, url: str) -> dict[str, Any]:
        host, port = self._decide(url, "GET")
        answer = self._post("/navigate", {"url": url})
        self._require_proxy(answer)
        return {
            "url": str(answer.get("url", url)),
            "title": str(answer.get("title", "")),
            "host": host,
            "port": port,
            "status": int(answer.get("status", 0) or 0),
            "text": str(answer.get("text", "")),
            "login": bool(answer.get("login")),
        }

    def fill(self, selector: str, reference: str, *, vault: Vault, host: str = "") -> dict[str, Any]:
        """Type a vault secret into a field, and record its name, never its value.

        The value exists in this process for the length of the call. It is sent to
        the sidecar over the internal network, typed, and dropped. What is recorded
        is the reference: `filled secret://NAME into #selector`.
        """
        if not reference.startswith("secret://"):
            raise WebRefused(f"fill takes a secret:// reference, not a value: {reference!r}")
        name = reference[len("secret://") :]
        try:
            value = vault.resolve(reference)
        except VaultError as exc:
            raise WebRefused(str(exc)) from exc
        if not selector:
            raise WebRefused("fill needs a selector")
        answer = self._post("/fill", {"selector": selector, "value": value})
        self._require_proxy(answer)
        if not answer.get("filled"):
            raise WebRefused(f"the sidecar did not fill {selector}")
        self.record(
            {"host": host, "port": 0, "method": "FILL", "allowed": True,
             "reason": f"filled secret://{name} into {selector}"}
        )
        return {"selector": selector, "secret": name}

    def act(self, url: str, fields: dict[str, str], *, submit: str = "",
            vault: Vault | None = None, resolve: Callable[[str], str] | None = None,
            host: str = "") -> dict[str, Any]:
        """Fill a form from the vault and submit it, in one session (#229).

        A login is a sequence, and `/fill` closes the page after one selector. This keeps the
        page open from the first field to the click, and answers with where it landed: the
        caller needs `login` to decide whether the credential worked or has to be asked for
        again.

        The references are `secret://NAME`, as everywhere else: the value exists in this
        process for the length of the call, is typed, and is dropped. What is recorded is the
        name of each secret and the selector it went into, never a value.
        """
        self._decide(url, "POST")
        resolved: dict[str, str] = {}
        recorded: list[str] = []
        lookup: Callable[[str], str]
        if resolve is not None:
            lookup = resolve
        elif vault is not None:
            lookup = vault.resolve
        else:
            raise WebRefused("act needs a vault or a resolver to read the references")
        for selector, reference in fields.items():
            if not reference.startswith("secret://"):
                raise WebRefused(f"act takes secret:// references, not values: {reference!r}")
            name = reference[len("secret://"):]
            try:
                resolved[selector] = lookup(reference)
            except VaultError as exc:
                raise WebRefused(str(exc)) from exc
            recorded.append(f"secret://{name} into {selector}")
        answer = self._post("/act", {"url": url, "fields": resolved, "submit": submit})
        self._require_proxy(answer)
        self.record(
            {"host": host, "port": 0, "method": "ACT", "allowed": True,
             "reason": "filled " + ", ".join(recorded) + (f" then clicked {submit}" if submit else "")}
        )
        return {
            "url": str(answer.get("url", url)),
            "title": str(answer.get("title", "")),
            "status": int(answer.get("status", 0) or 0),
            "text": str(answer.get("text", "")),
            "login": bool(answer.get("login")),
        }

    def screenshot(self, url: str, name: str = "page") -> Path:
        self._decide(url, "GET")
        answer = self._post("/screenshot", {"url": url})
        self._require_proxy(answer)
        encoded = answer.get("png")
        if not isinstance(encoded, str) or not encoded:
            raise WebRefused("the sidecar returned no image")
        directory = self.run_dir / "web"
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{re.sub(r'[^a-z0-9-]+', '-', name.lower()).strip('-') or 'page'}.png"
        target.write_bytes(base64.b64decode(encoded))
        self.record(
            {"host": urlsplit(url).hostname or "", "port": 0, "method": "SCREENSHOT",
             "allowed": True, "reason": f"stored {target.name}"}
        )
        return target

    # -- the guarantees this client adds on top of the proxy ---------------
    def _decide(self, url: str, method: str) -> tuple[str, int]:
        if not URL.match(url):
            raise WebRefused(
                f"only http and https are allowed: {url!r}", layer="tool", target=url,
                fix="give the browser an http or https URL",
            )
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port or (443 if parts.scheme == "https" else 80)
        allowed, reason = decide(self.rules, host, port)
        self.record({"host": host, "port": port, "method": method, "allowed": allowed, "reason": reason})
        if not allowed:
            raise WebRefused(
                f"{host}:{port} refused: {reason}", layer="allowlist", target=f"{host}:{port}",
                fix=f"add {host} to ORCH_WEB_ALLOWED_HOSTS, and grant it in the unit's contract",
            )
        return host, port

    def _require_proxy(self, answer: dict[str, Any]) -> None:
        reported = str(answer.get("proxy", "")).strip()
        if not reported:
            raise WebRefused(
                "the sidecar is not behind the proxy: refusing to use it", layer="proxy",
                fix="point the browser service at the proxy (ORCH_WEB_PROXY on both)",
            )
        if self.proxy and reported != self.proxy:
            raise WebRefused(
                f"the sidecar reports proxy {reported!r}, expected {self.proxy!r}", layer="proxy",
                fix="give the browser service and the orchestrator the same ORCH_WEB_PROXY",
            )

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.endpoint:
            raise WebRefused(
                "no browser endpoint configured (ORCH_WEB_ENDPOINT)", layer="tool",
                fix="set ORCH_WEB_ENDPOINT to the sidecar's address, and start the browser service",
            )
        body = json.dumps(payload).encode("utf-8")
        # The URL is built from the configured endpoint and a fixed path, never from
        # caller input: this is the orchestrator talking to its own sidecar.
        request = urllib.request.Request(  # noqa: S310
            f"{self.endpoint}{path}", data=body, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:  # noqa: S310
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise WebRefused(
                f"the sidecar refused {path}: {exc.code} {detail}", layer="tool", target=path,
                fix="read the sidecar's own reason above; it is the component that said no",
            ) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise WebRefused(
                f"the sidecar is unreachable at {self.endpoint}: {exc}", layer="tool",
                target=self.endpoint,
                fix="start the browser service, and check ORCH_WEB_ENDPOINT names it",
            ) from exc
