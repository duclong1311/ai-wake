"""Dashboard timeline, status and notices computed from slots and windows."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from wake.config import AccountConfig, AppConfig, parse_work_intervals
from wake.db import StateDB
from wake.web.app import build_dashboard_payload
from wake.web.timeline import short_error

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DAY = "2026-12-29"  # a Tuesday


def at(hhmm: str) -> datetime:
    return datetime.fromisoformat(f"{DAY}T{hhmm}:00").replace(tzinfo=TZ).astimezone(UTC)


def make_cfg(tmp_path: Path, **overrides: Any) -> AppConfig:
    fields: dict[str, Any] = {
        "id": "acc",
        "tool": "claude",
        "home": tmp_path,
        "work": parse_work_intervals(["09:00-12:00", "13:30-18:00"]),
        **overrides,
    }
    return AppConfig(timezone_name=TZ.key, timezone=TZ, accounts=(AccountConfig(**fields),))


@pytest.fixture
def db(tmp_path: Path) -> StateDB:
    """Pings planned at 06:30, 11:30 and 16:30; the first two went out one minute late."""
    db = StateDB(tmp_path / "state.db")
    db.replace_pending_slots(
        account_id="acc",
        work_date=DAY,
        planned_times=[at("06:30"), at("11:30"), at("16:30")],
        now=at("00:01"),
    )
    first, second, _ = db.get_slots_for_date("acc", DAY)
    db.update_slot(first.id, status="sent", reason="ok", now=at("06:31"))
    db.update_slot(second.id, status="sent", reason="ok", now=at("11:31"))
    return db


def set_window(db: StateDB, *, resets: str | None, weekly_used: float = 30.0) -> None:
    resets_at = at(resets) if resets else None
    db.upsert_window(
        account_id="acc",
        model_pool="default",
        opened_at=resets_at - timedelta(hours=5) if resets_at else None,
        resets_at=resets_at,
        used_percent=38.0,
        weekly_used_percent=weekly_used,
        weekly_resets_at=at("12:00") + timedelta(days=5),
        source="cli",
        now=at("14:00"),
    )


def labels(card: dict[str, Any]) -> list[str]:
    return [s["label"] for s in card["slots_today"]]


def test_normal_day(tmp_path: Path, db: StateDB) -> None:
    set_window(db, resets="16:31")
    payload = build_dashboard_payload(make_cfg(tmp_path), db, now=at("14:20"))
    card = payload["cards"][0]

    assert labels(card) == ["sent", "sent", "next"]
    assert card["status"] == {"label": "Window open", "tone": "open"}
    # The 16:30 ping falls one minute before the reset, so the engine sends it right after
    assert card["timeline"]["windows"] == [
        {"start": 391, "end": 691, "kind": "past"},
        {"start": 691, "end": 991, "kind": "open"},
        {"start": 991, "end": 1291, "kind": "planned"},
    ]
    assert payload["next_ping"] == {"local": "16:30", "date": DAY, "days_ahead": 0}
    assert payload["axis"] == {"start": 6 * 60, "end": 22 * 60}
    assert payload["now_minute"] == 14 * 60 + 20
    assert payload["notices"] == []
    assert payload["scheduler_stalled"] is False


def test_ping_inside_an_open_window_plans_no_new_window(tmp_path: Path, db: StateDB) -> None:
    set_window(db, resets="19:00")
    card = build_dashboard_payload(make_cfg(tmp_path), db, now=at("14:20"))["cards"][0]
    assert [w["kind"] for w in card["timeline"]["windows"]] == ["past", "past", "open"]


def test_pending_slot_left_behind_means_scheduler_is_not_running(tmp_path: Path, db: StateDB) -> None:
    set_window(db, resets=None)
    # A few minutes late is normal: the timer ticks once a minute and a tick can take a while
    on_time = build_dashboard_payload(make_cfg(tmp_path), db, now=at("16:33"))
    assert on_time["scheduler_stalled"] is False

    late = build_dashboard_payload(make_cfg(tmp_path), db, now=at("16:40"))
    assert late["scheduler_stalled"] is True
    assert labels(late["cards"][0])[-1] == "not sent"
    assert late["cards"][0]["status"]["tone"] == "bad"
    assert late["notices"][0]["title"] == "Automatic pings are not running."
    assert "16:30" in late["notices"][0]["text"]
    assert late["next_ping"] == {"local": "06:30", "date": "2026-12-30", "days_ahead": 1}


def test_weekly_guard_pauses_the_rest_of_the_day(tmp_path: Path, db: StateDB) -> None:
    set_window(db, resets=None, weekly_used=88.0)
    payload = build_dashboard_payload(make_cfg(tmp_path), db, now=at("14:20"))
    card = payload["cards"][0]
    assert labels(card)[-1] == "paused"
    assert card["status"] == {"label": "Pings paused", "tone": "bad"}
    assert all(w["kind"] != "planned" for w in card["timeline"]["windows"])
    assert payload["next_ping"] is None
    assert payload["notices"][0]["text"] == "12% weekly left, below the 15% guard."


@pytest.mark.parametrize(
    ("status", "reason", "label", "text"),
    [
        ("skipped", "rate_limited", "quota reached", "Quota reached, no window opened."),
        ("failed", "auth_expired", "failed", "Sign in again with the official CLI."),
        ("failed", "timeout", "failed", "timeout"),
    ],
)
def test_failed_ping_is_reported(
    tmp_path: Path, db: StateDB, status: Any, reason: str, label: str, text: str
) -> None:
    set_window(db, resets=None)
    second = db.get_slots_for_date("acc", DAY)[1]
    db.update_slot(second.id, status=status, reason=reason, now=at("11:31"))
    payload = build_dashboard_payload(make_cfg(tmp_path), db, now=at("14:20"))
    assert labels(payload["cards"][0]) == ["sent", label, "next"]
    assert payload["cards"][0]["status"] == {"label": "Ping failed", "tone": "bad"}
    assert payload["notices"] == [
        {"tone": "bad", "title": "acc: 11:30 ping failed.", "text": text}
    ]


@pytest.mark.parametrize("off", [{"mode": "monitor_only"}, {"enabled": False}])
def test_leftover_slots_of_a_switched_off_account_raise_no_alarm(
    tmp_path: Path, db: StateDB, off: dict[str, Any]
) -> None:
    payload = build_dashboard_payload(make_cfg(tmp_path, **off), db, now=at("16:40"))
    assert payload["scheduler_stalled"] is False
    assert labels(payload["cards"][0]) == ["sent", "sent"]
    assert payload["next_ping"] is None


def test_weekend_skips_to_monday_and_window_from_yesterday_is_clipped(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "empty.db")
    saturday = datetime(2027, 1, 2, 1, 0, tzinfo=TZ).astimezone(UTC)
    db.upsert_window(
        account_id="acc",
        model_pool="default",
        opened_at=saturday - timedelta(hours=3),
        resets_at=saturday + timedelta(hours=2),
        used_percent=1.0,
        weekly_used_percent=None,
        weekly_resets_at=None,
        source="cli",
        now=saturday,
    )
    payload = build_dashboard_payload(make_cfg(tmp_path), db, now=saturday)
    timeline = payload["cards"][0]["timeline"]
    assert timeline == {"work": [], "windows": [{"start": 0, "end": 180, "kind": "open"}]}
    assert payload["axis"] == {"start": 0, "end": 12 * 60}
    assert payload["next_ping"] == {"local": "06:30", "date": "2027-01-04", "days_ahead": 2}


def test_short_error_unwraps_truncated_agy_json() -> None:
    raw = 'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): Individual quota reached.","status":"RESOURC'
    assert short_error(raw) == "RESOURCE_EXHAUSTED (code 429): Individual quota reached."
    assert short_error("timeout\n after 60s") == "timeout after 60s"
    assert len(short_error("x" * 500)) == 140


def test_manual_ping_is_drawn_unless_a_window_was_already_open(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "manual.db")
    for hhmm in ("07:00", "07:20", "12:05"):
        db.record_run(
            account_id="acc", slot_id=None, started_at=at(hhmm), duration_ms=1, exit_code=0, tokens_used=1
        )
    card = build_dashboard_payload(make_cfg(tmp_path), db, now=at("18:00"))["cards"][0]
    assert card["timeline"]["windows"] == [
        {"start": 420, "end": 720, "kind": "past"},
        {"start": 725, "end": 1025, "kind": "past"},
    ]
