"""The profile files: written by the agent, kept small, and refused rather than truncated (#179).

Kevin's request: the agent keeps `SOUL.md` and `IDENTITY.md` current from its interactions, and
`USER.md` holds what it knows about the person. These tests hold the two properties that make
that safe to hand to an agent - the budgets are refusals, and every write is a catalogue row -
and the property that makes it useful: the prompt carries them every run, including the
first-run ritual when there is nothing yet.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.contracts import ContractError, parse_profile
from orchestra.profile import FILES, Profile, ProfileError


class ProfileTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "profile"
        self.addCleanup(self._tmp.cleanup)
        self.profile = Profile(self.root)

    def test_a_file_over_its_budget_is_refused_not_truncated(self) -> None:
        budget = FILES["identity"][1]
        with self.assertRaises(ProfileError) as ctx:
            self.profile.write("identity", "x" * (budget + 1))
        self.assertIn(str(budget), str(ctx.exception))
        self.assertFalse(self.profile.path("identity").exists())
        self.profile.write("identity", "x" * budget)
        self.assertEqual(len(self.profile.read("identity")), budget)

    def test_a_profile_file_is_readable_by_its_owner_only(self) -> None:
        """What the agent knows about the person is not the box's business (#411)."""
        import stat

        self.profile.write("user", "Kevin, Paris, works on a multi-agent demo.")
        mode = stat.S_IMODE(self.profile.path("user").stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_a_file_cannot_be_emptied(self) -> None:
        self.profile.write("soul", "Dry, direct, no enthusiasm.")
        with self.assertRaises(ProfileError):
            self.profile.write("soul", "   ")
        self.assertEqual(self.profile.read("soul"), "Dry, direct, no enthusiasm.")

    def test_an_unknown_file_is_refused_by_name(self) -> None:
        with self.assertRaises(ProfileError):
            self.profile.write("mood", "sunny")

    def test_each_write_returns_the_digest_the_record_names(self) -> None:
        digest = self.profile.write("user", "Always answer in French.")
        self.assertEqual(self.profile.digests()["user"], digest)
        self.assertNotIn("soul", self.profile.digests())

    def test_the_first_run_asks_and_a_written_profile_does_not(self) -> None:
        self.assertFalse(self.profile.exists())
        first = self.profile.render()
        self.assertIn("No profile is written yet", first)
        self.assertIn("profile", first)
        self.profile.write("identity", "Name: Atlas")
        later = self.profile.render()
        self.assertIn("Name: Atlas", later)
        self.assertNotIn("No profile is written yet", later)
        # What is still missing is named, so the agent fills it when the conversation allows.
        self.assertIn("SOUL.md", later)


class ParseProfileTest(unittest.TestCase):
    def test_a_proposal_is_checked_before_it_is_written(self) -> None:
        reply = json.dumps({"reply": "Noted.", "profile": {"identity": "Name: Atlas"}})
        self.assertEqual(parse_profile(reply), {"identity": "Name: Atlas"})

    def test_a_malformed_proposal_is_a_contract_error(self) -> None:
        for proposal in (
            {"profile": "Atlas"},
            {"profile": {}},
            {"profile": {"mood": "sunny"}},
            {"profile": {"identity": ""}},
            {"profile": {"identity": 42}},
            {"profile": {"identity": "x" * 5000}},
        ):
            with self.subTest(proposal=proposal), self.assertRaises(ContractError):
                parse_profile(json.dumps({"reply": "ok", **proposal}))

    def test_a_reply_without_a_proposal_yields_nothing(self) -> None:
        self.assertEqual(parse_profile(json.dumps({"reply": "ok"})), {})


class LeadWritesTheProfileTest(unittest.TestCase):
    """The agent updates the files itself, and the change is visible in the catalogue."""

    def _chat(self, run_id: str, task: str, reply: dict, **env: str):
        from orchestra.agents.lead import Lead
        from orchestra.config import Config

        variables = {
            "ORCH_PROVIDER": "mock",
            "ORCH_WORKSPACE": str(self.root),
            "ORCH_INPUTS": str(self.root),
            "ORCH_RUN_ID": run_id,
            **env,
        }
        with mock.patch.dict(os.environ, variables, clear=True):
            lead = Lead(Config.from_env(), task)
            provider = mock.Mock()
            provider.complete.return_value = mock.Mock(
                text=json.dumps(reply), model="mock-lead", tokens_in=1, tokens_out=1
            )
            try:
                with mock.patch.object(lead, "provider", provider):
                    result = lead.execute()
                return result, provider, lead
            finally:
                lead.registry.close()
                lead.catalog.close()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_the_first_reply_can_write_the_identity_and_the_soul(self) -> None:
        result, _, _ = self._chat(
            "chat-01",
            "je m'appelle Kevin, tutoie-moi",
            {
                "reply": "Entendu, Kevin.",
                "profile": {
                    "identity": "Name: Atlas",
                    "soul": "Tutoiement. Réponses courtes, sans emphase.",
                },
            },
        )
        self.assertEqual(result["reply"], "Entendu, Kevin.")
        profile = Profile(self.root / "profile")
        self.assertIn("Atlas", profile.read("identity"))
        self.assertIn("Tutoiement", profile.read("soul"))

    def test_a_refused_proposal_says_so_and_the_run_still_answers(self) -> None:
        result, _, lead = self._chat(
            "chat-02",
            "voici comment tu dois parler",
            {"reply": "Compris.", "profile": {"soul": "x" * (FILES["soul"][1] + 10)}},
        )
        # The reply is still the reply, and the refusal is appended to it: a person must
        # not be told their preference was taken when it was not.
        self.assertTrue(result["reply"].startswith("Compris."))
        self.assertIn("Profile not updated (soul)", result["reply"])
        self.assertFalse((self.root / "profile" / "SOUL.md").exists())

    def test_the_next_run_reads_the_profile_in_its_prompt(self) -> None:
        Profile(self.root / "profile").write("user", "Always answer in French.")
        _, provider, _ = self._chat("chat-03", "bonjour", {"reply": "Salut."})
        prompt = provider.complete.call_args.kwargs["user"]
        self.assertIn("Always answer in French.", prompt)


if __name__ == "__main__":
    unittest.main()
