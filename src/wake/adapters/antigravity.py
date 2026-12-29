"""Antigravity CLI (`agy`) adapter using isolated HOME (or optional OS user) and `agy usage --json`."""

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

DEFAULT_MODEL_BY_POOL: dict[str, str] = {
    "gemini": "gemini-helium-low",
    "3p": "claude-sonnet-5-5-low",
}

# `agy` prefers the desktop keyring (Secret Service over D-Bus), which holds one login per OS
# user regardless of HOME, so every profile would share the last signed-in account. An
# unreachable bus makes `agy` fall back to a token file inside the isolated HOME. Unsetting the
# variable is not enough: `agy` still finds the bus on its own.
KEYRING_BLOCKED_DBUS_ADDRESS = "unix:path=/nonexistent"

# For an untouched 5h window `agy` can report a rolling `reset_time` of "now + 5h" instead of
# omitting it. A full quota resetting this close to 5h from now is treated as not opened yet.
UNOPENED_RESET_TOLERANCE = timedelta(minutes=2)

# Custom agent without agy's default instructions and tools, which otherwise add about 11k input
# tokens to every ping. Format: https://antigravity.google/docs/subagents.md
PING_AGENT_NAME = "wake-ping"
PING_AGENT_MARKDOWN = f"""---
name: {PING_AGENT_NAME}
description: Used by ai-wake to open a quota window with as few tokens as possible.
excludeDefaultComponents: true
mainAgent: true
subagent: false
tools: []
---
Reply only: OK
"""


class AntigravityAdapter:
    """Adapter for Google's official `agy` CLI (verified against agy v1.6.4+)."""

    tool: ToolType = "antigravity"

    def __init__(
        self,
        *,
        binary: str = "agy",
        ping_timeout_sec: float = 130.0,
    ) -> None:
        self.binary = binary
        self.ping_timeout_sec = ping_timeout_sec

    def _prepare_invocation(
        self, account: AccountConfig, args: list[str]
    ) -> tuple[list[str], dict[str, str]]:
        if account.os_user:
            cmd = ["sudo", "-n", "-u", account.os_user, "-H", self.binary, *args]
            return cmd, build_clean_env()

        if account.home is None:
            raise ValueError(
                f"Antigravity account {account.id!r} requires either 'home' or 'os_user'"
            )
        account.home.mkdir(parents=True, exist_ok=True)
        overrides = {
            "HOME": str(account.home),
            "XDG_CONFIG_HOME": str(account.home / ".config"),
            "XDG_DATA_HOME": str(account.home / ".local/share"),
            "DBUS_SESSION_BUS_ADDRESS": KEYRING_BLOCKED_DBUS_ADDRESS,
        }
        return [self.binary, *args], build_clean_env(overrides=overrides)

    def check_auth(self, account: AccountConfig) -> AuthStatus:
        cmd, env = self._prepare_invocation(account, ["login", "--status"])
        out = run_cli(cmd, env=env, timeout_sec=15.0)
        if out.exit_code == 0:
            return AuthStatus(logged_in=True, auth_method="google")
        return AuthStatus(
            logged_in=False,
            error=_auth_error_text(out.combined_text) or f"exit_{out.exit_code}",
            check_failed=failed_before_answering(out),
        )

    def read_limits(
        self, account: AccountConfig, *, now: datetime | None = None
    ) -> list[LimitSnapshot]:
        """Read zero-token structured quota pools via `agy usage --json`."""
        utc_now = (now or datetime.now(UTC)).astimezone(UTC)
        cmd, env = self._prepare_invocation(account, ["usage", "--json"])
        out = run_cli(cmd, env=env, timeout_sec=20.0)
        if out.exit_code != 0 or not out.stdout.strip():
            return []

        snapshots = parse_agy_usage_json(
            out.stdout,
            account_id=account.id,
            preferred_pool=account.model_pool,
            utc_now=utc_now,
        )
        return [s for s in snapshots if account.tracks_pool(s.model_pool)]

    def send_ping(self, account: AccountConfig) -> PingResult:
        """Ping with the lean agent, or with agy's default agent if the lean one cannot run."""
        if account.home is None or not _ensure_ping_agent(account.home):
            return self._send_ping(account)

        result = self._send_ping(account, agent=PING_AGENT_NAME)
        if (
            result.ok
            or result.is_rate_limited
            or result.is_network_error
            or result.tokens_used > 0
        ):
            return result
        return self._send_ping(account)

    def _send_ping(self, account: AccountConfig, *, agent: str | None = None) -> PingResult:
        model_slug = account.model or DEFAULT_MODEL_BY_POOL.get(
            account.model_pool, "gemini-helium-low"
        )
        args = [
            "--no-server",
            "--disable-slash-commands",
            *(["--agent", agent] if agent else []),
            "--model",
            model_slug,
            "--effort",
            "low",
            "-p",
            "Reply only: OK",
            "--output-format",
            "json",
            "--print-timeout",
            "2m",
        ]
        cmd, env = self._prepare_invocation(account, args)
        out = run_cli(cmd, env=env, timeout_sec=self.ping_timeout_sec)
        tokens, json_ok, json_err = _parse_agy_print_json(out.stdout)

        if out.exit_code == 0 and json_ok:
            return PingResult(
                ok=True,
                exit_code=0,
                duration_ms=out.duration_ms,
                tokens_used=tokens,
            )

        is_rate, is_net, summary = classify_failure(out)
        if json_err and summary.startswith("exit_"):
            summary = json_err[:180]
        return PingResult(
            ok=False,
            exit_code=out.exit_code or 1,
            duration_ms=out.duration_ms,
            tokens_used=tokens,
            is_rate_limited=is_rate,
            is_network_error=is_net,
            error_summary=summary,
        )


