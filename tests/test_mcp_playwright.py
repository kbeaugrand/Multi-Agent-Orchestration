"""A browser server for the workers, and the one network it may ask for (#200).

Kevin asked that a worker be able to consume the Playwright MCP so the lead can request a
browser action. v1 said an MCP server runs with no network; a browser server needs one, so the
manifest can now name the proxy's network - and only that one. These tests cover the manifest
rules and what the spawn actually asks the launcher for.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra import mcp
from orchestra.mcp import Manifest, McpError


def _manifest(**overrides: object) -> Manifest:
    fields = {
        "name": "playwright",
        "version": "0.1.0",
        "description": "Drive a headless Chromium",
        "transport": "stdio",
        "command": "npx",
        "args": ["--no-install", "@playwright/mcp", "--headless", "--no-sandbox"],
        "image": "orchestra-mcp-playwright:local",
        "network": "web",
    }
    fields.update(overrides)
    return Manifest(**fields)  # type: ignore[arg-type]


class ManifestTest(unittest.TestCase):
    def test_a_browser_server_may_ask_for_the_proxy_network(self) -> None:
        manifest = _manifest()
        manifest.validate()
        self.assertEqual(manifest.as_dict()["network"], "web")
        self.assertEqual(manifest.as_dict()["image"], "orchestra-mcp-playwright:local")

    def test_a_server_that_asks_for_another_network_is_refused(self) -> None:
        with self.assertRaises(McpError) as raised:
            _manifest(network="host").validate()
        self.assertIn("is not one a server may ask for", str(raised.exception))

    def test_a_server_with_no_image_runs_in_the_agent_image(self) -> None:
        manifest = _manifest(image="", network="none")
        manifest.validate()
        self.assertEqual(manifest.as_dict()["image"], "")

    def test_the_digest_changes_when_the_network_or_the_image_changes(self) -> None:
        plain = _manifest(image="", network="none").digest()
        self.assertNotEqual(plain, _manifest().digest())


class SpawnTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.install_dir = self.root / "mcp"
        self.install_dir.mkdir()
        self.queue = self.root / "queue"
        self.queue.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def _install(self, manifest: Manifest) -> None:
        record = {**manifest.as_dict(), "manifest_sha256": manifest.digest()}
        (self.install_dir / f"{manifest.name}.json").write_text(json.dumps(record), encoding="utf-8")

    def _spawn(self, manifest: Manifest, **kwargs: object) -> object:
        self._install(manifest)
        captured: dict[str, object] = {}

        def submit(_queue: Path, request: object) -> str:
            captured["request"] = request
            return "req-1"

        with (
            mock.patch("orchestra.queue.submit", submit),
            mock.patch("orchestra.queue.await_result", return_value={"ok": True, "outcome": {}}),
        ):
            mcp.spawn("playwright", install_dir=self.install_dir, queue_dir=self.queue, unit_id="unit-1", **kwargs)  # type: ignore[arg-type]
        return captured["request"]

    def test_a_web_server_asks_for_the_proxy_network_its_own_image_and_the_proxy(self) -> None:
        request = self._spawn(_manifest(), env={"HTTPS_PROXY": "http://webproxy:3128"})
        self.assertEqual(request.network, "weblan")  # type: ignore[attr-defined]
        self.assertEqual(request.image, "orchestra-mcp-playwright:local")  # type: ignore[attr-defined]
        self.assertEqual(request.env["HTTPS_PROXY"], "http://webproxy:3128")  # type: ignore[attr-defined]
        self.assertEqual(request.argv[:2], ["npx", "--no-install"])  # type: ignore[attr-defined]

    def test_a_server_without_a_network_keeps_the_agent_image_and_no_route(self) -> None:
        request = self._spawn(_manifest(image="", network="none"))
        self.assertEqual(request.network, "none")  # type: ignore[attr-defined]
        self.assertEqual(request.image, "orchestra-demo:local")  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()


class IndexTest(unittest.TestCase):
    """The manifest has to name something the image can actually run (#200)."""

    def setUp(self) -> None:
        import json
        from pathlib import Path

        entries = json.loads(Path("data/mcp/index.json").read_text(encoding="utf-8"))
        self.playwright = next(entry for entry in entries if entry["name"] == "playwright")

    def test_the_server_is_started_from_the_package_it_installs(self) -> None:
        # `npx --no-install` exits 127: the global install lands in /usr/lib/node_modules and
        # npx looks in a local node_modules. The probe in CI is what settled it.
        self.assertEqual(self.playwright["command"], "sh")
        script = " ".join(self.playwright["args"])
        self.assertIn("npm root -g", script)
        self.assertIn("@playwright/mcp/cli.js", script)
        self.assertNotIn("--no-install", script)

    def test_it_asks_for_the_proxy_network_and_its_own_image(self) -> None:
        self.assertEqual(self.playwright["network"], "web")
        self.assertEqual(self.playwright["image"], "orchestra-mcp-playwright:local")

    def test_it_names_the_browser_the_image_ships(self) -> None:
        """The image carries Chromium under /ms-playwright, and no Chrome channel.

        Without `--browser chromium` the server asks for /opt/google/chrome/chrome, does not
        find it, and answers the call with "Chromium distribution 'chrome' is not found" -
        which is a fact about the image, not about the page (#200).
        """
        script = " ".join(self.playwright["args"])
        self.assertIn("--browser chromium", script)
        self.assertNotIn("--browser chrome", script)


class BrowserImageTest(unittest.TestCase):
    """The browser the server expects has to be in the image (#200)."""

    def test_the_image_installs_the_browser_the_server_asks_for(self) -> None:
        # The base image ships chromium-1148; the server asks for the build of the playwright
        # version it depends on, and answered "Browser chrome-for-testing is not installed"
        # until the image installed it.
        from pathlib import Path

        dockerfile = Path("docker/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("install-browser chromium", dockerfile)

    def test_the_server_and_its_base_image_are_pinned(self) -> None:
        """A rebuild must produce the same image, and a version that moved broke this once.

        `@latest` resolved to a version whose playwright wanted chromium-1259 while the base
        image carried chromium-1148, and the first call answered "Browser chrome-for-testing is
        not installed" - a version change nobody made, read as a broken server (#200).
        """
        from pathlib import Path

        dockerfile = Path("docker/Dockerfile").read_text(encoding="utf-8")
        self.assertNotIn("@playwright/mcp@latest", dockerfile)
        self.assertIn('@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}', dockerfile)
        self.assertIn("ARG PLAYWRIGHT_MCP_VERSION=0.0.88", dockerfile)
        # The base image is named by digest as well as tag.
        self.assertIn("mcr.microsoft.com/playwright:v1.66.1-noble@sha256:", dockerfile)
