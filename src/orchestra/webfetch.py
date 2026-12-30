"""Fetching a page from a unit, and only through the proxy (#200).

The proxy decides per host; this module is the caller's half of that contract. It asks the same
allowlist before it dials, using the proxy's own matcher, so a unit gets a refusal it can act on
instead of a timeout, and the two cannot drift into two different opinions about the same host.

Three rules shape it:

* **No allowlist, no fetch.** An empty list is a refusal, not a permission: the failure mode of a
  missing setting must be "no web", never "all web".
* **The proxy is the only route.** A fetch goes through the configured proxy, and a deployment
  that configures none gets a refusal rather than a direct connection from inside a container
  that was supposed to have no route of its own.
* **What comes back is bounded.** A page is evidence, not a payload: the body is capped, the cap
  is reported, and a URL that carries credentials is refused before anything is sent.

A contract may narrow the deployment's list - the lead can grant a unit fewer hosts - and this
module intersects the two. It never widens them.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .webproxy import DEFAULT_PORTS, decide, parse_allowlist

#: A page larger than this is truncated, and the answer says so. Enough for an article, small
#: enough that one fetch cannot fill the model's context by itself.
MAX_BYTES = 200_000
FETCH_TIMEOUT_S = 20.0
#: Only reading: a write to somebody else's system is not a research tool (#200, open question).
SCHEMES = ("http", "https")


class FetchRefused(RuntimeError):
    """The fetch did not happen, and the message says why a unit can act on."""


@dataclass(frozen=True)
class Page:
    """What a fetch returned: where it landed, what it said, and how much was kept."""

    url: str
    status: int
    text: str
    bytes: int
    truncated: bool
    host: str
    rule: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "host": self.host,
            "status": self.status,
            "text": self.text,
            "bytes": self.bytes,
            "truncated": self.truncated,
            "rule": self.rule,
        }


def _target(url: str) -> tuple[str, str, int, str]:
    """The scheme, host, port and path of a URL, refusing anything that is not a plain page."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in SCHEMES:
        raise FetchRefused(f"{url!r}: only http and https are fetched, got {scheme or 'no scheme'!r}")
    if parts.username or parts.password:
        raise FetchRefused(f"{parts.hostname}: a URL that carries credentials is refused")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise FetchRefused(f"{url!r}: no host")
    port = parts.port or DEFAULT_PORTS[scheme]
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return scheme, host, port, path


def _proxy_handler(proxy: str) -> urllib.request.BaseHandler:
    """The one route out. A bare ``host:port`` is an HTTP proxy for both schemes."""
    address = proxy.strip()
    if "://" not in address:
        address = f"http://{address}"
    return urllib.request.ProxyHandler({"http": address, "https": address})


def fetch(
    url: str,
    *,
    allowlist: str,
    proxy: str,
    hosts: str = "",
    timeout_s: float = FETCH_TIMEOUT_S,
    max_bytes: int = MAX_BYTES,
) -> dict[str, Any]:
    """Read one page through the proxy, or raise ``FetchRefused`` with the reason.

    ``hosts`` is the contract's own narrowing: when it is set, the host must pass both lists.
    """
    scheme, host, port, path = _target(url)
    if not proxy.strip():
        raise FetchRefused(
            "no proxy is configured (ORCH_WEB_PROXY): a unit reaches the web through the proxy "
            "and never directly, so there is no route to use"
        )
    rules = parse_allowlist(allowlist)
    allowed, reason = decide(rules, host, port)
    if not allowed:
        raise FetchRefused(reason)
    if hosts.strip():
        narrow, why = decide(parse_allowlist(hosts), host, port)
        if not narrow:
            raise FetchRefused(f"the contract does not grant this host: {why}")
    # S310 asks about file: and custom schemes; _target refused anything but http and https.
    request = urllib.request.Request(  # noqa: S310
        f"{scheme}://{host}{'' if port == DEFAULT_PORTS[scheme] else ':' + str(port)}{path}",
        headers={"User-Agent": "orchestra-webfetch/1", "Accept": "text/html,text/plain,*/*"},
        method="GET",
    )
    opener = urllib.request.build_opener(_proxy_handler(proxy))
    try:
        with opener.open(request, timeout=timeout_s) as answer:
            body = answer.read(max_bytes + 1)
            status = int(getattr(answer, "status", 0) or 0)
            final = answer.geturl()
    except urllib.error.HTTPError as exc:
        # A 404 is an answer, not a failure of the fetch: the unit should see it.
        body = exc.read(max_bytes + 1) if hasattr(exc, "read") else b""
        status = int(exc.code)
        final = url
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise FetchRefused(f"{host}: the proxy could not fetch it: {exc}") from exc
    truncated = len(body) > max_bytes
    text = body[:max_bytes].decode("utf-8", errors="replace")
    return Page(
        url=final,
        status=status,
        text=text,
        bytes=len(body),
        truncated=truncated,
        host=host,
        rule=reason,
    ).as_dict()
