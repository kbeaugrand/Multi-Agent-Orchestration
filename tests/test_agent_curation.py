"""Curation over agents (#198): duplicates and superseded versions, decided by the lead.

The catalogue can list agents; only a judgement can say two of them are the same specialist
written twice. What is asserted here is the rule around that judgement: nothing is erased, the
newest version of a name cannot be retired into an empty shelf, and a proposal that names
something the catalogue does not hold is refused with its reason.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents import store
from orchestra.agents.lead import Lead
from orchestra.catalog import open_catalog

CHARTER = "You are an epidemiologist. You separate incidence from prevalence."


class RecordingRegistry:
    def __init__(self) -> None:
        self.rows: list[tuple[str, dict]] = []

    def log(self, kind, unit, payload=None):
        self.rows.append((kind, dict(payload or {})))

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.rows]


class QuietLog:
    def emit(self, *args, **kwargs) -> None:
        return None


class FakeIndex:
    def __init__(self) -> None:
        self.dropped: list[tuple[str, int]] = []
        self.available = False

    def drop(self, name: str, version: int) -> bool:
        self.dropped.append((name, version))
        return True

    def best(self, task: str):
        return None, "not consulted"

    def index(self, **fields) -> bool:
        return True


class Recorder:
    """A provider that answers the review with what the test wants it to propose."""

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)

    def complete(self, *, tag, system, user, model=None, metadata=None):
        return SimpleNamespace(text=self.replies.pop(0), model=model or "mock", tokens_in=1, tokens_out=1)


def make_lead(tmp: Path, index: FakeIndex) -> Lead:
    lead = Lead.__new__(Lead)
    lead.registry = RecordingRegistry()
    lead.log = QuietLog()
    lead.task = "curate"
    lead.config = SimpleNamespace(run_id="run-curate-0001", workspace=tmp, model_lead="mock")
    lead.catalog = mock.Mock()
    lead.catalog.call = mock.MagicMock()
    lead.catalog.call.return_value.__enter__ = lambda self: self
    lead.catalog.call.return_value.__exit__ = lambda self, *args: False
    lead.catalog.agents.return_value = []
    lead.catalog.append = mock.Mock()
    lead._agent_index_obj = index
    lead._redactor = lambda: (lambda text: text)
    lead.budget = SimpleNamespace(
        check_wallclock=lambda: None, check_tokens=lambda: None, charge_tokens=lambda a, b: None
    )
    return lead


def two_versions(root: Path) -> list[dict]:
    """One specialist with two versions, as a run that improved it would leave them."""
    rows = []
    for version, charter in ((1, CHARTER), (2, CHARTER + " Also: age.")):
        record = store.write_version(
            root, name="epidemiologist", version=version, description="incidence vs prevalence", charter=charter
        )
        rows.append(
            {
                "role": "epidemiologist",
                "version": version,
                "prompt_path": f"{record.path}/{store.AGENT_FILE}",
                "prompt_sha": record.digest,
                "gate": "active",
            }
        )
    return rows


class ReviewTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        store_root = store.agents_root(self.root)
        self.rows = two_versions(store_root)
        self.index = FakeIndex()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _lead(self, *replies: str) -> Lead:
        lead = make_lead(self.root, self.index)
        lead.catalog.agents.return_value = list(self.rows)
        lead.provider = Recorder(*replies)
        return lead

    def test_a_superseded_version_is_retired_and_nothing_is_erased(self) -> None:
        lead = self._lead(json.dumps({"agent_proposals": [
            {"action": "retire", "name": "epidemiologist", "version": 1, "why": "v2 supersedes it"}
        ]}))
        lead.review_agents()
        retired = [call.kwargs for call in lead.catalog.append.call_args_list if call.kwargs["kind"] == "agent_retired"]
        self.assertEqual(len(retired), 1)
        self.assertEqual(retired[0]["data"]["role"], "epidemiologist")
        self.assertEqual(retired[0]["data"]["version"], 1)
        self.assertEqual(self.index.dropped, [("epidemiologist", 1)])
        # The words of the retired version are still on disk: a retirement is a decision, not
        # a deletion.
        self.assertTrue(store.read_version(store.agents_root(self.root), "epidemiologist", 1).charter)

    def test_the_newest_version_of_a_name_is_not_retired(self) -> None:
        lead = self._lead(json.dumps({"agent_proposals": [
            {"action": "retire", "name": "epidemiologist", "version": 2, "why": "I prefer v1"}
        ]}))
        lead.review_agents()
        retired = [c.kwargs for c in lead.catalog.append.call_args_list if c.kwargs["kind"] == "agent_retired"]
        self.assertEqual(retired, [])
        self.assertEqual(lead.registry.kinds(), ["knowledge_reorganised"])
        self.assertFalse(lead.registry.rows[0][1]["accepted"])

    def test_a_proposal_that_names_nothing_in_the_catalogue_is_refused(self) -> None:
        lead = self._lead(json.dumps({"agent_proposals": [
            {"action": "retire", "name": "radiologist", "version": 1, "why": "duplicate"}
        ]}))
        lead.review_agents()
        retired = [c.kwargs for c in lead.catalog.append.call_args_list if c.kwargs["kind"] == "agent_retired"]
        self.assertEqual(retired, [])
        self.assertIn("not in the catalogue", lead.registry.rows[0][1]["detail"])

    def test_a_proposal_without_a_reason_is_refused(self) -> None:
        lead = self._lead(json.dumps({"agent_proposals": [
            {"action": "retire", "name": "epidemiologist", "version": 1}
        ]}))
        lead.review_agents()
        retired = [c.kwargs for c in lead.catalog.append.call_args_list if c.kwargs["kind"] == "agent_retired"]
        self.assertEqual(retired, [])
        self.assertIn("invalid agent proposal", lead.registry.rows[0][1]["detail"])

    def test_an_answer_that_is_not_a_bounded_list_is_refused(self) -> None:
        lead = self._lead("nothing to say")
        lead.review_agents()
        self.assertIn("agent_review_rejected", lead.registry.kinds())
        retired = [c.kwargs for c in lead.catalog.append.call_args_list if c.kwargs["kind"] == "agent_retired"]
        self.assertEqual(retired, [])

    def test_a_single_agent_is_not_reviewed(self) -> None:
        lead = self._lead()
        lead.catalog.agents.return_value = self.rows[:1]
        lead.review_agents()
        self.assertEqual(lead.registry.rows, [])

    def test_the_fixed_roles_are_not_curated(self) -> None:
        # The five role definitions live in the same table; a role is not a specialist and
        # curation must not touch it.
        lead = self._lead()
        lead.catalog.agents.return_value = [
            {"role": "worker", "version": 1, "prompt_path": "src/orchestra/prompts/worker.md", "gate": "active"},
            {"role": "lead", "version": 1, "prompt_path": "src/orchestra/prompts/lead.md", "gate": "active"},
        ]
        lead.review_agents()
        self.assertEqual(lead.registry.rows, [])


class CatalogueRetirementTest(unittest.TestCase):
    """The catalogue keeps the decision, so a selection can leave a retired version out."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_retired_version_is_marked_not_deleted(self) -> None:
        catalog = open_catalog(self.workspace)
        try:
            for version in (1, 2):
                catalog.append(
                    session_id="run-1",
                    actor="orchestrator",
                    kind="agent_registered",
                    data={
                        "role": "epidemiologist",
                        "version": version,
                        "prompt_path": f"agents/epidemiologist/versions/v{version}/AGENT.md",
                        "prompt_sha": f"sha{version}",
                        "model": "mock",
                        "tools": [],
                    },
                )
            catalog.append(
                session_id="run-1",
                actor="curator",
                kind="agent_retired",
                data={"role": "epidemiologist", "version": 1, "why": "superseded"},
            )
            rows = [row for row in catalog.agents() if row["role"] == "epidemiologist"]
        finally:
            catalog.close()
        self.assertEqual([(row["version"], row["gate"]) for row in rows], [(1, "retired"), (2, "active")])

    def test_a_catalogue_written_before_the_column_still_opens(self) -> None:
        import sqlite3

        path = self.workspace / "state" / "catalog.sqlite"
        path.parent.mkdir(parents=True, exist_ok=True)
        legacy = sqlite3.connect(path)
        legacy.executescript(
            "CREATE TABLE agents (role TEXT NOT NULL, version INTEGER NOT NULL, prompt_path TEXT NOT NULL,"
            " prompt_sha TEXT NOT NULL, model TEXT NOT NULL DEFAULT '', tools TEXT NOT NULL DEFAULT '[]',"
            " created_at TEXT NOT NULL, PRIMARY KEY (role, version));"
        )
        legacy.commit()
        legacy.close()
        catalog = open_catalog(self.workspace)
        try:
            catalog.append(
                session_id="run-1",
                actor="curator",
                kind="agent_retired",
                data={"role": "epidemiologist", "version": 1, "why": "superseded"},
            )
        finally:
            catalog.close()
        self.assertTrue(path.is_file())


if __name__ == "__main__":
    unittest.main()
