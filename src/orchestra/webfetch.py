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

from .protocols import Protocols
from .webproxy import DEFAULT_PORTS
from .webrefusal import LayerRefused

#: A page larger than this is truncated, and the answer says so. Enough for an article, small
#: enough that one fetch cannot fill the model's context by itself.
MAX_BYTES = 200_000
FETCH_TIMEOUT_S = 20.0
SCHEMES = ("http", "https")
#: Every method is allowed (#200, the owner's answer). The allowlist is therefore the boundary
#: for writes too: a host on it can be posted to, so the list must only hold hosts where that is
#: acceptable, and the method is recorded with every decision.
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")
#: A body is bounded, and so is what it may claim to be: a fetch is not a file upload.
MAX_BODY_BYTES = 64_000
#: The two statuses a proxy uses to refuse a request it will not forward.
PROXY_REFUSAL_CODES = frozenset({403, 407})

CONTENT_TYPES = ("application/json", "text/plain", "application/x-www-form-urlencoded")


class FetchRefused(LayerRefused):
    """The fetch did not happen, and the layer that refused it says why (#237)."""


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
    method: str = "GET"
    #: What the server said it was sending. A refusal that says "202" without saying
    #: "text/html" leaves a person guessing which of the two answered (#237).
    content_type: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "host": self.host,
            "status": self.status,
            "text": self.text,
            "bytes": self.bytes,
            "truncated": self.truncated,
            "rule": self.rule,
            "method": self.method,
            "content_type": self.content_type,
        }


def _served(answer: Any) -> str:
    """The content type the server said it was sending, without its parameters.

    It is what makes a refusal readable: "202" alone leaves a person guessing whether the site
    queued the work or something else answered (#237).
    """
    headers = getattr(answer, "headers", None)
    try:
        raw = str(headers.get("Content-Type", "") or "") if headers is not None else ""
    except (AttributeError, TypeError):  # a double without headers, or a list of pairs
        raw = ""
    return raw.split(";")[0].strip().lower()


def _target(url: str) -> tuple[str, str, int, str]:
    """The scheme, host, port and path of a URL, refusing anything that is not a plain page."""
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in SCHEMES:
        raise FetchRefused(
            f"{url!r}: only http and https are fetched, got {scheme or 'no scheme'!r}",
            layer="tool", target=url, fix="fetch an http or https URL",
        )
    if parts.username or parts.password:
        raise FetchRefused(
            f"{parts.hostname}: a URL that carries credentials is refused",
            layer="tool", target=str(parts.hostname or ""),
            fix="keep the credential in the vault and send it as a header, never in the URL",
        )
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise FetchRefused(f"{url!r}: no host", layer="tool", target=url,
                           fix="fetch a URL that names a host")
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
    method: str = "GET",
    body: str = "",
    content_type: str = "application/json",
    timeout_s: float = FETCH_TIMEOUT_S,
    max_bytes: int = MAX_BYTES,
) -> dict[str, Any]:
    """Read one page through the proxy, or raise ``FetchRefused`` with the reason.

    ``hosts`` is the contract's own narrowing: when it is set, the host must pass both lists.
    """
    scheme, host, port, path = _target(url)
    verb = method.strip().upper() or "GET"
    if verb not in METHODS:
        raise FetchRefused(
            f"{method!r} is not a method this tool sends; one of {', '.join(METHODS)}",
            layer="tool", target=host, fix=f"use one of {', '.join(METHODS)}",
        )
    payload = body.encode("utf-8") if body else b""
    if payload and len(payload) > MAX_BODY_BYTES:
        raise FetchRefused(
            f"the body is {len(payload)} bytes; the limit is {MAX_BODY_BYTES}",
            layer="tool", target=host, fix=f"send at most {MAX_BODY_BYTES} bytes",
        )
    if payload and verb in {"GET", "HEAD"}:
        raise FetchRefused(f"a {verb} does not take a body", layer="tool", target=host,
                           fix="use POST, PUT or PATCH to send a body")
    mime = content_type.split(";")[0].strip().lower()
    if payload and mime not in CONTENT_TYPES:
        raise FetchRefused(
            f"content type {mime!r} is not sent; one of {', '.join(CONTENT_TYPES)}",
            layer="tool", target=host, fix=f"send one of {', '.join(CONTENT_TYPES)}",
        )
    if not proxy.strip():
        raise FetchRefused(
            "no proxy is configured (ORCH_WEB_PROXY): a unit reaches the web through the proxy "
            "and never directly, so there is no route to use",
            layer="proxy", target=host,
            fix="set ORCH_WEB_PROXY to the proxy's host:port, and start the proxy service",
        )
    # One decision function for every protocol (#236): the same call the proxy makes and the
    # clients make, so the allowlist cannot mean two different things in two places.
    protocols = Protocols.from_env()
    decision = protocols.decide(scheme, host, port, allowlist=allowlist)
    if not decision.allowed:
        raise FetchRefused(
            decision.reason, layer="allowlist", target=f"{host}:{port}",
            fix=f"{decision.fix} (it is the deployment's list, and a contract can only "
                f"narrow it)",
        )
    if hosts.strip():
        narrowed = protocols.decide(scheme, host, port, allowlist=hosts)
        if not narrowed.allowed:
            raise FetchRefused(
                f"the contract does not grant this host: {narrowed.reason}", layer="contract",
                target=f"{host}:{port}",
                fix=f"the unit's contract must grant {host} in web.hosts; the deployment's "
                    f"allowlist alone is not enough",
            )
    # S310 asks about file: and custom schemes; _target refused anything but http and https.
    headers = {"User-Agent": "orchestra-webfetch/1", "Accept": "text/html,text/plain,*/*"}
    if payload:
        headers["Content-Type"] = mime
    request = urllib.request.Request(  # noqa: S310
        f"{scheme}://{host}{'' if port == DEFAULT_PORTS[scheme] else ':' + str(port)}{path}",
        data=payload or None,
        headers=headers,
        method=verb,
    )
    opener = urllib.request.build_opener(_proxy_handler(proxy))
    try:
        with opener.open(request, timeout=timeout_s) as answer:
            raw = answer.read(max_bytes + 1)
            status = int(getattr(answer, "status", 0) or 0)
            final = answer.geturl()
            served = _served(answer)
    except urllib.error.HTTPError as exc:
        # A 404 is an answer, not a failure of the fetch: the unit should see it. A refusal with
        # no body at all is not - through a proxy, that is the proxy saying no (#237), and
        # calling it "a page with status 403" is how a run reported "nothing was found" after
        # nine refusals it never described.
        raw = exc.read(max_bytes + 1) if hasattr(exc, "read") else b""
        if exc.code in PROXY_REFUSAL_CODES and not raw.strip():
            raise FetchRefused(
                f"{host}:{port}: refused with {exc.code} and no body - through a proxy that is "
                "the proxy refusing the request",
                layer="proxy", target=f"{host}:{port}",
                fix="check that the proxy may reach this host: a host it refuses answers this "
                    "way, and the proxy's own log says why",
            ) from exc
        status = int(exc.code)
        final = url
        served = _served(exc)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise FetchRefused(
            f"{host}: the proxy could not fetch it: {exc}", layer="proxy", target=f"{host}:{port}",
            fix="check the proxy is running and that it may reach this host",
        ) from exc
    truncated = len(raw) > max_bytes
    text = raw[:max_bytes].decode("utf-8", errors="replace")
    return Page(
        url=final,
        status=status,
        text=text,
        bytes=len(raw),
        truncated=truncated,
        host=host,
        rule=decision.reason,
        method=verb,
        content_type=served,
    ).as_dict()
