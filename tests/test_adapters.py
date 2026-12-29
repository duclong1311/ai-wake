"""Unit tests for Claude, Antigravity, and Codex official CLI adapters."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wake.adapters.antigravity import (
    KEYRING_BLOCKED_DBUS_ADDRESS,
    PING_AGENT_MARKDOWN,
    AntigravityAdapter,
    parse_agy_usage_json,
)
from wake.adapters.base import PingResult
from wake.adapters.claude import ClaudeAdapter
from wake.adapters.codex import CodexAdapter, parse_codex_app_server_output
from wake.adapters.runner import CmdOutput, classify_failure, parse_timestamp
from wake.config import AccountConfig

SAMPLE_AGY_USAGE_JSON = json.dumps(
    {
        "status": "SUCCESS",
        "usage": {"total_tokens": 0},
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.4646,
                                "reset_time": "2026-12-28T19:00:31Z",
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.9141,
                                "reset_time": "2026-12-28T08:12:43Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 1,
                            },
                            {
                                "id": "3p-5h",
                                "window": "5h",
                                "remaining_fraction": 1,
                            },
                        ],
                    },
                ]
            },
        },
    }
)


def test_parse_agy_usage_json_both_pools() -> None:
    now = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)
    snaps = parse_agy_usage_json(
        SAMPLE_AGY_USAGE_JSON,
        account_id="agy-main",
        preferred_pool="gemini",
        utc_now=now,
    )
    assert len(snaps) == 2
    gem, tp = snaps[0], snaps[1]

    assert gem.model_pool == "gemini"
    assert gem.five_hour is not None
    assert gem.five_hour.is_open is True
    assert gem.five_hour.used_percent == pytest.approx(8.59, abs=0.05)
    assert gem.weekly is not None
    assert gem.weekly.used_percent == pytest.approx(53.54, abs=0.05)

    # Unopened 3p pool has remaining_fraction=1 and no reset_time -> is_open=False, used=0%
    assert tp.model_pool == "3p"
    assert tp.five_hour is not None
    assert tp.five_hour.is_open is False
    assert tp.five_hour.used_percent == 0.0


def test_antigravity_invocation_isolation_and_ping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_run_cli(cmd: list[str], **kwargs: object) -> CmdOutput:
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return CmdOutput(
            exit_code=0,
            stdout=json.dumps({"status": "SUCCESS", "usage": {"total_tokens": 11}}),
            stderr="",
            duration_ms=510,
        )

    monkeypatch.setattr("wake.adapters.antigravity.run_cli", fake_run_cli)
    adapter = AntigravityAdapter()

    # 1. Isolated HOME mode (no sudo needed)
    acc_home = AccountConfig(
        id="agy-p1", tool="antigravity", home=tmp_path / "agy-home", model_pool="3p"
    )
    res = adapter.send_ping(acc_home)
    assert res.ok is True
    assert res.tokens_used == 11
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert "--no-server" in cmd
    assert "claude-sonnet-5-5-low" in cmd
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["HOME"] == str(tmp_path / "agy-home")

    # 2. OS user isolation mode (sudo -n -u <os_user> -H)
    acc_os = AccountConfig(id="agy-os", tool="antigravity", os_user="agy2", model_pool="gemini")
    adapter.check_auth(acc_os)
    os_cmd = captured["cmd"]
    assert isinstance(os_cmd, list)
    assert os_cmd[:5] == ["sudo", "-n", "-u", "agy2", "-H"]


AGY_OK = CmdOutput(
    exit_code=0,
    stdout='{"status": "SUCCESS", "usage": {"total_tokens": 406}}',
    stderr="",
    duration_ms=1,
)
# Real `agy` 1.6.4 output for an agent it does not know
AGY_UNKNOWN_AGENT = CmdOutput(
    exit_code=1,
    stdout='{"status":"ERROR","error":"unknown agent \\"wake-ping\\"","usage":{"total_tokens":0}}',
    stderr='error: unknown agent "wake-ping" (available: )',
    duration_ms=1,
)


def _run_agy_pings(
    monkeypatch: pytest.MonkeyPatch, account: AccountConfig, outputs: list[CmdOutput]
) -> tuple[PingResult, list[bool]]:
    """Ping once with canned CLI outputs; also return which calls used the lean agent."""
    lean_calls: list[bool] = []

    def fake_run_cli(cmd: list[str], **kwargs: object) -> CmdOutput:
        lean_calls.append("--agent" in cmd and cmd[cmd.index("--agent") + 1] == "wake-ping")
        return outputs[len(lean_calls) - 1]

    monkeypatch.setattr("wake.adapters.antigravity.run_cli", fake_run_cli)
    return AntigravityAdapter().send_ping(account), lean_calls


def test_agy_ping_uses_lean_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    account = AccountConfig(id="agy", tool="antigravity", home=tmp_path, model_pool="gemini")
    agent_file = tmp_path / ".gemini/config/agents/wake-ping.md"

    result, lean_calls = _run_agy_pings(monkeypatch, account, [AGY_OK])
    assert (result.ok, result.tokens_used, lean_calls) == (True, 406, [True])
    assert agent_file.read_text(encoding="utf-8") == PING_AGENT_MARKDOWN
    assert "excludeDefaultComponents: true" in PING_AGENT_MARKDOWN

    # An outdated file from an earlier version is refreshed
    agent_file.write_text("old", encoding="utf-8")
    _run_agy_pings(monkeypatch, account, [AGY_OK])
    assert agent_file.read_text(encoding="utf-8") == PING_AGENT_MARKDOWN


def test_agy_ping_falls_back_when_lean_agent_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = AccountConfig(id="agy", tool="antigravity", home=tmp_path, model_pool="gemini")
    result, lean_calls = _run_agy_pings(monkeypatch, account, [AGY_UNKNOWN_AGENT, AGY_OK])
    assert result.ok is True
    assert lean_calls == [True, False]


@pytest.mark.parametrize(
    "stderr", ["RESOURCE_EXHAUSTED (code 429): Individual quota reached.", "connection refused"]
)
def test_agy_ping_does_not_fall_back_on_quota_or_network_errors(
    stderr: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = AccountConfig(id="agy", tool="antigravity", home=tmp_path, model_pool="gemini")
    failure = CmdOutput(exit_code=3, stdout="", stderr=stderr, duration_ms=1)
    result, lean_calls = _run_agy_pings(monkeypatch, account, [failure])
    assert result.ok is False
    assert lean_calls == [True]


def test_agy_ping_uses_default_agent_when_file_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / ".gemini").write_text("not a directory", encoding="utf-8")
    blocked = AccountConfig(id="agy", tool="antigravity", home=tmp_path, model_pool="gemini")
    other_user = AccountConfig(id="agy2", tool="antigravity", os_user="agy2", model_pool="gemini")
    for account in (blocked, other_user):
        result, lean_calls = _run_agy_pings(monkeypatch, account, [AGY_OK])
        assert (result.ok, lean_calls) == (True, [False])


@pytest.mark.parametrize("method", ["check_auth", "read_limits", "send_ping"])
def test_antigravity_home_profiles_never_reach_shared_keyring(
    method: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host_bus = "unix:path=/run/user/1000/bus"
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", host_bus)
    envs: list[dict[str, str]] = []

    def fake_run_cli(cmd: list[str], *, env: dict[str, str], **kwargs: object) -> CmdOutput:
        envs.append(env)
        return CmdOutput(exit_code=0, stdout="{}", stderr="", duration_ms=1)

    monkeypatch.setattr("wake.adapters.antigravity.run_cli", fake_run_cli)
    adapter = AntigravityAdapter()
    homes = [tmp_path / "a", tmp_path / "b"]
    for home in homes:
        getattr(adapter, method)(AccountConfig(id=home.name, tool="antigravity", home=home))

    assert [e["HOME"] for e in envs] == [str(h) for h in homes]
    # Must be set to an unreachable bus, not unset: agy finds the bus on its own.
    assert [e["DBUS_SESSION_BUS_ADDRESS"] for e in envs] == [KEYRING_BLOCKED_DBUS_ADDRESS] * 2
    # The override is limited to the subprocess, so notify-send keeps the real bus.
    assert os.environ["DBUS_SESSION_BUS_ADDRESS"] == host_bus


@pytest.mark.parametrize(
    ("window", "remaining", "resets_in", "expected_open"),
    [
        ("5h", 1, timedelta(hours=5), False),  # rolling reset time: nothing used yet
        ("5h", 1, timedelta(hours=5, seconds=20), False),  # clock skew / slow CLI
        ("5h", 0.999, timedelta(hours=5), True),  # just used
        ("5h", 1, timedelta(hours=4, minutes=50), True),  # fixed reset time: tiny ping counted as 0%
        ("5h", 1, None, False),
        ("weekly", 1, timedelta(hours=5), True),  # rule is specific to the 5h window
    ],
)
def test_agy_rolling_reset_time_is_an_unopened_window(
    window: str, remaining: float, resets_in: timedelta | None, expected_open: bool
) -> None:
    now = datetime(2026, 12, 29, 3, 42, 33, tzinfo=UTC)
    bucket: dict[str, object] = {
        "id": f"gemini-{window}",
        "window": window,
        "remaining_fraction": remaining,
    }
    if resets_in is not None:
        bucket["reset_time"] = (now + resets_in).isoformat()
    raw = json.dumps({"command": {"data": {"groups": [{"name": "Gemini", "buckets": [bucket]}]}}})

    (snap,) = parse_agy_usage_json(raw, account_id="agy", utc_now=now)
    quota = snap.five_hour if window == "5h" else snap.weekly
    assert quota is not None
    assert quota.is_open is expected_open
    assert (quota.resets_at is not None) is expected_open


@pytest.mark.parametrize(("track", "expected"), [(True, ["gemini", "3p"]), (False, ["gemini"])])
def test_antigravity_read_limits_honors_track_other_pools(
    track: bool, expected: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "wake.adapters.antigravity.run_cli",
        lambda cmd, **kw: CmdOutput(
            exit_code=0, stdout=SAMPLE_AGY_USAGE_JSON, stderr="", duration_ms=1
        ),
    )
    account = AccountConfig(
        id="agy",
        tool="antigravity",
        home=tmp_path / "agy",
        model_pool="gemini",
        track_other_pools=track,
    )
    assert [s.model_pool for s in AntigravityAdapter().read_limits(account)] == expected


def test_antigravity_auth_error_skips_keyring_fallback_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stderr = (
        "W1228 18:45:03.879618       1 composite_token_storage.go:987] Failed to load stored "
        "token from keyring, falling back to file: dial unix /nonexistent: connect: no such file "
        "or directory\n"
        "Error: not signed in; run 'agy login' to sign in"
    )
    monkeypatch.setattr(
        "wake.adapters.antigravity.run_cli",
        lambda cmd, **kwargs: CmdOutput(exit_code=1, stdout="", stderr=stderr, duration_ms=1),
    )
    account = AccountConfig(id="agy", tool="antigravity", home=tmp_path / "agy")
    auth = AntigravityAdapter().check_auth(account)
    assert auth.logged_in is False
    assert auth.error == "Error: not signed in; run 'agy login' to sign in"


def test_claude_adapter_strips_api_keys_avoids_bare_and_reads_statusline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-be-stripped")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-should-be-stripped")

    limits_dir = tmp_path / "claude-limits"
    limits_dir.mkdir()
    now = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)
    reset_5h = int((now + timedelta(hours=3)).timestamp())
    reset_7d = int((now + timedelta(days=4)).timestamp())
    (limits_dir / "claude-1.json").write_text(
        json.dumps(
            {
                "rate_limits": {
                    "five_hour": {"used_percentage": 32.5, "resets_at": reset_5h},
                    "seven_day": {"used_percentage": 61.0, "resets_at": reset_7d},
                }
            }
        ),
        encoding="utf-8",
    )

    adapter = ClaudeAdapter(claude_limits_dir=limits_dir)
    acc = AccountConfig(id="claude-1", tool="claude", home=tmp_path / "claude-home")

    snaps = adapter.read_limits(acc, now=now)
    assert len(snaps) == 1
    assert snaps[0].five_hour is not None
    assert snaps[0].five_hour.used_percent == 32.5
    assert snaps[0].five_hour.is_open is True
    assert snaps[0].weekly is not None
    assert snaps[0].weekly.used_percent == 61.0

    # When read after 5h window expired, 5h resets to 0% & closed while weekly stays active
    snaps_later = adapter.read_limits(acc, now=now + timedelta(hours=4))
    assert snaps_later[0].five_hour is not None
    assert snaps_later[0].five_hour.is_open is False
    assert snaps_later[0].five_hour.used_percent == 0.0

    # Verify ping command strips API keys and NEVER uses --bare
    captured: dict[str, object] = {}

    def fake_run_cli(cmd: list[str], **kwargs: object) -> CmdOutput:
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        return CmdOutput(
            exit_code=0,
            stdout=json.dumps({"usage": {"input_tokens": 5, "output_tokens": 2}}),
            stderr="",
            duration_ms=650,
        )

    monkeypatch.setattr("wake.adapters.claude.run_cli", fake_run_cli)
    ping = adapter.send_ping(acc)
    assert ping.ok is True
    assert ping.tokens_used == 7
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert "--bare" not in cmd
    env = captured["env"]
    assert isinstance(env, dict)
    assert "ANTHROPIC_API_KEY" not in env
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "claude-home")


def test_codex_app_server_parser_and_missing_binary(tmp_path: Path) -> None:
    now = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)
    rpc_out = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "codex"}}}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "result": {
                        "rateLimits": {
                            "primary": {
                                "usedPercent": 45.0,
                                "resetsAt": (now + timedelta(hours=2)).isoformat(),
                            },
                            "secondary": {
                                "usedPercent": 70.0,
                                "resetsAt": (now + timedelta(days=3)).isoformat(),
                            },
                        }
                    },
                }
            ),
        ]
    )
    snap = parse_codex_app_server_output(rpc_out, account_id="codex-1", utc_now=now)
    assert snap is not None
    assert snap.five_hour is not None
    assert snap.five_hour.used_percent == 45.0
    assert snap.weekly is not None
    assert snap.weekly.used_percent == 70.0

    adapter = CodexAdapter(binary="nonexistent-codex-bin-xyz")
    acc = AccountConfig(id="codex-1", tool="codex", home=tmp_path / "codex-home")
    auth = adapter.check_auth(acc)
    assert auth.logged_in is False
    assert auth.error == "binary_not_found:nonexistent-codex-bin-xyz"


@pytest.mark.parametrize(
    "message",
    [
        # From `agy` 1.6.4 output (shortened) when the 5h quota is used up
        'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached."}',
        "RESOURCE_EXHAUSTED",
        "request failed (code 429)",
        "Individual quota reached.",
    ],
)
def test_agy_quota_errors_are_rate_limits(message: str) -> None:
    out = CmdOutput(exit_code=3, stdout="", stderr=message, duration_ms=1)
    is_rate, is_net, _ = classify_failure(out)
    assert is_rate is True
    assert is_net is False


def test_runner_error_classification_and_timestamps() -> None:
    rate_out = CmdOutput(exit_code=1, stdout="", stderr="Error: 5-hour usage limit reached", duration_ms=200)
    is_rate, is_net, _ = classify_failure(rate_out)
    assert is_rate is True and is_net is False

    net_out = CmdOutput(exit_code=1, stdout="", stderr="ECONNRESET: connection reset by peer", duration_ms=200)
    is_rate2, is_net2, _ = classify_failure(net_out)
    assert is_rate2 is False and is_net2 is True

    assert parse_timestamp(1798448400) is not None
    assert parse_timestamp("2026-12-28T08:12:43Z") is not None
