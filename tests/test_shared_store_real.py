"""The prefix policy of the shared area, against a real store.

A stub can prove what document we write; only a store can prove what it enforces. These tests
skip cleanly when no store is configured, the same way the publish tests do.

The CI job that runs them creates three identities from :mod:`orchestra.shared_store` - an
admin that makes the bucket, unit ``a`` granted its own prefix and the shared area, unit ``b``
granted the same for its own - and then tries, with ``a``'s credential, to touch ``b``.
"""

import os
import tempfile
import unittest
from pathlib import Path

from orchestra.publish import PublishError, S3Client, S3Config
from orchestra.shared_store import SharedArea

RUN = "ci-shared"
A = f"runs/{RUN}/units/a/"
B = f"runs/{RUN}/units/b/"
SHARED = f"runs/{RUN}/shared/"


def store_from(env, access_key: str, secret_key: str) -> S3Client | None:
    url = env.get("ORCH_S3_URL", "").strip()
    if not url or not access_key or not secret_key:
        return None
    return S3Client(S3Config(
        endpoint=url, access_key=access_key, secret_key=secret_key,
        bucket=env.get("ORCH_S3_BUCKET", "pages").strip() or "pages",
    ))


class PrefixPolicyTests(unittest.TestCase):
    def setUp(self) -> None:
        env = os.environ
        self.unit_a = store_from(env, env.get("ORCH_S3_UNIT_ACCESS_KEY", ""),
                                 env.get("ORCH_S3_UNIT_SECRET_KEY", ""))
        self.unit_b = store_from(env, env.get("ORCH_S3_OTHER_ACCESS_KEY", ""),
                                 env.get("ORCH_S3_OTHER_SECRET_KEY", ""))
        self.admin = store_from(env, env.get("ORCH_S3_ADMIN_ACCESS_KEY", ""),
                                env.get("ORCH_S3_ADMIN_SECRET_KEY", ""))
        if not (self.unit_a and self.unit_b and self.admin):
            self.skipTest("no store with per-unit credentials configured")
        self.admin.ensure_bucket()

    def test_a_unit_writes_its_own_prefix(self) -> None:
        assert self.unit_a is not None
        self.unit_a.put(f"{A}own.txt", b"mine")
        self.assertEqual(self.unit_a.get(f"{A}own.txt"), b"mine")

    def test_a_unit_writes_the_shared_area_when_it_was_granted_it(self) -> None:
        assert self.unit_a is not None
        self.unit_a.put(f"{SHARED}from-a.txt", b"for the others")
        self.assertEqual(self.unit_a.get(f"{SHARED}from-a.txt"), b"for the others")

    def test_a_unit_cannot_write_a_sibling_prefix(self) -> None:
        assert self.unit_a is not None
        with self.assertRaises(PublishError) as caught:
            self.unit_a.put(f"{B}intrusion.txt", b"should not land")
        self.assertIn("403", str(caught.exception))

    def test_a_unit_cannot_read_a_sibling_prefix(self) -> None:
        assert self.unit_b is not None
        assert self.unit_a is not None
        self.unit_b.put(f"{B}private.txt", b"b only")
        with self.assertRaises(PublishError) as caught:
            self.unit_a.get(f"{B}private.txt")
        self.assertIn("403", str(caught.exception))

    def test_a_unit_cannot_escape_the_run_it_belongs_to(self) -> None:
        assert self.unit_a is not None
        with self.assertRaises(PublishError) as caught:
            self.unit_a.put("runs/someone-else/shared/x.txt", b"nope")
        self.assertIn("403", str(caught.exception))

    def test_the_console_credential_reads_what_the_orchestrator_published(self) -> None:
        console = store_from(os.environ, os.environ.get("ORCH_S3_CONSOLE_ACCESS_KEY", ""),
                             os.environ.get("ORCH_S3_CONSOLE_SECRET_KEY", ""))
        if console is None:
            self.skipTest("no console credential configured")
        assert self.admin is not None
        self.admin.put(f"runs/{RUN}/index.html", b"<html>published</html>")
        self.assertEqual(console.get(f"runs/{RUN}/index.html"), b"<html>published</html>")

    def test_the_console_credential_cannot_replace_a_page(self) -> None:
        # The console serves pages to a browser; a console that could write would be able to
        # serve something the run never published.
        console = store_from(os.environ, os.environ.get("ORCH_S3_CONSOLE_ACCESS_KEY", ""),
                             os.environ.get("ORCH_S3_CONSOLE_SECRET_KEY", ""))
        if console is None:
            self.skipTest("no console credential configured")
        with self.assertRaises(PublishError) as caught:
            console.put(f"runs/{RUN}/index.html", b"<html>replaced</html>")
        self.assertIn("403", str(caught.exception))

    def test_the_shared_area_still_obeys_the_write_quota(self) -> None:
        assert self.unit_a is not None
        area = SharedArea(self.unit_a, RUN, quota_bytes=4)
        area.write("small.txt", b"1234")
        from orchestra.sandbox import QuotaExceeded

        with self.assertRaises(QuotaExceeded):
            area.write("more.txt", b"5")


