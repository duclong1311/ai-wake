"""Unit tests for the FastAPI multi-account usage dashboard (`/`, `/api/dashboard`, `/api/refresh`)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from wake.adapters.base import (
    AuthStatus,
    LimitSnapshot,
    PingResult,
    ToolType,
    WakeAdapter,
    WindowQuota,
)
from wake.cli import _collect_status_rows
from wake.config import AccountConfig, AppConfig, RuntimeSettings, parse_work_intervals
from wake.db import StateDB
from wake.web import create_app
from wake.web.app import build_dashboard_payload


@dataclass
class StubAdapter:
    tool: ToolType
    by_account: dict[str, list[LimitSnapshot]] = field(default_factory=dict)

    def check_auth(self, account: object) -> AuthStatus:
        return AuthStatus(logged_in=True)

    def read_limits(self, account: object) -> list[LimitSnapshot]:
        acc_id = getattr(account, "id", "")
        return list(self.by_account.get(acc_id, []))

    def send_ping(self, account: object) -> PingResult:
        return PingResult(ok=True, exit_code=0, duration_ms=100)


def test_dashboard_aggregates_multi_agy_claude_and_codex_accounts(tmp_path: Path) -> None:
    cfg_path = tmp_path / "accounts.yaml"
    cfg_path.write_text(
        """
timezone: Asia/Ho_Chi_Minh
accounts:
  - id: agy-personal
    tool: antigravity
    home: /tmp/agy1
    model_pool: gemini
    burn_hours: 2.5
  - id: agy-work
    tool: antigravity
    home: /tmp/agy2
    model_pool: gemini
    burn_hours: 3.0
  - id: claude-personal
    tool: claude
    home: /tmp/claude1
    burn_hours: 2.5
  - id: codex-pro
    tool: codex
    home: /tmp/codex1
    mode: monitor_only
