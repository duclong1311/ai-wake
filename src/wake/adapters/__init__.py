"""Tool adapters registry for Claude Code, Codex, and Antigravity CLI."""

from __future__ import annotations

from pathlib import Path

from wake.adapters.antigravity import AntigravityAdapter
from wake.adapters.base import (
    AccountMode,
    AuthStatus,
    LimitSnapshot,
    PingResult,
    QuotaSource,
    ToolType,
    WakeAdapter,
    WindowQuota,
)
from wake.adapters.claude import ClaudeAdapter
from wake.adapters.codex import CodexAdapter


def build_default_adapters(claude_limits_dir: str | Path) -> dict[ToolType, WakeAdapter]:
    """Instantiate all 3 official CLI adapters."""
    return {
        "claude": ClaudeAdapter(claude_limits_dir=claude_limits_dir),
        "antigravity": AntigravityAdapter(),
        "codex": CodexAdapter(),
    }


__all__ = [
    "AccountMode",
    "AntigravityAdapter",
    "AuthStatus",
    "ClaudeAdapter",
    "CodexAdapter",
    "LimitSnapshot",
    "PingResult",
    "QuotaSource",
    "ToolType",
    "WakeAdapter",
    "WindowQuota",
    "build_default_adapters",
]
