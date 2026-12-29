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
        self.assertIn("\t$(ENV) $(RUN_ENV) $(PYTHON) -m orchestra run", self.text)

    def test_the_posix_command_is_unchanged(self) -> None:
        # `make -n` prints the recipe without running it: the console command must
        # still start with the variable prefix a POSIX shell understands.
        printed = subprocess.run(
            ["make", "-n", "serve"], capture_output=True, text=True, check=True
        ).stdout
        self.assertIn("ORCH_WORKSPACE=", printed)
        self.assertIn("-m orchestra serve --port 8080", printed)
        self.assertNotIn("set \"ORCH_WORKSPACE", printed)


if __name__ == "__main__":
    unittest.main()
