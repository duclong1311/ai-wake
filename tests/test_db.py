"""Unit tests for SQLite WAL state store and per-account file locking."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from wake.db import AccountLockBusyError, StateDB, acquire_account_lock


def test_sqlite_wal_windows_slots_runs_and_alerts(tmp_path: Path) -> None:
    db = StateDB(tmp_path / "state.db")
    now = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)

    db.upsert_window(
        account_id="agy-1",
        model_pool="gemini",
        opened_at=now,
        resets_at=now + timedelta(hours=5),
        used_percent=12.5,
        weekly_used_percent=53.5,
        weekly_resets_at=now + timedelta(days=2),
        source="cli",
        now=now,
    )
    win = db.get_window("agy-1", "gemini")
    assert win is not None
    assert win.used_percent == 12.5
    assert win.weekly_used_percent == 53.5

    # Partial update without weekly fields preserves existing weekly snapshot
    db.upsert_window(
        account_id="agy-1",
        model_pool="gemini",
        opened_at=now,
        resets_at=now + timedelta(hours=5),
        used_percent=25.0,
        source="estimated",
        now=now + timedelta(minutes=10),
    )
    win2 = db.get_window("agy-1", "gemini")
    assert win2 is not None
    assert win2.used_percent == 25.0
    assert win2.weekly_used_percent == 53.5

    # Slots & runs
    slots = db.replace_pending_slots(
        account_id="agy-1",
        work_date="2026-12-28",
        planned_times=[now + timedelta(minutes=5), now + timedelta(hours=5, minutes=5)],
        now=now,
    )
    assert len(slots) == 2
    assert db.get_due_slots(now) == []
    due = db.get_due_slots(now + timedelta(minutes=5))
    assert len(due) == 1

    run_id = db.record_run(
        account_id="agy-1",
        slot_id=due[0].id,
        started_at=now + timedelta(minutes=5),
        duration_ms=850,
        exit_code=0,
        tokens_used=12,
    )
    assert run_id > 0
    assert len(db.list_recent_runs(account_id="agy-1")) == 1

    # Alert deduplication
    assert db.should_send_alert("weekly_floor:agy-1:2026-12-28", "agy-1", now=now) is True
    assert db.should_send_alert("weekly_floor:agy-1:2026-12-28", "agy-1", now=now) is False


def test_account_file_lock_non_blocking(tmp_path: Path) -> None:
    locks = tmp_path / "locks"
    with acquire_account_lock(locks, "claude-1"):
        with pytest.raises(AccountLockBusyError), acquire_account_lock(locks, "claude-1"):
            pass
        # Different account lock must succeed concurrently
        with acquire_account_lock(locks, "claude-2"):
            pass