""",
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    settings = RuntimeSettings(config_path=cfg_path, state_dir=state_dir)
    now = datetime.now(UTC)

    agy_stub = StubAdapter(
        tool="antigravity",
        by_account={
            "agy-personal": [
                LimitSnapshot(
                    account_id="agy-personal",
                    tool="antigravity",
                    model_pool="gemini",
                    five_hour=WindowQuota(
                        window="5h",
                        used_percent=42.0,
                        remaining_percent=58.0,
                        resets_at=now + timedelta(hours=2),
                        is_open=True,
                    ),
                    weekly=WindowQuota(
                        window="weekly",
                        used_percent=30.0,  # 70% remaining with 18h left -> under-use alert!
                        remaining_percent=70.0,
                        resets_at=now + timedelta(hours=18),
                        is_open=True,
                    ),
                ),
                LimitSnapshot(
                    account_id="agy-personal",
                    tool="antigravity",
                    model_pool="3p",
                    five_hour=WindowQuota(
                        window="5h", used_percent=0.0, remaining_percent=100.0, is_open=False
                    ),
                    weekly=WindowQuota(
                        window="weekly", used_percent=0.0, remaining_percent=100.0, is_open=False
                    ),
                ),
            ],
            "agy-work": [
                LimitSnapshot(
                    account_id="agy-work",
                    tool="antigravity",
                    model_pool="gemini",
                    five_hour=WindowQuota(
                        window="5h", used_percent=0.0, remaining_percent=100.0, is_open=False
                    ),
                    weekly=WindowQuota(
                        window="weekly",
                        used_percent=90.0,  # 10% remaining < 15% floor -> quota guard active!
                        remaining_percent=10.0,
                        resets_at=now + timedelta(days=2),
                        is_open=True,
                    ),
                )
            ],
        },
    )
    claude_stub = StubAdapter(
        tool="claude",
        by_account={
            "claude-personal": [
                LimitSnapshot(
                    account_id="claude-personal",
                    tool="claude",
                    model_pool="default",
                    five_hour=WindowQuota(
                        window="5h",
                        used_percent=18.5,
                        remaining_percent=81.5,
                        resets_at=now + timedelta(hours=4),
                        is_open=True,
                    ),
                    weekly=WindowQuota(
                        window="weekly",
                        used_percent=55.0,
                        remaining_percent=45.0,
                        resets_at=now + timedelta(days=4),
                        is_open=True,
                    ),
                )
            ]
        },
    )
    codex_stub = StubAdapter(tool="codex")

    adapters: dict[ToolType, WakeAdapter] = {
        "antigravity": agy_stub,
        "claude": claude_stub,
        "codex": codex_stub,
    }

    # Record a sample run in SQLite so recent_runs table is exercised too
    db = StateDB(settings.db_path)
    db.record_run(
        account_id="claude-personal",
        slot_id=None,
        started_at=now - timedelta(minutes=15),
        duration_ms=480,
        exit_code=0,
        tokens_used=9,
    )

    app = create_app(settings, adapters_override=adapters)

    async def _run_checks() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # 1. Health & HTML entrypoint
            assert (await client.get("/api/health")).json()["status"] == "ok"
            html_res = await client.get("/")
            assert html_res.status_code == 200
            assert "ai-wake Usage Dashboard" in html_res.text

            # 2. Trigger POST /api/refresh to populate all multi-account snapshots
            ref_res = await client.post("/api/refresh")
            assert ref_res.status_code == 200
            payload = ref_res.json()

            assert payload["summary"]["total_accounts"] == 4
            assert payload["summary"]["enabled_accounts"] == 4
            assert payload["summary"]["open_5h_windows"] == 2
            assert payload["summary"]["weekly_floor_alerts"] == 1
            assert payload["summary"]["weekly_underuse_candidates"] == 1
            assert len(payload["recent_runs"]) == 1

            cards_by_id = {c["account_id"]: c for c in payload["cards"]}
            assert len(cards_by_id["agy-personal"]["pools"]) == 2
            assert cards_by_id["agy-personal"]["pools"][0]["model_pool"] == "gemini"
            assert cards_by_id["agy-personal"]["pools"][0]["underuse"]["tier"] == "24h"
            assert cards_by_id["agy-work"]["pools"][0]["weekly_floor_active"] is True
            assert cards_by_id["claude-personal"]["pools"][0]["five_hour_used_percent"] == 18.5

            # 3. Single-account refresh endpoint
            single_res = await client.post("/api/refresh?account_id=agy-personal")
            assert single_res.status_code == 200

    asyncio.run(_run_checks())


def test_dashboard_returns_503_when_config_missing(tmp_path: Path) -> None:
    settings = RuntimeSettings(
        config_path=tmp_path / "missing.yaml",
        state_dir=tmp_path / "state",
    )
    app = create_app(settings)

    async def _check_503() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            res = await client.get("/api/dashboard")
            assert res.status_code == 503

    asyncio.run(_check_503())


def test_untracked_pool_rows_already_stored_are_hidden(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    now = datetime.now(UTC)
    for pool in ("gemini", "3p"):
        db.upsert_window(
            account_id="agy",
            model_pool=pool,
            opened_at=now,
            resets_at=now + timedelta(hours=5),
            used_percent=1.0,
            weekly_used_percent=95.0,
            weekly_resets_at=now + timedelta(days=3),
            source="cli",
            now=now,
        )

    def pools(track: bool) -> tuple[list[str], list[object]]:
        acc = AccountConfig(
            id="agy",
            tool="antigravity",
            home=tmp_path,
            model_pool="gemini",
            work=parse_work_intervals(["09:00-12:00"]),
            track_other_pools=track,
        )
        cfg = AppConfig(timezone_name="UTC", timezone=ZoneInfo("UTC"), accounts=(acc,))
        payload = build_dashboard_payload(cfg, db, now=now)
        status = _collect_status_rows(cfg, db, now)
        return [p["model_pool"] for p in payload["cards"][0]["pools"]], [r["model_pool"] for r in status]

    assert pools(True) == (["gemini", "3p"], ["3p", "gemini"])
    assert pools(False) == (["gemini"], ["gemini"])
