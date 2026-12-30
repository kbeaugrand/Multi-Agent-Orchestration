"""The supervisor is what a person starts, and the operator container is not it.

Kevin's requirement (#166): the orchestrator, the lead and every worker get only the files
they need. The lead's list is in `orchestra.roles`; the supervisor's is its compose service,
which is why this file asserts the compose side of the same claim.

CI has no PyYAML, so these tests read the file the way the other compose tests do.
"""

from __future__ import annotations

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


class SupervisorServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")

    def test_the_supervisor_mounts_the_workspace_it_hands_over_and_the_queue(self) -> None:
        # The workspace is there for ownership, not for work: the lead's directories are
        # created and chowned by the supervisor, because a bind source Docker creates is a
        # root-owned empty directory the lead cannot write.
        for name in ("orchestra", "orchestra-llm"):
            with self.subTest(service=name):
                self.assertEqual(
                    volumes(block(self.text, name)),
                    ["workspace:/workspace", "queue:/queue"],
                )

    def test_the_operator_container_keeps_the_workspace_it_needs(self) -> None:
        # catalog, skills, vault, schedule, export, report, mcp and isolation-check all read
        # or write the checkout. They are commands, not runs, so they get their own service,
        # and they take the shared runtime's mounts rather than a list of their own.
        shared = self.text[self.text.index("x-orchestra: &orchestra") : self.text.index("\nservices:")]
        self.assertIn("- workspace:/workspace", shared)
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
        anchors = [
            word[1:]
            for line in text.splitlines()
            for word in line.split()
            if word.startswith("&")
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

    def test_the_lead_is_told_which_networks_it_may_join(self) -> None:
        demo = block(self.text, "orchestra")
        llm = block(self.text, "orchestra-llm")
        self.assertIn("ORCH_LEAD_NETWORKS: memory,secrets,storage", demo)
        self.assertIn("ORCH_LEAD_NETWORKS: memory,secrets,storage,model", llm)


if __name__ == "__main__":
    unittest.main()
