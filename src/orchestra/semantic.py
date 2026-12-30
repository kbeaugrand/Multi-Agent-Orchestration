"""Semantic memory: find what a task needs by meaning, not by recency.

Neo4j stays the source of truth. This module keeps a derived index next to it: each entry,
entity and relation is embedded when it is written, and the vector goes to SeaweedFS's
S3 Vectors API under the node's own id. A recall embeds the task, asks the index for the
nearest ids, and the graph resolves those ids back to current, sourced lines.

Three decisions shape it:

* **The index holds no text.** A vector carries `kind`, `scope` and a digest of the text it
  was made from, and nothing else. The words stay in Neo4j, where the vault rules already
  apply, so a stale or leaked index cannot hand back a fact the graph no longer holds.
* **The index follows the model.** Its name carries a fingerprint of the embedding model
  and its dimension. A different model is a different vector space, so it gets a new index
  instead of silently mixing two spaces in one; `orchestra reindex-memory` fills it.
* **Neo4j can run alone.** A failed lookup or write warns and backs off. An explicit
  `reindex-memory` instead reports the failure to the operator.

Embeddings come from an OpenAI-compatible `/v1/embeddings`. The reranker is a Qwen3-Reranker
served by `/v1/completions`: LM Studio has no rerank endpoint and returns no logprobs, so the
reranker answers "yes" or "no" for each candidate, and it is a filter, not a score.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.client import HTTPException
from typing import Any
from urllib.parse import urlparse

from .publish import S3Client, S3Config

KINDS = ("memory", "entity", "relation", "skill")
#: Embeddings per request: a batch is one HTTP call, and the model has a context to respect.
EMBED_BATCH = 16
# Qwen's byte-level tokenizer needs at most one token per UTF-8 byte, plus special tokens.
EMBED_CHUNK_BYTES = 8192 - 2
#: Vectors per PutVectors. 4096 floats are about 40 KB of JSON, and the store caps a body.
PUT_BATCH = 8
LOOKUP_BATCH = 100
#: How long a failed backend is left alone before the next attempt.
COOLDOWN_S = 30.0
RERANK_WORKERS = 4

_NAME = re.compile(r"^[a-z0-9][a-z0-9.-]{1,40}$")
_RERANK_SYSTEM = (
    "Judge whether the Document meets the requirements based on the Query and the Instruct "
    'provided. Note that the answer can only be "yes" or "no".'
)
_RERANK_INSTRUCT = "Given a task to carry out, retrieve the stored memory facts that are relevant to it"


class SemanticError(RuntimeError):
    """Raised by the clients; the index turns it into a warning."""


class VectorError(SemanticError):
    """The vector store answered, and said no."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Item:
    """One node to index: its id, what it is, and the sentence that stands for it."""

    id: str
    kind: str
    text: str
    scope: str = ""

    def digest(self) -> str:
        return hashlib.sha256(self.text.strip().encode("utf-8")).hexdigest()[:16]

    def metadata(self) -> dict[str, str]:
        found = {"kind": self.kind, "sha": self.digest()}
        if self.scope:
            found["scope"] = self.scope
        return found


@dataclass(frozen=True)
class Hit:
    """A nearest neighbour: an id and how far it is (cosine distance, 0 is identical)."""

    id: str
    kind: str
    distance: float


