"""The host targets must run on Windows too, where make uses cmd.exe.

`VAR=value command` is a POSIX shell form; cmd.exe tries to run `VAR=value` as a
program. The Docker targets were already guarded against that; the host targets -
including the two a Windows user needs to see the console - were not.
"""

from __future__ import annotations

import re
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

    def test_the_targets_that_remain_use_the_platform_prefixes(self) -> None:
        for target in ("demo:", "test:", "docker-demo:", "docker-check:", "docker-fetch:"):
            self.assertIn(target, self.text)
        # A run needs a container runtime: `demo` is the container demo, not a local one.
        self.assertIn("demo: docker-demo", self.text)
        self.assertNotIn("$(PYTHON) -m orchestra demo", self.text)

    def test_the_posix_command_is_unchanged(self) -> None:
        # `make -n` prints the recipe without running it: the console command must
        # still start with the variable prefix a POSIX shell understands.
        printed = subprocess.run(
            ["make", "-n", "docker-demo"], capture_output=True, text=True, check=True
        ).stdout
        self.assertIn("ORCH_HOST_INPUTS=", printed)
        self.assertIn("docker compose --profile demo run --rm orchestra demo", printed)
        self.assertNotIn("set \"ORCH_WORKSPACE", printed)

    def test_the_host_inputs_prefix_is_per_platform(self) -> None:
        windows_block = self.text.split("ifeq ($(OS),Windows_NT)", 1)[1].split("else", 1)[0]
        self.assertIn('HOST_ENV := set "ORCH_HOST_INPUTS=$(INPUTS)" &&', windows_block)
        posix_block = self.text.split("ifeq ($(OS),Windows_NT)", 1)[1].split("else", 1)[1].split("endif", 1)[0]
        self.assertIn("HOST_ENV := ORCH_HOST_INPUTS=$(INPUTS)", posix_block)
        # The workspace is a named volume (#184): no target passes a host path for it.
        self.assertNotIn("ORCH_HOST_WORKSPACE", self.text)


class RunTargetsTest(unittest.TestCase):
    """There is one way to run a run, and the targets say so.

    Before #166 the Makefile offered two modes: a demo that ran agent code in the
    orchestrator's own container, and an "isolated" one that started the trigger first.
    There is one mode now - the supervisor starts a lead container, the lead starts one
    container per unit - so the two old targets are aliases, and the host path the
    trigger needs is on the target a person actually runs.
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

    def test_the_demo_passes_the_host_workspace_the_trigger_needs(self) -> None:
        target = self._target("docker-demo")
        self.assertIn("$(HOST_ENV)", target)
        self.assertIn("--profile demo", target)
        self.assertIn("orchestra demo", target)

    def test_the_llm_demo_does_the_same_in_its_own_profile(self) -> None:
        target = self._target("docker-llm")
        self.assertIn("$(HOST_ENV)", target)
        self.assertIn("--profile llm", target)
        self.assertIn("orchestra-llm demo", target)

    def test_the_makefile_keeps_one_target_per_thing_a_person_does(self) -> None:
        # Kevin asked for a Makefile that stays simple: the aliases, the local conveniences
        # and the seed are gone, and a command that has no target is written out in the
        # README as the compose or `python -m orchestra` call it is.
        targets = {
            line.split(":", 1)[0]
            for line in self.text.splitlines()
            if re.match(r"^[a-z][a-z0-9-]*:", line)
        }
        self.assertEqual(
            targets,
            {
                "help", "demo", "test", "lint", "typecheck", "docker-build", "docker-up",
                "docker-demo", "docker-check", "docker-llm", "docker-fetch", "clean",
            },
        )
        for gone in ("docker-workspace-seed", "docker-workspace-backup", "docker-export",
                     "docker-isolated", "docker-netcheck", "catalog", "serve", "export"):
            with self.subTest(target=gone):
                self.assertNotIn(f"\n{gone}:", self.text)

    def test_the_isolated_environment_is_gone_with_the_mode_it_selected(self) -> None:
        # ORCH_QUEUE_DIR is on the service now, because a run without a container runtime
        # is a failure rather than a mode.
        self.assertNotIn("ISOLATED_ENV", self.text)

    def test_the_run_is_fetched_out_of_the_volume(self) -> None:
        target = self._target("docker-fetch")
        self.assertIn("RUN_ID_FETCH", target)
        # The deployment drops CAP_CHOWN: a copy that tries to keep ownership fails.
        self.assertIn("--no-preserve=ownership", target)

    def test_the_target_expands_to_the_documented_command(self) -> None:
        printed = subprocess.run(
            ["make", "-n", "docker-demo"], capture_output=True, text=True, check=True
        ).stdout
        self.assertIn("ORCH_HOST_INPUTS=", printed)
        # The workspace is a volume the trigger names, not a host path (#184).
        self.assertNotIn("ORCH_HOST_WORKSPACE", printed)
        self.assertIn("docker compose --profile demo run --rm orchestra demo", printed)
