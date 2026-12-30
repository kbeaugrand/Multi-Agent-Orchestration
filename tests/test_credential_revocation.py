"""A credential is taken back when its unit is done, and when its run ends (#159).

The store's IAM is the only thing that can say a credential no longer works, so the proof
that matters is against a real store (``tests/test_shared_store_real.py``). What is asserted
here is the bookkeeping around it: the ledger, the revoke call, and a sweep that is safe to
run twice and safe to run after a run was killed.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from orchestra import shared_store
from orchestra.shared_store import (
    CredentialError,
    credentials_for,
    forget_credential,
    ledger_path,
    record_credential,
    sweep,
)


class LedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_minted_credential_is_written_down_before_it_is_handed_over(self) -> None:
        record_credential(self.workspace, "run-1", name="unit-run-1-a", unit_id="a", access_key="AK1")
        entries = credentials_for(self.workspace, "run-1")
        self.assertEqual([entry["name"] for entry in entries], ["unit-run-1-a"])
        self.assertEqual(entries[0]["unit"], "a")
        # The secret is never written: the ledger says what exists, not how to use it.
        self.assertNotIn("secret", json.dumps(entries).lower())

    def test_the_same_name_is_one_entry_not_two(self) -> None:
        record_credential(self.workspace, "run-1", name="unit-run-1-a", unit_id="a", access_key="AK1")
        record_credential(self.workspace, "run-1", name="unit-run-1-a", unit_id="a", access_key="AK2")
        entries = credentials_for(self.workspace, "run-1")
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["access_key"], "AK2")

    def test_a_revoked_credential_leaves_the_ledger(self) -> None:
        record_credential(self.workspace, "run-1", name="unit-run-1-a", unit_id="a", access_key="AK1")
        forget_credential(self.workspace, "run-1", "unit-run-1-a")
        self.assertEqual(credentials_for(self.workspace, "run-1"), [])

    def test_a_run_with_no_ledger_has_nothing_live(self) -> None:
        self.assertEqual(credentials_for(self.workspace, "run-never-ran"), [])
        self.assertEqual(ledger_path(self.workspace, "run-never-ran").name, shared_store.CREDENTIALS_FILE)

    def test_an_unreadable_ledger_reads_as_nothing_rather_than_crashing(self) -> None:
        path = ledger_path(self.workspace, "run-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not json", encoding="utf-8")
        self.assertEqual(credentials_for(self.workspace, "run-1"), [])


class FakeAdmin:
    """The store's IAM, as far as the sweep uses it: a user that may or may not still exist."""

    def __init__(self, refuse: set[str] | None = None) -> None:
        self.refuse = refuse or set()
        self.revoked: list[str] = []

    def revoke(self, name: str) -> list[str]:
        if name in self.refuse:
            raise CredentialError(f"the store refused DeleteUser: HTTP 403 AccessDenied {name}")
        self.revoked.append(name)
        return ["user"]


class SweepTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        record_credential(self.workspace, "run-1", name="unit-run-1-a", unit_id="a", access_key="AK1")
        record_credential(self.workspace, "run-1", name="unit-run-1-b", unit_id="b", access_key="AK2")
        record_credential(self.workspace, "run-2", name="unit-run-2-a", unit_id="a", access_key="AK3")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_sweep_revokes_what_this_run_still_has_live(self) -> None:
        admin = FakeAdmin()
        outcome = sweep(admin, self.workspace, "run-1")
        self.assertEqual(sorted(admin.revoked), ["unit-run-1-a", "unit-run-1-b"])
        self.assertEqual(outcome["refused"], {})
        self.assertEqual(credentials_for(self.workspace, "run-1"), [])
        # Another run's credentials are not this sweep's business.
        self.assertEqual(len(credentials_for(self.workspace, "run-2")), 1)

    def test_the_sweep_is_idempotent(self) -> None:
        admin = FakeAdmin()
        sweep(admin, self.workspace, "run-1")
        second = sweep(admin, self.workspace, "run-1")
        self.assertEqual(second, {"revoked": {}, "refused": {}})
        self.assertEqual(len(admin.revoked), 2)  # nothing was revoked twice

    def test_a_refusal_is_reported_and_the_rest_is_still_revoked(self) -> None:
        admin = FakeAdmin(refuse={"unit-run-1-a"})
        outcome = sweep(admin, self.workspace, "run-1")
        self.assertEqual(list(outcome["refused"]), ["unit-run-1-a"])
        self.assertIn("AccessDenied", outcome["refused"]["unit-run-1-a"])
        self.assertEqual(admin.revoked, ["unit-run-1-b"])
        # The one that could not be revoked stays on the ledger, so the next sweep tries again.
        self.assertEqual([entry["name"] for entry in credentials_for(self.workspace, "run-1")], ["unit-run-1-a"])


