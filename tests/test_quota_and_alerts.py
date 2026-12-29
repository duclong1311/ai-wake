"""Stale weekly quota, windows opened by `wake test`, limit messages, unsent alerts, bad config."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from wake.adapters.base import AuthStatus, LimitSnapshot, PingResult, ToolType
from wake.adapters.runner import CmdOutput, classify_failure
from wake.cli import main
from wake.config import (
    AccountConfig,
    AppConfig,
    ConfigError,
    RuntimeSettings,
    load_config,
    parse_work_intervals,
)
from wake.db import StateDB
from wake.engine import AlertEvent, WakeEngine
from wake.notifier import CompositeNotifier, DesktopNotifier, TelegramNotifier
from wake.web.app import build_dashboard_payload, create_app

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
SLOT = datetime(2026, 12, 28, 6, 30, tzinfo=TZ).astimezone(UTC)  # Monday, first planned ping


@dataclass
class SilentCli:
    """A CLI that reports no quota, like Claude's outside an interactive session."""

    tool: ToolType = "claude"
    result: PingResult = field(
        default_factory=lambda: PingResult(ok=True, exit_code=0, duration_ms=1, tokens_used=6)
    )
    pings: int = 0

    def check_auth(self, account: object) -> AuthStatus:
        return AuthStatus(logged_in=True)

    def read_limits(self, account: object) -> list[LimitSnapshot]:
        return []

    def send_ping(self, account: object) -> PingResult:
        self.pings += 1
        return self.result


@dataclass
class FlakySink:
    online: bool = False
    received: list[AlertEvent] = field(default_factory=list)

    def send(self, event: AlertEvent) -> bool:
        if self.online:
            self.received.append(event)
        return self.online


def make(tmp_path: Path, sink: FlakySink | None = None) -> tuple[WakeEngine, StateDB, SilentCli]:
    account = AccountConfig(
        id="a", tool="claude", home=tmp_path / "a", work=parse_work_intervals(["09:00-18:00"])
    )
    db, cli = StateDB(tmp_path / "state.db"), SilentCli()
    engine = WakeEngine(
        config=AppConfig(timezone_name=str(TZ), timezone=TZ, accounts=(account,)),
        db=db,
        adapters={"claude": cli},
        locks_dir=tmp_path / "locks",
        alert_sink=sink,
    )
    return engine, db, cli


@pytest.mark.parametrize(("reset_in_hours", "paused"), [(-1, False), (1, True)])
def test_weekly_guard_ends_when_the_week_resets(
    tmp_path: Path, reset_in_hours: int, paused: bool
) -> None:
    engine, db, cli = make(tmp_path)
    engine.ensure_daily_slots(SLOT)
    slot = db.get_slots_for_date("a", "2026-12-28")[0].planned_at
    db.upsert_window(
        account_id="a",
        weekly_used_percent=92.0,
        weekly_resets_at=slot + timedelta(hours=reset_in_hours),
        now=slot - timedelta(days=1),
    )
    card = build_dashboard_payload(engine.config, db, now=slot)["cards"][0]
    assert (card["status"]["label"] == "Pings paused") is paused
    assert card["pools"][0]["weekly_used_percent"] == (92.0 if paused else 0.0)

    engine.tick(slot)
    assert cli.pings == (0 if paused else 1)


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("AI_WAKE_STATE_DIR", str(tmp_path / "state"))
    path = tmp_path / "accounts.yaml"
    path.write_text(f"accounts:\n  - {{id: a, tool: claude, home: {tmp_path / 'a'}}}\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("ok", [True, False])
def test_wake_test_send_saves_the_window_it_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: Path, ok: bool
) -> None:
    cli = SilentCli(result=PingResult(ok=ok, exit_code=0 if ok else 1, duration_ms=1))
    monkeypatch.setattr("wake.cli.build_default_adapters", lambda *_: {"claude": cli})
    command = ["-c", str(config), "test", "a", "--send"]
    before = datetime.now(UTC)

    assert main(command) == (0 if ok else 1)
    db = StateDB(tmp_path / "state" / "state.db")
    window = db.get_window("a")
    if not ok:
        assert window is None
        return
    assert window is not None and window.resets_at is not None
    assert abs(window.resets_at - before - timedelta(hours=5)) < timedelta(minutes=1)

    # Pinging again inside that window does not move its end
    assert main(command) == 0
    again = db.get_window("a")
    assert cli.pings == 2
    assert again is not None and again.resets_at == window.resets_at