@dataclass(frozen=True)
class SemanticConfig:
    embed_model: str
    base_url: str
    vector_url: str
    access_key: str
    secret_key: str = field(repr=False)
    api_key: str = field(default="", repr=False)
    rerank_model: str = ""
    dimension: int = 4096
    bucket: str = "orchestra-memory"
    index: str = "memory"
    region: str = "us-east-1"
    allowed_hosts: tuple[str, ...] = ()
    #: Neighbours asked of the index, and how many of them the reranker judges.
    candidates: int = 24
    rerank_candidates: int = 12
    #: The nearest neighbours a reranker refusal cannot remove (0 makes the reranker a pure filter).
    rerank_keep: int = 1
    #: 0 keeps every neighbour; above 0 drops the ones further than this cosine distance.
    max_distance: float = 0.0
    embed_timeout_s: float = 120.0
    rerank_timeout_s: float = 30.0
    rerank_budget_s: float = 20.0
    vector_timeout_s: float = 15.0
    #: Per-node work limit, independent of the per-input token window.
    max_chars: int = 12_000

    @property
    def index_name(self) -> str:
        """The index for this model and dimension: another model gets another index."""
        fingerprint = hashlib.sha256(f"{self.embed_model}|{self.dimension}".encode()).hexdigest()[:8]
        return f"{self.index}-{fingerprint}"


def _number(env: dict[str, str], name: str, default: float, minimum: float) -> float:
    raw = str(env.get(name, "")).strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise SemanticError(f"{name} must be a number, got {raw!r}") from None
    if not math.isfinite(value) or (isinstance(default, int) and not value.is_integer()):
        raise SemanticError(f"{name} must be a finite {'integer' if isinstance(default, int) else 'number'}")
    if value < minimum:
        raise SemanticError(f"{name} must be at least {minimum:g}, got {raw!r}")
    return value


def config_from_env(env: dict[str, str]) -> SemanticConfig | None:
    """The semantic memory the environment configures, or None when it is not asked for.

    `ORCH_EMBED_MODEL` is the switch: without it nothing here runs and memory behaves as
    it did. With it, the rest has to be there, and a gap is an error that says which.
    """
    model = str(env.get("ORCH_EMBED_MODEL", "")).strip()
    if not model:
        return None
    base_url = (str(env.get("ORCH_EMBED_URL", "")).strip() or str(env.get("ORCH_BASE_URL", "")).strip()).rstrip("/")
    if not base_url:
        raise SemanticError("ORCH_EMBED_MODEL is set but neither ORCH_EMBED_URL nor ORCH_BASE_URL is")
    try:
        parsed = urlparse(base_url)
        host = (parsed.hostname or "").lower()
    except ValueError:
        raise SemanticError("invalid embedding URL") from None
    if not host or parsed.scheme not in ("http", "https") or parsed.username is not None:
        raise SemanticError("the embedding URL must be an HTTP(S) URL without credentials")
    allowed = tuple(
        part.strip().lower() for part in str(env.get("ORCH_ALLOWED_HOSTS", "")).split(",") if part.strip()
    ) or (host,)
    if host not in allowed:
        raise SemanticError(f"refusing to call {host!r}: not in ORCH_ALLOWED_HOSTS ({', '.join(allowed)})")
    vector_url = (str(env.get("ORCH_VECTOR_URL", "")).strip() or str(env.get("ORCH_S3_URL", "")).strip()).rstrip("/")
    if not vector_url:
        raise SemanticError("ORCH_EMBED_MODEL is set but neither ORCH_VECTOR_URL nor ORCH_S3_URL is")
    try:
        target = urlparse(vector_url)
    except ValueError:
        raise SemanticError("invalid vector store URL") from None
    if not target.hostname or target.scheme not in ("http", "https") or target.username is not None:
        raise SemanticError("the vector store URL must be an HTTP(S) URL without credentials")
    access = str(env.get("ORCH_VECTOR_ACCESS_KEY", "")).strip()
    secret = str(env.get("ORCH_VECTOR_SECRET_KEY", "")).strip()
    if not access and not secret:
        access = str(env.get("ORCH_S3_ACCESS_KEY", "")).strip()
        secret = str(env.get("ORCH_S3_SECRET_KEY", "")).strip()
    if not access or not secret:
        raise SemanticError(
            "the vector store needs a credential: set ORCH_VECTOR_ACCESS_KEY and ORCH_VECTOR_SECRET_KEY "
            "(in Compose, ORCH_S3_MEMORY_ACCESS_KEY and ORCH_S3_MEMORY_SECRET_KEY)"
        )
    bucket = str(env.get("ORCH_VECTOR_BUCKET", "")).strip() or "orchestra-memory"
    index = str(env.get("ORCH_VECTOR_INDEX", "")).strip() or "memory"
    for label, value in (("ORCH_VECTOR_BUCKET", bucket), ("ORCH_VECTOR_INDEX", index)):
        if not _NAME.match(value):
            raise SemanticError(f"{label} must be lowercase letters, digits, dots and dashes, got {value!r}")
    dimension = int(_number(env, "ORCH_EMBED_DIM", 4096, 1))
    candidates = int(_number(env, "ORCH_RECALL_CANDIDATES", 24, 1))
    return SemanticConfig(
        embed_model=model,
        base_url=base_url,
        vector_url=vector_url,
        access_key=access,
        secret_key=secret,
        api_key=str(env.get("ORCH_API_KEY", "")).strip(),
        rerank_model=str(env.get("ORCH_RERANK_MODEL", "")).strip(),
        dimension=dimension,
        bucket=bucket,
        index=index,
        region=str(env.get("ORCH_S3_REGION", "")).strip() or "us-east-1",
        allowed_hosts=allowed,
        candidates=min(candidates, 100),
        rerank_candidates=int(_number(env, "ORCH_RERANK_CANDIDATES", 12, 1)),
        rerank_keep=int(_number(env, "ORCH_RERANK_KEEP", 1, 0)),
        max_distance=_number(env, "ORCH_RECALL_MAX_DISTANCE", 0.0, 0.0),
        embed_timeout_s=_number(env, "ORCH_EMBED_TIMEOUT_S", 120.0, 1.0),
        rerank_timeout_s=_number(env, "ORCH_RERANK_TIMEOUT_S", 30.0, 1.0),
        rerank_budget_s=_number(env, "ORCH_RERANK_BUDGET_S", 20.0, 1.0),
        vector_timeout_s=_number(env, "ORCH_VECTOR_TIMEOUT_S", 15.0, 1.0),
        max_chars=int(_number(env, "ORCH_EMBED_MAX_CHARS", 12_000, 500)),
    )


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit]


