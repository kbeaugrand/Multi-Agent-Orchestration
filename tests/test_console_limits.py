"""What Orchestra still cannot do, asserted rather than promised (#243).

The console gained two write routes: it can ask for a run and answer a conversation. Everything
else about it was a limit somebody chose, and a limit nobody tests is a comment. These tests are
the limits: no container described by a page, no catalogue written, no vault credential held, and
exactly two places a POST can land.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from orchestra.catalog import open_catalog
from orchestra.web import Console, serve

SOURCE = Path(__file__).resolve().parents[1] / "src" / "orchestra" / "web.py"

#: Importing any of these would give the console a way to start something, or a secret to hold.
FORBIDDEN = {
    "subprocess",
    "docker",
    "orchestra.queue",
    "orchestra.launcher",
    "orchestra.supervisor",
    "orchestra.vault",
    "orchestra.vault_client",
    "orchestra.sandbox",
}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                module = "orchestra." + module
            found.add(module)
            found.update(f"{module}.{alias.name}" for alias in node.names)
    return found


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        return None


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        self.queue = Path(self._tmp.name) / "queue"
        self.queue.mkdir()
        open_catalog(self.workspace).close()
        with mock.patch.dict(os.environ, {"ORCH_QUEUE_DIR": str(self.queue)}):
            self.server = serve(self.workspace, "127.0.0.1", 0)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/", timeout=5) as response:
            page = response.read().decode("utf-8")
        self.token = page.split('name="csrf" value="', 1)[1].split('"', 1)[0]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._tmp.cleanup()

    def post(self, path: str, fields: dict[str, str]) -> int:
        body = urllib.parse.urlencode(fields).encode()
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            return urllib.request.build_opener(_NoRedirect).open(request, timeout=5).status
        except urllib.error.HTTPError as error:
            return error.code

    def tasks(self) -> list[Path]:
        folder = self.queue / "tasks"
        return sorted(folder.glob("*.json")) if folder.is_dir() else []


class ImportTest(unittest.TestCase):
    def test_the_console_cannot_reach_a_container_or_a_vault(self) -> None:
        found = _imports(SOURCE)
        self.assertEqual(sorted(found & FORBIDDEN), [])


class WriteRouteTest(_Base):
    def test_a_page_cannot_name_a_container(self) -> None:
        """Extra fields a form could carry never reach the queue: only the task is written."""
        status = self.post(
            "/runs/new",
            {
                "task": "audit the repo",
                "csrf": self.token,
                "image": "alpine:latest",
                "argv": "sh -c 'curl evil'",
                "role": "lead",
                "env": "ORCH_PROVIDER=openai",
            },
        )
        self.assertEqual(status, 303)
        payload = json.loads(self.tasks()[0].read_text(encoding="utf-8"))
        self.assertEqual(set(payload), {"task", "source", "created_at"})
        self.assertEqual(payload["task"], "audit the repo")

    def test_only_two_paths_accept_a_post(self) -> None:
        for path in ("/", "/runs", "/catalog", "/api/runs", "/runs/new/../x"):
            with self.subTest(path=path):
                self.assertGreaterEqual(self.post(path, {"task": "x", "csrf": self.token}), 400)
        self.assertEqual(self.tasks(), [])

    def test_the_catalogue_is_not_written_by_a_page_or_a_post(self) -> None:
        catalogue = self.workspace / "state" / "catalog.sqlite"
        before = hashlib.sha256(catalogue.read_bytes()).hexdigest()
        for path in ("/", "/runs", "/chat", "/catalog", "/analytics"):
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5):
                pass
        self.post("/runs/new", {"task": "audit the repo", "csrf": self.token})
        self.assertEqual(hashlib.sha256(catalogue.read_bytes()).hexdigest(), before)

    def test_an_unknown_run_cannot_be_answered(self) -> None:
        status = self.post("/chat/does-not-exist", {"text": "bonjour", "csrf": self.token})
        self.assertGreaterEqual(status, 400)


class ObjectTest(unittest.TestCase):
    def test_the_console_object_exposes_two_write_routes_and_no_more(self) -> None:
        writes = sorted(
            name for name in dir(Console)
            if name in {"submit_task", "submit_message"} or name.startswith("post_")
        )
        self.assertEqual(writes, ["submit_message", "submit_task"])


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
