"""Adapter protocol and normalized quota/auth models derived from Phase 0 CLI verification."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, Protocol

ToolType = Literal["claude", "codex", "antigravity"]
AccountMode = Literal["wake", "monitor_only"]
QuotaSource = Literal["cli", "estimated"]


@dataclass(slots=True)
class AuthStatus:
    """Normalized authentication state of an isolated account profile."""

    logged_in: bool
    auth_method: str | None = None
    expires_at: datetime | None = None
    plan_tier: str | None = None
    error: str | None = None
    # The CLI could not find out (offline, timeout, not installed), so this is not a sign-out
    check_failed: bool = False


@dataclass(slots=True)
class WindowQuota:
    """Normalized 5h or weekly quota window."""

    window: Literal["5h", "weekly"]
    used_percent: float
    remaining_percent: float
    resets_at: datetime | None = None
    opened_at: datetime | None = None
    is_open: bool = False
    source: QuotaSource = "cli"


@dataclass(slots=True)
class LimitSnapshot:
    """Point-in-time quota snapshot for one account (and optional model pool)."""

    account_id: str
    tool: ToolType
    model_pool: str = "default"
    five_hour: WindowQuota | None = None
    weekly: WindowQuota | None = None
    fetched_at: datetime | None = None
    raw_meta: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class PingResult:
    """Result of sending a minimal wake-up prompt via an official CLI."""

    ok: bool
    exit_code: int
    duration_ms: int
    tokens_used: int = 0
    is_rate_limited: bool = False
    is_network_error: bool = False
    error_summary: str | None = None


class WakeAdapter(Protocol):
    """Uniform interface every CLI tool adapter implements."""

    tool: ToolType

    def check_auth(self, account: object) -> AuthStatus:
        """Check whether the isolated profile is currently signed in (0 tokens)."""
        ...

    def read_limits(self, account: object) -> list[LimitSnapshot]:
        """Read 5h and weekly quota windows (returns 1+ pools, e.g. gemini & 3p for agy)."""
        ...

    def send_ping(self, account: object) -> PingResult:
        """Send a minimal official-CLI prompt to open a fresh 5-hour quota window."""
        ...
