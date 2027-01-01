"""The shared area of a run, and the grants that bound each agent's reach into it."""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra import cli
from orchestra.publish import S3Client, S3Config
from orchestra.sandbox import PathEscape, QuotaExceeded
from orchestra.shared_store import (
    Grant,
    Identity,
    SharedArea,
    SharedStoreUnavailable,
    area_from_env,
    attachments_grants,
    bucket_grants,
    console_grant,
    identities_document,
    key,
    lead_grant,
    memory_grant,
    policy_document,
    shared_prefix,
    unit_grant,
    unit_prefix,
)

ACCESS = "unit-access-key"
SECRET = "unit-secret-key"  # noqa: S105 - a fixture, not a secret
BUCKET = "pages"


class FakeStore:
    """A store that keeps what it was given, and records every call."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def __call__(self, request, timeout=None):
        import io

        method = request.get_method()
        path = request.full_url.split("/", 3)[3]
        object_key = path.split("/", 1)[1]
        self.calls.append((method, object_key))
        if method == "PUT":
            self.objects[object_key] = request.data or b""
        elif object_key not in self.objects:
            import urllib.error

            raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, io.BytesIO(b""))

        body = self.objects.get(object_key, b"")

        class Response:
            def read(self):
                return body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return Response()


def client(store):
    config = S3Config(endpoint="http://seaweedfs:8333", access_key=ACCESS, secret_key=SECRET, bucket=BUCKET)
    return S3Client(config, opener=store)


class KeyTests(unittest.TestCase):
    def test_the_shared_area_of_a_run_is_a_prefix_of_that_run(self):
        self.assertEqual(key("run-1", "shared", "notes/report.md"), "runs/run-1/shared/notes/report.md")
        self.assertEqual(shared_prefix("run-1"), "runs/run-1/shared/")
        self.assertEqual(unit_prefix("run-1", "audit-mod_01"), "runs/run-1/units/audit-mod_01/")

    def test_a_path_that_escapes_the_prefix_is_refused(self):
        for relative in ("../other-run/shared/x", "/etc/passwd", ""):
            with self.subTest(relative=relative), self.assertRaises(PathEscape):
                key("run-1", "shared", relative)


class GrantTests(unittest.TestCase):
    def test_a_unit_reads_the_shared_area_and_the_units_its_inputs_name(self):
        grant = unit_grant("run-1", "summary", ["audit-mod_01", "audit-mod_02"])
        self.assertEqual(
            grant.write, ("runs/run-1/units/summary/", "runs/run-1/shared/")
        )
        self.assertEqual(
            grant.read,
            (
                "runs/run-1/shared/",
                "runs/run-1/units/summary/",
                "runs/run-1/units/audit-mod_01/",
                "runs/run-1/units/audit-mod_02/",
            ),
        )

    def test_a_unit_never_grants_itself_a_sibling_it_was_not_given(self):
        grant = unit_grant("run-1", "summary", ["audit-mod_01"])
        self.assertNotIn("runs/run-1/units/audit-mod_02/", grant.read)

    def test_a_unit_that_names_itself_does_not_get_its_prefix_twice(self):
        grant = unit_grant("run-1", "summary", ["summary"])
        self.assertEqual(grant.read.count("runs/run-1/units/summary/"), 1)

    def test_the_lead_reaches_the_whole_run_and_the_console_only_reads(self):
        lead = lead_grant("run-1")
        self.assertEqual(lead.write, ("runs/run-1/",))
        console = console_grant("run-1")
        self.assertEqual(console.write, ())
        self.assertEqual(console.read, ("runs/run-1/",))
        self.assertFalse([action for action in console.actions(BUCKET) if action.startswith("Write")])


class StackCredentialTests(unittest.TestCase):
    """The credentials the stack itself holds: pages (orchestrator writes, console reads) and
    attachments (console writes and reads, orchestrator reads).

    The point of the page pair is that the process serving pages to a browser cannot replace
    one; the point of the attachments pair is that the credential which may write a file a
    person shared cannot write a page. Both are asserted on the grants and on the file the
    store starts from.
    """

    ENV = {
        "ORCH_S3_BUCKET": "pages",
        "ORCH_S3_ACCESS_KEY": "orchestra-key",
        "ORCH_S3_SECRET_KEY": "orchestra-secret",
        "ORCH_S3_CONSOLE_ACCESS_KEY": "console-key",
        "ORCH_S3_CONSOLE_SECRET_KEY": "console-secret",
        "ORCH_S3_ATTACHMENTS_BUCKET": "attachments",
        "ORCH_S3_ATTACHMENTS_ACCESS_KEY": "attachments-key",
        "ORCH_S3_ATTACHMENTS_SECRET_KEY": "attachments-secret",  # noqa: S105 - a fixture
        "ORCH_S3_ATTACHMENTS_CONSOLE_ACCESS_KEY": "attachments-console-key",
        "ORCH_S3_ATTACHMENTS_CONSOLE_SECRET_KEY": "attachments-console-secret",  # noqa: S105 - a fixture
    }

    def test_the_orchestrator_administers_and_the_console_only_reads(self):
        orchestrator, console = bucket_grants()
        self.assertTrue(orchestrator.admin)
        self.assertIn("Admin", orchestrator.actions(BUCKET))
        self.assertIn(f"Write:{BUCKET}/*", orchestrator.actions(BUCKET))
        console_actions = console.actions(BUCKET)
        self.assertIn(f"Read:{BUCKET}/*", console_actions)
        self.assertIn(f"List:{BUCKET}", console_actions)
        self.assertEqual(
            [action for action in console_actions if action.startswith(("Write", "Admin"))], [],
            "the console credential can write: the read-only promise is empty",
        )

    def test_no_grant_built_from_a_contract_carries_admin(self):
        # A unit that could administer the bucket could mint itself a wider credential, which
        # is the one thing the per-unit grant exists to prevent.
        for grant in (unit_grant("run-1", "a", []), lead_grant("run-1"), console_grant("run-1")):
            self.assertFalse(grant.admin)

    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_the_command_writes_the_stack_identities_and_prints_no_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "keys" / "s3-identities.json"
            with mock.patch.dict(os.environ, self.ENV, clear=False):
                code, printed, _ = self._run(["store-identities", "--out", str(target)])
            self.assertEqual(code, 0, printed)
            document = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(
                [item["name"] for item in document["identities"]],
                ["orchestra", "console", "orchestra-attachments", "console-attachments"],
            )
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            # The file holds the secrets; the terminal never does.
            self.assertNotIn("orchestra-secret", printed)
            self.assertNotIn("console-secret", printed)
            console_actions = document["identities"][1]["actions"]
            self.assertEqual(
                [action for action in console_actions if action.startswith(("Write", "Admin"))], []
            )

    def test_the_attachments_pair_can_write_an_attachment_and_not_a_page(self):
        orchestrator, console = attachments_grants()
        self.assertFalse(orchestrator.admin)
        self.assertFalse(console.admin)
        read = orchestrator.actions("attachments")
        self.assertIn("Read:attachments/*", read)
        self.assertEqual(
            [action for action in read if action.startswith(("Write", "Admin"))], [],
            "the orchestrator's attachments credential can write an attachment",
        )
        write = console.actions("attachments")
        self.assertIn("Write:attachments/*", write)
        self.assertIn("Read:attachments/*", write)
        self.assertEqual(
            [action for action in write if "pages" in action], [],
            "the console's attachments credential names the pages bucket",
        )

    def test_the_command_puts_each_identity_on_its_own_bucket(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s3-identities.json"
            with mock.patch.dict(os.environ, self.ENV, clear=False):
                code, printed, _ = self._run(["store-identities", "--out", str(target)])
            self.assertEqual(code, 0, printed)
            document = json.loads(target.read_text(encoding="utf-8"))
            identities = {item["name"]: item["actions"] for item in document["identities"]}
            console_attachments = identities["console-attachments"]
            self.assertIn("Write:attachments/*", console_attachments)
            self.assertEqual([action for action in console_attachments if "pages" in action], [])
            # The page pair is what it was: the console still cannot write a page, and its page
            # credential reaches no attachment.
            self.assertEqual(
                [action for action in identities["console"] if action.startswith(("Write", "Admin"))], []
            )
            self.assertEqual([action for action in identities["console"] if "attachments" in action], [])
            self.assertIn("Read:attachments/*", identities["orchestra-attachments"])
            self.assertEqual(
                [action for action in identities["orchestra-attachments"] if action.startswith(("Write", "Admin"))],
                [],
            )

    def test_one_bucket_for_pages_and_attachments_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s3-identities.json"
            env = dict(self.ENV, ORCH_S3_ATTACHMENTS_BUCKET="pages")
            with mock.patch.dict(os.environ, env, clear=False):
                code, _, err = self._run(["store-identities", "--out", str(target)])
            self.assertEqual(code, 2)
            self.assertIn("the attachments bucket is the pages bucket", err)
            self.assertFalse(target.exists(), "a refused document was written anyway")

    def test_a_missing_attachments_key_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s3-identities.json"
            env = dict(self.ENV, ORCH_S3_ATTACHMENTS_CONSOLE_SECRET_KEY="")
            with mock.patch.dict(os.environ, env, clear=False):
                code, _, err = self._run(["store-identities", "--out", str(target)])
            self.assertEqual(code, 2)
            self.assertIn("ORCH_S3_ATTACHMENTS_CONSOLE_SECRET_KEY", err)

    def test_one_key_in_both_slots_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s3-identities.json"
            env = dict(self.ENV, ORCH_S3_CONSOLE_ACCESS_KEY="orchestra-key")
            with mock.patch.dict(os.environ, env, clear=False):
                code, _, err = self._run(["store-identities", "--out", str(target)])
            self.assertEqual(code, 2)
            self.assertIn("the console would be able to write", err)
            self.assertFalse(target.exists(), "a refused document was written anyway")

    def test_a_missing_key_is_named(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s3-identities.json"
            env = dict(self.ENV, ORCH_S3_CONSOLE_SECRET_KEY="")
            with mock.patch.dict(os.environ, env, clear=False):
                code, _, err = self._run(["store-identities", "--out", str(target)])
            self.assertEqual(code, 2)
            self.assertIn("ORCH_S3_CONSOLE_SECRET_KEY", err)
            self.assertNotIn("orchestra-secret", err)

    def test_the_memory_credential_reaches_the_vector_api_and_nothing_else(self):
        grant = memory_grant()
        self.assertFalse(grant.admin)
        self.assertEqual(grant.actions(BUCKET), ["s3vectors:*"])

    def test_a_memory_pair_adds_a_third_identity_without_touching_the_pages(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s3-identities.json"
            env = dict(
                self.ENV,
                ORCH_S3_MEMORY_ACCESS_KEY="memory-key",
                ORCH_S3_MEMORY_SECRET_KEY="memory-secret",  # noqa: S106 - a fixture
            )
            with mock.patch.dict(os.environ, env, clear=False):
                code, printed, _ = self._run(["store-identities", "--out", str(target)])
            self.assertEqual(code, 0, printed)
            identities = {item["name"]: item for item in json.loads(target.read_text(encoding="utf-8"))["identities"]}
            self.assertEqual(
                list(identities),
                ["orchestra", "console", "orchestra-attachments", "console-attachments", "memory"],
            )
            self.assertEqual(identities["memory"]["actions"], ["s3vectors:*"])
            self.assertNotIn("memory-secret", printed)

    def test_memory_stays_optional_but_half_a_pair_and_a_shared_key_are_refused(self):
        cases = {
            "half a pair": dict(self.ENV, ORCH_S3_MEMORY_ACCESS_KEY="memory-key"),
            "the console's key": dict(
                self.ENV,
                ORCH_S3_MEMORY_ACCESS_KEY="console-key",
                ORCH_S3_MEMORY_SECRET_KEY="memory-secret",  # noqa: S106 - a fixture
            ),
        }
        for label, env in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / "s3-identities.json"
                with mock.patch.dict(os.environ, env, clear=False):
                    code, _, err = self._run(["store-identities", "--out", str(target)])
                self.assertEqual(code, 2, err)
                self.assertFalse(target.exists())
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "s3-identities.json"
            with mock.patch.dict(os.environ, self.ENV, clear=False):
                self.assertEqual(self._run(["store-identities", "--out", str(target)])[0], 0)
            names = [item["name"] for item in json.loads(target.read_text(encoding="utf-8"))["identities"]]
            self.assertEqual(names, ["orchestra", "console", "orchestra-attachments", "console-attachments"])


class PolicyDocumentTests(unittest.TestCase):
    def test_each_identity_carries_only_its_own_prefixes(self):
        document = identities_document(
            [
                Identity("unit-summary", "AK1", "SK1", unit_grant("run-1", "summary", ["audit-mod_01"])),
                Identity("unit-audit", "AK2", "SK2", unit_grant("run-1", "audit-mod_01", [])),
            ],
            BUCKET,
        )
        identities = {entry["name"]: entry for entry in document["identities"]}  # type: ignore[index]
        summary = identities["unit-summary"]["actions"]
        audit = identities["unit-audit"]["actions"]
        self.assertIn(f"Write:{BUCKET}/runs/run-1/units/summary/*", summary)
        self.assertIn(f"Read:{BUCKET}/runs/run-1/units/audit-mod_01/*", summary)
        self.assertNotIn(f"Read:{BUCKET}/runs/run-1/units/summary/*", audit)
        self.assertNotIn(f"Write:{BUCKET}/runs/run-1/units/audit-mod_01/*", summary)

    def test_an_identity_never_prints_its_secret(self):
        identity = Identity("unit", "AK", "SK-SECRET-VALUE", Grant())
        self.assertNotIn("SK-SECRET-VALUE", repr(identity))


class SharedAreaTests(unittest.TestCase):
    def test_a_write_lands_under_the_run_prefix_and_a_read_returns_it(self):
        store = FakeStore()
        area = SharedArea(client(store), "run-1", quota_bytes=1000)
        area.write("notes/report.md", b"# report")
        self.assertEqual(store.objects["runs/run-1/shared/notes/report.md"], b"# report")
        self.assertEqual(area.read("notes/report.md"), b"# report")

    def test_the_quota_is_enforced_where_the_write_happens(self):
        store = FakeStore()
        area = SharedArea(client(store), "run-1", quota_bytes=10)
        area.write("a.txt", b"123456")
        with self.assertRaises(QuotaExceeded) as caught:
            area.write("b.txt", b"12345")
        self.assertIn("quota", str(caught.exception))
        self.assertNotIn("runs/run-1/shared/b.txt", store.objects)
        self.assertEqual(area.bytes_left(), 4)

    def test_no_store_is_a_named_failure_not_a_local_directory(self):
        with self.assertRaises(SharedStoreUnavailable) as caught:
            area_from_env(None, "run-1", quota_bytes=10)
        self.assertIn("ORCH_S3_URL", str(caught.exception))


class IamPolicyTests(unittest.TestCase):
    """The policy a minted credential carries: what it may read, write and list."""

    def policy(self, grant):
        import json

        return json.loads(policy_document(grant, BUCKET))

    def test_a_read_grant_is_a_get_on_its_prefix_only(self):
        statements = self.policy(Grant(read=("runs/run-1/units/a/",)))["Statement"]
        gets = [s for s in statements if "s3:GetObject" in s["Action"]]
        self.assertEqual(gets[0]["Resource"], [f"arn:aws:s3:::{BUCKET}/runs/run-1/units/a/*"])
        self.assertFalse([s for s in statements if "s3:PutObject" in s["Action"]])

    def test_a_write_grant_is_a_put_on_its_prefix_only(self):
        statements = self.policy(Grant(write=("runs/run-1/units/a/",)))["Statement"]
        puts = [s for s in statements if "s3:PutObject" in s["Action"]]
        self.assertEqual(puts[0]["Resource"], [f"arn:aws:s3:::{BUCKET}/runs/run-1/units/a/*"])

    def test_listing_is_limited_to_the_prefix_it_was_granted(self):
        statements = self.policy(unit_grant("run-1", "a", []))["Statement"]
        lists = [s for s in statements if "s3:ListBucket" in s["Action"]]
        self.assertTrue(lists)
        for statement in lists:
            self.assertEqual(statement["Resource"], [f"arn:aws:s3:::{BUCKET}"])
            self.assertIn("Condition", statement)
            for prefix in statement["Condition"]["StringLike"]["s3:prefix"]:
                self.assertTrue(prefix.endswith("*"))

    def test_the_console_policy_can_read_the_run_and_never_write_it(self):
        statements = self.policy(console_grant("run-1"))["Statement"]
        actions = [action for statement in statements for action in statement["Action"]]
        self.assertIn("s3:GetObject", actions)
        self.assertNotIn("s3:PutObject", actions)


class FakeIam:
    """The store's IAM API, as far as the orchestrator uses it."""

    def __init__(self, fail: int = 0, existing: bool = False, fail_action: str = ""):
        self.calls: list[tuple[str, str, dict]] = []
        self.fail = fail
        #: Answer CreateUser the way a store answers a name it already holds (#330).
        self.existing = existing
        #: Fail this action once, then behave: a store whose gateway dropped one request.
        self.fail_action = fail_action
        self.failed_once = False

    def __call__(self, request, timeout=None):
        import io
        import urllib.error

        body = (request.data or b"").decode()
        self.calls.append((request.get_method(), body, dict(request.headers)))
        if self.fail:
            raise urllib.error.HTTPError(request.full_url, self.fail, "no", {}, io.BytesIO(b""))

        action = body.split("Action=")[1].split("&")[0]
        if self.existing and action == "CreateUser":
            raise urllib.error.HTTPError(
                request.full_url, 409, "conflict", {},
                io.BytesIO(b"<Error><Code>EntityAlreadyExists</Code>"
                           b"<Message>The user already exists</Message></Error>"),
            )
        if self.fail_action == action and not self.failed_once:
            self.failed_once = True
            raise urllib.error.HTTPError(
                request.full_url, 500, "oops", {}, io.BytesIO(b"<Error><Code>InternalError</Code></Error>"),
            )
        payload = ""
        if action == "CreateAccessKey":
            payload = ("<CreateAccessKeyResponse><CreateAccessKeyResult><AccessKey>"
                       "<AccessKeyId>MINTEDKEY</AccessKeyId>"
                       "<SecretAccessKey>MINTEDSECRET</SecretAccessKey>"
                       "</AccessKey></CreateAccessKeyResult></CreateAccessKeyResponse>")

        class Response:
            def read(self):
                return payload.encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        return Response()