class MintedCredentialTests(unittest.TestCase):
    """A credential minted by the orchestrator, against a real store (#162).

    This is the half the issue is about: the orchestrator's key creates a user, gives it a
    key and a policy scoped to one prefix, and the credential that comes back reaches that
    prefix and nothing else. The store disables IAM write operations by default
    (`-s3.iam.readOnly`), so the job that runs this starts it with write operations on.
    """

    def test_the_orchestrator_mints_a_unit_credential(self) -> None:
        from orchestra.shared_store import IamAdmin, unit_grant

        env = os.environ
        admin = store_from(env, env.get("ORCH_S3_ADMIN_ACCESS_KEY", ""), env.get("ORCH_S3_ADMIN_SECRET_KEY", ""))
        if admin is None:
            self.skipTest("no store with an admin credential configured")
        admin.ensure_bucket()
        bucket = env.get("ORCH_S3_BUCKET", "pages").strip() or "pages"
        credential = IamAdmin(admin.config).mint("ci-minted-unit", unit_grant(RUN, "minted", []), bucket)
        minted = store_from(env, credential.access_key, credential.secret_key)
        assert minted is not None
        # Its own prefix: written and read back with the credential that was just minted.
        minted.put(f"runs/{RUN}/units/minted/own.txt", b"minted")
        self.assertEqual(minted.get(f"runs/{RUN}/units/minted/own.txt"), b"minted")
        # A sibling prefix: refused, because the policy the orchestrator attached says so.
        with self.assertRaises(PublishError) as caught:
            minted.put(f"{B}from-minted.txt", b"should not land")
        self.assertIn("403", str(caught.exception))


class RevocationTests(unittest.TestCase):
    """A credential the orchestrator takes back stops working, against a real store (#159)."""

    def test_a_revoked_credential_is_refused_by_the_store(self) -> None:
        from orchestra.shared_store import IamAdmin, unit_grant

        env = os.environ
        admin = store_from(env, env.get("ORCH_S3_ADMIN_ACCESS_KEY", ""), env.get("ORCH_S3_ADMIN_SECRET_KEY", ""))
        if admin is None:
            self.skipTest("no store with an admin credential configured")
        admin.ensure_bucket()
        bucket = env.get("ORCH_S3_BUCKET", "pages").strip() or "pages"
        name = "ci-revoked-unit"
        credential = IamAdmin(admin.config).mint(name, unit_grant(RUN, "revoked", []), bucket)
        minted = store_from(env, credential.access_key, credential.secret_key)
        assert minted is not None
        minted.put(f"runs/{RUN}/units/revoked/before.txt", b"before")
        self.assertEqual(minted.get(f"runs/{RUN}/units/revoked/before.txt"), b"before")

        IamAdmin(admin.config).revoke(name)

        # The key no longer works: not a delete call that was sent, a credential the store
        # refuses. Reading with it must fail, and it must fail as a refusal, not as a missing
        # object that would mean the credential still worked.
        with self.assertRaises(PublishError) as caught:
            minted.get(f"runs/{RUN}/units/revoked/before.txt")
        self.assertIn("403", str(caught.exception))
        # Revoking twice is not an error: a sweep may meet a credential it already removed.
        self.assertEqual(IamAdmin(admin.config).revoke(name), [])


