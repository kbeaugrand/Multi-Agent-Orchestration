"""The shared area of a run, and the grants that bound each agent's reach into it."""

import unittest

from orchestra.publish import S3Client, S3Config
from orchestra.sandbox import PathEscape, QuotaExceeded
from orchestra.shared_store import (
    Grant,
    Identity,
    SharedArea,
    SharedStoreUnavailable,
    area_from_env,
    console_grant,
    identities_document,
    key,
    lead_grant,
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
