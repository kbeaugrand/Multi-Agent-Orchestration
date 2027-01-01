"""A run's result as one self-contained page, published to a local S3 store.

Two decisions shape this module:

* **No runtime dependency.** S3 requests are signed with AWS Signature V4 over ``urllib``:
  HMAC and SHA-256 are in the standard library, so the project still installs nothing.
* **Self-contained means self-contained.** The page carries no ``<script>``, no external
  ``href`` or ``src``, and inline CSS only. It opens offline, and it cannot call out to
  anything - which is also what makes it safe to hand to someone.

What this does not claim: a published page is not secret. It is a rendering of what the
run already wrote into the workspace, and the store it lands in is on an internal network
with no route out, not an access-controlled publication.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .vault import Vault

EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


class PublishError(RuntimeError):
    """Raised when a page cannot be rendered or published."""


class StoreUnavailable(PublishError):
    """Raised when the store does not answer at all."""


@dataclass(frozen=True)
class S3Config:
    endpoint: str
    access_key: str
    secret_key: str = field(repr=False)
    bucket: str = "pages"
    region: str = "us-east-1"
    timeout_s: float = 10.0

    def __repr__(self) -> str:  # never let a secret key reach a log through a repr
        return (
            f"S3Config(endpoint={self.endpoint!r}, bucket={self.bucket!r},"
            f" access_key={self.access_key!r}, secret_key=<hidden>)"
        )


def config_from_env(env: dict[str, str]) -> S3Config | None:
    """The store the environment configures, or None when none is configured."""
    endpoint = str(env.get("ORCH_S3_URL", "")).strip()
    if not endpoint:
        return None
    access = str(env.get("ORCH_S3_ACCESS_KEY", "")).strip()
    secret = str(env.get("ORCH_S3_SECRET_KEY", "")).strip()
    if not access or not secret:
        raise PublishError("ORCH_S3_URL is set but ORCH_S3_ACCESS_KEY or ORCH_S3_SECRET_KEY is empty")
    return S3Config(
        endpoint=endpoint.rstrip("/"),
        access_key=access,
        secret_key=secret,
        bucket=str(env.get("ORCH_S3_BUCKET", "")).strip() or "pages",
        region=str(env.get("ORCH_S3_REGION", "")).strip() or "us-east-1",
        timeout_s=float(env.get("ORCH_S3_TIMEOUT", "10") or 10),
    )


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


class S3Client:
    """The two operations a page needs: put an object, get it back."""

    def __init__(self, config: S3Config, opener: Callable[..., Any] | None = None,
                 now: Callable[[], datetime] | None = None) -> None:
        self.config = config
        self._open = opener or urllib.request.urlopen
        self._now = now or (lambda: datetime.now(timezone.utc))

    # -- signing ------------------------------------------------------------
    def _authorization_for(self, method: str, canonical_uri: str, payload_hash: str,
                           amz_date: str, date: str, service: str = "s3",
                           canonical_query: str = "") -> str:
        canonical_headers = f"host:{self._host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
        signed_headers = "host;x-amz-content-sha256;x-amz-date"
        canonical_request = "\n".join(
            [method, canonical_uri, canonical_query, canonical_headers, signed_headers, payload_hash]
        )
        if self._debug():
            print(f"S3DEBUG canonical_uri={canonical_uri}", file=sys.stderr)
            print(f"S3DEBUG canonical_headers={canonical_headers!r}", file=sys.stderr)
            print(f"S3DEBUG canonical_request={canonical_request!r}", file=sys.stderr)
        scope = f"{date}/{self.config.region}/{service}/aws4_request"
        string_to_sign = "\n".join(
            ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_request.encode()).hexdigest()]
        )
        signing_key = _hmac(f"AWS4{self.config.secret_key}".encode(), date)
        signing_key = _hmac(signing_key, self.config.region)
        signing_key = _hmac(signing_key, service)
        signing_key = _hmac(signing_key, "aws4_request")
        signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
        return (
            f"AWS4-HMAC-SHA256 Credential={self.config.access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )

    @staticmethod
    def _debug() -> bool:
        return bool(os.environ.get("ORCH_S3_DEBUG", "").strip())

    @property
    def _host(self) -> str:
        return urllib.parse.urlparse(self.config.endpoint).netloc

    def _request(self, method: str, key: str, data: bytes | None = None,
                 content_type: str = "application/octet-stream",
                 query: dict[str, str] | None = None) -> bytes:
        payload = data if data is not None else b""
        payload_hash = hashlib.sha256(payload).hexdigest()
        stamp = self._now()
        amz_date = stamp.strftime("%Y%m%dT%H%M%SZ")
        date = stamp.strftime("%Y%m%d")
        path = f"/{self.config.bucket}/{urllib.parse.quote(key.lstrip('/'), safe='/-_.~')}"
        # SigV4 signs the query sorted by name and percent-encoded, so the canonical form is
        # built here and the URL is built from the same pairs: two orderings would produce a
        # signature the store recomputes differently, which reads as a wrong secret.
        canonical_query = ""
        if query:
            canonical_query = "&".join(
                f"{urllib.parse.quote(name, safe='-_.~')}={urllib.parse.quote(value, safe='-_.~')}"
                for name, value in sorted(query.items())
            )
            path = f"{path}?{canonical_query}"
        url = f"{self.config.endpoint}{path}"
        request = urllib.request.Request(url, data=payload if data is not None else None, method=method)  # noqa: S310
        # No explicit Host header: http.client already sends one, and a duplicate made
        # the server compute a different canonical request than the one we signed.
        request.add_header("x-amz-content-sha256", payload_hash)
        request.add_header("x-amz-date", amz_date)
        # The signature covers the path the request actually takes, bucket included: signing
        # the key alone made SeaweedFS answer SignatureDoesNotMatch, because the server signs
        # what it received (/<bucket>/<key>) and not what we meant.
        request.add_header(
            "Authorization",
            self._authorization_for(method, path.split("?")[0], payload_hash, amz_date, date,
                                    canonical_query=canonical_query),
        )
        if data is not None:
            request.add_header("Content-Type", content_type)
        try:
            with self._open(request, timeout=self.config.timeout_s) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise PublishError(
                f"the store refused {method} {key}: HTTP {exc.code}{self._reason(exc)}"
            ) from None
        except (urllib.error.URLError, OSError) as exc:
            raise StoreUnavailable(f"the store did not answer at {self.config.endpoint}: {exc}") from None

    def ensure_bucket(self) -> None:
        """Create the bucket if it is not there yet.

        S3 wants the bucket to exist before an object lands in it, and SeaweedFS creates
        one on `PUT /<bucket>`. It is idempotent there, so a publish does not need to know
        whether this is the first page of the store's life.
        """
        payload = b""
        payload_hash = hashlib.sha256(payload).hexdigest()
        stamp = self._now()
        amz_date = stamp.strftime("%Y%m%dT%H%M%SZ")
        date = stamp.strftime("%Y%m%d")
        url = f"{self.config.endpoint}/{urllib.parse.quote(self.config.bucket, safe='')}"
        request = urllib.request.Request(url, data=payload, method="PUT")  # noqa: S310
        request.add_header("x-amz-content-sha256", payload_hash)
        request.add_header("x-amz-date", amz_date)
        request.add_header(
            "Authorization",
            self._authorization_for("PUT", "/" + self.config.bucket, payload_hash, amz_date, date),
        )
        try:
            with self._open(request, timeout=self.config.timeout_s):
                return
        except urllib.error.HTTPError:
            # A bucket that already exists, or a store that refuses this call, is not a reason to
            # stop here: the PUT that follows says what actually went wrong.
            return
        except (urllib.error.URLError, OSError) as exc:
            # A store that is not listening is not a bucket that exists (#292). Swallowing this
            # made the init container report success while nothing had been created, and the
            # registry that waits for it then started against an empty store.
            raise PublishError(
                f"cannot reach the store at {self.config.endpoint}: {exc}"
            ) from exc

    @staticmethod
    def _reason(exc: urllib.error.HTTPError) -> str:
        """The store's own code and message, when it sent one.

        "HTTP 403" alone sends a person looking in the wrong place: the difference between
        AccessDenied and SignatureDoesNotMatch is the whole diagnosis.
        """
        import re as _re

        try:
            body = exc.read().decode("utf-8", "replace")[:2000]
        except OSError:
            return ""
        code = _re.search(r"<Code>([^<]{1,80})</Code>", body)
        message = _re.search(r"<Message>([^<]{1,200})</Message>", body)
        if not code and not message:
            return ""
        parts = [part.group(1).strip() for part in (code, message) if part]
        return " " + " - ".join(parts)

    def list_prefix(self, prefix: str) -> list[str]:
        """Every key under a prefix, in one page per thousand.

        A shared area is asked "what did this unit write?" before anyone reads it, and a store
        answers that with ListObjectsV2: `list-type=2&prefix=...`. Continuation is followed so
        a prefix with more than a thousand objects still comes back whole.
        """
        keys: list[str] = []
        token = ""
        while True:
            query = {"list-type": "2", "prefix": prefix}
            if token:
                query["continuation-token"] = token
            body = self._request("GET", "", query=query).decode("utf-8", "replace")
            keys += [match.group(1) for match in re.finditer(r"<Key>([^<]*)</Key>", body)]
            token_match = re.search(r"<NextContinuationToken>([^<]*)</NextContinuationToken>", body)
            if not token_match:
                return keys
            token = token_match.group(1)

    def put(self, key: str, data: bytes, content_type: str = "text/html; charset=utf-8") -> str:
        self._request("PUT", key, data, content_type=content_type)
        return key

    def get(self, key: str) -> bytes:
        return self._request("GET", key)


# -- the page ---------------------------------------------------------------
_STYLE = """
body { font: 16px/1.5 -apple-system, "Segoe UI", Roboto, sans-serif; margin: 0 auto; max-width: 60rem;
       padding: 2rem 1.25rem; color: #1c1c1e; background: #fdfdfc; }
h1, h2 { line-height: 1.2; }
h1 { font-size: 1.6rem; margin-bottom: .25rem; }
h2 { font-size: 1.2rem; margin-top: 2rem; border-bottom: 1px solid #e5e5e0; padding-bottom: .25rem; }
table { border-collapse: collapse; width: 100%; font-size: .95rem; }
th, td { text-align: left; padding: .35rem .5rem; border-bottom: 1px solid #ecece8; }
th { font-weight: 600; }
code, pre { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: .9rem; }
pre { background: #f4f4f1; padding: .75rem; overflow-x: auto; white-space: pre-wrap; }
.meta { color: #6b6b70; font-size: .9rem; }
"""


def _text(value: Any) -> str:
    return html.escape(str(value), quote=True)


def render_page(run_dir: Path, *, run_id: str, vault: Vault | None = None) -> str:
    """One self-contained HTML page for a finished run.

    A value the vault knows is refused before anything is rendered: a page is published,
    and a published page is not secret.
    """
    report = run_dir / "report.md"
    metrics_path = run_dir / "metrics.json"
    body = report.read_text(encoding="utf-8") if report.is_file() else ""
    metrics: dict[str, Any] = {}
    if metrics_path.is_file():
        try:
            loaded = json.loads(metrics_path.read_text(encoding="utf-8"))
            metrics = loaded if isinstance(loaded, dict) else {}
        except json.JSONDecodeError:
            metrics = {}

    if vault is not None:
        for name, text in (("report", body), ("metrics", json.dumps(metrics))):
            leaked = vault.first_leak(text)
            if leaked:
                raise PublishError(f"refusing to publish {name}: it holds the value of secret://{leaked}")

    rows = "\n".join(
        f"<tr><th>{_text(key)}</th><td>{_text(value)}</td></tr>"
        for key, value in sorted(metrics.items())
        if not isinstance(value, (dict, list))
    )
    artifacts = sorted(
        path.relative_to(run_dir).as_posix()
        for path in (run_dir / "artifacts").rglob("*")
        if path.is_file()
    ) if (run_dir / "artifacts").is_dir() else []
    artifact_items = "\n".join(f"<li><code>{_text(name)}</code></li>" for name in artifacts)

    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"<title>Run {_text(run_id)}</title>\n<style>{_STYLE}</style>\n</head>\n<body>\n"
        f"<h1>Run {_text(run_id)}</h1>\n"
        '<p class="meta">Rendered from the run\'s own report and metrics. '
        "One file, no script, no external asset.</p>\n"
        f"<h2>Metrics</h2>\n<table>\n{rows or '<tr><td>no metrics</td></tr>'}\n</table>\n"
        f"<h2>Artifacts</h2>\n<ul>\n{artifact_items or '<li>none</li>'}\n</ul>\n"
        f"<h2>Report</h2>\n<pre>{_text(body) if body else 'no report'}</pre>\n"
        "</body>\n</html>\n"
    )


def publish_run(workspace: Path, run_id: str, client: S3Client, *, vault: Vault | None = None,
                source_dir: Path | None = None) -> str:
    """Render the run's page and put it in the store under ``runs/<run-id>/index.html``."""
    run_dir = source_dir or (workspace / "runs" / run_id)
    if not run_dir.is_dir():
        raise PublishError(f"no run directory at {run_dir}")
    page = render_page(run_dir, run_id=run_id, vault=vault)
    client.ensure_bucket()
    return client.put(f"runs/{run_id}/index.html", page.encode("utf-8"))
