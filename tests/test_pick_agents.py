"""The lead finds a specialist by intent, the way it finds a skill (#198).

The owner's rule: agents are capital, so the next run should not need a plan that happens to
name one. The index answers "who is this for", the catalogue answers "is that version still
the one I hold", and a unit that names an agent itself is never overruled.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from orchestra.agents import store
from orchestra.agents.index import Match
from orchestra.agents.lead import Lead
from orchestra.contracts import TaskContract, UnitAgent
from orchestra.observability import _agent_search_line

CHARTER = "You are an epidemiologist. You separate incidence from prevalence."
METHOD = "State the denominator first."


class RecordingRegistry:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, dict]] = []

    def log(self, kind, unit, payload=None):
        self.rows.append((kind, unit, dict(payload or {})))

    def kinds(self) -> list[str]:
        return [kind for kind, _, _ in self.rows]


class QuietLog:
    def emit(self, *args, **kwargs) -> None:
        return None


class FakeCatalog:
    def __init__(self, rows: list[dict] | None = None) -> None:
        self.rows = list(rows or [])
        self.appended: list[dict] = []

    def next_agent_version(self, role: str, prompt_sha: str) -> int:
        for row in self.rows:
            if row["role"] == role and row["prompt_sha"] == prompt_sha:
                return int(row["version"])
        same = [int(row["version"]) for row in self.rows if row["role"] == role]
        return (max(same) + 1) if same else 1

    def agents(self) -> list[dict]:
        return list(self.rows)

    def append(self, *, session_id, actor, kind, data=None, **kwargs) -> None:
        self.appended.append({"kind": kind, "data": dict(data or {})})
        if kind == "agent_registered":
            self.rows.append(dict(data or {}))


class FakeIndex:
    def __init__(self, match: Match | None, why: str = "") -> None:
        self.match = match
        self.why = why
        self.available = True
        self.asked: list[str] = []
        self.written: list[dict] = []

    def index(self, **fields) -> bool:
        self.written.append(fields)
        return True

    def best(self, task: str):
        self.asked.append(task)
        return self.match, self.why


def a_contract(kind: str = "generic", agent: UnitAgent | None = None) -> TaskContract:
    return TaskContract(
        id="epi-1",
        objective="compare incidence between two populations over one year",
        deliverable="runs/run-pick-0001/artifacts/epi-1.md",
        acceptance=("states the denominator",),
        allowed_tools=("inputs.read", "workspace.write"),
        out_of_scope=("no clinical advice",),
        kind=kind,
        agent=agent,
    )


class PickByIntentTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = store.agents_root(Path(self._tmp.name))
        store.write(
            self.root, name="epidemiologist", description="incidence vs prevalence", charter=CHARTER, method=METHOD
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _lead(self, index: FakeIndex, rows: list[dict] | None = None) -> Lead:
        lead = Lead.__new__(Lead)
        lead.registry = RecordingRegistry()
        lead.log = QuietLog()
        lead.agent_selection = {}
        lead.agent_search = None
        lead._agent_index_obj = index
        lead.config = SimpleNamespace(run_id="run-pick-0001", workspace=Path(self._tmp.name), model_worker="mock")
        lead.catalog = FakeCatalog(rows)
        return lead

    def test_the_index_offers_a_specialist_and_the_unit_runs_as_it(self) -> None:
        lead = self._lead(FakeIndex(Match("epidemiologist", 1, 0.71)), rows=[])
        # The catalogue must already hold the version the index offered: register it as a run
        # would, then let the plan find it.
        lead._register_agent(store.read(self.root, "epidemiologist"), a_contract(), self.root)
        plan = lead._attach_agents([a_contract()])
        self.assertEqual(plan[0].payload["agent"]["charter"], CHARTER)
        self.assertEqual(lead.agent_selection["epi-1"]["chosen_by"], "index")
        self.assertEqual(lead.agent_selection["epi-1"]["version"], 1)
        self.assertEqual(lead.agent_search["chosen"]["epi-1"]["name"], "epidemiologist")
        self.assertEqual(lead.registry.kinds(), ["unit_agent_selected"])

    def test_a_version_the_catalogue_no_longer_holds_is_not_offered(self) -> None:
        lead = self._lead(FakeIndex(Match("epidemiologist", 7, 0.9)), rows=[])
        plan = lead._attach_agents([a_contract()])
        self.assertNotIn("agent", plan[0].payload)
        self.assertIn("not a version the catalogue still holds", lead.agent_search["reason"])
        self.assertEqual(lead.registry.kinds(), [])

    def test_a_unit_that_names_an_agent_is_never_overruled(self) -> None:
        index = FakeIndex(Match("radiologist", 1, 0.99))
        lead = self._lead(index)
        plan = lead._attach_agents([a_contract(agent=UnitAgent("epidemiologist"))])
        self.assertEqual(plan[0].payload["agent"]["name"], "epidemiologist")
        self.assertEqual(lead.agent_selection["epi-1"]["chosen_by"], "contract")
        self.assertEqual(index.asked, [])  # the index was not even asked

    def test_a_curator_unit_is_left_to_its_own_prompt(self) -> None:
        index = FakeIndex(Match("epidemiologist", 1, 0.99))
        lead = self._lead(index)
        plan = lead._attach_agents([a_contract(kind="curate")])
        self.assertNotIn("agent", plan[0].payload)
        self.assertEqual(index.asked, [])

    def test_nothing_near_means_a_plain_worker_and_a_reason(self) -> None:
        lead = self._lead(FakeIndex(None, "nothing scored at least 0.35"))
        plan = lead._attach_agents([a_contract()])
        self.assertNotIn("agent", plan[0].payload)
        self.assertIn("nothing scored", lead.agent_search["reason"])

    def test_the_pick_can_be_turned_off(self) -> None:
        index = FakeIndex(Match("epidemiologist", 1, 0.99))
        lead = self._lead(index)
        with mock.patch.dict(os.environ, {"ORCH_PICK_AGENTS": "0"}):
            plan = lead._attach_agents([a_contract()])
        self.assertNotIn("agent", plan[0].payload)
        self.assertEqual(index.asked, [])
        self.assertIsNone(lead.agent_search)


class ReportTest(unittest.TestCase):
    def test_the_report_says_who_was_picked_and_how(self) -> None:
        line = _agent_search_line({"queried": True, "chosen": {"epi-1": {"name": "epidemiologist"}}})
        self.assertIn("epidemiologist", line)
        self.assertIn("by intent", line)

    def test_the_report_says_when_the_index_offered_nothing(self) -> None:
        line = _agent_search_line({"queried": True, "chosen": {}, "reason": "nothing scored at least 0.35"})
        self.assertIn("nothing offered", line)
        self.assertIn("nothing scored", line)

    def test_without_a_vector_api_the_report_says_so(self) -> None:
        line = _agent_search_line({"queried": False, "reason": "no vector API"})
        self.assertIn("not consulted", line)


if __name__ == "__main__":
    unittest.main()
