"""Unit tests verifying simulation math against the design document's benchmark table."""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from wake.config import AccountConfig, parse_work_intervals
from wake.scheduler import (
    compute_remaining_work_hours,
    optimize_day_schedule,
    plan_account_day,
)

STANDARD_WORK = parse_work_intervals(["09:00-12:00", "13:30-18:00"])


@pytest.mark.parametrize(
    ("burn_hours", "expected_baseline_h", "expected_best_h", "expected_first_slot"),
    [
        # Exact rows from design doc section "Chọn giờ wake up"
        (2.0, 4.0, 6.0, 6 * 60),        # 06:00 -> 6.0h (vs 4.0h without wake)
        (2.5, 5.0, 6.5, 6 * 60 + 30),   # 06:30 (latest in 05:30-06:30) -> 6.5h (vs 5.0h)
        (3.0, 6.0, 7.0, 7 * 60),        # 07:00 (latest in 05:00-07:00) -> 7.0h (vs 6.0h)
        (3.5, 7.0, 7.5, 7 * 60),        # 07:00 (latest in 04:30-07:00) -> 7.5h (vs 7.0h)
        (4.0, 7.5, 7.5, None),          # 7.5h without sending any wake ping!
    ],
)
def test_design_doc_simulation_table(
    burn_hours: float,
    expected_baseline_h: float,
    expected_best_h: float,
    expected_first_slot: int | None,
) -> None:
    plan = optimize_day_schedule(STANDARD_WORK, burn_hours)
    assert plan.baseline_work_minutes == int(expected_baseline_h * 60)
    assert plan.active_work_minutes == int(expected_best_h * 60)
    if expected_first_slot is None:
        assert plan.slot_minutes == ()
    else:
        assert plan.slot_minutes[0] == expected_first_slot


def test_monitor_only_and_off_day_produce_no_slots() -> None:
    mon_acc = AccountConfig(
        id="codex-pro",
        tool="codex",
        mode="monitor_only",
        work=STANDARD_WORK,
    )
    wake_acc = AccountConfig(
        id="claude-1",
        tool="claude",
        mode="wake",
        work=STANDARD_WORK,
        days=(0, 1, 2, 3, 4),  # Mon-Fri
    )
    monday = date(2026, 12, 28)
    saturday = date(2027, 1, 2)

    assert plan_account_day(mon_acc, monday).slot_minutes == ()
    assert plan_account_day(wake_acc, saturday).slot_minutes == ()
    assert len(plan_account_day(wake_acc, monday).slot_minutes) == 3


def test_compute_remaining_work_hours_excludes_nights_and_weekends() -> None:
    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    acc = AccountConfig(
        id="claude-1",
        tool="claude",
        work=STANDARD_WORK,
        days=(0, 1, 2, 3, 4),  # Mon-Fri, 7.5h/day
    )
    # Friday 13:30 -> Monday 09:00 should only count Friday afternoon (4.5h), skipping Sat/Sun!
    now = datetime(2027, 1, 1, 13, 30, tzinfo=tz)
    until = datetime(2027, 1, 4, 9, 0, tzinfo=tz)
    assert compute_remaining_work_hours(acc, now, until, tz) == 4.5
