"""Run-level budgets: tokens, wall-clock and number of spawned units.

A budget is the only thing that stops a runaway team. Every check is explicit and
raises, so the orchestrator can stop cleanly instead of degrading silently.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field


class BudgetExceeded(RuntimeError):
    """Raised when a run would exceed one of its hard limits."""

    def __init__(self, kind: str, used: float, limit: float) -> None:
        self.kind = kind
        self.used = used
        self.limit = limit
        super().__init__(f"{kind} budget exhausted ({used:g} / {limit:g})")


@dataclass
class Usage:
    tokens_in: int = 0
    tokens_out: int = 0
    units_spawned: int = 0
    units_verified: int = 0
    attempts: int = 0

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out

    def as_dict(self) -> dict[str, int]:
        return {
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "tokens": self.tokens,
            "units_spawned": self.units_spawned,
            "units_verified": self.units_verified,
            "attempts": self.attempts,
        }


@dataclass
class Budget:
    token_limit: int
    wallclock_limit_s: int
    unit_limit: int
    usage: Usage = field(default_factory=Usage)
    started_at: float = field(default_factory=time.monotonic)

    def elapsed_s(self) -> float:
        return time.monotonic() - self.started_at

    def check_wallclock(self) -> None:
        if self.elapsed_s() >= self.wallclock_limit_s:
            raise BudgetExceeded("wallclock", self.elapsed_s(), self.wallclock_limit_s)

    def check_tokens(self, extra: int = 0) -> None:
        if self.usage.tokens + extra > self.token_limit:
            raise BudgetExceeded("token", self.usage.tokens + extra, self.token_limit)

    def reserve_unit(self) -> None:
        if self.usage.units_spawned + 1 > self.unit_limit:
            raise BudgetExceeded("unit", self.usage.units_spawned + 1, self.unit_limit)
        self.check_wallclock()
        self.usage.units_spawned += 1

    def charge_tokens(self, tokens_in: int, tokens_out: int) -> None:
        self.usage.tokens_in += max(0, tokens_in)
        self.usage.tokens_out += max(0, tokens_out)
        self.check_tokens()

    def snapshot(self) -> dict[str, float | int]:
        return {
            **self.usage.as_dict(),
            "elapsed_s": round(self.elapsed_s(), 3),
            "token_limit": self.token_limit,
            "wallclock_limit_s": self.wallclock_limit_s,
            "unit_limit": self.unit_limit,
        }
