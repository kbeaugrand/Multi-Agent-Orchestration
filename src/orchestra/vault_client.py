"""Secrets fetched by name from an OpenBao vault, at the moment of use.

The vault is a service now, not a file on the host: the value a run needs is read when
it is needed, by name, and nothing about it reaches a log, a registry row, a catalog
entry or an error message.

Two decisions shape this module:

* **No runtime dependency.** The same posture as the Neo4j client: HTTP and JSON through
  ``urllib``. The project still installs nothing to run.
* **A vault that is down is a named failure, not a dead run.** The caller gets an
  exception that names what it could not read and why, records it, and carries on with
  everything that did not need that secret.

What this does not claim: the secret still ends up in the memory of whatever process
uses it, and the host's ``.env`` still holds the token that opens the vault.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


class VaultError_(RuntimeError):
    """Raised when the vault cannot be reached or refuses a request."""


class SecretMissing(VaultError_):
    """Raised when the vault answers but does not hold the name asked for."""


class VaultUnavailable(VaultError_):
    """Raised when the vault does not answer at all."""


@dataclass(frozen=True)
class VaultConfig:
    """Where the vault is and how to open it. The token is never printed."""

    url: str
    token: str
    mount: str = "secret"
    timeout_s: float = 5.0

    def __repr__(self) -> str:  # never let a token reach a log through a repr
        return f"VaultConfig(url={self.url!r}, mount={self.mount!r}, token=<hidden>)"


def config_from_env(env: dict[str, str]) -> VaultConfig | None:
    """The vault the environment configures, or None when none is configured.

    A URL without a token is a configuration mistake, not "no vault": it is refused
    here, where the message can name the variable, instead of at the first read.
    """
    url = str(env.get("ORCH_VAULT_URL", "")).strip()
    if not url:
        return None
    token = str(env.get("ORCH_VAULT_TOKEN", "")).strip()
    if not token:
        raise VaultError_("ORCH_VAULT_URL is set but ORCH_VAULT_TOKEN is empty")
    if not url.startswith(("http://", "https://")):
        raise VaultError_(f"ORCH_VAULT_URL must be an http(s) URL, got {url!r}")
    mount = str(env.get("ORCH_VAULT_MOUNT", "")).strip() or "secret"
    return VaultConfig(url=url.rstrip("/"), token=token, mount=mount)


class OpenBaoClient:
    """The KV engine over HTTP: read a name, write a name, list names."""

    def __init__(self, config: VaultConfig, opener: Callable[..., Any] | None = None) -> None:
        self.config = config
        self._open = opener or urllib.request.urlopen

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                 token: str = "") -> dict[str, Any]:
        url = f"{self.config.url}/v1/{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = urllib.request.Request(url, data=data, method=method)  # noqa: S310
        request.add_header("X-Vault-Token", token or self.config.token)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self._open(request, timeout=self.config.timeout_s) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise SecretMissing(f"the vault holds no secret named {path.rsplit('/', 1)[-1]!r}") from None
            raise VaultUnavailable(f"the vault refused {method} {path}: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise VaultUnavailable(f"the vault did not answer at {self.config.url}: {exc}") from None
        if not body.strip():
            return {}
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            raise VaultUnavailable(f"the vault answered {method} {path} with something that is not JSON") from None
        return parsed if isinstance(parsed, dict) else {}

    def get(self, name: str) -> str:
        """Read one secret by name. A missing name is a clear error, not a traceback."""
        body = self._request("GET", f"{self.config.mount}/data/{name}")
        data = body.get("data") or {}
        inner = data.get("data") if isinstance(data, dict) else None
        if not isinstance(inner, dict) or "value" not in inner:
            raise SecretMissing(f"the vault holds no secret named {name!r}")
        return str(inner["value"])

    def put(self, name: str, value: str) -> None:
        """Write one secret. Used by the tests and by an operator, never by a run."""
        self._request("POST", f"{self.config.mount}/data/{name}", {"data": {"value": value}})

    def put_fields(self, name: str, fields: dict[str, str]) -> None:
        """Write several keys under one name.

        The page that writes the vault (#229) is the only caller: a credential is a user name
        and a password, and the run reads it back by name with :meth:`get_fields`. This client
        holds the token that may read every secret, so the *service* must not use it - it gets
        its own write-only token, and that token's policy is what bounds this call.
        """
        self._request("POST", f"{self.config.mount}/data/{name}", {"data": dict(fields)})

    def get_fields(self, name: str) -> dict[str, str]:
        """Every key stored under a name. A missing name is a clear error, not a traceback."""
        body = self._request("GET", f"{self.config.mount}/data/{name}")
        data = body.get("data") or {}
        inner = data.get("data") if isinstance(data, dict) else None
        if not isinstance(inner, dict) or not inner:
            raise SecretMissing(f"the vault holds no secret named {name!r}")
        return {str(key): str(value) for key, value in inner.items()}

    def names(self) -> list[str]:
        """The names the vault holds, sorted. Never the values."""
        body = self._request("LIST", f"{self.config.mount}/metadata")
        data = body.get("data") or {}
        keys = data.get("keys") if isinstance(data, dict) else None
        return sorted(str(key) for key in (keys or []))

    def sealed(self) -> bool:
        """Whether the vault is up but sealed, which is the normal state after a restart.

        `GET /v1/sys/health` answers without a token: 200 when active and unsealed, 501
        when unsealed but standby, 503 when sealed. A vault that does not answer at all is
        reported as not sealed, because "sealed" is a state only a live server has.
        """
        try:
            body = self._request_unauthenticated("GET", "sys/health")
        except VaultUnavailable:
            return False
        return bool(body.get("sealed", False))

    def _request_unauthenticated(self, method: str, path: str) -> dict[str, Any]:
        url = f"{self.config.url}/v1/{path}"
        request = urllib.request.Request(url, method=method)  # noqa: S310
        try:
            with self._open(request, timeout=self.config.timeout_s) as response:
                body = response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            # 503 is the sealed answer: the status code is the information, not an error.
            try:
                return json.loads(exc.read().decode("utf-8"))
            except (json.JSONDecodeError, OSError):
                raise VaultUnavailable(f"the vault answered {method} /v1/{path}: HTTP {exc.code}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise VaultUnavailable(f"the vault did not answer at {self.config.url}: {exc}") from None
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            raise VaultUnavailable(f"the vault answered {method} /v1/{path} with something that is not JSON") from None
        return parsed if isinstance(parsed, dict) else {}

    def write_policy(self, name: str, rules: str, *, token: str = "") -> None:
        """Write an ACL policy. Needs a token that may write policy - the root token."""
        self._request("PUT", f"sys/policies/acl/{name}", {"policy": rules}, token=token)

    def create_token(self, token_id: str, policies: list[str], *, token: str = "",
                     display_name: str = "orchestra") -> str:
        """Register a token with a value the operator chose, and return it.

        `id` is the point: the stack's token already exists in `.env`, so setup registers
        that value instead of printing a new one for someone to copy.
        """
        self._request(
            "POST",
            "auth/token/create",
            {
                "id": token_id,
                "policies": policies,
                "no_parent": True,
                "no_default_policy": True,
                "ttl": "0",
                "display_name": display_name,
            },
            token=token,
        )
        return token_id

    def has(self, name: str) -> bool:
        try:
            self.get(name)
        except SecretMissing:
            return False
        return True


class OpenBaoVault:
    """A vault that answers like :class:`orchestra.vault.Vault`, backed by the service.

    The memory layer and the web sidecar ask it by name when they need a value; the
    local file stays the fallback so a machine without a vault still runs.
    """

    def __init__(self, client: OpenBaoClient, fallback: Any = None) -> None:
        self.client = client
        self.fallback = fallback
        self.read: list[str] = []
        #: What this vault has handed out, so a sink can redact it like a file value.
        self._fetched: dict[str, str] = {}

    def has(self, name: str) -> bool:
        if self.client.has(name):
            return True
        return bool(self.fallback is not None and self.fallback.has(name))

    def get(self, name: str) -> str:
        self.read.append(name)
        try:
            value = self.client.get(name)
            self._fetched[name] = value
            return value
        except SecretMissing:
            if self.fallback is not None and self.fallback.has(name):
                return str(self.fallback.get(name))
            raise

    def names(self) -> list[Any]:
        from .vault import Secret

        names = {secret.name for secret in self.client_names()}
        if self.fallback is not None:
            names |= {secret.name for secret in self.fallback.names()}
        return [Secret(name, "") for name in sorted(names)]

    def client_names(self) -> list[Any]:
        from .vault import Secret

        return [Secret(name, "") for name in self.client.names()]

    def resolve(self, reference: str) -> str:
        if not reference.startswith("secret://"):
            raise VaultError_(f"not a secret reference: {reference!r}")
        return self.get(reference[len("secret://") :])

    def redact(self, text: str) -> str:
        """Replace a value this vault handed out with its name, longest value first."""
        out = text
        for name, value in sorted(self._fetched.items(), key=lambda item: -len(item[1])):
            if len(value) >= 8 and value in out:
                out = out.replace(value, f"secret://{name}")
        if self.fallback is not None:
            out = self.fallback.redact(out)
        return out

    def first_leak(self, text: str) -> str | None:
        """The name of the first value this vault handed out that appears in the text."""
        for name, value in self._fetched.items():
            if len(value) >= 8 and value in text:
                return name
        return self.fallback.first_leak(text) if self.fallback is not None else None


def open_vault(env: dict[str, str], fallback_path: Any = None) -> Any:
    """The vault the environment configures: the service when one is set, else the file."""
    from pathlib import Path

    from .vault import Vault

    fallback = Vault(Path(fallback_path)) if fallback_path else None
    config = config_from_env(env)
    if config is None:
        return fallback
    return OpenBaoVault(OpenBaoClient(config), fallback)
