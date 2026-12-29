"""A secret fetched by a real run never lands in what the run writes.

The unit tests prove the redaction function. This one proves the property where it
matters: it starts a stub vault that holds a fixture value, points a real `orchestra
demo` run at it, and then greps everything the run wrote. If the value is in a log line,
a registry row, a catalog entry or a report, this fails.
"""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from orchestra.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = "fixture-neo4j-password-value"


class _VaultHandler(BaseHTTPRequestHandler):
    """The KV v2 shape the client reads, and a record of what was asked."""

    seen: list[str] = []

    def do_GET(self) -> None:  # noqa: N802 - the base class names it
        _VaultHandler.seen.append(self.path)
        body = json.dumps({"data": {"data": {"value": FIXTURE}, "metadata": {}}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_LIST(self) -> None:  # noqa: N802
        _VaultHandler.seen.append(self.path)
        body = json.dumps({"data": {"keys": ["ORCH_NEO4J_PASSWORD"]}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:  # noqa: N802
        _VaultHandler.seen.append(self.path)
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args) -> None:  # keep the test output clean
        return None


class SecretNeverReachesTheArtefactsTest(unittest.TestCase):
    def setUp(self):
        _VaultHandler.seen = []
        self.server = HTTPServer(("127.0.0.1", 0), _VaultHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir()
        self._env = dict(os.environ)
        os.environ.update(
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(REPO_ROOT / "data"),
                "ORCH_PROVIDER": "mock",
                "ORCH_RUN_ID": "run-vault-leak-0001",
                "ORCH_MAX_WORKERS": "2",
                "ORCH_MAX_ATTEMPTS": "2",
                "ORCH_DEMO_INJECT_FAULT": "1",
                "ORCH_LOG_LEVEL": "info",
                "ORCH_VAULT_URL": f"http://127.0.0.1:{self.server.server_port}",
                "ORCH_VAULT_TOKEN": "fixture-vault-token",
                # A database that is configured but unreachable: the client still asks
                # the vault for the password at the moment it builds the client, and the
                # run carries on with a recorded warning.
                "ORCH_NEO4J_URL": "http://127.0.0.1:1",
            }
        )

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        os.environ.clear()
        os.environ.update(self._env)
        self._tmp.cleanup()

    def test_the_run_asks_the_vault_and_writes_the_value_nowhere(self):
        self.assertEqual(main(["demo"]), 0)
        asked = [path for path in _VaultHandler.seen if "ORCH_NEO4J_PASSWORD" in path]
        self.assertTrue(asked, "the run never asked the vault for the password: the test proves nothing")

        offenders = []
        for path in self.workspace.rglob("*"):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if FIXTURE in text:
                offenders.append(str(path.relative_to(self.workspace)))
        self.assertEqual(offenders, [], f"the secret value reached {offenders}")

    def test_the_run_records_that_the_database_could_not_be_read(self):
        self.assertEqual(main(["demo"]), 0)
        log = (self.workspace / "runs" / "run-vault-leak-0001" / "events.jsonl").read_text(encoding="utf-8")
        self.assertIn("memory", log)
        self.assertNotIn(FIXTURE, log)


if __name__ == "__main__":
    unittest.main()
