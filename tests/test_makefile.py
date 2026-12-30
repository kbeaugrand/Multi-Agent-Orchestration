"""The host targets must run on Windows too, where make uses cmd.exe.

`VAR=value command` is a POSIX shell form; cmd.exe tries to run `VAR=value` as a
program. The Docker targets were already guarded against that; the host targets -
including the two a Windows user needs to see the console - were not.
"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path


class MakefilePlatformTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = Path("Makefile").read_text(encoding="utf-8")

    def test_the_windows_branch_uses_the_cmd_form(self) -> None:
        windows_block = self.text.split("ifeq ($(OS),Windows_NT)", 1)[1].split("else", 1)[0]
        self.assertIn('ENV := set "ORCH_WORKSPACE=$(WORKSPACE)"', windows_block)
        self.assertIn('set "ORCH_INPUTS=$(INPUTS)"', windows_block)
        self.assertIn('RUN_ENV := set "ORCH_RUN_ID=$(RUN_ID)"', windows_block)
        self.assertNotIn("ENV := ORCH_WORKSPACE=", windows_block)

    def test_the_posix_branch_keeps_the_prefix_form(self) -> None:
        posix_block = self.text.split("ifeq ($(OS),Windows_NT)", 1)[1].split("endif", 1)[0]
        posix_block = posix_block.split("else", 1)[1]
        self.assertIn("ENV := ORCH_WORKSPACE=$(WORKSPACE) ORCH_INPUTS=$(INPUTS) ORCH_PROVIDER=mock", posix_block)
        self.assertIn("RUN_ENV := ORCH_RUN_ID=$(RUN_ID)", posix_block)

    def test_python_defaults_per_platform(self) -> None:
        windows_block = self.text.split("ifeq ($(OS),Windows_NT)", 1)[1].split("else", 1)[0]
        self.assertIn("PYTHON ?= python\n", windows_block)
        posix_block = self.text.split("ifeq ($(OS),Windows_NT)", 1)[1].split("else", 1)[1].split("endif", 1)[0]
        self.assertIn("PYTHON ?= python3\n", posix_block)

    def test_the_host_targets_use_both_prefixes(self) -> None:
        for target in ("serve:", "export:", "demo:", "catalog:", "isolation:", "netcheck:"):
            self.assertIn(target, self.text)
        self.assertIn("\t$(ENV) $(PYTHON) -m orchestra serve --port 8080", self.text)
        # A run needs a container runtime: `demo` is the container demo, not a local one.
        self.assertIn("demo: docker-demo", self.text)
        self.assertNotIn("$(PYTHON) -m orchestra demo", self.text)

    def test_the_posix_command_is_unchanged(self) -> None:
        # `make -n` prints the recipe without running it: the console command must
        # still start with the variable prefix a POSIX shell understands.
        printed = subprocess.run(
            ["make", "-n", "serve"], capture_output=True, text=True, check=True
        ).stdout
        self.assertIn("ORCH_WORKSPACE=", printed)
        self.assertIn("-m orchestra serve --port 8080", printed)
        self.assertNotIn("set \"ORCH_WORKSPACE", printed)

    def test_the_host_workspace_prefix_is_per_platform(self) -> None:
        windows_block = self.text.split("ifeq ($(OS),Windows_NT)", 1)[1].split("else", 1)[0]
        self.assertIn('HOST_ENV := set "ORCH_HOST_WORKSPACE=$(WORKSPACE)" &&', windows_block)
        posix_block = self.text.split("ifeq ($(OS),Windows_NT)", 1)[1].split("else", 1)[1].split("endif", 1)[0]
        self.assertIn("HOST_ENV := ORCH_HOST_WORKSPACE=$(WORKSPACE)", posix_block)


class IsolatedModeTargetsTest(unittest.TestCase):
    """`docker-demo` runs agent code in the orchestrator's own container.

    The sibling-container mode needs the trigger up and the queue pointed at, and
    nothing in the Makefile said so until a user noticed the volumes were unused.
    """

    def setUp(self) -> None:
        self.text = Path("Makefile").read_text(encoding="utf-8")

    def _target(self, name: str) -> str:
        lines = self.text.splitlines()
        start = next(index for index, line in enumerate(lines) if line == f"{name}:")
        out = [lines[start]]
        for line in lines[start + 1 :]:
            if line and not line.startswith("\t"):
                break
            out.append(line)
        return "\n".join(out)

    def test_the_isolated_variables_are_both_passed(self) -> None:
        self.assertIn(
            "ISOLATED_ENV := ORCH_QUEUE_DIR=/queue ORCH_LAUNCHER_IMAGE=orchestra-demo:local",
            self.text,
        )

    def test_docker_isolated_starts_the_trigger_and_uses_the_queue(self) -> None:
        target = self._target("docker-isolated")
        self.assertIn("docker compose up -d trigger", target)
        self.assertIn("$(HOST_ENV)", target)
        self.assertIn("$(addprefix -e ,$(ISOLATED_ENV))", target)
        # The demo carries the `demo` profile; `run` alone would also need a task.
        self.assertIn("--profile demo", target)
        self.assertIn("orchestra demo", target)

    def test_docker_llm_isolated_uses_the_llm_profile(self) -> None:
        target = self._target("docker-llm-isolated")
        self.assertIn("--profile llm up -d trigger", target)
        self.assertIn("orchestra-llm demo", target)
        self.assertIn("$(addprefix -e ,$(ISOLATED_ENV))", target)

    def test_down_stops_the_stack(self) -> None:
        self.assertIn("docker compose --profile llm down", self._target("docker-isolated-down"))

    def test_the_targets_expand_to_the_documented_command(self) -> None:
        printed = subprocess.run(
            ["make", "-n", "docker-isolated"], capture_output=True, text=True, check=True
        ).stdout
        self.assertIn("ORCH_HOST_WORKSPACE=", printed)
        self.assertIn("-e ORCH_QUEUE_DIR=/queue", printed)
        self.assertIn("docker compose up -d trigger", printed)


if __name__ == "__main__":
    unittest.main()
