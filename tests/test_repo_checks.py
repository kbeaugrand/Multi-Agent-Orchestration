"""The repository's own checks are configuration, and configuration drifts (#263).

The CI runner has no PyYAML, so these read the files as text, the way the compose tests do: what
is asserted is that the pieces a person relies on are actually there - the ecosystems, the jobs,
the reasons for each waiver - not that YAML parses.
"""

from __future__ import annotations

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def text(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


class DependabotTest(unittest.TestCase):
    """Dependabot covers the ecosystems this repository actually has (#263)."""

    def setUp(self) -> None:
        self.body = text(".github/dependabot.yml")

    def test_every_ecosystem_the_repository_has_is_watched(self) -> None:
        for ecosystem in ("pip", "github-actions", "docker"):
            self.assertIn(f"package-ecosystem: {ecosystem}", self.body)

    def test_the_images_compose_runs_are_watched(self) -> None:
        # One entry reads `docker/` (the Dockerfile stages), one reads `/` with the compose
        # ecosystem: `docker` alone only looks at Dockerfiles and Kubernetes manifests, and an
        # entry for `/` failed with "No Dockerfiles nor Kubernetes YAML found in /".
        self.assertIn('directory: "/docker"', self.body)
        self.assertIn("package-ecosystem: docker-compose", self.body)
        self.assertIn('directory: "/"', self.body)

    def test_updates_are_weekly_and_limited(self) -> None:
        # A daily cadence fills the board with dependency pull requests nobody reads; an
        # unlimited one does it faster.
        self.assertIn("interval: weekly", self.body)
        self.assertIn("open-pull-requests-limit", self.body)
        self.assertNotIn("interval: daily", self.body)

    def test_patch_and_minor_are_grouped_and_majors_are_not(self) -> None:
        self.assertIn('update-types: ["minor", "patch"]', self.body)

    def test_no_npm_entry_until_a_manifest_exists(self) -> None:
        # The MCP servers come from the internal registry at approval time (#260); an npm entry
        # with no package.json would only make Dependabot fail to find one.
        self.assertNotIn("package-ecosystem: npm", self.body)


class SecurityWorkflowTest(unittest.TestCase):
    """Each check is its own job, so a failure names which one fired (#263)."""

    def setUp(self) -> None:
        self.body = text(".github/workflows/security.yml")

    def test_it_runs_on_pull_requests_on_main_and_on_a_schedule(self) -> None:
        self.assertIn("pull_request:", self.body)
        self.assertIn("branches: [main]", self.body)
        self.assertIn("cron:", self.body)

    def test_the_four_jobs_exist(self) -> None:
        for name in ("dependencies (pip-audit)", "static analysis (bandit)", "secret scan (gitleaks)", "coverage"):
            self.assertIn(name, self.body)

    def test_the_secret_scan_uses_the_reviewed_allowlists(self) -> None:
        self.assertIn("--config .gitleaks.toml", self.body)

    def test_the_secret_scan_reads_the_whole_history_and_redacts(self) -> None:
        # A secret removed in a later commit is still a leaked secret, and the log of a public
        # repository must not repeat the finding.
        self.assertIn("fetch-depth: 0", self.body)
        self.assertIn("--redact", self.body)

    def test_the_audit_covers_this_project_and_not_the_runner_image(self) -> None:
        self.assertIn("python -m venv /tmp/audit", self.body)
        self.assertIn("pip-audit --requirement", self.body)

    def test_the_coverage_number_reaches_the_pull_request(self) -> None:
        # A number that only exists in a job log is a number nobody reads in review.
        self.assertIn("pull-requests: write", self.body)
        self.assertIn("GITHUB_STEP_SUMMARY", self.body)
        self.assertIn("repos/${GITHUB_REPOSITORY}/issues/", self.body)

    def test_it_asks_for_no_write_access_it_does_not_use(self) -> None:
        self.assertIn("permissions:", self.body)
        self.assertIn("contents: read", self.body)


class BanditWaiversTest(unittest.TestCase):
    """A waiver without a reason is a hole (#263)."""

    def setUp(self) -> None:
        self.body = text(".github/bandit.yaml")

    def test_every_skipped_test_is_explained(self) -> None:
        import re

        skips = re.findall(r"^\s*-\s*(B\d+)\s*$", self.body, re.MULTILINE)
        self.assertTrue(skips, "the waiver file names no test")
        for skip in skips:
            # Each id is preceded by comment lines saying why it is safe here.
            before = self.body.split(f"- {skip}", 1)[0]
            tail = before.rstrip().splitlines()[-3:]
            self.assertTrue(
                any(line.strip().startswith("#") for line in tail),
                f"{skip} is waived without a reason",
            )

    def test_the_dangerous_categories_are_not_waived(self) -> None:
        # A gate that waives everything is not a gate.
        for skip in ("B102", "B301", "B307", "B602", "B605"):
            self.assertNotIn(f"- {skip}", self.body)


class SecretScanAllowlistTest(unittest.TestCase):
    """Every allowlist entry is a reviewed decision, not a blind spot (#263)."""

    def setUp(self) -> None:
        self.body = text(".gitleaks.toml")

    def test_the_default_ruleset_is_extended_not_replaced(self) -> None:
        self.assertIn("useDefault = true", self.body)

    def test_each_allowlist_says_what_it_covers_and_why(self) -> None:
        import re

        blocks = re.findall(r"\[\[allowlists\]\](.*?)(?=\[\[|\Z)", self.body, re.DOTALL)
        self.assertGreaterEqual(len(blocks), 2)
        for block in blocks:
            self.assertIn("description", block)
            self.assertTrue("paths" in block or "regexes" in block, block)

    def test_the_demo_corpus_is_covered(self) -> None:
        # Its fake credentials are the material the agents analyse; a scan that fails on them
        # would be switched off within a week.
        self.assertIn("data/sample_repo/", self.body)


class SecurityPolicyTest(unittest.TestCase):
    def test_it_says_how_to_report_privately(self) -> None:
        body = text("SECURITY.md")
        self.assertIn("Report a vulnerability", body)
        self.assertIn("in scope", body.lower())
        self.assertIn("Dependabot", body)


class OperationsDocTest(unittest.TestCase):
    def test_the_checks_are_explained_where_a_maintainer_looks(self) -> None:
        body = text("docs/operations.md")
        self.assertIn("What GitHub checks", body)
        self.assertIn(".github/bandit.yaml", body)


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
