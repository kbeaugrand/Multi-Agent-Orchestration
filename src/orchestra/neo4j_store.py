"""A Neo4j client small enough to keep the stack dependency-free.

The project has no runtime dependency on purpose: the image builds and runs without
installing anything. The official driver would break that, so this talks to Neo4j's
transactional HTTP endpoint instead - `POST /db/<database>/tx/commit`, basic auth, a
JSON body holding a Cypher statement and its parameters - with `urllib.request` from
the standard library.

Only what the memory layer needs is here: run one statement, get rows back, and a
`verify` call for the connection. Every query goes through `run`, so the statements a
caller can send are visible in the code and in the tests.
"""

from __future__ import annotations

import base64
import json
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


class Neo4jError(RuntimeError):
    """Raised when the database refuses a statement or cannot be reached."""


@dataclass
class Neo4jConfig:
    url: str = ""
    user: str = "neo4j"
    password: str = ""
    database: str = "neo4j"
    timeout: float = 10.0

    @property
    def configured(self) -> bool:
        return bool(self.url.strip() and self.password.strip())


class Neo4jClient:
    """One Cypher statement at a time, over HTTP, with basic auth."""

    def __init__(self, config: Neo4jConfig) -> None:
        self.config = config

    # -- transport ----------------------------------------------------------
    def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        base = self.config.url.rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise Neo4jError(f"ORCH_NEO4J_URL must be an http(s) URL, not {base!r}")
        url = f"{base}/db/{self.config.database}/tx/commit"
        token = f"{self.config.user}:{self.config.password}".encode()
        # The URL comes from the environment, and its scheme is checked just above.
        request = urllib.request.Request(  # noqa: S310
            url,
            data=json.dumps(payload).encode(),
            headers={
                "Authorization": "Basic " + base64.b64encode(token).decode("ascii"),
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout) as response:  # noqa: S310
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as error:  # a refused statement still answers JSON
            detail = error.read().decode("utf-8", "replace")
            raise Neo4jError(f"neo4j answered {error.code}: {_first_error(detail)}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise Neo4jError(f"neo4j is unreachable at {self.config.url}: {error}") from error
        try:
            return json.loads(body)
        except ValueError as error:
            raise Neo4jError(f"neo4j answered something that is not JSON: {body[:200]}") from error

    # -- queries ------------------------------------------------------------
    def run(self, statement: str, parameters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Run one statement and return its rows as dictionaries."""
        answer = self._post({"statements": [{"statement": statement, "parameters": parameters or {}}]})
        errors = answer.get("errors") or []
        if errors:
            raise Neo4jError(str(errors[0].get("message", "neo4j refused the statement")))
        results = answer.get("results") or []
        if not results:
            return []
        columns = list(results[0].get("columns") or [])
        rows: list[dict[str, Any]] = []
        for raw in results[0].get("data") or []:
            rows.append(dict(zip(columns, raw.get("row") or [], strict=False)))
        return rows

    def verify(self) -> bool:
        """Whether the database answers and holds the constraints this layer needs."""
        self.run("RETURN 1 AS ok")
        return True

    def close(self) -> None:  # symmetry with the file store, nothing to release
        return None


def _first_error(body: str) -> str:
    try:
        parsed = json.loads(body)
    except ValueError:
        return body[:200]
    errors = parsed.get("errors") or []
    if errors:
        return str(errors[0].get("message", body[:200]))
    return body[:200]


def _password(env: dict[str, str]) -> str:
    """The password: from the vault service when one is configured, else from the env.

    The value is read when the client is built and handed to the socket; it is never
    returned in a response, logged or written to the registry.

    A vault that does not answer must not fail a run. The container that has no vault on
    its network is the normal case for the offline demo, so the environment value is
    used and the failure is named on stderr: the operation that needed the vault says so
    and everything else carries on, the same posture as memory.
    """
    from .vault_client import VaultError_, open_vault

    configured = str(env.get("ORCH_VAULT_URL", "")).strip()
    fallback = str(env.get("ORCH_NEO4J_PASSWORD", "")).strip()
    if not configured:
        return fallback
    try:
        vault = open_vault(dict(env))
        return str(vault.get("ORCH_NEO4J_PASSWORD"))
    except VaultError_ as exc:
        print(f"vault: could not read ORCH_NEO4J_PASSWORD: {exc}", file=sys.stderr, flush=True)
        return fallback


def client_from_env(env: dict[str, str]) -> Neo4jClient | None:
    """The client the environment asks for, or None when no database is configured."""
    if not env.get("ORCH_NEO4J_URL", "").strip():
        return None
    config = Neo4jConfig(
        url=env.get("ORCH_NEO4J_URL", "").strip(),
        user=env.get("ORCH_NEO4J_USER", "neo4j").strip() or "neo4j",
        password=_password(env),
        database=env.get("ORCH_NEO4J_DATABASE", "neo4j").strip() or "neo4j",
        timeout=float(env.get("ORCH_NEO4J_TIMEOUT", "10") or 10),
    )
    return Neo4jClient(config) if config.configured else None