def _ensure_ping_agent(home: Path) -> bool:
    """Write the lean agent into the profile's agy config; False if that is not possible."""
    path = home / ".gemini" / "config" / "agents" / f"{PING_AGENT_NAME}.md"
    try:
        if not path.is_file() or path.read_text(encoding="utf-8") != PING_AGENT_MARKDOWN:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(PING_AGENT_MARKDOWN, encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return True


def _auth_error_text(text: str) -> str:
    """Prefer the `Error:` line over the keyring fallback warning `agy` logs before it."""
    for line in text.splitlines():
        if line.startswith("Error:"):
            return line[:160]
    return text[:160]


def parse_agy_usage_json(
    raw_stdout: str,
    *,
    account_id: str,
    preferred_pool: str = "gemini",
    utc_now: datetime | None = None,
) -> list[LimitSnapshot]:
    """Parse `agy usage --json` output into normalized LimitSnapshot entries (`gemini` & `3p`)."""
    now = (utc_now or datetime.now(UTC)).astimezone(UTC)
    try:
        payload = json.loads(raw_stdout)
    except json.JSONDecodeError:
        return []

    if not isinstance(payload, dict):
        return []

    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return []

    pools: dict[str, dict[str, WindowQuota]] = {}
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        grp_name = str(grp.get("name", "")).lower()
        buckets = grp.get("buckets")
        if not isinstance(buckets, list):
            continue

        for b in buckets:
            if not isinstance(b, dict):
                continue
            bid = str(b.get("id", "")).lower()
            if bid.startswith("gemini") or "gemini" in grp_name:
                pool = "gemini"
            elif bid.startswith("3p") or "claude" in grp_name or "gpt" in grp_name:
                pool = "3p"
            else:
                pool = bid.split("-", 1)[0] or "default"

            win_type = str(b.get("window", "")).lower()
            if win_type not in ("5h", "weekly"):
                continue

            quota = _parse_agy_bucket(b, win_type=win_type, utc_now=now)
            if quota is not None:
                pools.setdefault(pool, {})[win_type] = quota

    snapshots: list[LimitSnapshot] = []
    for pool_name, win_map in pools.items():
        snapshots.append(
            LimitSnapshot(
                account_id=account_id,
                tool="antigravity",
                model_pool=pool_name,
                five_hour=win_map.get("5h"),
                weekly=win_map.get("weekly"),
                fetched_at=now,
            )
        )

    snapshots.sort(key=lambda s: (0 if s.model_pool == preferred_pool else 1, s.model_pool))
    return snapshots


def _parse_agy_bucket(
    bucket: dict[str, Any], *, win_type: str, utc_now: datetime
) -> WindowQuota | None:
    rem_frac_raw = bucket.get("remaining_fraction")
    if rem_frac_raw is None:
        return None
    rem_frac = max(0.0, min(1.0, float(rem_frac_raw)))
    rem_pct = rem_frac * 100.0
    used_pct = max(0.0, 100.0 - rem_pct)

    resets_at = parse_timestamp(bucket.get("reset_time"))
    if resets_at is not None and resets_at <= utc_now:
        return WindowQuota(
            window="5h" if win_type == "5h" else "weekly",
            used_percent=0.0,
            remaining_percent=100.0,
            resets_at=None,
            opened_at=None,
            is_open=False,
            source="cli",
        )

    span = timedelta(hours=5) if win_type == "5h" else timedelta(days=7)
    if (
        win_type == "5h"
        and rem_frac >= 1.0
        and resets_at is not None
        and abs(resets_at - utc_now - span) <= UNOPENED_RESET_TOLERANCE
    ):
        resets_at = None
    is_open = resets_at is not None and resets_at > utc_now
    opened_at = (resets_at - span) if is_open and resets_at else None
    return WindowQuota(
        window="5h" if win_type == "5h" else "weekly",
        used_percent=round(used_pct, 2),
        remaining_percent=round(rem_pct, 2),
        resets_at=resets_at,
        opened_at=opened_at,
        is_open=is_open,
        source="cli",
    )


def _parse_agy_print_json(stdout: str) -> tuple[int, bool, str | None]:
    if not stdout.strip():
        return 0, True, None
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return 0, True, None
    if not isinstance(data, dict):
        return 0, True, None
    usage = data.get("usage")
    tokens = int(usage.get("total_tokens", 0)) if isinstance(usage, dict) else 0
    status = str(data.get("status", "SUCCESS")).upper()
    if status not in ("SUCCESS", "OK", ""):
        err = str(data.get("error") or data.get("response") or status)
        return tokens, False, err
    return tokens, True, None
