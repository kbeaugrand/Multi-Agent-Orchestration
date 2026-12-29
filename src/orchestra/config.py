"""Runtime configuration, read from the environment only.

Everything the orchestrator needs is explicit: no config files are read from disk,
so the container has a single, auditable source of truth (its environment).
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{5,40}$")


class ConfigError(RuntimeError):
    """Raised when the environment cannot produce a valid configuration."""


def _int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:  # pragma: no cover - defensive
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def _str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    return default if raw is None or raw == "" else raw


@dataclass(frozen=True)
class Config:
    """Immutable run configuration."""

    workspace: Path
    inputs: Path
    provider: str
    model_lead: str
    model_worker: str
    max_workers: int
    max_units: int
    max_attempts: int
    token_budget: int
    wallclock_budget_s: int
    write_quota_mb: int
    unit_timeout_s: int
    run_id: str
    inject_fault: bool
    log_level: str

    @property
    def run_dir(self) -> Path:
        return self.workspace / "runs" / self.run_id

    @classmethod
    def from_env(cls) -> "Config":
        workspace = Path(_str("ORCH_WORKSPACE", "/workspace")).resolve()
        inputs = Path(_str("ORCH_INPUTS", "/data")).resolve()
        provider = _str("ORCH_PROVIDER", "mock").strip().lower()
        if provider not in {"mock", "openai"}:
            raise ConfigError(f"ORCH_PROVIDER must be 'mock' or 'openai', got {provider!r}")

        run_id = _str("ORCH_RUN_ID", "").strip()
        if not run_id:
            run_id = "run-" + uuid.uuid4().hex[:12]
        if not _RUN_ID_RE.match(run_id):
            raise ConfigError(
                "ORCH_RUN_ID must match ^[a-z0-9][a-z0-9-]{5,40}$ (lowercase, digits, dashes)"
            )

        return cls(
            workspace=workspace,
            inputs=inputs,
            provider=provider,
            model_lead=_str("ORCH_MODEL_LEAD", "mock-lead"),
            model_worker=_str("ORCH_MODEL_WORKER", "mock-worker"),
            max_workers=_int("ORCH_MAX_WORKERS", 4, minimum=1),
            max_units=_int("ORCH_MAX_UNITS", 24, minimum=1),
            max_attempts=_int("ORCH_MAX_ATTEMPTS", 2, minimum=1),
            token_budget=_int("ORCH_TOKEN_BUDGET", 200_000, minimum=1_000),
            wallclock_budget_s=_int("ORCH_WALLCLOCK_BUDGET_S", 900, minimum=10),
            write_quota_mb=_int("ORCH_WRITE_QUOTA_MB", 64, minimum=1),
            unit_timeout_s=_int("ORCH_UNIT_TIMEOUT_S", 180, minimum=5),
            run_id=run_id,
            inject_fault=_str("ORCH_DEMO_INJECT_FAULT", "1") not in {"0", "false", "no"},
            log_level=_str("ORCH_LOG_LEVEL", "info").lower(),
        )

    def child_env(self) -> dict[str, str]:
        """Environment handed to worker and verifier subprocesses.

        A deliberately small allowlist: a child agent gets no API key unless the
        provider needs one, and never inherits the whole parent environment.
        """
        env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUNBUFFERED": "1",
            "LANG": "C.UTF-8",
            "ORCH_WORKSPACE": str(self.workspace),
            "ORCH_INPUTS": str(self.inputs),
            "ORCH_PROVIDER": self.provider,
            "ORCH_MODEL_WORKER": self.model_worker,
            "ORCH_WRITE_QUOTA_MB": str(self.write_quota_mb),
            "ORCH_DEMO_INJECT_FAULT": "1" if self.inject_fault else "0",
        }
        if self.provider == "openai":
            for key in ("ORCH_API_KEY", "ORCH_BASE_URL"):
                if key in os.environ:
                    env[key] = os.environ[key]
        return env
