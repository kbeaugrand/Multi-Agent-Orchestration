"""The prefix policy of the shared area, against a real store.

A stub can prove what document we write; only a store can prove what it enforces. These tests
skip cleanly when no store is configured, the same way the publish tests do.

The CI job that runs them creates three identities from :mod:`orchestra.shared_store` - an
admin that makes the bucket, unit ``a`` granted its own prefix and the shared area, unit ``b``
granted the same for its own - and then tries, with ``a``'s credential, to touch ``b``.
"""

import os
import unittest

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
    """The credential the orchestrator mints, against a real store.

    This is the path a unit actually takes: the orchestrator holds the admin key, mints a
    narrow credential through the store's IAM API, and hands it to the container. A stub can
    prove the request we send; only a store can prove the credential it hands back reaches the
    unit's own prefix and nothing else.
    """

    def setUp(self) -> None:
        env = os.environ
        self.admin = store_from(env, env.get("ORCH_S3_ACCESS_KEY", ""),
                                env.get("ORCH_S3_SECRET_KEY", ""))
        if self.admin is None:
            self.skipTest("no store with an admin credential configured")
        self.admin.ensure_bucket()

    def test_the_orchestrator_mints_a_credential_that_reaches_only_its_unit(self) -> None:
        from orchestra.execution import store_access

        plain, secret = store_access("ci-mint", "minted", [], env=dict(os.environ))
        self.assertEqual(plain.get("ORCH_SHARED_STORE"), "1")
        client = S3Client(S3Config(
            endpoint=plain["ORCH_S3_URL"],
            access_key=secret["ORCH_S3_ACCESS_KEY"],
            secret_key=secret["ORCH_S3_SECRET_KEY"],
            bucket=plain["ORCH_S3_BUCKET"],
        ))
        mine = "runs/ci-mint/units/minted/mine.txt"
        client.put(mine, b"mine")
        self.assertEqual(client.get(mine), b"mine")
        # And the minted credential is narrow: a sibling prefix is refused, by the store.
        with self.assertRaises(PublishError) as caught:
            client.put("runs/ci-mint/units/other/x.txt", b"nope")
        self.assertIn("403", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