@pytest.mark.parametrize(
    "message",
    ["You've hit your session limit · resets 10pm", "You’ve hit your limit · resets 3pm"],
)
def test_claude_limit_messages_are_rate_limits(message: str) -> None:
    out = CmdOutput(exit_code=1, stdout=f'{{"is_error": true, "result": "{message}"}}', stderr="", duration_ms=1)
    assert classify_failure(out)[:2] == (True, False)


def test_alert_is_sent_again_until_it_gets_through(tmp_path: Path) -> None:
    sink = FlakySink()
    engine, db, cli = make(tmp_path, sink)
    engine.ensure_daily_slots(SLOT)
    slot = db.get_slots_for_date("a", "2026-12-28")[0].planned_at
    cli.result = PingResult(ok=False, exit_code=1, duration_ms=1, error_summary="boom")
    for minute in range(31):
        engine.tick(slot + timedelta(minutes=minute))
    assert cli.pings == 6 and sink.received == []

    sink.online = True
    for minute in range(31, 35):
        engine.tick(slot + timedelta(minutes=minute))
    assert [(e.kind, e.account_id, e.is_retry) for e in sink.received] == [("ping_failed", "a", True)]
    assert "boom" in sink.received[0].message


def test_unsent_alert_is_dropped_when_it_is_old(tmp_path: Path) -> None:
    sink = FlakySink()
    engine, db, _ = make(tmp_path, sink)
    event = AlertEvent(kind="ping_failed", account_id="a", title="t", message="m")
    engine._emit_once(alert_key="k", event=event, utc_now=SLOT - timedelta(hours=14))
    sink.online = True
    engine.tick(SLOT - timedelta(hours=1))
    assert sink.received == []
    assert db.list_unsent_alerts(since=SLOT - timedelta(days=9)) == []


def test_desktop_alert_is_not_repeated_while_telegram_is_down(monkeypatch: pytest.MonkeyPatch) -> None:
    shown: list[object] = []
    monkeypatch.setattr(DesktopNotifier, "is_available", lambda self: True)
    monkeypatch.setattr("wake.notifier.subprocess.run", lambda *args, **kwargs: shown.append(args))
    telegram = TelegramNotifier(
        bot_token="1:x", chat_id="1", transport=httpx.MockTransport(lambda _: httpx.Response(502))
    )
    both = CompositeNotifier([telegram, DesktopNotifier()])
    for is_retry in (False, True, True):
        event = AlertEvent(kind="ping_failed", account_id="a", title="t", message="m", is_retry=is_retry)
        assert both.send(event) is False
    assert len(shown) == 1
    assert CompositeNotifier([DesktopNotifier()]).send(event) is True
    assert CompositeNotifier([]).send(event) is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("accounts: [\n", "Invalid YAML"),
        ("accounts:\n  - {id: a, tool: claude, home: /x, burn_hours: two}\n", "burn_hours must be a number, got 'two'"),
        ("defaults: {catchup_minutes: soon}\naccounts:\n  - {id: a, tool: claude, home: /x}\n", "catchup_minutes must be a number"),
        ("defaults: {underuse_warning: {pacing_gap_percent: }}\naccounts:\n  - {id: a, tool: claude, home: /x}\n", "pacing_gap_percent must be a number"),
    ],
)
def test_mistakes_in_accounts_yaml_are_explained(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str, expected: str
) -> None:
    path = tmp_path / "accounts.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=expected):
        load_config(path)

    app = create_app(RuntimeSettings(config_path=path, state_dir=tmp_path))

    async def call(method: str, url: str) -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url)

    for method, url in (("GET", "/api/dashboard"), ("POST", "/api/refresh")):
        response = asyncio.run(call(method, url))
        assert response.status_code == 503
        assert expected in response.json()["detail"]
    assert main(["-c", str(path), "tick"]) == 2
    assert expected in capsys.readouterr().err
