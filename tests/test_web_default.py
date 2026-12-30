"""The web works out of the box, because a person runs one command (#210).

Kevin started the stack the way it is documented - `orchestra chat --start`, no profile, no
make target - and `web.fetch` refused: no proxy configured. The pieces existed; nothing
connected them on the default path. These tests hold the wiring, so it cannot come apart
again without a failing test.

CI has no PyYAML, so `compose.yaml` is read the way the other compose tests read it.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from tests.test_compose_supervisor import block

REPO_ROOT = Path(__file__).resolve().parents[1]


class WebWiringTest(unittest.TestCase):
    def setUp(self) -> None:
        self.compose = (REPO_ROOT / "compose.yaml").read_text(encoding="utf-8")

    def test_the_proxy_is_in_the_default_stack(self) -> None:
        """No profile: `docker compose up` must bring the proxy, or the web needs a flag."""
        proxy = block(self.compose, "webproxy")
        self.assertNotIn("profiles:", proxy)
        self.assertIn("orchestra-proxy:local", proxy)

    def test_the_supervisors_hand_the_lead_the_proxy_route(self) -> None:
        """Both stacks a person starts - mock and real model - name the proxy by default."""
        for service in ("orchestra", "orchestra-llm"):
            with self.subTest(service=service):
                found = block(self.compose, service)
                self.assertIn("ORCH_WEB_PROXY: ${ORCH_WEB_PROXY:-webproxy:3128}", found)

    def test_the_lead_joins_the_proxy_network(self) -> None:
        """The route is a container name, so the lead has to be on `weblan` to resolve it."""
        for service in ("orchestra", "orchestra-llm"):
            with self.subTest(service=service):
                found = block(self.compose, service)
                self.assertIn("weblan", found.split("ORCH_LEAD_NETWORKS:", 1)[1].splitlines()[0])

    def test_the_supervisors_wait_for_the_proxy(self) -> None:
        for service in ("orchestra", "orchestra-llm"):
            with self.subTest(service=service):
                self.assertIn("webproxy:", block(self.compose, service))

    def test_chat_start_starts_the_proxy(self) -> None:
        """The one command a person types brings the route up with the rest of the stack."""
        source = (REPO_ROOT / "src" / "orchestra" / "cli.py").read_text(encoding="utf-8")
        self.assertIn('"scheduler", "console", "webproxy"', source)

    def test_the_example_env_already_names_the_proxy(self) -> None:
        """The allowlist is the only thing a person fills; the route is already right."""
        example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("ORCH_WEB_PROXY=webproxy:3128", example)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