class _ModelServer:
    """POST JSON to the model server, the way the provider does: one allowed host, a bearer key."""

    def __init__(self, config: SemanticConfig, opener: Callable[..., Any] | None = None) -> None:
        self.config = config
        self._open = opener or urllib.request.urlopen

    def post(self, path: str, payload: dict[str, Any], timeout_s: float, *, retries: int = 1) -> dict[str, Any]:
        headers = {"Content-Type": "application/json", "User-Agent": "orchestra-demo/0.1"}
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        body = json.dumps(payload).encode("utf-8")
        last: Exception | None = None
        for attempt in range(retries + 1):
            request = urllib.request.Request(  # noqa: S310
                f"{self.config.base_url}{path}", data=body, headers=headers, method="POST"
            )
            try:
                with self._open(request, timeout=timeout_s) as response:
                    result = json.loads(response.read().decode("utf-8"))
                    if not isinstance(result, dict):
                        raise SemanticError(f"invalid JSON response from {path}")
                    return result
            except urllib.error.HTTPError as exc:
                last = SemanticError(f"HTTP {exc.code} from {self.config.base_url}{path}")
                if exc.code < 500:
                    break
            except (OSError, HTTPException, ValueError) as exc:
                last = SemanticError(f"{type(exc).__name__} calling {self.config.base_url}{path}: {exc}")
            if attempt < retries:
                time.sleep(1.0)
        raise last or SemanticError(f"no answer from {self.config.base_url}{path}")


