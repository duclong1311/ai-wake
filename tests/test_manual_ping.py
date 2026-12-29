"""Manual pings: `WakeEngine.ping_now` and `POST /api/ping`."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from wake.adapters.base import AuthStatus, LimitSnapshot, PingResult, WindowQuota
from wake.cli import main
from wake.config import RuntimeSettings
from wake.db import RunRecord, StateDB, acquire_account_lock
from wake.web import create_app

HEADERS = {"X-AI-Wake": "1"}


@dataclass
class FakeAdapter:
    tool: Any = "claude"
    logged_in: bool = True
    result: PingResult = field(
        default_factory=lambda: PingResult(ok=True, exit_code=0, duration_ms=5, tokens_used=406)
    )
    pings: int = 0
    limits: list[LimitSnapshot] = field(default_factory=list)

    def check_auth(self, account: object) -> AuthStatus:
        return AuthStatus(logged_in=self.logged_in)

    def read_limits(self, account: object) -> list[LimitSnapshot]:
        return self.limits

    def send_ping(self, account: object) -> PingResult:
        self.pings += 1
        return self.result


@pytest.fixture
def settings(tmp_path: Path) -> RuntimeSettings:
    cfg = tmp_path / "accounts.yaml"
    cfg.write_text(
        "timezone: Asia/Ho_Chi_Minh\n"
        "accounts:\n"
        "  - {id: main, tool: claude, home: /tmp/a}\n"
        "  - {id: watch, tool: claude, home: /tmp/b, mode: monitor_only}\n"
        "  - {id: retired, tool: claude, home: /tmp/c, enabled: false}\n",
        encoding="utf-8",
    )
    return RuntimeSettings(config_path=cfg, state_dir=tmp_path / "state")


Post = Callable[..., httpx.Response]


@pytest.fixture
def adapter() -> FakeAdapter:
    return FakeAdapter()


@pytest.fixture
def post(settings: RuntimeSettings, adapter: FakeAdapter) -> Post:
    app = create_app(settings, adapters_override={"claude": adapter})

    def _post(account: str = "main", headers: dict[str, str] = HEADERS) -> httpx.Response:
        async def _send() -> httpx.Response:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.post("/api/ping", params={"account_id": account}, headers=headers)

        return asyncio.run(_send())

    return _post


def runs(settings: RuntimeSettings) -> list[RunRecord]:
    return StateDB(settings.db_path).list_recent_runs()


def test_ping_opens_window_once(settings: RuntimeSettings, adapter: FakeAdapter, post: Post) -> None:
    res = post()
    assert res.status_code == 200
    assert res.json()["ping"] == {"ok": True, "error": None, "tokens_used": 406}
    card = res.json()["dashboard"]["cards"][0]
    assert card["pools"][0]["five_hour_open"] is True
    assert "open" in [w["kind"] for w in card["timeline"]["windows"]]
    assert [(r.account_id, r.slot_id, r.tokens_used) for r in runs(settings)] == [("main", None, 406)]

    again = post()
    assert again.status_code == 409
    assert "already has a window open" in again.json()["detail"]
    assert adapter.pings == 1


def test_weekly_floor_does_not_block_a_manual_ping(
    settings: RuntimeSettings, adapter: FakeAdapter, post: Post
) -> None:
    now = datetime.now(UTC)
    StateDB(settings.db_path).upsert_window(
        account_id="main",
        model_pool="default",
        opened_at=None,
        resets_at=None,
        used_percent=0.0,
        weekly_used_percent=95.0,
        weekly_resets_at=now + timedelta(days=2),
        source="cli",
        now=now,
    )
    assert post().status_code == 200
    assert adapter.pings == 1


@pytest.mark.parametrize(
    ("account", "status"), [("watch", 409), ("retired", 409), ("missing", 404)]
)
def test_accounts_that_must_not_be_pinged(
    adapter: FakeAdapter, post: Post, account: str, status: int
) -> None:
    assert post(account).status_code == status
    assert adapter.pings == 0


def test_request_without_header_is_rejected(adapter: FakeAdapter, post: Post) -> None:
    assert post(headers={}).status_code == 403
    assert adapter.pings == 0


def test_signed_out_or_busy_account_is_refused(
    settings: RuntimeSettings, adapter: FakeAdapter, post: Post
) -> None:
    with acquire_account_lock(settings.locks_dir, "main"):
        busy = post()
    assert (busy.status_code, busy.json()["detail"]) == (409, "main is already being pinged.")

    adapter.logged_in = False
    assert "signed out" in post().json()["detail"]
    assert adapter.pings == 0


def test_failed_ping_is_reported_and_opens_nothing(
    settings: RuntimeSettings, adapter: FakeAdapter, post: Post
) -> None:
    adapter.result = PingResult(
        ok=False, exit_code=3, duration_ms=5, is_rate_limited=True, error_summary="quota reached"
    )
    body = post().json()
    assert body["ping"] == {"ok": False, "error": "quota reached", "tokens_used": 0}
    card = body["dashboard"]["cards"][0]
    assert card["pools"][0]["five_hour_open"] is False
    assert card["timeline"]["windows"] == []
    assert runs(settings)[0].error_summary == "quota reached"


def _claude_reading(five_hour: WindowQuota | None, fetched_at: datetime) -> LimitSnapshot:
    return LimitSnapshot(
        account_id="main",
        tool="claude",
        five_hour=five_hour,
        weekly=WindowQuota(window="weekly", used_percent=1.0, remaining_percent=99.0),
        fetched_at=fetched_at,
    )


@pytest.mark.parametrize("stale_five_hour", [False, True])
@pytest.mark.parametrize("reader", ["refresh one", "refresh all", "wake test"])
def test_reading_quota_does_not_forget_the_window_a_ping_opened(
    settings: RuntimeSettings,
    adapter: FakeAdapter,
    post: Post,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    stale_five_hour: bool,
) -> None:
    """Claude's file is only rewritten in an interactive session, so it predates our ping."""
    before = datetime.now(UTC) - timedelta(hours=1)
    ended = WindowQuota(window="5h", used_percent=0.0, remaining_percent=100.0, resets_at=before)
    adapter.limits = [_claude_reading(ended if stale_five_hour else None, before)]
    assert post().status_code == 200

    # Past the few minutes in which any reading is distrusted
    db = StateDB(settings.db_path)
    opened = datetime.now(UTC) - timedelta(minutes=8)
    db.upsert_window(
        account_id="main", opened_at=opened, resets_at=opened + timedelta(hours=5), source="estimated"
    )

    if reader == "wake test":
        monkeypatch.setenv("AI_WAKE_STATE_DIR", str(settings.state_dir))
        monkeypatch.setattr("wake.cli.build_default_adapters", lambda *_: {"claude": adapter})
        assert main(["-c", str(settings.config_path), "test", "main"]) == 0
    else:
        app = create_app(settings, adapters_override={"claude": adapter})

        async def _refresh() -> None:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                params = {"account_id": "main"} if reader == "refresh one" else {}
                assert (await client.post("/api/refresh", params=params)).status_code == 200

        asyncio.run(_refresh())

    win = db.get_window("main")
    assert win is not None
    assert win.resets_at == opened + timedelta(hours=5)
    assert win.weekly_used_percent == 1.0
    assert post().status_code == 409
    assert adapter.pings == 1


def test_a_newer_reading_still_replaces_the_estimate(
    settings: RuntimeSettings, adapter: FakeAdapter, post: Post
) -> None:
    assert post().status_code == 200
    now = datetime.now(UTC)
    real = WindowQuota(
        window="5h",
        used_percent=3.0,
        remaining_percent=97.0,
        resets_at=now + timedelta(hours=4),
        is_open=True,
    )
    adapter.limits = [_claude_reading(real, now)]
    assert "already has a window open" in post().json()["detail"]
    win = StateDB(settings.db_path).get_window("main")
    assert win is not None
    assert (win.source, win.resets_at) == ("cli", now + timedelta(hours=4))
