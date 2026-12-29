"""A minimal stdio MCP server, small enough to prove the path end to end.

It speaks just enough JSON-RPC to answer `initialize` and `tools/list` on stdin,
and `--self-test` answers one `initialize` and exits, so a sibling container can
prove it ran without a stdin stream wired to it.

This is a test fixture, not a general server: it reads nothing but stdin and
touches no filesystem, which is exactly what the isolation claims need.
"""

from __future__ import annotations

import json
import sys

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "echo-local", "version": "0.1.0"}
TOOLS = [
    {
        "name": "echo",
        "description": "Return the text it was given. Proves the server is reachable.",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}},
    }
]


def _answer(request: dict) -> dict | None:
    method = request.get("method")
    request_id = request.get("id")
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"protocolVersion": PROTOCOL_VERSION, "serverInfo": SERVER_INFO, "capabilities": {}},
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = request.get("params") or {}
        arguments = params.get("arguments") or {}
        if params.get("name") == "echo":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {"content": [{"type": "text", "text": str(arguments.get("text", ""))}]},
            }
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "no such tool"}}
    if request_id is None:
        return None
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "no such method"}}


def main(argv: list[str]) -> int:
    if "--self-test" in argv:
        answer = _answer({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        print(json.dumps(answer), flush=True)
        return 0
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except ValueError:
            continue
        answer = _answer(request)
        if answer is not None:
            print(json.dumps(answer), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