class IamAdminTests(unittest.TestCase):
    def admin(self, store):
        from datetime import datetime, timezone

        from orchestra.shared_store import IamAdmin

        config = S3Config(endpoint="http://seaweedfs:8333", access_key="admin-key",
                          secret_key=SECRET, bucket=BUCKET)
        return IamAdmin(config, opener=store,
                        now=lambda: datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc))

    def test_minting_creates_the_user_scopes_it_then_returns_the_key(self):
        store = FakeIam()
        credential = self.admin(store).mint("unit-a", unit_grant("run-1", "a", []), BUCKET)
        actions = [body.split("Action=")[1].split("&")[0] for _, body, _ in store.calls]
        self.assertEqual(actions, ["CreateUser", "CreateAccessKey", "PutUserPolicy"])
        self.assertEqual(credential.access_key, "MINTEDKEY")
        self.assertEqual(credential.secret_key, "MINTEDSECRET")
        self.assertIn("PolicyDocument", store.calls[2][1])

    def test_a_user_that_already_exists_is_not_a_refusal(self):
        # The state a retry wants (#330): the failed attempt created the user, so the second
        # one meets a name that exists. Refusing it makes every retry fail forever.
        from orchestra.shared_store import CredentialError  # noqa: F401 - the type is not raised

        store = FakeIam(existing=True)
        credential = self.admin(store).mint("unit-a", unit_grant("run-1", "a", []), BUCKET)
        actions = [body.split("Action=")[1].split("&")[0] for _, body, _ in store.calls]
        self.assertEqual(actions, ["CreateUser", "CreateAccessKey", "PutUserPolicy"])
        self.assertEqual(credential.access_key, "MINTEDKEY")

    def test_another_refusal_from_create_user_still_raises(self):
        from orchestra.shared_store import CredentialError

        with self.assertRaises(CredentialError):
            self.admin(FakeIam(fail=403)).mint("unit-a", unit_grant("run-1", "a", []), BUCKET)

    def test_a_mint_that_failed_at_the_policy_succeeds_on_the_retry(self):
        # The whole loop, with the real admin: the first attempt creates the user and the key
        # and then loses the policy call; the second meets EntityAlreadyExists and finishes.
        from orchestra.shared_store import CredentialError
        from orchestra.supervisor import _mint_with_patience

        store = FakeIam(existing=True, fail_action="PutUserPolicy")
        admin = self.admin(store)
        credential = _mint_with_patience(admin, "unit-a", unit_grant("run-1", "a", []), BUCKET, attempts=2)
        self.assertEqual(credential.access_key, "MINTEDKEY")
        self.assertIsInstance(store.failed_once, bool)
        self.assertNotIsInstance(credential, CredentialError)

    def test_the_call_is_signed_for_the_iam_service_not_for_s3(self):
        store = FakeIam()
        self.admin(store).create_user("unit-a")
        authorization = store.calls[0][2]["Authorization"]
        self.assertIn("/us-east-1/iam/aws4_request", authorization)
        self.assertNotIn("/us-east-1/s3/aws4_request", authorization)

    def test_a_refused_call_is_named(self):
        from orchestra.shared_store import CredentialError

        with self.assertRaises(CredentialError) as caught:
            self.admin(FakeIam(fail=403)).create_user("unit-a")
        self.assertIn("HTTP 403", str(caught.exception))

    def test_the_store_s_own_reason_reaches_the_error(self):
        """The refusal used to say only "HTTP 403", which cost weeks of guessing (#162)."""
        import io
        import urllib.error

        from orchestra.shared_store import describe_refusal

        body = (
            b"<?xml version=\"1.0\"?><Error><Code>AccessDenied</Code>"
            b"<Message>Access Denied.</Message></Error>"
        )
        refusal = urllib.error.HTTPError("http://seaweedfs:8333/", 403, "Forbidden", {}, io.BytesIO(body))
        text = describe_refusal(refusal)
        self.assertIn("HTTP 403", text)
        self.assertIn("AccessDenied", text)
        self.assertIn("Access Denied.", text)

    def test_a_refusal_that_is_not_an_s3_error_is_still_readable(self):
        import io
        import urllib.error

        from orchestra.shared_store import describe_refusal

        refusal = urllib.error.HTTPError(
            "http://seaweedfs:8333/", 502, "Bad Gateway", {}, io.BytesIO(b"<html>\n  nginx  \n</html>")
        )
        self.assertEqual(describe_refusal(refusal), "HTTP 502 <html> nginx </html>")

    def test_a_refusal_with_no_body_says_only_the_status(self):
        import io
        import urllib.error

        from orchestra.shared_store import describe_refusal

        refusal = urllib.error.HTTPError("http://seaweedfs:8333/", 403, "Forbidden", {}, io.BytesIO(b""))
        self.assertEqual(describe_refusal(refusal), "HTTP 403")

    def test_a_credential_never_prints_its_secret(self):
        from orchestra.shared_store import Credential

        self.assertNotIn("SECRET-VALUE", repr(Credential("unit-a", "AK", "SECRET-VALUE")))


