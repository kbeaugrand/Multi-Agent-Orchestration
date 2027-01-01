"""The page a run publishes: what it contains, and what it never does."""

import io
import json
import os
import re
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from orchestra.entrypoints import bucket
from orchestra.publish import (
    PublishError,
    S3Client,
    S3Config,
    StoreUnavailable,
    config_from_env,
    publish_run,
    render_page,
)
from orchestra.vault import Vault

ACCESS = "test-access-key"
SECRET = "test-secret-key"  # noqa: S105 - a fixture, not a secret
OTHER_SECRET = "another-secret-key"  # noqa: S105 - a fixture, not a secret
FIXED = datetime(2026, 12, 29, 12, 0, 0, tzinfo=timezone.utc)


class BucketInitWaitTest(unittest.TestCase):
    """A store that has just started is waited for, not failed on (#292).

    `registry-bucket` runs as soon as the store's container starts, and its S3 gateway needs a
    few seconds more. One attempt made the init exit non-zero on a fresh start, and the registry
    that waits for it never started either: four containers down, one cause.
    """

    def setUp(self) -> None:
        self.env = mock.patch.dict(
            os.environ,
            {
                "ORCH_S3_URL": "http://store:8333",
                "ORCH_S3_ACCESS_KEY": "k",
                "ORCH_S3_SECRET_KEY": "s",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def _run(self, client: object, wait: float = 5.0) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(bucket, "S3Client", return_value=client), \
                mock.patch.object(bucket.time, "sleep", return_value=None), \
                redirect_stdout(out), redirect_stderr(err):
            code = bucket.main(["--bucket", "mcp", "--registry-state", "--wait", str(wait)])
        return code, out.getvalue() + err.getvalue()

    def test_a_store_that_answers_on_the_third_attempt_is_used(self) -> None:
        client = mock.Mock()
        client.ensure_bucket.side_effect = [
            PublishError("cannot reach the store"),
            PublishError("cannot reach the store"),
            None,
        ]
        code, printed = self._run(client)
        self.assertEqual(code, 0)
        self.assertEqual(client.ensure_bucket.call_count, 3)
        self.assertIn("waiting for the store", printed)
        self.assertIn("bucket mcp: ready", printed)

    def test_a_store_that_never_answers_is_a_sentence_with_the_address(self) -> None:
        client = mock.Mock()
        client.ensure_bucket.side_effect = PublishError("connection refused")
        code, printed = self._run(client, wait=0.0)
        self.assertEqual(code, 1)
        self.assertIn("never answered", printed)
        self.assertIn("http://store:8333", printed)
        self.assertIn("docker compose run --rm registry-bucket", printed)

    def test_the_seed_runs_once_the_bucket_is_there(self) -> None:
        client = mock.Mock()
        client.get.side_effect = PublishError("missing")
        code, _ = self._run(client)
        self.assertEqual(code, 0)
        self.assertTrue(client.put.called)


class FakeResponse:
    def __init__(self, body: bytes = b""):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class StoreStub:
    """An S3-shaped store that keeps what it was given."""

    def __init__(self, error: Exception | None = None):
        self.objects: dict[str, bytes] = {}
        self.requests: list[tuple[str, str, dict]] = []
        self.error = error

    def __call__(self, request, timeout=None):
        self.requests.append((request.get_method(), request.full_url, dict(request.headers)))
        if self.error is not None:
            raise self.error
        # "/<bucket>/<key>" - the store keeps the key, not the bucket prefix.
        path = request.full_url.split("/", 3)[3]
        if "/" not in path:
            # `PUT /<bucket>` - the store creates it and keeps nothing.
            return FakeResponse()
        key = path.split("/", 1)[1]
        if request.get_method() == "PUT":
            self.objects[key] = request.data or b""
            return FakeResponse()
        if key in self.objects:
            return FakeResponse(self.objects[key])
        raise urllib.error.HTTPError(request.full_url, 404, "not found", {}, io.BytesIO(b""))


def client(store, **kwargs):
    config = S3Config(endpoint="http://seaweedfs:8333", access_key=ACCESS, secret_key=SECRET,
                      bucket=kwargs.pop("bucket", "pages"), **kwargs)
    return S3Client(config, opener=store, now=lambda: FIXED)


class ConfigTests(unittest.TestCase):
    def test_no_url_means_no_store(self):
        self.assertIsNone(config_from_env({}))

    def test_credentials_are_required_when_a_url_is_set(self):
        with self.assertRaises(PublishError):
            config_from_env({"ORCH_S3_URL": "http://seaweedfs:8333"})

    def test_the_config_never_prints_its_secret(self):
        config = config_from_env(
            {"ORCH_S3_URL": "http://seaweedfs:8333", "ORCH_S3_ACCESS_KEY": ACCESS,
             "ORCH_S3_SECRET_KEY": SECRET}
        )
        assert config is not None
        self.assertNotIn(SECRET, repr(config))
        self.assertIn("<hidden>", repr(config))


class SigningTests(unittest.TestCase):
    def test_a_request_carries_a_sigv4_authorization_header(self):
        store = StoreStub()
        client(store).put("runs/r1/index.html", b"<html></html>")
        method, url, headers = store.requests[0]
        self.assertEqual(method, "PUT")
        self.assertEqual(url, "http://seaweedfs:8333/pages/runs/r1/index.html")
        authorization = headers.get("Authorization", "")
        self.assertTrue(authorization.startswith(
            f"AWS4-HMAC-SHA256 Credential={ACCESS}/20261229/us-east-1/s3/aws4_request"))
        self.assertIn("SignedHeaders=host;x-amz-content-sha256;x-amz-date", authorization)
        self.assertRegex(authorization, r"Signature=[0-9a-f]{64}$")
        self.assertEqual(headers.get("X-amz-date"), "20261229T120000Z")
        import hashlib

        self.assertEqual(headers.get("X-amz-content-sha256"), hashlib.sha256(b"<html></html>").hexdigest())

    def test_the_signature_covers_the_bucket_in_the_path(self):
        """The server signs the path it received, so the signature must cover /<bucket>/<key>.

        Signing the key alone produced a real 403 SignatureDoesNotMatch from SeaweedFS: every
        unit test agreed with itself and the store disagreed.
        """
        import hashlib
        import hmac

        store = StoreStub()
        client(store).put("runs/r1/index.html", b"<html></html>")
        headers = store.requests[0][2]
        signature = headers["Authorization"].rsplit("Signature=", 1)[1]
        payload_hash = hashlib.sha256(b"<html></html>").hexdigest()

        def sign(canonical_uri: str) -> str:
            canonical_request = "\n".join([
                "PUT", canonical_uri, "",
                f"host:seaweedfs:8333\nx-amz-content-sha256:{payload_hash}\nx-amz-date:20261229T120000Z\n",
                "host;x-amz-content-sha256;x-amz-date", payload_hash,
            ])
            string_to_sign = "\n".join([
                "AWS4-HMAC-SHA256", "20261229T120000Z", "20261229/us-east-1/s3/aws4_request",
                hashlib.sha256(canonical_request.encode()).hexdigest(),
            ])
            key = ("AWS4" + SECRET).encode()
            for part in ("20261229", "us-east-1", "s3", "aws4_request"):
                key = hmac.new(key, part.encode(), hashlib.sha256).digest()
            return hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()

        self.assertEqual(signature, sign("/pages/runs/r1/index.html"))
        self.assertNotEqual(signature, sign("/runs/r1/index.html"))

    def test_the_signature_depends_on_the_secret(self):
        first, second = StoreStub(), StoreStub()
        client(first).put("runs/r1/index.html", b"x")
        S3Client(S3Config(endpoint="http://seaweedfs:8333", access_key=ACCESS, secret_key=OTHER_SECRET,
                          bucket="pages"), opener=second, now=lambda: FIXED).put("runs/r1/index.html", b"x")
        self.assertNotEqual(
            first.requests[0][2].get("Authorization"), second.requests[0][2].get("Authorization")
        )

    def test_a_key_with_a_space_is_quoted_in_the_path(self):
        store = StoreStub()
        client(store).put("runs/r 1/index.html", b"x")
        self.assertEqual(store.requests[0][1], "http://seaweedfs:8333/pages/runs/r%201/index.html")

    def test_a_store_that_does_not_answer_is_named(self):
        store = StoreStub(error=urllib.error.URLError("Name or service not known"))
        with self.assertRaises(StoreUnavailable) as caught:
            client(store).put("runs/r1/index.html", b"x")
        self.assertIn("did not answer", str(caught.exception))
        self.assertNotIn(SECRET, str(caught.exception))

    def test_a_store_that_refuses_is_named(self):
        store = StoreStub(error=urllib.error.HTTPError("http://seaweedfs:8333", 403, "denied", {}, io.BytesIO(b"")))
        with self.assertRaises(PublishError) as caught:
            client(store).put("runs/r1/index.html", b"x")
        self.assertIn("HTTP 403", str(caught.exception))


class PageTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.run_dir = Path(self._tmp.name) / "runs" / "run-1"
        (self.run_dir / "artifacts").mkdir(parents=True)
        (self.run_dir / "report.md").write_text("# Report\n\nAll six modules audited.\n", encoding="utf-8")
        (self.run_dir / "metrics.json").write_text(
            json.dumps({"status": "accepted", "units": 7, "tokens": 1234}), encoding="utf-8"
        )
        (self.run_dir / "artifacts" / "report.md").write_text("# same\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_page_carries_the_report_and_the_metrics(self):
        page = render_page(self.run_dir, run_id="run-1")
        self.assertIn("Run run-1", page)
        self.assertIn("All six modules audited.", page)
        self.assertIn("<td>accepted</td>", page)
        self.assertIn("<td>1234</td>", page)
        self.assertIn("artifacts/report.md", page)

    def test_the_page_is_self_contained(self):
        page = render_page(self.run_dir, run_id="run-1")
        self.assertNotIn("<script", page.lower())
        for pattern in (r'src\s*=', r'href\s*=\s*"http', r'href\s*=\s*"//', r'@import'):
            self.assertIsNone(re.search(pattern, page, re.IGNORECASE), pattern)
        self.assertIn("<style>", page)

    def test_html_in_the_report_is_escaped(self):
        (self.run_dir / "report.md").write_text("<script>alert(1)</script>\n", encoding="utf-8")
        page = render_page(self.run_dir, run_id="run-1")
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_a_page_holding_a_vault_value_is_refused_before_it_is_rendered(self):
        (self.run_dir / "report.md").write_text("the password is s3cr3t-value-here\n", encoding="utf-8")
        vault_path = Path(self._tmp.name) / "secrets.env"
        vault_path.write_text("ORCH_NEO4J_PASSWORD=s3cr3t-value-here\n", encoding="utf-8")
        with self.assertRaises(PublishError) as caught:
            render_page(self.run_dir, run_id="run-1", vault=Vault(vault_path))
        self.assertIn("secret://ORCH_NEO4J_PASSWORD", str(caught.exception))

    def test_a_run_without_a_report_still_renders(self):
        (self.run_dir / "report.md").unlink()
        page = render_page(self.run_dir, run_id="run-1")
        self.assertIn("no report", page)


class PublishTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.workspace = Path(self._tmp.name)
        self.run_dir = self.workspace / "runs" / "run-1"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "report.md").write_text("# Report\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def test_what_was_published_comes_back_byte_for_byte(self):
        store = StoreStub()
        key = publish_run(self.workspace, "run-1", client(store))
        self.assertEqual(key, "runs/run-1/index.html")
        self.assertEqual(store.objects[key], render_page(self.run_dir, run_id="run-1").encode("utf-8"))
        self.assertEqual(client(store).get(key), store.objects[key])

    def test_a_run_that_does_not_exist_is_refused(self):
        with self.assertRaises(PublishError):
            publish_run(self.workspace, "no-such-run", client(StoreStub()))


CONFIGURED = bool(os.environ.get("ORCH_S3_URL", "").strip())


@unittest.skipUnless(CONFIGURED, "no S3 store configured (ORCH_S3_URL / ORCH_S3_ACCESS_KEY / ORCH_S3_SECRET_KEY)")
class RealStoreTests(unittest.TestCase):
    """Against a real store, because the thing under test is whether it accepts the request."""

    def setUp(self):
        config = config_from_env(dict(os.environ))
        assert config is not None
        self.client = S3Client(config)

    def test_an_object_put_comes_back_byte_for_byte(self):
        payload = b"<!doctype html><p>published by the test</p>"
        self.client.ensure_bucket()
        self.client.put("runs/test-probe/index.html", payload)
        self.assertEqual(self.client.get("runs/test-probe/index.html"), payload)

    def test_a_key_nobody_wrote_is_an_error_naming_the_store(self):
        self.client.ensure_bucket()
        with self.assertRaises(PublishError) as caught:
            self.client.get("runs/never-written/index.html")
        self.assertIn("HTTP", str(caught.exception))


class ConsoleServingTests(unittest.TestCase):
    """The console serves a published page on the loopback port, from the store."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.workspace = Path(self._tmp.name)
        self.run_dir = self.workspace / "runs" / "run-1"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "report.md").write_text("# Report\n", encoding="utf-8")
        self.store = StoreStub()
        publish_run(self.workspace, "run-1", client(self.store))
        self._env = {key: os.environ.get(key) for key in
                     ("ORCH_S3_URL", "ORCH_S3_ACCESS_KEY", "ORCH_S3_SECRET_KEY", "ORCH_S3_BUCKET")}
        os.environ.update(
            {
                "ORCH_S3_URL": "http://seaweedfs:8333",
                "ORCH_S3_ACCESS_KEY": ACCESS,
                "ORCH_S3_SECRET_KEY": SECRET,
                "ORCH_S3_BUCKET": "pages",
            }
        )

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._tmp.cleanup()

    def console(self):
        from orchestra.web import Console

        return Console(self.workspace)

    def test_a_published_page_is_served_as_it_was_rendered(self):
        from unittest import mock

        with mock.patch("orchestra.publish.S3Client", lambda config: client(self.store)):
            status, body = self.console().render("/pages/run-1/")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.store.objects["runs/run-1/index.html"].decode("utf-8"))

    def test_an_unknown_page_is_a_404_with_a_sentence(self):
        from unittest import mock

        with mock.patch("orchestra.publish.S3Client", lambda config: client(self.store)):
            status, body = self.console().render("/pages/no-such-run/")
        self.assertEqual(status, 404)
        self.assertIn("HTTP 404", body)

    def test_a_store_that_is_configured_and_unusable_is_not_called_absent(self):
        # #332: the URL is set and one credential is missing. Saying "no store is configured"
        # sends a person looking for a store they already set.
        os.environ.pop("ORCH_S3_ACCESS_KEY", None)
        status, body = self.console().render("/pages/run-1/")
        self.assertEqual(status, 503)
        self.assertIn("configured but not usable", body)
        self.assertIn("ORCH_S3_ACCESS_KEY", body)
        self.assertNotIn("no page store is configured", body)

    def test_a_store_that_does_not_answer_is_an_unavailable_not_a_missing_page(self):
        from unittest import mock

        from orchestra.publish import StoreUnavailable

        class Down:
            def get(self, key):
                raise StoreUnavailable("the store did not answer at http://seaweedfs:8333: timed out")

        with mock.patch("orchestra.publish.S3Client", lambda config: Down()):
            status, body = self.console().render("/pages/run-1/")
        self.assertEqual(status, 503)
        self.assertIn("did not answer", body)

    def test_a_refusal_that_is_not_a_missing_object_is_not_a_404(self):
        from unittest import mock

        from orchestra.publish import PublishError

        class Forbidden:
            def get(self, key):
                raise PublishError("the store refused GET runs/run-1/index.html: HTTP 403 AccessDenied")

        with mock.patch("orchestra.publish.S3Client", lambda config: Forbidden()):
            status, body = self.console().render("/pages/run-1/")
        self.assertEqual(status, 503)
        self.assertIn("HTTP 403", body)

    def test_without_a_store_the_console_says_so(self):
        for key in ("ORCH_S3_URL",):
            os.environ.pop(key, None)
        status, body = self.console().render("/pages/run-1/")
        self.assertEqual(status, 404)
        self.assertIn("no page store is configured", body)


if __name__ == "__main__":
    unittest.main()