class Embedder:
    """Text to vectors, through `/v1/embeddings`."""

    def __init__(self, config: SemanticConfig, opener: Callable[..., Any] | None = None) -> None:
        self.config = config
        self._server = _ModelServer(config, opener)

    def embed(self, texts: list[str]) -> list[list[float]]:
        chunks: list[str] = []
        ends: list[int] = []
        for text in texts:
            raw = _clip(text, self.config.max_chars).encode("utf-8")
            while len(raw) > EMBED_CHUNK_BYTES:
                part = raw[:EMBED_CHUNK_BYTES].decode("utf-8", errors="ignore")
                chunks.append(part)
                raw = raw[len(part.encode("utf-8")):]
            chunks.append(raw.decode("utf-8"))
            ends.append(len(chunks))
        vectors: list[list[float]] = []
        for start in range(0, len(chunks), EMBED_BATCH):
            vectors += self._batch(chunks[start:start + EMBED_BATCH])
        if len(vectors) == len(texts):
            return vectors
        # Pool long inputs under one graph id. Weight by length so a short tail does
        # not count as much as a full chunk. Cosine distance ignores the overall scale.
        pooled: list[list[float]] = []
        start = 0
        for end in ends:
            if end - start == 1:
                pooled.append(vectors[start])
            else:
                weights = [len(chunk) for chunk in chunks[start:end]]
                total = sum(weights)
                pooled.append([
                    sum(value * weight for value, weight in zip(column, weights, strict=True)) / total
                    for column in zip(*vectors[start:end], strict=True)
                ])
            start = end
        return pooled

    def _batch(self, texts: list[str]) -> list[list[float]]:
        payload = {"model": self.config.embed_model, "input": texts}
        data = self._server.post("/embeddings", payload, self.config.embed_timeout_s)
        try:
            rows = sorted(data["data"], key=lambda row: row["index"])
            if [row["index"] for row in rows] != list(range(len(texts))):
                raise SemanticError("the embedding response indexes do not match the requested inputs")
            vectors = [[float(value) for value in row["embedding"]] for row in rows]
        except (KeyError, TypeError, ValueError) as exc:
            raise SemanticError(f"the embedding answer is not shaped as expected: {exc!r}") from None
        for vector in vectors:
            if not all(math.isfinite(value) for value in vector):
                raise SemanticError("the embedding contains a non-finite value")
            if len(vector) != self.config.dimension:
                raise SemanticError(
                    f"{self.config.embed_model} returned {len(vector)} dimensions but ORCH_EMBED_DIM is "
                    f"{self.config.dimension}"
                )
        return vectors


class Reranker:
    """A yes or no per candidate, from a Qwen3-Reranker behind `/v1/completions`."""

    def __init__(self, config: SemanticConfig, opener: Callable[..., Any] | None = None) -> None:
        self.config = config
        self._server = _ModelServer(config, opener)

    @staticmethod
    def prompt(query: str, document: str) -> str:
        return (
            f"<|im_start|>system\n{_RERANK_SYSTEM}<|im_end|>\n"
            f"<|im_start|>user\n<Instruct>: {_RERANK_INSTRUCT}\n<Query>: {query}\n<Document>: {document}<|im_end|>\n"
            "<|im_start|>assistant\n<think>\n\n</think>\n\n"
        )

    def judge_one(self, query: str, document: str, timeout_s: float) -> bool | None:
        payload = {
            "model": self.config.rerank_model,
            "prompt": self.prompt(_clip(query, 4000), _clip(document, 2000)),
            "max_tokens": 1,
            "temperature": 0,
        }
        data = self._server.post("/completions", payload, timeout_s, retries=0)
        try:
            answer = str(data["choices"][0]["text"]).strip().lower()
        except (KeyError, IndexError, TypeError):
            raise SemanticError("the reranker answer is not shaped as expected") from None
        if answer.startswith("yes"):
            return True
        if answer.startswith("no"):
            return False
        return None


