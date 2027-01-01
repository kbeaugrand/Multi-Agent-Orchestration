"""The one page that writes the vault (#229).

When a run needs a credential, it asks the person for it. This is the service that answers
that ask: it serves one fixed form, and it takes what the person typed and writes it into the
vault. Nothing about the value comes back to the run except through the vault, by name.

Three decisions shape this module:

* **One template, written once.** The page lives in the repository as
  ``docker/vault-request/request.html``. The service reads it from the store at startup (the
  store is where the rest of the served pages live) and falls back to its own copy only when
  the store holds no such object. It never generates a page: it substitutes the request's own
  fields into markers, and escapes them. A page a model could write is a page a model could
  be talked into leaking through.
* **The value goes person -> vault, and stops there.** The form posts to this service, this
  service writes the vault, and the answer is a short "done". No echo, no log line, no
  registry row: the request's id is the only thing either side says out loud.
* **A request is a capability with an end.** An unknown id and an expired one get the same
  refusal; an answered request cannot be answered again; the id is 32 random bytes.
"""

from __future__ import annotations

import argparse
import contextlib
import html
import os
import sys
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .credential_request import (
    AlreadyFulfilled,
    CredentialRequest,
    ExpiredRequest,
    RequestError,
    RequestStore,
    UnknownRequest,
)

#: Where the template lives in the store. The store is the served-pages home: a page the
#: deployment wants to hand a person is an object there, not a file in an image.
TEMPLATE_KEY = "templates/vault-request.html"
#: The copy baked into the image, used only when the store holds no object at that key.
TEMPLATE_FALLBACK = Path("/vault-request/request.html")
#: The form's action path, and the markers the template carries. All five are substituted;
#: a marker the template lost is a template this service refuses, not a page with a hole.
MARKERS = ("<!--reason-->", "<!--site-->", "<!--run-->", "<!--action-->", "<!--fields-->")
#: A form body larger than this is refused before it is read: the fields are a password and a
#: user name, not a document.
MAX_FORM_BYTES = 64_000
#: Field names a request may ask for. The service renders one input per name, so a name that
#: is not one of these would be an input the person cannot recognise.
FIELD_NAMES = ("username", "password", "email", "token", "api_key", "login", "code")

