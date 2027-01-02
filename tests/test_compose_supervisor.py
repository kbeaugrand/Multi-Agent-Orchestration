"""The supervisor is what a person starts, and the operator container is not it.

Kevin's requirement (#166): the orchestrator, the lead and every worker get only the files
they need. The lead's list is in `orchestra.roles`; the supervisor's is its compose service,
which is why this file asserts the compose side of the same claim.

CI has no PyYAML, so these tests read the file the way the other compose tests do.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path


def block(text: str, name: str) -> str:
    """One top-level service's lines, without a YAML parser (CI has no PyYAML)."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line == f"  {name}:")
    out = [lines[start]]
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    ") and not line.startswith("  #"):
            break
        out.append(line)
    return "\n".join(out)


def volumes(service: str) -> list[str]:
    lines = service.splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("volumes:"):
            inside = True
            continue
        if inside:
            if stripped.startswith("- "):
                out.append(stripped[2:])
            elif stripped and not stripped.startswith("#"):
                break
    return out


def workspace_subpaths(service: str) -> list[str]:
    """The workspace subdirectories a service mounts (#186), in file order."""
    out: list[str] = []
    source = ""
    for line in service.splitlines():
        stripped = line.strip()
        if stripped.startswith("- "):
            source = ""
        elif stripped.startswith("source:"):
            source = stripped.split(":", 1)[1].strip()
        elif stripped.startswith("subpath:") and source == "workspace":
            out.append(stripped.split(":", 1)[1].strip())
    return out


def root_writers(text: str) -> list[str]:
    """Services that mount the workspace root read-write, by name."""
    out: list[str] = []
    for name in ("scheduler", "trigger", "orchestra", "orchestra-cli", "orchestra-llm",
                 "orchestra-llm-cli", "orchestra-web", "console"):
        for mount in volumes(block(text, name)):
            if mount.startswith("workspace:/workspace") and not mount.endswith(":ro"):
                out.append(name)
    return out


class SupervisorServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")

    def test_the_supervisor_mounts_the_run_tree_and_the_queue(self) -> None:
        # #186: the run tree, not the workspace root. The supervisor creates and hands over
        # the run directory; the directories the lead mounts are the trigger's to prepare,
        # because the trigger is the one container that may write the workspace root.
        for name in ("orchestra", "orchestra-llm"):
            with self.subTest(service=name):
                self.assertEqual(workspace_subpaths(block(self.text, name)), ["runs", "state"])
                self.assertIn("- queue:/queue", block(self.text, name))

    def test_a_service_that_mounts_a_subdirectory_waits_for_it(self) -> None:
        # Docker refuses a volume subpath that does not exist, and an older Compose mounts
        # the whole volume instead of failing: the one-shot that creates the directories
        # runs first, and every service that mounts one waits for it (#186).
        # The ones with their own mount list: the subdirectories, and the wait.
        for name in ("orchestra", "orchestra-llm", "console"):
            with self.subTest(service=name):
                service = block(self.text, name)
                self.assertTrue(workspace_subpaths(service), name)
                self.assertIn("workspace-init", service)
        # The ones that take the shared runtime's mounts: the anchor's subdirectories, and
        # the wait of their own.
        shared = self.text[self.text.index("x-orchestra: &orchestra") : self.text.index("\nservices:")]
        self.assertTrue(workspace_subpaths(shared))
        for name in ("orchestra-cli", "orchestra-llm-cli", "orchestra-web"):
            with self.subTest(service=name):
                service = block(self.text, name)
                self.assertIn("<<: *orchestra", service)
                self.assertIn("workspace-init", service)
        init = block(self.text, "workspace-init")
        self.assertIn('user: "0:0"', init)
        self.assertIn("mkdir -p /workspace/runs", init)
        self.assertIn("network_mode: none", init)

    def test_only_the_trigger_writes_the_workspace_root(self) -> None:
        # The rule of #186, and the one a person can check: one container holds the root
        # read-write, every other one gets a named subdirectory of it.
        self.assertEqual(root_writers(self.text), ["trigger"])

    def test_the_operator_container_keeps_the_workspace_it_needs(self) -> None:
        # catalog, skills, vault, schedule, export, report, mcp and isolation-check all read
        # or write the checkout. They are commands, not runs, so they get their own service,
        # and they take the shared runtime's mounts rather than a list of their own.
        shared = self.text[self.text.index("x-orchestra: &orchestra") : self.text.index("\nservices:")]
        # A subdirectory at a time, never the root (#186).
        self.assertNotIn("target: /workspace\n", shared)
        for subpath in ("runs", "skills", "state", "console"):
            with self.subTest(subpath=subpath):
                self.assertIn(f"subpath: {subpath}", shared)
        self.assertIn("- ./data:/data:ro", shared)
        for name in ("orchestra-cli", "orchestra-llm-cli"):
            with self.subTest(service=name):
                service = block(self.text, name)
                self.assertIn("<<: *orchestra", service)
                self.assertNotIn("volumes:", service)

    def test_the_supervisor_is_what_the_readme_tells_a_person_to_run(self) -> None:
        readme = Path("README.md").read_text(encoding="utf-8")
        self.assertIn("docker compose --profile demo run --rm orchestra demo", readme)

    def test_a_run_starts_its_lead_through_the_trigger(self) -> None:
        for name in ("orchestra", "orchestra-llm"):
            with self.subTest(service=name):
                service = block(self.text, name)
                self.assertIn("ORCH_QUEUE_DIR: /queue", service)
                self.assertTrue(
                    "trigger:" in service or "- trigger" in service,
                    "the supervisor does not wait for the trigger",
                )


