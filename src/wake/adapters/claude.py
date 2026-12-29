"""Claude Code (`claude`) official CLI adapter using CLAUDE_CONFIG_DIR isolation."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from wake.adapters.base import (
    AuthStatus,
    LimitSnapshot,
    PingResult,
    ToolType,
    WindowQuota,
)
from wake.adapters.runner import (
    build_clean_env,
    classify_failure,
    failed_before_answering,
    parse_timestamp,
    run_cli,
)
from wake.config import AccountConfig

STRIPPED_ENV_VARS: tuple[str, ...] = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


class ClaudeAdapter:
    """Adapter for Anthropic's official `claude` CLI."""

    tool: ToolType = "claude"

    def __init__(
        self,
        *,
        claude_limits_dir: str | Path,
        binary: str = "claude",
        ping_timeout_sec: float = 120.0,
    ) -> None:
        self.claude_limits_dir = Path(claude_limits_dir).expanduser()
        self.binary = binary
        self.ping_timeout_sec = ping_timeout_sec

    def _env_for(self, account: AccountConfig) -> dict[str, str]:
        if account.home is None:
            raise ValueError(f"Claude account {account.id!r} requires 'home'")
        account.home.mkdir(parents=True, exist_ok=True)
        return build_clean_env(
            unset_vars=STRIPPED_ENV_VARS,
            overrides={"CLAUDE_CONFIG_DIR": str(account.home)},
        )

    def check_auth(self, account: AccountConfig) -> AuthStatus:
        env = self._env_for(account)
        out = run_cli([self.binary, "auth", "status"], env=env, timeout_sec=15.0)
        try:
            payload = json.loads(out.stdout)
        except json.JSONDecodeError:
            is_ok = out.exit_code == 0 and "true" in out.stdout.lower()
            return AuthStatus(
                logged_in=is_ok,
                error=None if is_ok else (out.combined_text[:160] or f"exit_{out.exit_code}"),
                check_failed=not is_ok and failed_before_answering(out),
            )

        logged_in = bool(payload.get("loggedIn", False))
        auth_method = str(payload.get("authMethod") or "") or None
        expires_at = parse_timestamp(payload.get("loginExpiresAt"))
        plan_tier = str(payload.get("subscriptionType") or payload.get("planTier") or "") or None
        return AuthStatus(
            logged_in=logged_in,
            auth_method=auth_method,
            expires_at=expires_at,
            plan_tier=plan_tier,
        )

    def read_limits(
        self, account: AccountConfig, *, now: datetime | None = None
    ) -> list[LimitSnapshot]:
        """Read passive statusLine JSON written to `<claude_limits_dir>/<account.id>.json`."""
        utc_now = (now or datetime.now(UTC)).astimezone(UTC)
        state_file = self.claude_limits_dir / f"{account.id}.json"
        if not state_file.is_file():
            return []

        try:
            payload = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []

        if not isinstance(payload, dict):
            return []

        rl = payload.get("rate_limits") or payload.get("rateLimits")
        if not isinstance(rl, dict):
            return []

        five_h = _parse_claude_bucket(
            rl.get("five_hour") or rl.get("fiveHour"),
            window="5h",
            window_span=timedelta(hours=5),
            utc_now=utc_now,
        )
        weekly = _parse_claude_bucket(
            rl.get("seven_day") or rl.get("sevenDay") or rl.get("weekly"),
            window="weekly",
            window_span=timedelta(days=7),
            utc_now=utc_now,
        )
        if five_h is None and weekly is None:
            return []

        mtime = datetime.fromtimestamp(state_file.stat().st_mtime, tz=UTC)
        return [
            LimitSnapshot(
                account_id=account.id,
                tool="claude",
                model_pool=account.model_pool,
                five_hour=five_h,
                weekly=weekly,
                fetched_at=mtime,
            )
        ]

    def send_ping(self, account: AccountConfig) -> PingResult:
        """Send a minimal subscription prompt (never pass --bare, which disables OAuth)."""
        env = self._env_for(account)
        model = account.model or "haiku"
        cmd = [
            self.binary,
            "-p",
            "Reply only: OK",
            "--model",
            model,
            "--effort",
            "low",
            "--no-session-persistence",
            "--setting-sources",
            "",
            "--tools",
            "",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--output-format",
            "json",
        ]
        out = run_cli(cmd, env=env, timeout_sec=self.ping_timeout_sec)
        tokens = _extract_claude_tokens(out.stdout)

        if out.exit_code == 0 and not _json_indicates_error(out.stdout):
            return PingResult(
                ok=True,
                exit_code=0,
                duration_ms=out.duration_ms,
                tokens_used=tokens,
            )

        is_rate, is_net, summary = classify_failure(out)
        return PingResult(
            ok=False,
            exit_code=out.exit_code or 1,
            duration_ms=out.duration_ms,
            tokens_used=tokens,
            is_rate_limited=is_rate,
            is_network_error=is_net,
            error_summary=summary,
        )


def _parse_claude_bucket(
    raw: Any,
    *,
    window: str,
    window_span: timedelta,
    utc_now: datetime,
) -> WindowQuota | None:
    if not isinstance(raw, dict):
        return None

    resets_at = parse_timestamp(
        raw.get("resets_at") or raw.get("reset_at") or raw.get("resetsAt")
    )

    used_raw = raw.get("used_percentage")
    if used_raw is None:
        used_raw = raw.get("used_percent")
    if used_raw is None and raw.get("remaining_fraction") is not None:
        used_raw = (1.0 - float(raw["remaining_fraction"])) * 100.0
    if used_raw is None:
        return None

    used_pct = max(0.0, min(100.0, float(used_raw)))

    # If recorded reset timestamp is already in the past, the window has expired & reset to 0%
    if resets_at is not None and resets_at <= utc_now:
        return WindowQuota(
            window="5h" if window == "5h" else "weekly",
            used_percent=0.0,
            remaining_percent=100.0,
            resets_at=None,
            opened_at=None,
            is_open=False,
            source="cli",
        )

    is_open = resets_at is not None and resets_at > utc_now
    opened_at = (resets_at - window_span) if is_open and resets_at else None
    return WindowQuota(
        window="5h" if window == "5h" else "weekly",
        used_percent=round(used_pct, 2),
        remaining_percent=round(max(0.0, 100.0 - used_pct), 2),
        resets_at=resets_at,
        opened_at=opened_at,
        is_open=is_open,
        source="cli",
    )


def _extract_claude_tokens(stdout: str) -> int:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return 0
    if not isinstance(data, dict):
        return 0
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return 0
    return int(usage.get("input_tokens", 0)) + int(usage.get("output_tokens", 0))


def _json_indicates_error(stdout: str) -> bool:
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and bool(data.get("is_error", False))