DONE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Saved to the vault</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;
font:16px/1.5 system-ui,sans-serif;background:#0f1115;color:#e8e8ea}
main{width:min(30rem,calc(100% - 2rem));padding:2rem}h1{font-size:1.15rem;margin:0 0 .5rem}
p{margin:0;color:#b9bcc4}</style></head>
<body><main><h1>Saved to the vault</h1>
<p>The run can carry on. Nothing you typed was shown to the assistant, and this link no
longer works.</p></main></body></html>
"""

REFUSAL_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>This link does not work</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;
font:16px/1.5 system-ui,sans-serif;background:#0f1115;color:#e8e8ea}
main{width:min(30rem,calc(100% - 2rem));padding:2rem}h1{font-size:1.15rem;margin:0 0 .5rem}
p{margin:0;color:#b9bcc4}</style></head>
<body><main><h1>This link does not work</h1>
<p>It has expired, it has already been answered, or it never existed. Ask the run for a new
one.</p></main></body></html>
"""


class Template:
    """The fixed form, read once, with the request's own fields substituted in."""

    def __init__(self, text: str, source: str) -> None:
        missing = [marker for marker in MARKERS if marker not in text]
        if missing:
            raise RequestError(f"the template is missing {', '.join(missing)}")
        self.text = text
        self.source = source

    @classmethod
    def load(cls, fetch: Callable[[str], bytes] | None, fallback: Path = TEMPLATE_FALLBACK
             ) -> Template:
        """From the store when it holds the object, from the image's copy when it does not."""
        if fetch is not None:
            try:
                return cls(fetch(TEMPLATE_KEY).decode("utf-8"), f"store:{TEMPLATE_KEY}")
            except Exception:  # noqa: BLE001, S110 - a store that is down must not stop the page
                pass
        try:
            text = fallback.read_text(encoding="utf-8")
        except OSError:
            raise RequestError(f"no template: the store held none and {fallback} is unreadable") from None
        return cls(text, f"file:{fallback}")

    def render(self, request: CredentialRequest, action: str) -> str:
        fields = "".join(_input(name) for name in request.fields)
        page = self.text
        page = page.replace("<!--reason-->", html.escape(request.reason))
        page = page.replace("<!--site-->", html.escape(request.site))
        page = page.replace("<!--run-->", html.escape(f"{request.run_id} / {request.unit}"))
        page = page.replace("<!--action-->", html.escape(action, quote=True))
        return page.replace("<!--fields-->", fields)


def _input(name: str) -> str:
    """One labelled input, built from the name alone. The label is the name, title-cased."""
    kind = "password" if name in {"password", "token", "api_key", "code"} else "text"
    autocomplete = "current-password" if kind == "password" else "username"
    label = name.replace("_", " ").capitalize()
    return (
        f'<label for="f-{html.escape(name, quote=True)}">{html.escape(label)}'
        f'<input id="f-{html.escape(name, quote=True)}" name="{html.escape(name, quote=True)}" '
        f'type="{kind}" autocomplete="{autocomplete}" required /></label>'
    )


class Writer:
    """Writes one credential into the vault. The only thing that ever sees the value."""

    def __init__(self, put: Callable[[str, dict[str, str]], None]) -> None:
        self._put = put

    def write(self, request: CredentialRequest, values: dict[str, str]) -> str:
        # The prefix is what the page service's own policy allows, and nothing else: a
        # token that can write `ORCH_CREDENTIAL_*` and read nothing is the least this
        # service can hold while still doing its one job.
        name = f"ORCH_CREDENTIAL_{request.id}"
        self._put(name, {**values, "site": request.site, "run_id": request.run_id})
        return name


class Service:
    """The two routes, without an HTTP server in the way: testable on its own."""

    def __init__(self, store: RequestStore, writer: Writer, template: Template,
                 base_url: str = "") -> None:
        self.store = store
        self.writer = writer
        self.template = template
        self.base_url = base_url

    def page(self, request_id: str) -> tuple[int, str]:
        try:
            request = self.store.read(request_id)
        except UnknownRequest:
            return 404, REFUSAL_PAGE
        if request.expired() or self.store.fulfilled(request.id):
            return 404, REFUSAL_PAGE
        return 200, self.template.render(request, action=f"/r/{request.id}")

    def submit(self, request_id: str, form: dict[str, list[str]]) -> tuple[int, str]:
        try:
            request = self.store.read(request_id)
        except UnknownRequest:
            return 404, REFUSAL_PAGE
        # A used or expired link is dead whatever was posted to it: checking the fields first
        # answered "you left one empty" to a link that no longer exists, which is both a worse
        # message and a hint that the request is still there.
        if request.expired() or self.store.fulfilled(request.id):
            return 404, REFUSAL_PAGE
        values: dict[str, str] = {}
        for name in request.fields:
            submitted = (form.get(name) or [""])[0].strip()
            if not submitted:
                return 400, REFUSAL_PAGE
            values[name] = submitted
        try:
            self.store.fulfil(request.id)
        except (AlreadyFulfilled, ExpiredRequest):
            return 404, REFUSAL_PAGE
        except RequestError as exc:
            # The answer could not be recorded: the marker is unwritable, so the vault was not
            # asked and nothing was saved. A traceback here closes the connection on the person
            # who just typed a password, and the run keeps waiting with nothing said (#348).
            return 503, _message(
                f"The answer could not be recorded ({exc}). Nothing was saved, the run is still "
                "waiting for it, and this link still works: try again once the directory can be "
                "written."
            )
        try:
            self.writer.write(request, values)
        except Exception as exc:  # noqa: BLE001 - a vault that refuses is a page, not a 500
            # The marker was written first, so that two answers cannot both write a secret.
            # It goes back now: a marker without a value would hand the run an empty secret,
            # which is worse than a page that says "try again".
            self.store.unfulfil(request.id)
            return 502, _message(f"The vault refused the write: {type(exc).__name__}.")
        return 200, DONE_PAGE


def _message(text: str) -> str:
    return DONE_PAGE.replace("Saved to the vault", "Not saved").replace(
        "The run can carry on. Nothing you typed was shown to the assistant, and this link no\nlonger works.",
        html.escape(text),
    )


def make_handler(service: Service) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, status: int, body: str, content_type: str = "text/html; charset=utf-8") -> None:
            payload = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            # A page that writes a secret is not a page anything else may frame or cache.
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802 - the name is the protocol's
            path = urllib.parse.urlsplit(self.path).path
            if path == "/healthz":
                self._send(200, "ok", "text/plain; charset=utf-8")
                return
            if path.startswith("/r/"):
                status, body = service.page(path[len("/r/"):])
                self._send(status, body)
                return
            self._send(404, REFUSAL_PAGE)

        def do_POST(self) -> None:  # noqa: N802 - the name is the protocol's
            path = urllib.parse.urlsplit(self.path).path
            if not path.startswith("/r/"):
                self._send(404, REFUSAL_PAGE)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > MAX_FORM_BYTES:
                self._send(400, REFUSAL_PAGE)
                return
            raw = self.rfile.read(length).decode("utf-8", "replace")
            form = urllib.parse.parse_qs(raw, keep_blank_values=True, strict_parsing=False)
            status, body = service.submit(path[len("/r/"):], form)
            self._send(status, body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
            # The path holds the request id and nothing else, and the body is never logged:
            # a default access log is exactly how a secret ends up in a file.
            path = self.path.split("?")[0]
            sys.stderr.write(f"vault-request {path}\n")

    return Handler


def main(argv: list[str] | None = None, env: dict[str, str] | None = None) -> int:
    environ = dict(os.environ if env is None else env)
    parser = argparse.ArgumentParser(description="serve the one page that writes the vault")
    # Binding every interface is the point: the port is published on the host's loopback
    # only, and inside the container this is the address the published port reaches.
    parser.add_argument("--listen", default="0.0.0.0:8099")  # noqa: S104
    parser.add_argument("--requests", default="/queue/vault-requests")
    parser.add_argument("--template", default=str(TEMPLATE_FALLBACK))
    parser.add_argument("--base-url", default=environ.get("ORCH_VAULT_REQUEST_URL", ""))
    args = parser.parse_args(argv)

    from .publish import S3Client
    from .publish import config_from_env as s3_config
    from .vault_client import OpenBaoClient, VaultError_
    from .vault_client import config_from_env as vault_config

    s3 = s3_config(environ)
    fetch: Callable[[str], bytes] | None = None
    if s3 is not None:
        client = S3Client(s3)

        def fetch(key: str) -> bytes:
            return client.get(key)

    template = Template.load(fetch, Path(args.template))

    try:
        config = vault_config(environ)
    except VaultError_ as exc:
        # A URL without a token is a configuration mistake, not "no vault": say which one
        # instead of serving a page that could never save anything.
        sys.stderr.write(f"vault-request: {exc}\n")
        return 2
    if config is None:
        sys.stderr.write("vault-request: ORCH_VAULT_URL is not set, so no credential could be saved\n")
        return 2
    vault = OpenBaoClient(config)

    def put(name: str, values: dict[str, str]) -> None:
        try:
            vault.put_fields(name, values)
        except VaultError_ as exc:
            raise RequestError(str(exc)) from None

    service = Service(RequestStore(Path(args.requests)), Writer(put), template, args.base_url)
    host, _, port = args.listen.rpartition(":")
    # Binding every interface is the point: the published port reaches this one, and on the
    # host side that port is bound to 127.0.0.1 alone (compose.yaml).
    server = ThreadingHTTPServer((host or "0.0.0.0", int(port)), make_handler(service))  # noqa: S104
    sys.stderr.write(
        f"vault-request: listening on {args.listen}, template from {template.source}, "
        f"requests in {args.requests}\n"
    )
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()
    return 0