class UnitEnvironmentTests(unittest.TestCase):
    def test_the_credential_travels_apart_from_the_plain_environment(self):
        from orchestra.shared_store import Credential, unit_env

        config = S3Config(endpoint="http://seaweedfs:8333", access_key="admin", secret_key=SECRET, bucket=BUCKET)
        credential = Credential("unit-a", "MINTEDKEY", "MINTEDSECRET")
        plain, secret = unit_env("run-1", "a", credential, config)
        self.assertEqual(plain["ORCH_SHARED_PREFIX"], "runs/run-1/shared/")
        self.assertEqual(plain["ORCH_SHARED_WRITE_PREFIX"], "runs/run-1/units/a/")
        self.assertNotIn("MINTEDSECRET", str(plain))
        self.assertEqual(secret["ORCH_S3_SECRET_KEY"], "MINTEDSECRET")


class LauncherCredentialTests(unittest.TestCase):
    """A store credential must not be readable from the host's process list."""

    def request(self):
        from orchestra.launcher import ContainerRequest

        return ContainerRequest(
            unit_id="a", image="python:3.12-slim", argv=["python", "-c", "print(1)"],
            env={"ORCH_SHARED_PREFIX": "runs/run-1/shared/"},
            secret_env={"ORCH_S3_SECRET_KEY": "MINTEDSECRET"},
        )

    def test_the_value_never_appears_in_the_docker_arguments(self):
        from pathlib import Path

        from orchestra import roles
        from orchestra.launcher import docker_args

        args = docker_args(self.request(), workspace=Path("/w"), name="n",
                           mounts=roles.mounts("unit", unit_id="a"))
        joined = " ".join(args)
        self.assertNotIn("MINTEDSECRET", joined)
        self.assertIn("ORCH_S3_SECRET_KEY", args)
        self.assertIn("ORCH_SHARED_PREFIX=runs/run-1/shared/", args)

    def test_the_value_reaches_the_docker_client_environment(self):
        import tempfile
        from pathlib import Path

        from orchestra.launcher import execute

        seen: dict[str, object] = {}

        class Result:
            returncode = 0
            stdout = "ok"
            stderr = ""

        def runner(args, **kwargs):
            seen.update(kwargs)
            return Result()

        with tempfile.TemporaryDirectory() as folder:
            execute(self.request(), workspace=Path(folder), store=Path(folder) / "store", runner=runner)
        self.assertEqual(seen["env"]["ORCH_S3_SECRET_KEY"], "MINTEDSECRET")

    def test_a_name_set_twice_is_refused(self):
        from pathlib import Path

        from orchestra.launcher import LaunchRefused, validate

        request = self.request()
        request.env["ORCH_S3_SECRET_KEY"] = SECRET
        with self.assertRaises(LaunchRefused) as caught:
            validate(request, workspace=Path("/w"), store=Path("/w/store"))
        self.assertIn("ORCH_S3_SECRET_KEY", str(caught.exception))