class MintingPolicyTest(unittest.TestCase):
    """What a lead may do through the store's IAM: its own run's units, nothing else (#162)."""

    def test_the_policy_names_the_run_s_unit_users_and_no_other(self) -> None:
        from orchestra.shared_store import minting_policy, unit_user_prefix

        document = json.loads(minting_policy("run-1"))
        statement = document["Statement"][0]
        self.assertEqual(statement["Effect"], "Allow")
        self.assertIn("iam:CreateUser", statement["Action"])
        self.assertIn("iam:DeleteUser", statement["Action"])
        self.assertEqual(statement["Resource"], [f"arn:aws:iam:::user/{unit_user_prefix('run-1')}*"])
        # A wildcard over every user would be the admin key by another name.
        self.assertNotIn("*", statement["Resource"])

    def test_the_unit_user_prefix_is_the_run_and_nothing_shared(self) -> None:
        from orchestra.shared_store import unit_user_prefix

        self.assertEqual(unit_user_prefix("run-1"), "unit-run-1-")
        self.assertNotEqual(unit_user_prefix("run-1"), unit_user_prefix("run-11"))

    def test_minting_attaches_the_policy_under_its_own_name(self) -> None:
        from orchestra.publish import S3Config

        calls: list[tuple[str, dict[str, str]]] = []

        def recorder(action: str, params: dict[str, str]) -> str:
            calls.append((action, dict(params)))
            if action == "CreateAccessKey":
                return "<AccessKeyId>AK</AccessKeyId><SecretAccessKey>S</SecretAccessKey>"
            return "<ok/>"

        admin = shared_store.IamAdmin(
            S3Config(
                endpoint="http://seaweedfs:8333",
                access_key="admin",
                secret_key=os.environ.get("ORCH_TEST_STORE_SECRET", "stand-in"),  # noqa: S106
                bucket="pages",
            )
        )
        admin._call = recorder  # type: ignore[method-assign]
        admin.mint(
            "lead-run-1",
            shared_store.lead_grant("run-1"),
            "pages",
            iam_policy=shared_store.minting_policy("run-1"),
        )
        policies = [(call[1].get("PolicyName"), call[1].get("PolicyDocument")) for call in calls
                    if call[0] == "PutUserPolicy"]
        self.assertEqual([name for name, _ in policies], ["shared-area", shared_store.MINTING_POLICY])
        self.assertIn("iam:CreateUser", policies[1][1])


class RevokeCallTest(unittest.TestCase):
    """The IAM calls one revocation makes, against a fake store."""

    def _admin(
        self,
        calls: list[tuple[str, dict[str, str]]],
        *,
        keys: tuple[str, ...] = ("AK1",),
        policies: tuple[str, ...] = ("shared-area",),
        exists: bool = True,
    ):
        from datetime import datetime, timezone

        from orchestra.publish import S3Config

        class Response:
            def __init__(self, body: str) -> None:
                self.body = body

            def read(self) -> bytes:
                return self.body.encode()

            def __enter__(self) -> Response:
                return self

            def __exit__(self, *args) -> bool:
                return False

        def opener(request, timeout=None):
            import urllib.parse

            body = urllib.parse.parse_qs((request.data or b"").decode())
            action = (body.get("Action") or [""])[0]
            calls.append((action, {key: value[0] for key, value in body.items()}))
            if action == "ListAccessKeys":
                return Response("<ListAccessKeysResponse>" + "".join(
                    f"<AccessKeyId>{key}</AccessKeyId>" for key in keys) + "</ListAccessKeysResponse>")
            if action == "ListUserPolicies":
                return Response("<ListUserPoliciesResponse>" + "".join(
                    f"<member>{name}</member>" for name in policies) + "</ListUserPoliciesResponse>")
            if action == "GetUser" and not exists:
                import io
                import urllib.error

                raise urllib.error.HTTPError(
                    request.full_url, 404, "not found", {},
                    io.BytesIO(b"<Error><Code>NoSuchEntity</Code></Error>"))
            return Response("<ok/>")

        config = S3Config(
            endpoint="http://seaweedfs:8333",
            access_key="admin",
            secret_key=os.environ.get("ORCH_TEST_STORE_SECRET", "stand-in"),  # noqa: S106 - not a credential
            bucket="pages",
        )
        return shared_store.IamAdmin(
            config, opener=opener, now=lambda: datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)
        )

    def test_revoking_deletes_the_keys_the_policy_and_the_user(self) -> None:
        calls: list[tuple[str, dict[str, str]]] = []
        done = self._admin(calls).revoke("unit-run-1-a")
        self.assertEqual(
            [action for action, _ in calls],
            [
                "ListAccessKeys",
                "DeleteAccessKey",
                "ListUserPolicies",
                "DeleteUserPolicy",
                "GetUser",
                "DeleteUser",
            ],
        )
        self.assertEqual(calls[1][1]["AccessKeyId"], "AK1")
        self.assertIn("user", done)

    def test_revoking_a_user_that_is_already_gone_does_nothing(self) -> None:
        calls: list[tuple[str, dict[str, str]]] = []
        done = self._admin(calls, keys=(), policies=(), exists=False).revoke("unit-run-1-a")
        self.assertEqual(done, [])
        self.assertNotIn("DeleteUser", [action for action, _ in calls])


if __name__ == "__main__":
    unittest.main()