class VectorStore:
    """The S3 Vectors API of SeaweedFS: signed JSON posts, one operation per path."""

    _ensured: set[tuple[str, str, str]] = set()
    _lock = threading.Lock()

    def __init__(self, config: SemanticConfig, opener: Callable[..., Any] | None = None,
                 now: Callable[[], datetime] | None = None) -> None:
        self.config = config
        self._open = opener or urllib.request.urlopen
        self._now = now or (lambda: datetime.now(timezone.utc))
        # Reuses the page store's SigV4 signer: the same algorithm, another service name.
        self._signer = S3Client(
            S3Config(endpoint=config.vector_url, access_key=config.access_key, secret_key=config.secret_key,
                     region=config.region)
        )

    def call(self, operation: str, body: dict[str, Any]) -> dict[str, Any]:
        payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
        payload_hash = hashlib.sha256(payload).hexdigest()
        stamp = self._now()
        amz_date = stamp.strftime("%Y%m%dT%H%M%SZ")
        request = urllib.request.Request(  # noqa: S310
            f"{self.config.vector_url}/{operation}", data=payload, method="POST"
        )
        request.add_header("Content-Type", "application/json")
        request.add_header("x-amz-content-sha256", payload_hash)
        request.add_header("x-amz-date", amz_date)
        request.add_header(
            "Authorization",
            self._signer._authorization_for(
                "POST", f"/{operation}", payload_hash, amz_date, stamp.strftime("%Y%m%d"), service="s3vectors"
            ),
        )
        try:
            with self._open(request, timeout=self.config.vector_timeout_s) as response:
                raw = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:300]
            if exc.code == 404:
                # The bucket or the index is gone (a wiped volume): create them again next time.
                with self._lock:
                    self._ensured.discard((self.config.vector_url, self.config.bucket, self.config.index_name))
            raise VectorError(f"{operation}: HTTP {exc.code} {detail}".strip(), exc.code) from None
        except (OSError, HTTPException, ValueError) as exc:
            raise VectorError(
                f"{operation}: the vector store did not answer at {self.config.vector_url}: {exc}"
            ) from None
        try:
            result = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raise VectorError(f"{operation}: the answer is not JSON") from None
        if not isinstance(result, dict):
            raise VectorError(f"{operation}: expected a JSON object")
        return result

    def _idempotent(self, operation: str, body: dict[str, Any]) -> None:
        try:
            self.call(operation, body)
        except VectorError as exc:
            if exc.status != 409:  # already there is what was asked for
                raise

    def ensure(self) -> None:
        """Create the bucket and the index when they are not there; cheap once done."""
        marker = (self.config.vector_url, self.config.bucket, self.config.index_name)
        with self._lock:
            if marker in self._ensured:
                return
        self._idempotent("CreateVectorBucket", {"vectorBucketName": self.config.bucket})
        self._idempotent(
            "CreateIndex",
            {
                "vectorBucketName": self.config.bucket,
                "indexName": self.config.index_name,
                "dataType": "float32",
                "dimension": self.config.dimension,
                "distanceMetric": "cosine",
                "metadataConfiguration": {"nonFilterableMetadataKeys": ["sha"]},
            },
        )
        with self._lock:
            self._ensured.add(marker)

    def _target(self) -> dict[str, str]:
        return {"vectorBucketName": self.config.bucket, "indexName": self.config.index_name}

    def put(self, rows: list[tuple[Item, list[float]]]) -> None:
        for start in range(0, len(rows), PUT_BATCH):
            self.call(
                "PutVectors",
                {
                    **self._target(),
                    "vectors": [
                        {"key": item.id, "data": {"float32": vector}, "metadata": item.metadata()}
                        for item, vector in rows[start:start + PUT_BATCH]
                    ],
                },
            )

    def delete(self, keys: list[str]) -> None:
        for start in range(0, len(keys), LOOKUP_BATCH):
            self.call("DeleteVectors", {**self._target(), "keys": keys[start:start + LOOKUP_BATCH]})

    @staticmethod
    def _rows(data: dict[str, Any]) -> list[dict[str, Any]]:
        rows = data.get("vectors") or []
        if not isinstance(rows, list) or not all(
            isinstance(row, dict) and row.get("key") and isinstance(row.get("metadata"), dict) for row in rows
        ):
            raise VectorError("invalid vector store response: expected keys with metadata")
        return rows

    def digests(self, keys: list[str]) -> dict[str, str]:
        """The text digest each key was indexed from, for the keys the index holds."""
        found: dict[str, str] = {}
        for start in range(0, len(keys), LOOKUP_BATCH):
            data = self.call(
                "GetVectors", {**self._target(), "keys": keys[start:start + LOOKUP_BATCH], "returnMetadata": True}
            )
            for row in self._rows(data):
                found[row["key"]] = str(row["metadata"].get("sha", ""))
        return found

    def query(self, vector: list[float], top_k: int, kinds: Iterable[str] = ()) -> list[Hit]:
        body: dict[str, Any] = {
            **self._target(),
            "topK": top_k,
            "queryVector": {"float32": vector},
            "returnDistance": True,
            "returnMetadata": True,
        }
        wanted = sorted(set(kinds))
        if wanted and set(wanted) != set(KINDS):
            body["filter"] = {"kind": {"$in": wanted}}
        data = self.call("QueryVectors", body)
        hits = []
        for row in self._rows(data):
            distance = row.get("distance")
            if not isinstance(distance, (float, int)) or not math.isfinite(distance):
                raise VectorError("QueryVectors: missing or invalid cosine distance")
            hits.append(Hit(row["key"], row["metadata"].get("kind", ""), distance))
        hits.sort(key=lambda hit: hit.distance)
        return hits