class ListingTests(unittest.TestCase):
    """The shared area answers "what is in it" from the store, not from a local guess."""

    def test_listing_asks_for_the_shared_prefix_and_returns_relative_names(self):
        calls = []

        from orchestra.shared_store import SharedArea

        class Client:
            def list_prefix(self, prefix):
                calls.append(prefix)
                if prefix.endswith("notes/"):
                    return [f"{prefix}b.md"]
                return [f"{prefix}a.md", f"{prefix}notes/b.md"]

        area = SharedArea(Client(), "run-1", quota_bytes=10)
        self.assertEqual(area.names(), ["a.md", "notes/b.md"])
        self.assertEqual(area.names("notes"), ["b.md"])
        self.assertEqual(calls, ["runs/run-1/shared/", "runs/run-1/shared/notes/"])

    def test_exists_asks_the_store_for_the_key_itself(self):
        from orchestra.publish import PublishError
        from orchestra.shared_store import SharedArea

        seen = []

        class Client:
            def get(self, key):
                seen.append(key)
                if key.endswith("missing.md"):
                    raise PublishError("the store refused GET: HTTP 404")
                return b"there"

        area = SharedArea(Client(), "run-1", quota_bytes=10)
        self.assertTrue(area.exists("there.md"))
        self.assertFalse(area.exists("missing.md"))
        self.assertEqual(seen, ["runs/run-1/shared/there.md", "runs/run-1/shared/missing.md"])

    def test_a_listing_query_is_signed_in_its_canonical_form(self):
        import hashlib
        import hmac

        from orchestra.publish import S3Client, S3Config

        captured = {}

        class Response:
            def read(self):
                return b"<ListBucketResult><Key>pages/runs/run-1/shared/a.md</Key></ListBucketResult>"

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def opener(request, timeout=None):
            captured["url"] = request.full_url
            captured["authorization"] = request.headers.get("Authorization", "")
            return Response()

        config = S3Config(endpoint="http://seaweedfs:8333", access_key="AK", secret_key=SECRET, bucket="pages")
        client = S3Client(config, opener=opener, now=lambda: __import__("datetime").datetime(
            2026, 12, 29, 12, 0, 0, tzinfo=__import__("datetime").timezone.utc))
        self.assertEqual(client.list_prefix("runs/run-1/shared/"), ["pages/runs/run-1/shared/a.md"])
        # The query goes on the URL sorted by name, and the signature covers that same string.
        self.assertIn("?list-type=2&prefix=runs%2Frun-1%2Fshared%2F", captured["url"])
        canonical_query = "list-type=2&prefix=runs%2Frun-1%2Fshared%2F"
        canonical_request = "\n".join([
            "GET", "/pages/", canonical_query,
            "host:seaweedfs:8333\nx-amz-content-sha256:"
            + hashlib.sha256(b"").hexdigest() + "\nx-amz-date:20261229T120000Z\n",
            "host;x-amz-content-sha256;x-amz-date", hashlib.sha256(b"").hexdigest(),
        ])
        string_to_sign = "\n".join([
            "AWS4-HMAC-SHA256", "20261229T120000Z", "20261229/us-east-1/s3/aws4_request",
            hashlib.sha256(canonical_request.encode()).hexdigest(),
        ])
        key = ("AWS4" + SECRET).encode()
        for part in ("20261229", "us-east-1", "s3", "aws4_request"):
            key = hmac.new(key, part.encode(), hashlib.sha256).digest()
        expected = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
        self.assertIn(f"Signature={expected}", captured["authorization"])


