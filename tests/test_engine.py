"""Unit tests for the 6-step WakeEngine pipeline, retries, locks, and under-use alerts."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from wake.adapters.antigravity import AntigravityAdapter
from wake.adapters.base import (
    AuthStatus,
    LimitSnapshot,
    PingResult,
    ToolType,
    WakeAdapter,
    WindowQuota,
)
from wake.adapters.runner import CmdOutput
from wake.config import AccountConfig, AppConfig, parse_work_intervals
from wake.db import StateDB, acquire_account_lock
from wake.engine import AlertEvent, WakeEngine

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
WORK = parse_work_intervals(["09:00-12:00", "13:30-18:00"])


@dataclass
class FakeAdapter:
    tool: ToolType = "claude"
    auth: AuthStatus = field(default_factory=lambda: AuthStatus(logged_in=True))
    snapshots: list[LimitSnapshot] = field(default_factory=list)
    ping_result: PingResult = field(
        default_factory=lambda: PingResult(ok=True, exit_code=0, duration_ms=420, tokens_used=8)
    )
    ping_calls: int = 0

    def check_auth(self, account: object) -> AuthStatus:
        return self.auth

    def read_limits(self, account: object) -> list[LimitSnapshot]:
        return list(self.snapshots)

    def send_ping(self, account: object) -> PingResult:
        self.ping_calls += 1
        return self.ping_result


@dataclass
class MemoryAlerts:
    events: list[AlertEvent] = field(default_factory=list)

    def send(self, event: AlertEvent) -> None:
        self.events.append(event)


def _make_engine(
    tmp_path: Path,
    account: AccountConfig,
    adapter: WakeAdapter,
    alerts: MemoryAlerts,
) -> tuple[WakeEngine, StateDB]:
    cfg = AppConfig(timezone_name="Asia/Ho_Chi_Minh", timezone=TZ, accounts=(account,))
    db = StateDB(tmp_path / "state.db")
    engine = WakeEngine(
        config=cfg,
        db=db,
        adapters={account.tool: adapter},
        locks_dir=tmp_path / "locks",
        alert_sink=alerts,
    )
    return engine, db


def test_happy_path_sends_ping_and_estimates_window_when_cli_silent(tmp_path: Path) -> None:
    acc = AccountConfig(id="claude-1", tool="claude", home=tmp_path / "p1", work=WORK, burn_hours=2.5)
    adapter = FakeAdapter(tool="claude")
    alerts = MemoryAlerts()
    engine, db = _make_engine(tmp_path, acc, adapter, alerts)

    # Monday 2026-12-28 06:30 Asia/Ho_Chi_Minh == 2026-12-27 23:30 UTC
    due_time = datetime(2026, 12, 28, 6, 30, tzinfo=TZ).astimezone(UTC)
    summary = engine.tick(due_time)

    assert summary.sent == 1
    assert adapter.ping_calls == 1
    win = db.get_window("claude-1", "default")
    assert win is not None
    assert win.source == "estimated"
    assert win.resets_at == due_time + timedelta(hours=5)


def test_step2_missed_catchup_skips_and_replans(tmp_path: Path) -> None:
    acc = AccountConfig(id="claude-1", tool="claude", home=tmp_path / "p1", work=WORK, burn_hours=2.5)
    adapter = FakeAdapter(tool="claude")
    alerts = MemoryAlerts()
    engine, db = _make_engine(tmp_path, acc, adapter, alerts)

    morning = datetime(2026, 12, 28, 5, 0, tzinfo=TZ).astimezone(UTC)
    engine.ensure_daily_slots(morning)

    # Machine wakes up 50 minutes after 06:30 (> 30m catchup_minutes) -> 07:20
    late_wake = datetime(2026, 12, 28, 7, 20, tzinfo=TZ).astimezone(UTC)
    summary = engine.tick(late_wake)

    assert summary.skipped == 1
    assert adapter.ping_calls == 0
    slots = db.get_slots_for_date("claude-1", "2026-12-28")
    assert any(s.status == "skipped" and s.reason == "missed_catchup" for s in slots)
    assert any(s.status == "pending" and s.planned_at >= late_wake for s in slots)


def test_step3_open_window_skips_or_reschedules_near_reset(tmp_path: Path) -> None:
    acc = AccountConfig(
        id="agy-1",
        tool="antigravity",
        home=tmp_path / "agy1",
        model_pool="gemini",
        work=WORK,
        burn_hours=2.5,
    )
    due_time = datetime(2026, 12, 28, 6, 30, tzinfo=TZ).astimezone(UTC)

    # Case A: Window has 6 minutes left (<= 10m) -> reschedule to resets_at + 1m
    resets_soon = due_time + timedelta(minutes=6)
    adapter = FakeAdapter(
        tool="antigravity",
        snapshots=[
            LimitSnapshot(
                account_id="agy-1",
                tool="antigravity",
                model_pool="gemini",
                five_hour=WindowQuota(
                    window="5h",
                    used_percent=80.0,
                    remaining_percent=20.0,
                    resets_at=resets_soon,
                    is_open=True,
                ),
            )
        ],
    )
    alerts = MemoryAlerts()
    engine, db = _make_engine(tmp_path, acc, adapter, alerts)

    summary = engine.tick(due_time)
    assert summary.rescheduled == 1
    assert adapter.ping_calls == 0
    slots = db.get_slots_for_date("agy-1", "2026-12-28")
    assert slots[0].planned_at == resets_soon + timedelta(minutes=1)

    # Case B: Window has 2 hours left (> 10m) -> skipped
    far_reset = resets_soon + timedelta(hours=2)
    adapter.snapshots[0].five_hour = WindowQuota(
        window="5h",
        used_percent=30.0,
        remaining_percent=70.0,
        resets_at=far_reset,
        is_open=True,
    )
    summary2 = engine.tick(resets_soon + timedelta(minutes=1))
    assert summary2.skipped == 1
    assert adapter.ping_calls == 0


def test_step4_weekly_floor_skips_and_alerts_once(tmp_path: Path) -> None:
    acc = AccountConfig(
        id="agy-1",
        tool="antigravity",
        home=tmp_path / "agy1",
        model_pool="gemini",
        work=WORK,
        weekly_floor_percent=15.0,
    )
    due_time = datetime(2026, 12, 28, 6, 30, tzinfo=TZ).astimezone(UTC)
    adapter = FakeAdapter(
        tool="antigravity",
        snapshots=[
            LimitSnapshot(
                account_id="agy-1",
                tool="antigravity",
                model_pool="gemini",
                weekly=WindowQuota(
                    window="weekly",
                    used_percent=88.0,  # 12% remaining < 15% floor
                    remaining_percent=12.0,
                    resets_at=due_time + timedelta(days=2),
                    is_open=True,
                ),
            )
        ],
    )
    alerts = MemoryAlerts()
    engine, _ = _make_engine(tmp_path, acc, adapter, alerts)

    summary = engine.tick(due_time)
    assert summary.skipped == 1
    assert adapter.ping_calls == 0
    assert len(alerts.events) == 1
    assert alerts.events[0].kind == "weekly_floor_reached"


def test_step5_auth_expired_marks_failed_and_alerts(tmp_path: Path) -> None:
    acc = AccountConfig(id="claude-1", tool="claude", home=tmp_path / "p1", work=WORK)
    adapter = FakeAdapter(tool="claude", auth=AuthStatus(logged_in=False))
    alerts = MemoryAlerts()
    engine, _ = _make_engine(tmp_path, acc, adapter, alerts)

    due_time = datetime(2026, 12, 28, 6, 30, tzinfo=TZ).astimezone(UTC)
    summary = engine.tick(due_time)
    assert summary.failed == 1
    assert adapter.ping_calls == 0
    assert len(alerts.events) == 1
    assert alerts.events[0].kind == "auth_expired"


def test_step6_network_error_retries_up_to_limit_and_lock_busy_defers(tmp_path: Path) -> None:
    acc = AccountConfig(id="claude-1", tool="claude", home=tmp_path / "p1", work=WORK)
    adapter = FakeAdapter(
        tool="claude",
        ping_result=PingResult(
            ok=False,
            exit_code=1,
            duration_ms=1200,
            is_network_error=True,
            error_summary="connection_reset",
        ),
    )
    alerts = MemoryAlerts()
    engine, db = _make_engine(tmp_path, acc, adapter, alerts)

    t0 = datetime(2026, 12, 28, 6, 30, tzinfo=TZ).astimezone(UTC)

    # While locked by another process, tick defers cleanly
    with acquire_account_lock(tmp_path / "locks", "claude-1"):
        busy_summary = engine.tick(t0)
        assert busy_summary.locked_busy == 1
        assert adapter.ping_calls == 0

    # 6 consecutive failures every 5m (initial + 5 retries = 30m window) -> final failure + alert
    for step in range(6):
        s = engine.tick(t0 + timedelta(minutes=5 * step))
        if step < 5:
            assert s.retried == 1
            assert s.failed == 0
        else:
            assert s.failed == 1

    assert adapter.ping_calls == 6
    assert any(e.kind == "ping_failed" for e in alerts.events)
    slot = db.get_slots_for_date("claude-1", "2026-12-28")[0]
    assert slot.status == "failed"


def test_step6_agy_quota_429_skips_without_retry_or_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acc = AccountConfig(
        id="agy-1", tool="antigravity", home=tmp_path / "agy1", model_pool="gemini", work=WORK
    )
    pings = 0

    def fake_run_cli(cmd: list[str], **kwargs: object) -> CmdOutput:
        nonlocal pings
        if "-p" not in cmd:  # login --status succeeds; usage --json returns no snapshot
            return CmdOutput(exit_code=0, stdout="", stderr="", duration_ms=1)
        pings += 1
        err = 'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached."}'
        return CmdOutput(exit_code=3, stdout="", stderr=err, duration_ms=1)

    monkeypatch.setattr("wake.adapters.antigravity.run_cli", fake_run_cli)
    alerts = MemoryAlerts()
    engine, db = _make_engine(tmp_path, acc, AntigravityAdapter(), alerts)
    due_time = datetime(2026, 12, 28, 6, 30, tzinfo=TZ).astimezone(UTC)

    summary = engine.tick(due_time)
    assert (summary.skipped, summary.retried, summary.failed) == (1, 0, 0)
    assert db.get_slots_for_date("agy-1", "2026-12-28")[0].reason == "rate_limited"

    engine.tick(due_time + timedelta(minutes=5))
    assert pings == 1
    assert alerts.events == []


def test_agy_unopened_rolling_window_is_pinged_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acc = AccountConfig(
        id="agy-1", tool="antigravity", home=tmp_path / "agy1", model_pool="gemini", work=WORK
    )
    clock = datetime(2026, 12, 28, 6, 30, tzinfo=TZ).astimezone(UTC)
    opened_at: datetime | None = None
    server_registers_ping = False
    pings = 0

    def fake_run_cli(cmd: list[str], **kwargs: object) -> CmdOutput:
        nonlocal pings, opened_at
        stdout = ""
        if "-p" in cmd:
            pings += 1
            opened_at = clock
        elif "usage" in cmd:
            # Quota stays at 100%; the reset time rolls until the server registers the ping
            start = opened_at if (opened_at and server_registers_ping) else clock
            bucket = {
                "id": "gemini-5h",
                "window": "5h",
                "remaining_fraction": 1,
                "reset_time": (start + timedelta(hours=5)).isoformat(),
            }
            group = {"name": "Gemini Models", "buckets": [bucket]}
            stdout = json.dumps({"command": {"data": {"groups": [group]}}})
        return CmdOutput(exit_code=0, stdout=stdout, stderr="", duration_ms=1)

    monkeypatch.setattr("wake.adapters.antigravity.run_cli", fake_run_cli)
    engine, db = _make_engine(tmp_path, acc, AntigravityAdapter(), MemoryAlerts())
    engine.adapters["antigravity"].read_limits = lambda a: AntigravityAdapter.read_limits(  # type: ignore[method-assign]
        AntigravityAdapter(), a, now=clock
    )
    expected_reset = clock + timedelta(hours=5)

    assert engine.tick(clock).sent == 1
    win = db.get_window("agy-1", "gemini")
    assert win is not None and win.resets_at == expected_reset

    # A refresh moments later still sees a rolling reset time, but must keep our window
    clock += timedelta(minutes=1)
    engine.refresh_all_limits(clock)
    win = db.get_window("agy-1", "gemini")
    assert win is not None and win.resets_at == expected_reset

    # Once the reset time is fixed, the CLI value confirms the same window
    server_registers_ping = True
    clock += timedelta(minutes=10)
    engine.refresh_all_limits(clock)
    win = db.get_window("agy-1", "gemini")
    assert win is not None and (win.source, win.resets_at) == ("cli", expected_reset)

    engine.tick(clock)
    assert pings == 1


def test_weekly_underuse_warning_fires_for_monitor_only_account(tmp_path: Path) -> None:
    acc = AccountConfig(
        id="codex-pro",
        tool="codex",
        home=tmp_path / "codex",
        mode="monitor_only",
        work=WORK,
    )
    adapter = FakeAdapter(tool="codex")
    alerts = MemoryAlerts()
    engine, db = _make_engine(tmp_path, acc, adapter, alerts)

    now = datetime(2026, 12, 28, 10, 0, tzinfo=TZ).astimezone(UTC)
    # 18h left until weekly reset (< 24h) and only 35% used (65% remaining > 20% threshold)
    db.upsert_window(
        account_id="codex-pro",
        model_pool="default",
        weekly_used_percent=35.0,
        weekly_resets_at=now + timedelta(hours=18),
        now=now,
    )

    s1 = engine.tick(now)
    assert s1.alerts_emitted == 1
    assert alerts.events[0].kind == "weekly_underuse"
    assert alerts.events[0].metadata["tier"] == "24h"

    # Next minute must NOT spam duplicate alert for the same reset cycle
    s2 = engine.tick(now + timedelta(minutes=1))
    assert s2.alerts_emitted == 0