def _default_warn(message: str) -> None:
    print(f"warn: {message}", file=sys.stderr)


class SemanticIndex:
    """The graph's derived index. Only explicit repair propagates backend failures."""

    def __init__(
        self,
        config: SemanticConfig,
        *,
        embedder: Embedder | None = None,
        store: VectorStore | None = None,
        reranker: Reranker | None = None,
        warn: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self.embedder = embedder or Embedder(config)
        self.store = store or VectorStore(config)
        self.reranker = reranker if reranker is not None else (Reranker(config) if config.rerank_model else None)
        self.warn = warn or _default_warn
        self._clock = clock
        self._down_until = 0.0
        self._rerank_down_until = 0.0

    @classmethod
    def from_env(cls, env: dict[str, str], *, warn: Callable[[str], None] | None = None) -> SemanticIndex | None:
        """The index the environment configures; None when it is off or cannot be set up."""
        report = warn or _default_warn
        try:
            config = config_from_env(env)
        except SemanticError as exc:
            report(f"semantic memory is off: {exc}")
            return None
        return cls(config, warn=report) if config is not None else None

    # -- state --------------------------------------------------------------
    @property
    def reranks(self) -> bool:
        return self.reranker is not None

    def _usable(self) -> bool:
        return self._clock() >= self._down_until

    def _fail(self, what: str, exc: Exception) -> None:
        self._down_until = self._clock() + COOLDOWN_S
        self.warn(f"semantic memory: {what} failed, memory carries on without it: {exc}")

    # -- writing ------------------------------------------------------------
    def upsert(self, items: list[Item]) -> bool:
        """Embed and store these nodes. False when nothing was stored; a node is never lost for it.

        The node is already in Neo4j when this runs, so a failure leaves it unindexed, and
        `orchestra reindex-memory` brings the index back in line.
        """
        items = [item for item in items if item.text.strip()]
        if not items:
            return True
        if not self._usable():
            return False
        try:
            self._store(items)
        except (SemanticError, ValueError) as exc:
            self._fail("indexing", exc)
            return False
        return True

    def drop(self, ids: list[str]) -> bool:
        """Forget these nodes: they were superseded, so recall must stop offering them."""
        ids = [item for item in ids if item]
        if not ids:
            return True
        if not self._usable():
            return False
        try:
            self.store.ensure()
            self.store.delete(ids)
        except (SemanticError, ValueError) as exc:
            self._fail("removing from the index", exc)
            return False
        return True

    def _store(self, items: list[Item]) -> None:
        limit = self.config.max_chars
        for item in items:
            if len(item.text.strip()) > limit:
                self.warn(
                    f"semantic memory: {item.id} is {len(item.text.strip())} characters, only its first "
                    f"{limit} are embedded (ORCH_EMBED_MAX_CHARS)"
                )
        vectors = self.embedder.embed([item.text for item in items])
        self.store.ensure()
        self.store.put(list(zip(items, vectors, strict=True)))

    def reindex(self, items: list[Item], stale: list[str], *, force: bool = False) -> dict[str, int]:
        """Bring the index in line with the graph. Raises: the caller is a command that reports it.

        A node whose digest already matches is left alone, so a second run embeds nothing.
        """
        self.store.ensure()
        known = {} if force else self.store.digests([item.id for item in items])
        todo = [item for item in items if known.get(item.id) != item.digest()]
        for start in range(0, len(todo), EMBED_BATCH):
            self._store(todo[start:start + EMBED_BATCH])
        if stale:
            self.store.delete(stale)
        return {"indexed": len(todo), "unchanged": len(items) - len(todo), "removed": len(stale)}

    # -- reading ------------------------------------------------------------
    def search(self, query: str, kinds: Iterable[str] = (), limit: int = 0) -> list[Hit] | None:
        """The nearest nodes to the query, closest first.

        None means the index could not answer, which is different from an empty list: an
        empty list says nothing here is near, and the caller may trust that.
        """
        query = query.strip()
        if not query:
            return []
        if not self._usable():
            return None
        try:
            [vector] = self.embedder.embed([query])
            self.store.ensure()
            hits = self.store.query(vector, limit or self.config.candidates, kinds)
        except (SemanticError, ValueError) as exc:
            self._fail("search", exc)
            return None
        if self.config.max_distance > 0:
            hits = [hit for hit in hits if hit.distance <= self.config.max_distance]
        return hits

    def judge(self, query: str, documents: list[str]) -> list[bool | None]:
        """Whether each document is relevant to the query; None where it could not be judged.

        The calls run side by side and share one deadline. What the deadline or a failure
        leaves unjudged is None, which the caller keeps in the order the vectors gave.
        """
        unknown: list[bool | None] = [None] * len(documents)
        if self.reranker is None or not documents or self._clock() < self._rerank_down_until:
            return unknown
        reranker = self.reranker
        pool = ThreadPoolExecutor(max_workers=RERANK_WORKERS)
        futures = [
            pool.submit(reranker.judge_one, query, document, self.config.rerank_timeout_s)
            for document in documents
        ]
        wait(futures, timeout=self.config.rerank_budget_s)
        pool.shutdown(wait=False, cancel_futures=True)
        verdicts = list(unknown)
        failure: Exception | None = None
        for position, future in enumerate(futures):
            if not future.done() or future.cancelled():
                continue
            try:
                verdicts[position] = future.result()
            except (SemanticError, ValueError) as exc:
                failure = exc
        if all(verdict is None for verdict in verdicts):
            self._rerank_down_until = self._clock() + COOLDOWN_S
            self.warn(
                "semantic memory: reranking unavailable, keeping the vector order"
                + (f": {failure}" if failure else ": no answer within the budget")
            )
        return verdicts


def open_semantic(
    env: dict[str, str] | None = None, *, warn: Callable[[str], None] | None = None
) -> SemanticIndex | None:
    """The semantic index for this process's environment, or None when it is off."""
    return SemanticIndex.from_env(env if env is not None else dict(os.environ), warn=warn)