class StoreAccessTests(unittest.TestCase):
    """The orchestrator mints the unit's credential; a store that refuses fails the unit."""

    def test_no_store_means_no_store_environment(self):
        from orchestra.execution import store_access

        plain, secret = store_access("run-1", "u1", [], {})
        self.assertEqual((plain, secret), ({}, {}))

    def test_a_configured_store_hands_the_unit_its_prefixes_and_its_key(self):
        from unittest import mock

        from orchestra import execution

        class Admin:
            def __init__(self, config):
                pass

            def mint(self, name, grant, bucket):
                from orchestra.shared_store import Credential

                self.name = name
                return Credential(name, "MINTEDKEY", "MINTEDSECRET")

        with mock.patch("orchestra.shared_store.IamAdmin", Admin):
            plain, secret = execution.store_access(
                "run-1", "u1", [],
                {"ORCH_SHARED_STORE": "1", "ORCH_S3_URL": "http://seaweedfs:8333",
                 "ORCH_S3_ACCESS_KEY": "a", "ORCH_S3_SECRET_KEY": "s", "ORCH_S3_BUCKET": "pages"},
            )
        self.assertEqual(plain["ORCH_SHARED_STORE"], "1")
        self.assertEqual(plain["ORCH_RUN_ID"], "run-1")
        self.assertEqual(plain["ORCH_SHARED_WRITE_PREFIX"], "runs/run-1/units/u1/")
        self.assertEqual(secret["ORCH_S3_SECRET_KEY"], "MINTEDSECRET")

    def test_a_store_configured_for_pages_but_not_asked_for_mints_nothing(self):
        # The isolation check runs inside a container that has the store configured for pages:
        # minting a credential there would fail on a store that cannot mint, for a shared area
        # the run never asked for.
        from orchestra.execution import store_access

        plain, secret = store_access(
            "run-1", "u1", [],
            {"ORCH_S3_URL": "http://seaweedfs:8333", "ORCH_S3_ACCESS_KEY": "a",
             "ORCH_S3_SECRET_KEY": "s", "ORCH_S3_BUCKET": "pages"},
        )
        self.assertEqual((plain, secret), ({}, {}))

    def test_a_store_that_refuses_to_mint_fails_the_unit_by_name(self):
        from unittest import mock

        from orchestra import execution
        from orchestra.execution import ExecutionError

        class Admin:
            def __init__(self, config):
                pass

            def mint(self, name, grant, bucket):
                from orchestra.shared_store import CredentialError

                raise CredentialError("the store refused CreateUser: HTTP 403")

        with mock.patch("orchestra.shared_store.IamAdmin", Admin), self.assertRaises(ExecutionError) as caught:
            execution.store_access(
                "run-1", "u1", [],
                {"ORCH_SHARED_STORE": "1", "ORCH_S3_URL": "http://seaweedfs:8333",
                 "ORCH_S3_ACCESS_KEY": "a", "ORCH_S3_SECRET_KEY": "s"},
            )
        self.assertIn("u1", str(caught.exception))
        self.assertIn("HTTP 403", str(caught.exception))
