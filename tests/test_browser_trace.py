"""A worker that drives a browser says what it did, and keeps the pictures (#200).

Kevin's request: every MCP browser action leaves a trace line - tool, target, allowed, how
long - and any screenshot it took is stored with the run, listed in the report and reachable
from the console. The worker writes under its own directory (it cannot write the run's); the
lead owns the run directory and moves the files there.
"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.agents.worker import Toolbox
from orchestra.observability import render_report
from orchestra.sandbox import open_sandbox


def _png() -> str:
    # One pixel, enough to prove the bytes survive the trip.
    return base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 16).decode()


class WorkerTraceTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        (self.workspace / "runs" / "r1" / "artifacts").mkdir(parents=True)
        (root / "data").mkdir()
        self.sandbox = open_sandbox(self.workspace, root / "data", 8 * 1024 * 1024)
        self.toolbox = Toolbox(
            allowed=("inputs.read",),
            sandbox=self.sandbox,
            provider=mock.Mock(),
            unit_id="u1",
            deliverable="runs/r1/artifacts/u1.md",
            run_dir="runs/r1",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_screenshot_is_saved_and_the_step_is_written(self) -> None:
        answer = {
            "server": "playwright",
            "tool": "browser_navigate",
            "result": {"content": [{"type": "image", "mimeType": "image/png", "data": _png()}]},
            "images": [{"mime": "image/png", "data": _png()}],
            "exit_code": 0,
            "duration_s": 1.5,
        }
        self.toolbox._record_browser_step(  # noqa: SLF001 - the trace is the assertion
            "playwright", "browser_navigate", {"url": "http://pages/"}, answer
        )
        steps = (self.workspace / "runs" / "r1" / "artifacts" / "web" / "steps.jsonl").read_text()
        line = json.loads(steps.splitlines()[0])
        self.assertEqual(line["tool"], "browser_navigate")
        self.assertEqual(line["target"], "http://pages/")
        self.assertEqual(line["duration_ms"], 1500)
        self.assertEqual(len(line["images"]), 1)
        image = self.workspace / line["images"][0]
        self.assertTrue(image.is_file())
        self.assertTrue(image.read_bytes().startswith(b"\x89PNG"))

    def test_a_call_without_an_image_still_leaves_its_line(self) -> None:
        answer = {"server": "playwright", "tool": "browser_click", "result": {}, "images": [],
                  "exit_code": 0, "duration_s": 0.2}
        self.toolbox._record_browser_step(  # noqa: SLF001
            "playwright", "browser_click", {"element": "the search box"}, answer
        )
        line = json.loads(
            (self.workspace / "runs" / "r1" / "artifacts" / "web" / "steps.jsonl")
            .read_text()
            .splitlines()[0]
        )
        self.assertEqual(line["target"], "the search box")
        self.assertEqual(line["images"], [])


    def test_a_refused_call_keeps_the_layer_and_the_fix(self) -> None:
        answer = {"server": "webactions", "tool": "webactions", "result": {}, "images": [],
                  "exit_code": 0, "duration_s": 0.1}
        self.toolbox._record_browser_step(  # noqa: SLF001
            "webactions", "refused", {"url": "https://shop.example.com", "reason": "403 then 500"},
            answer, layer="answer", fix="open shop.example.com in a browser",
        )
        line = json.loads(
            (self.workspace / "runs" / "r1" / "artifacts" / "web" / "steps.jsonl")
            .read_text()
            .splitlines()[0]
        )
        self.assertEqual(line["layer"], "answer")
        self.assertEqual(line["fix"], "open shop.example.com in a browser")
        self.assertEqual(line["reason"], "403 then 500")


class ReportSectionTest(unittest.TestCase):
    def test_the_report_lists_the_actions_and_the_screenshots(self) -> None:
        report = render_report(
            run_id="r1",
            task="audit",
            status="accepted",
            plan_markdown="| unit |",
            tasks=[{"id": "u1", "status": "accepted", "attempts": 1, "deliverable": "d"}],
            verdicts=[],
            metrics={},
            skill=None,
            web={
                "steps": [
                    {"unit": "u1", "tool": "browser_navigate", "target": "http://pages/",
                     "exit_code": 0, "duration_ms": 1500, "images": ["runs/r1/web/a.png"]},
                ],
                "images": ["runs/r1/web/a.png"],
            },
        )
        self.assertIn("## Browser", report)
        self.assertIn("browser_navigate", report)
        self.assertIn("http://pages/", report)
        self.assertIn("`runs/r1/web/a.png`", report)

    def test_a_refused_step_is_reported_with_its_layer_and_fix(self) -> None:
        report = render_report(
            run_id="r1", task="audit", status="failed", plan_markdown="| unit |",
            tasks=[], verdicts=[], metrics={}, skill=None,
            web={"steps": [{"unit": "u1", "tool": "webactions", "target": "shop.example.com",
                            "exit_code": 0, "duration_ms": 90, "images": [],
                            "layer": "allowlist",
                            "fix": "add shop.example.com to ORCH_WEB_ALLOWED_HOSTS"}],
                  "images": []},
        )
        self.assertIn("layer `allowlist`", report)
        self.assertIn("add shop.example.com to ORCH_WEB_ALLOWED_HOSTS", report)

    def test_a_run_that_never_opened_a_browser_has_no_section(self) -> None:
        report = render_report(
            run_id="r1", task="audit", status="accepted", plan_markdown="| unit |",
            tasks=[], verdicts=[], metrics={}, skill=None, web={"steps": [], "images": []},
        )
        self.assertNotIn("## Browser", report)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()


class VisionTest(unittest.TestCase):
    """A screenshot can be given to a model that reads images, and the run says which (#200)."""

    def _toolbox(self, root: Path, *, vision: bool, cap: int = 2) -> Toolbox:
        (root / "data").mkdir(exist_ok=True)
        (root / "workspace" / "runs" / "r1" / "artifacts").mkdir(parents=True, exist_ok=True)
        sandbox = open_sandbox(root / "workspace", root / "data", 8 * 1024 * 1024)
        config = mock.Mock()
        config.vision_images = vision
        config.vision_max_images = cap
        config.model_worker = "qwen"
        config.mcp_dir = ""
        config.queue_dir = ""
        config.workspace = root / "workspace"
        return Toolbox(
            allowed=("inputs.read",),
            sandbox=sandbox,
            provider=mock.Mock(),
            unit_id="u1",
            deliverable="runs/r1/artifacts/u1.md",
            run_dir="runs/r1",
            config=config,
        )

    def _answer(self) -> dict:
        return {
            "server": "playwright",
            "tool": "browser_take_screenshot",
            "result": {},
            "images": [{"mime": "image/png", "data": _png()}],
            "exit_code": 0,
            "duration_s": 0.1,
        }

    def test_the_next_model_call_carries_the_screenshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            toolbox = self._toolbox(Path(tmp), vision=True)
            toolbox.provider.complete.return_value = mock.Mock(
                text="ok", model="qwen", tokens_in=1, tokens_out=1
            )
            toolbox._record_browser_step("playwright", "browser_take_screenshot", {}, self._answer())  # noqa: SLF001
            toolbox.complete(tag="work", system="s", user="u")
            sent = toolbox.provider.complete.call_args[1]["metadata"]
            self.assertEqual(len(sent["images"]), 1)
            self.assertEqual(sent["images"][0]["mime"], "image/png")

    def test_with_vision_off_the_screenshot_is_kept_but_not_sent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            toolbox = self._toolbox(Path(tmp), vision=False)
            toolbox.provider.complete.return_value = mock.Mock(
                text="ok", model="qwen", tokens_in=1, tokens_out=1
            )
            toolbox._record_browser_step("playwright", "browser_take_screenshot", {}, self._answer())  # noqa: SLF001
            toolbox.complete(tag="work", system="s", user="u")
            sent = toolbox.provider.complete.call_args[1]["metadata"]
            self.assertNotIn("images", sent)
            self.assertTrue(toolbox.vision_withheld)

    def test_the_cap_bounds_what_one_call_carries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            toolbox = self._toolbox(Path(tmp), vision=True, cap=1)
            toolbox.provider.complete.return_value = mock.Mock(
                text="ok", model="qwen", tokens_in=1, tokens_out=1
            )
            for _ in range(3):
                toolbox._record_browser_step(  # noqa: SLF001
                    "playwright", "browser_take_screenshot", {}, self._answer()
                )
            toolbox.complete(tag="work", system="s", user="u")
            sent = toolbox.provider.complete.call_args[1]["metadata"]
            self.assertEqual(len(sent["images"]), 1)

    def test_the_provider_builds_the_openai_image_parts(self) -> None:
        from orchestra.providers.openai_compatible import _user_content

        plain = _user_content("hello", None)
        self.assertEqual(plain, "hello")

        parts = _user_content("look", {"images": [{"mime": "image/png", "data": _png()}]})
        self.assertIsInstance(parts, list)
        self.assertEqual(parts[0], {"type": "text", "text": "look"})
        self.assertEqual(parts[1]["type"], "image_url")
        self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/png;base64,"))

    def test_the_report_says_when_the_model_did_not_see_the_picture(self) -> None:
        from orchestra.observability import render_report

        report = render_report(
            run_id="r1", task="t", status="accepted", plan_markdown="| u |",
            tasks=[], verdicts=[], metrics={}, skill=None,
            web={
                "steps": [{"unit": "u1", "tool": "browser_take_screenshot", "target": "",
                           "exit_code": 0, "duration_ms": 10, "vision": False,
                           "images": ["runs/r1/web/a.png"]}],
                "images": ["runs/r1/web/a.png"],
            },
        )
        self.assertIn("were **not** sent to the model", report)


class VisionWiringTest(unittest.TestCase):
    """The switch has to reach the container where the worker runs (#200)."""

    def test_the_lead_is_told_about_the_vision_settings(self) -> None:
        from orchestra.config import LEAD_FORWARDED_ENV

        self.assertIn("ORCH_VISION_IMAGES", LEAD_FORWARDED_ENV)
        self.assertIn("ORCH_VISION_MAX_IMAGES", LEAD_FORWARDED_ENV)

    def test_compose_passes_them_with_vision_off_by_default(self) -> None:
        from pathlib import Path

        compose = Path("compose.yaml").read_text(encoding="utf-8")
        self.assertIn("ORCH_VISION_IMAGES: ${ORCH_VISION_IMAGES:-0}", compose)
        self.assertIn("ORCH_VISION_MAX_IMAGES: ${ORCH_VISION_MAX_IMAGES:-2}", compose)

    def test_the_example_env_explains_the_switch(self) -> None:
        from pathlib import Path

        example = Path(".env.example").read_text(encoding="utf-8")
        self.assertIn("ORCH_VISION_IMAGES=0", example)