class AnchorsTest(unittest.TestCase):
    def test_every_anchor_is_defined_once(self) -> None:
        # Two blocks defining the same anchor is valid to a human reading them and fatal to
        # every `docker compose` command: the file does not parse at all.
        text = Path("compose.yaml").read_text(encoding="utf-8")
        # A YAML anchor is `&name`. `&&` in a shell command is not one, and counting it made
        # this test fail the first time a compose command chained three steps (#245).
        anchors = [
            match.group(1)
            for line in text.splitlines()
            for match in re.finditer(r"&([A-Za-z0-9_-]+)", line)
        ]
        self.assertEqual(len(anchors), len(set(anchors)), sorted(anchors))


class TriggerNamesTest(unittest.TestCase):
    """The trigger creates the lead container, so it needs the names compose invents."""

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")
        self.trigger = block(self.text, "trigger")
        self.project = next(
            line.split(":", 1)[1].strip()
            for line in self.text.splitlines()
            if line.startswith("name:")
        )

    def test_the_queue_volume_is_the_project_s_own(self) -> None:
        self.assertIn(f"ORCH_QUEUE_VOLUME: {self.project}_queue", self.trigger)

    def test_the_workspace_volume_is_the_project_s_own(self) -> None:
        # #184: the workspace is a volume the trigger names, so the name it passes and the
        # volume compose creates have to agree - the same failure as the queue, one mount
        # later, and just as silent.
        self.assertIn(f"ORCH_WORKSPACE_VOLUME: ${{ORCH_WORKSPACE_VOLUME:-{self.project}_workspace}}", self.trigger)
        declared = self.text.split("\nvolumes:", 1)[1].split("\nnetworks:", 1)[0]
        self.assertIn("\n  workspace:", declared)

    def test_no_service_binds_the_workspace_directory(self) -> None:
        # The point of #184: the workspace is not a directory on the machine, so no service
        # mounts one, and a service that still did would write outside the volume a run uses.
        self.assertNotIn("./workspace", self.text)
        self.assertNotIn("ORCH_HOST_WORKSPACE", self.text)

    def test_the_network_prefix_is_the_project_name(self) -> None:
        # A lead that asks for `memory` joins `<project>_memory`; if these two disagree the
        # container is created and cannot reach the database, and the reason is a name.
        self.assertIn(f"ORCH_NETWORK_PREFIX: {self.project}", self.trigger)

    def test_no_profile_keeps_a_memory_curator_waiting(self) -> None:
        # #171: the review is a container the trigger starts, not a service that polls. A
        # service here would be a second, always-on curator and a queue nobody drains.
        self.assertNotIn("\n  memory-curator:", self.text)
        self.assertNotIn("ORCH_CURATION_DIR", self.text)

    def test_the_thing_that_turns_a_console_task_into_a_run_is_in_the_default_stack(self) -> None:
        """#395: the console is in the default profile, so its consumer must be too.

        It was demo-only, and `docker compose up` then gave a page whose composer queued a task
        nobody consumed: a person typed, their message appeared, and no run ever started.
        """
        service = block(self.text, "run-supervisor")
        self.assertNotIn("profiles:", service, "run-supervisor is not in the default stack")
        self.assertIn("orchestra.entrypoints.console_runs", service)
        # And it carries the environment a run needs, or the run fails on its first unit, which
        # looks exactly like "the run never started".
        self.assertIn("ORCH_CONSOLE_TASKS: /tasks", service)
        # The environment comes from the anchor the run services share, not by repetition.
        self.assertIn("<<: *demo-environment", service)
        demo = self.text.split("environment: &demo-environment", 1)[1]
        self.assertIn("ORCH_VAULT_URL:", demo.split("ORCH_LEAD_NETWORKS", 1)[0])
        self.assertIn("ORCH_NEO4J_URL:", demo.split("ORCH_LEAD_NETWORKS", 1)[0])

    def test_the_lead_is_told_which_networks_it_may_join(self) -> None:
        demo = block(self.text, "orchestra")
        llm = block(self.text, "orchestra-llm")
        self.assertIn("ORCH_LEAD_NETWORKS: memory,secrets,storage", demo)
        self.assertIn("ORCH_LEAD_NETWORKS: memory,secrets,storage,model", llm)


if __name__ == "__main__":
    unittest.main()
