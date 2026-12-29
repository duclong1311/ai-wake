"""OpenAI Codex CLI (`codex`) adapter using CODEX_HOME isolation and `codex app-server`."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime, timedelta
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

STRIPPED_ENV_VARS: tuple[str, ...] = ("CODEX_API_KEY", "OPENAI_API_KEY")


class CodexAdapter:
    """Adapter for OpenAI's official `codex` CLI."""

    tool: ToolType = "codex"

    def __init__(
        self,
        *,
        binary: str = "codex",
        ping_timeout_sec: float = 120.0,
    ) -> None:
        self.binary = binary
        self.ping_timeout_sec = ping_timeout_sec

    def _env_for(self, account: AccountConfig) -> dict[str, str]:
        if account.home is None:
            raise ValueError(f"Codex account {account.id!r} requires 'home'")
        account.home.mkdir(parents=True, exist_ok=True)
        return build_clean_env(
            unset_vars=STRIPPED_ENV_VARS,
            overrides={"CODEX_HOME": str(account.home)},
        )

    def check_auth(self, account: AccountConfig) -> AuthStatus:
        env = self._env_for(account)
        if "/" not in self.binary and shutil.which(self.binary, path=env.get("PATH")) is None:
            return AuthStatus(
                logged_in=False, error=f"binary_not_found:{self.binary}", check_failed=True
            )

        out = run_cli([self.binary, "login", "status"], env=env, timeout_sec=15.0)
        if out.exit_code == 0 and "not logged in" not in out.combined_text.lower():
            return AuthStatus(logged_in=True, auth_method="chatgpt")

        # Fallback: metadata-only check on <CODEX_HOME>/auth.json (never opens or reads token bytes)
        assert account.home is not None
        auth_path = account.home / "auth.json"
        if auth_path.is_file() and auth_path.stat().st_size > 10:
            return AuthStatus(logged_in=True, auth_method="auth_file_present")

        return AuthStatus(
            logged_in=False,
            error=out.combined_text[:160] or "not_logged_in",
            check_failed=failed_before_answering(out),
        )

    def read_limits(
        self, account: AccountConfig, *, now: datetime | None = None
    ) -> list[LimitSnapshot]:
        """Query `codex app-server` `account/rateLimits/read` over JSON-RPC stdio (0 tokens)."""
        utc_now = (now or datetime.now(UTC)).astimezone(UTC)
        env = self._env_for(account)
        rpc_requests = "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "clientInfo": {"name": "ai-wake", "version": "0.2.1"},
                        },
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "account/rateLimits/read",
                        "params": {},
                    }
                ),
            ]
        ) + "\n"

        out = run_cli(
            [self.binary, "app-server"],
            env=env,
            stdin_text=rpc_requests,
            timeout_sec=15.0,
        )
        if out.binary_missing or not out.stdout.strip():
            return []

        snap = parse_codex_app_server_output(
            out.stdout,
            account_id=account.id,
            model_pool=account.model_pool,
            utc_now=utc_now,
        )
        return [snap] if snap is not None else []

    def send_ping(self, account: AccountConfig) -> PingResult:
        env = self._env_for(account)
        cmd = [
            self.binary,
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "--sandbox",
            "read-only",
            "-c",
            "model_reasoning_effort=low",
        ]
        if account.model:
            cmd.extend(["--model", account.model])
        cmd.append("Reply only: OK")

        out = run_cli(cmd, env=env, timeout_sec=self.ping_timeout_sec)
        if out.exit_code == 0:
            return PingResult(ok=True, exit_code=0, duration_ms=out.duration_ms)

        is_rate, is_net, summary = classify_failure(out)
        return PingResult(
            ok=False,
            exit_code=out.exit_code or 1,
            duration_ms=out.duration_ms,
            is_rate_limited=is_rate,
            is_network_error=is_net,
            error_summary=summary,
        )


def parse_codex_app_server_output(
    raw_stdout: str,
    *,
    account_id: str,
    model_pool: str = "default",
    utc_now: datetime | None = None,
) -> LimitSnapshot | None:
    """Parse newline-delimited JSON-RPC messages from `codex app-server`."""
    now = (utc_now or datetime.now(UTC)).astimezone(UTC)
    result_obj: dict[str, Any] | None = None

    for line in raw_stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            msg = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get("id") == 2 and isinstance(msg.get("result"), dict):
            result_obj = msg["result"]
            break

    if result_obj is None:
        return None

    rl = result_obj.get("rateLimits") or result_obj.get("rate_limits") or result_obj
    if not isinstance(rl, dict):
        return None

    five_h = _parse_codex_window(
        rl.get("primary") or rl.get("five_hour") or rl.get("fiveHour"),
        win_type="5h",
        span=timedelta(hours=5),
        utc_now=now,
    )
    weekly = _parse_codex_window(
        rl.get("secondary") or rl.get("weekly") or rl.get("seven_day"),
        win_type="weekly",
        span=timedelta(days=7),
        utc_now=now,
    )
    if five_h is None and weekly is None:
        return None

    return LimitSnapshot(
        account_id=account_id,
        tool="codex",
        model_pool=model_pool,
        five_hour=five_h,
        weekly=weekly,
        fetched_at=now,
    )


def _parse_codex_window(
    raw: Any,
    *,
    win_type: str,
    span: timedelta,
    utc_now: datetime,
) -> WindowQuota | None:
    if not isinstance(raw, dict):
        return None

    used_raw = raw.get("usedPercent")
    if used_raw is None:
        used_raw = raw.get("used_percent")
    if used_raw is None and raw.get("remainingPercent") is not None:
        used_raw = 100.0 - float(raw["remainingPercent"])
    if used_raw is None:
        return None

    used_pct = max(0.0, min(100.0, float(used_raw)))
    resets_at = parse_timestamp(
        raw.get("resetsAt") or raw.get("resets_at") or raw.get("resetTime")
    )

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

    is_open = resets_at is not None and resets_at > utc_now
    opened_at = (resets_at - span) if is_open and resets_at else None
    return WindowQuota(
        window="5h" if win_type == "5h" else "weekly",
        used_percent=round(used_pct, 2),
        remaining_percent=round(max(0.0, 100.0 - used_pct), 2),
        resets_at=resets_at,
        opened_at=opened_at,
        is_open=is_open,
        source="cli",
    )