class LeadMintingTests(unittest.TestCase):
    """A lead mints its own run's units, and nothing else (#162).

    The shared store hands the lead a credential that carries the minting policy, scoped to
    the users of its own run. This is the last thing between the demo and
    `ORCH_SHARED_STORE=1`, so it is proven against the real store rather than a stub.
    """

    def test_a_lead_mints_its_own_units_and_nothing_else(self) -> None:
        from orchestra.shared_store import CredentialError, IamAdmin, lead_grant, minting_policy, unit_grant

        env = os.environ
        admin = store_from(env, env.get("ORCH_S3_ADMIN_ACCESS_KEY", ""), env.get("ORCH_S3_ADMIN_SECRET_KEY", ""))
        if admin is None:
            self.skipTest("no store with an admin credential configured")
        admin.ensure_bucket()
        bucket = env.get("ORCH_S3_BUCKET", "pages").strip() or "pages"
        run = "ci-minting"
        lead = IamAdmin(admin.config).mint(
            f"lead-{run}", lead_grant(run), bucket, iam_policy=minting_policy(run)
        )
        lead_store = S3Config(
            endpoint=env["ORCH_S3_URL"], access_key=lead.access_key, secret_key=lead.secret_key, bucket=bucket
        )
        # Its own unit: allowed, and the credential it gets works.
        credential = IamAdmin(lead_store).mint(f"unit-{run}-a", unit_grant(run, "a", []), bucket)
        minted = store_from(env, credential.access_key, credential.secret_key)
        assert minted is not None
        minted.put(f"runs/{run}/units/a/own.txt", b"mine")
        self.assertEqual(minted.get(f"runs/{run}/units/a/own.txt"), b"mine")
        # Another run's unit: refused, by the resource the policy names.
        with self.assertRaises(CredentialError) as caught:
            IamAdmin(lead_store).mint("unit-other-run-a", unit_grant("other-run", "a", []), bucket)
        self.assertIn("403", str(caught.exception))


class SandboxStoreTests(unittest.TestCase):
    """The sandbox writes the run's shared area to the store, with a real credential.

    This is the half that works today: the orchestrator's own credential, a real store, and a
    path under `runs/<run>/shared/` that lands in the bucket instead of the workspace mount.
    The other half - a credential minted per unit - is ``MintedCredentialTests`` above (#162).
    """

    def test_the_shared_area_is_written_to_the_store(self) -> None:
        from orchestra.sandbox import open_sandbox

        env = dict(os.environ)
        url = env.get("ORCH_S3_URL", "").strip()
        if not url or not env.get("ORCH_S3_ACCESS_KEY"):
            self.skipTest("no store configured")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "workspace").mkdir()
            (root / "inputs").mkdir()
            sandbox = open_sandbox(
                root / "workspace", root / "inputs", 8 * 1024 * 1024,
                env=dict(env, ORCH_SHARED_STORE="1", ORCH_RUN_ID="ci-sandbox"),
            )
            sandbox.write_text("runs/ci-sandbox/shared/from-sandbox.txt", "through the store")
            self.assertEqual(
                sandbox.read_text("runs/ci-sandbox/shared/from-sandbox.txt"), "through the store"
            )
            # And it is really in the store, not in the directory the sandbox was given.
            self.assertFalse(
                (root / "workspace" / "runs" / "ci-sandbox" / "shared" / "from-sandbox.txt").exists()
            )


if __name__ == "__main__":
    unittest.main()
