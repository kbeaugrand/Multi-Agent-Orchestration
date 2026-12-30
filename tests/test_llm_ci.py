"""The CI proof of the `llm` profile, checked where it can be checked without Docker.

The job itself runs in GitHub Actions. What is verifiable here is the shape that makes
the job mean something: the stub upstream is CI-only, it sits on the one network the
relay can leave by, the profile is pointed at it, and the stub answers what a client
reads. A regression in any of those would leave a green job that proves nothing.
"""

from __future__ import annotations

import importlib.util
import json
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import ModuleType


def block(text: str, name: str) -> str:
    """One top-level service's lines, without a YAML parser.

    CI has no PyYAML, and adding a dependency to read a file this repo owns would be
    the tail wagging the dog.
    """
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line == f"  {name}:")
    out = [lines[start]]
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    ") and not line.startswith("  #"):
            break
        out.append(line)
    return "\n".join(out)


def load_stub() -> ModuleType:
    spec = importlib.util.spec_from_file_location("modelstub", Path("docker/modelstub.py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class StubIsCiOnlyTest(unittest.TestCase):
    def test_the_runtime_compose_file_does_not_know_the_stub(self) -> None:
        # If this fails, a stub upstream shipped in the product.
        self.assertNotIn("modelstub", Path("compose.yaml").read_text(encoding="utf-8"))

    def test_the_override_keeps_the_stub_behind_the_llm_profile(self) -> None:
        override = Path("compose.llm-ci.yaml").read_text(encoding="utf-8")
        stub = block(override, "modelstub")
        self.assertIn('profiles: ["llm"]', stub)
        # The image's entrypoint is `python -m orchestra`: a `command` would be
        # appended to it and the container would run the CLI, not the stub.
        self.assertIn('entrypoint: ["python", "/stub/modelstub.py"]', stub)
        self.assertNotIn("command:", stub)
        self.assertIn("- modelegress", stub)
        self.assertNotIn("model\n", stub)
        self.assertIn("read_only: true", stub)
        self.assertIn('user: "10001:10001"', stub)
        self.assertIn("      - ALL\n", stub)
        # Mounted, not baked into the image.
        self.assertIn("- ./docker/modelstub.py:/stub/modelstub.py:ro", stub)

    def test_the_profile_is_pointed_at_the_stub_and_the_orchestrator_at_the_relay(self) -> None:
        override = Path("compose.llm-ci.yaml").read_text(encoding="utf-8")
        relay = block(override, "modelrelay")
        self.assertIn("ORCH_BASE_URL: http://modelstub:9000/v1", relay)
        client = block(override, "orchestra-llm")
        self.assertIn("ORCH_BASE_URL: http://host.docker.internal:9000/v1", client)
        self.assertIn("ORCH_MODEL_LEAD: stub-model", client)


class StubAnswersTest(unittest.TestCase):
    def setUp(self) -> None:
        module = load_stub()
        self.server = module.make_server(0, "127.0.0.1")
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(self.base + path, timeout=10) as answer:  # noqa: S310
                return answer.status, json.loads(answer.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_models_answers_with_one_model(self) -> None:
        status, payload = self._get("/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"][0]["id"], "stub-model")

    def test_a_chat_completion_answers_with_content(self) -> None:
        body = json.dumps({"model": "stub-model", "messages": []}).encode("utf-8")
        request = urllib.request.Request(  # noqa: S310 - a loopback URL built here
            self.base + "/v1/chat/completions",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as answer:  # noqa: S310
            payload = json.loads(answer.read().decode("utf-8"))
        self.assertEqual(payload["choices"][0]["message"]["content"], "stub")

    def test_anything_else_is_a_404_not_an_empty_200(self) -> None:
        status, payload = self._get("/v1/embeddings")
        self.assertEqual(status, 404)
        self.assertIn("no route", payload["error"]["message"])


class WorkflowRunsTheProofTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")

    def test_the_job_exists_and_runs_the_three_assertions(self) -> None:
        self.assertIn("name: llm profile", self.text)
        self.assertIn("orchestra-llm-cli netcheck", self.text)
        self.assertIn("the stub is not reachable except through the relay", self.text)
        self.assertIn("-e ORCH_BASE_URL=not-a-url modelrelay", self.text)
        self.assertIn("--profile llm down -v", self.text)

    def test_no_line_breaks_out_of_a_block_scalar(self) -> None:
        # An inline script written flush-left ends the `run: |` block and the whole
        # workflow stops parsing - GitHub only says "line N", so the guard belongs
        # here, where it costs nothing. At the top level this file has no other keys.
        allowed = {"name:", "on:", "jobs:", "permissions:", "env:", "concurrency:", "defaults:"}
        for number, line in enumerate(self.text.splitlines(), start=1):
            if not line or line[0] in " #":
                continue
            self.assertTrue(
                any(line.startswith(key) for key in allowed),
                f"line {number} starts at column 0 inside a block scalar: {line!r}",
            )

    def test_every_job_keeps_its_steps(self) -> None:
        # A block scalar indented one level too far swallows the steps that follow it:
        # the workflow still parses, and the job then runs YAML as shell ("-: command
        # not found"). Steps live at exactly six spaces; anything deeper is a script.
        for step in (
            "which interpreter has playwright",
            "start the web profile, with exactly one allowlisted host",
            "the browser has no route out except the proxy",
            "prove it from inside a sibling container",
            "the relay refuses a base URL it cannot read",
            "stop the profile",
        ):
            self.assertIn(f"\n      - name: {step}\n", self.text, step)


if __name__ == "__main__":
    unittest.main()
