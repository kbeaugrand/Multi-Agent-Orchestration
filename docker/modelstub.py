"""A stub upstream for the model relay, used by the CI job and nothing else.

Proving the relay in CI needs a destination that answers, and it cannot be a real
model provider: a third party's outage would fail the build, and a credential would
have to exist for it. This serves the two shapes the client actually reads and
refuses everything else.

``compose.llm-ci.yaml`` mounts it read-only into the ``modelstub`` service, so the
file never enters the image.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL_ID = "stub-model"

MODELS = {"object": "list", "data": [{"id": MODEL_ID, "object": "model", "owned_by": "ci"}]}


def completion() -> dict:
    """The smallest answer a client will accept as a chat completion."""
    return {
        "id": "stub-completion",
        "object": "chat.completion",
        "model": MODEL_ID,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "stub"},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        print(f"stub {self.command} {self.path} {status}", flush=True)

    def do_GET(self) -> None:  # noqa: N802 - the base class names these
        if self.path.rstrip("/").endswith("/v1/models"):
            self._send(200, MODELS)
        else:
            self._send(404, {"error": {"message": f"no route for {self.path}"}})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if self.path.rstrip("/").endswith("/v1/chat/completions"):
            self._send(200, completion())
        else:
            self._send(404, {"error": {"message": f"no route for {self.path}"}})

    def log_message(self, fmt: str, *args: object) -> None:
        """Silence the default access log: one line per request, printed by _send."""
        return


def make_server(port: int = 0, host: str = "0.0.0.0") -> ThreadingHTTPServer:  # noqa: S104
    """A server on ``port`` (0 means any free port). The caller runs it."""
    return ThreadingHTTPServer((host, port), Handler)


def main() -> int:
    port = int(os.environ.get("ORCH_STUB_PORT", "9000"))
    server = make_server(port)
    print(
        f"model stub listening on {server.server_address[0]}:{server.server_address[1]}",
        flush=True,
    )
    with contextlib.suppress(KeyboardInterrupt):
        server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
