"""Simulation-based 5-hour quota wake-up slot optimizer & weekly pacing calculator."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from wake.config import AccountConfig, WorkInterval

WINDOW_MINUTES = 300  # 5 hours
STEP_MINUTES = 5
EARLIEST_CANDIDATE_MIN = 4 * 60  # 04:00


@dataclass(frozen=True, slots=True)
class SimulationPlan:
    """Optimal wake-up schedule selected by minute-by-minute simulation."""

    slot_minutes: tuple[int, ...]
    active_work_minutes: int
    baseline_work_minutes: int
    total_work_minutes: int

    @property
    def gained_minutes(self) -> int:
        return self.active_work_minutes - self.baseline_work_minutes

    def to_datetimes(self, work_date: date, tz: ZoneInfo) -> list[datetime]:
        day_start = datetime.combine(work_date, time(0, 0), tzinfo=tz)
        return [day_start + timedelta(minutes=m) for m in self.slot_minutes]


def _build_work_mask(
    intervals: tuple[WorkInterval, ...], from_minute: int = 0
) -> tuple[list[bool], int, int, int]:
    """Build 1440-element boolean work mask and return (mask, first_start, last_end, total_mins)."""
    mask = [False] * 1440
    first_start = 1440
    last_end = 0
    total = 0
    for iv in intervals:
        s = max(iv.start_min, from_minute, 0)
        e = min(iv.end_min, 1440)
        if s >= e:
            continue
        first_start = min(first_start, s)
        last_end = max(last_end, e)
        for m in range(s, e):
            if not mask[m]:
                mask[m] = True
                total += 1
    return mask, first_start, last_end, total


def simulate_day(
    intervals: tuple[WorkInterval, ...],
    burn_hours: float,
    wake_slots: tuple[int, ...],
    *,
    from_minute: int = 0,
    initial_window_resets_at_min: int | None = None,
    initial_window_remaining_mins: float | None = None,
) -> int:
    """Simulate a 24h day minute-by-minute and return active (unblocked) work minutes.

    - A 5h window holds `burn_capacity = burn_hours * 60` continuous working minutes.
    - When a scheduled wake slot occurs and no window is currently open, a fresh 5h window opens.
    - When the user is working (`work_mask[m] == True`) and no window is open, the user's own
      first message naturally opens a fresh 5h window at minute `m`.
    - Working while the open window still has remaining capacity consumes 1.0 minute of capacity
      and yields 1 active working minute; once capacity hits 0, the user is blocked until `resets_at`.
    """
    work_mask, _, last_end, total_work = _build_work_mask(intervals, from_minute=from_minute)
    if total_work == 0:
        return 0

    burn_capacity = burn_hours * 60.0
    wake_set = set(wake_slots)

    window_end: int | None = initial_window_resets_at_min
    remaining: float = (
        initial_window_remaining_mins if initial_window_remaining_mins is not None else 0.0
    )

    active_minutes = 0
    start_m = max(0, min([ from_minute, *wake_slots ]) if wake_slots else from_minute)

    for m in range(start_m, last_end):
        if window_end is not None and m >= window_end:
            window_end = None
            remaining = 0.0

        if m in wake_set and window_end is None:
            window_end = m + WINDOW_MINUTES
            remaining = burn_capacity

        if m >= from_minute and work_mask[m]:
            if window_end is None:
                window_end = m + WINDOW_MINUTES
                remaining = burn_capacity

            if remaining >= 1.0 - 1e-9:
                active_minutes += 1
                remaining = max(0.0, remaining - 1.0)
            elif remaining > 1e-9:
                # Fractional minute edge case (e.g. burn_hours with sub-minute fraction)
                active_minutes += 1
                remaining = 0.0

    return active_minutes


def _generate_chain(t0: int, last_work_end: int) -> tuple[int, ...]:
    slots: list[int] = []
    t = t0
    while t < last_work_end:
        slots.append(t)
        t += WINDOW_MINUTES
    return tuple(slots)


def optimize_day_schedule(
    intervals: tuple[WorkInterval, ...],
    burn_hours: float,
    *,
    earliest_candidate_min: int = EARLIEST_CANDIDATE_MIN,
    from_minute: int = 0,
) -> SimulationPlan:
    """Find optimal wake-up slots for a work day (or remaining work day from `from_minute`).

    Tie-breaking rules (matching the design specification):
    1. Maximize active working minutes.
    2. Prefer fewer automated wake pings (0 pings wins if baseline already achieves maximum).
    3. Prefer a later initial wake time (closer to work start).
    """
    _, first_start, last_end, total_work = _build_work_mask(intervals, from_minute=from_minute)
    if total_work == 0:
        return SimulationPlan(
            slot_minutes=(),
            active_work_minutes=0,
            baseline_work_minutes=0,
            total_work_minutes=0,
        )

    baseline = simulate_day(intervals, burn_hours, (), from_minute=from_minute)

    best_slots: tuple[int, ...] = ()
    best_work = baseline
    # Key: (active_work_minutes, -num_pings, latest_first_slot)
    best_key: tuple[int, int, int] = (baseline, 0, 1440)

    cand_start = max(earliest_candidate_min, from_minute)
    # Round cand_start up to next 5-minute boundary
    if cand_start % STEP_MINUTES != 0:
        cand_start += STEP_MINUTES - (cand_start % STEP_MINUTES)

    cand_limit = first_start if from_minute <= earliest_candidate_min else last_end

    for t0 in range(cand_start, cand_limit, STEP_MINUTES):
        chain = _generate_chain(t0, last_end)
        if not chain:
            continue
        worked = simulate_day(intervals, burn_hours, chain, from_minute=from_minute)
        key = (worked, -len(chain), chain[0])
        if key > best_key:
            best_key = key
            best_slots = chain
            best_work = worked

    return SimulationPlan(
        slot_minutes=best_slots,
        active_work_minutes=best_work,
        baseline_work_minutes=baseline,
        total_work_minutes=total_work,
    )


def plan_account_day(
    account: AccountConfig,
    work_date: date,
    *,
    from_minute: int = 0,
) -> SimulationPlan:
    """Compute wake-up plan for an account on `work_date`."""
    if not account.enabled or account.mode == "monitor_only":
        return SimulationPlan((), 0, 0, 0)
    if work_date.weekday() not in account.days:
        return SimulationPlan((), 0, 0, 0)
    return optimize_day_schedule(account.work, account.burn_hours, from_minute=from_minute)


def compute_remaining_work_hours(
    account: AccountConfig,
    now: datetime,
    until: datetime,
    tz: ZoneInfo,
) -> float:
    """Compute scheduled working hours remaining between `now` and `until` (for under-use alerts)."""
    if until <= now:
        return 0.0

    local_now = now.astimezone(tz)
    local_until = until.astimezone(tz)

    total_minutes = 0
    cursor_date = local_now.date()
    end_date = local_until.date()

    while cursor_date <= end_date:
        if cursor_date.weekday() in account.days:
            day_start = datetime.combine(cursor_date, time(0, 0), tzinfo=tz)
            for iv in account.work:
                iv_start = day_start + timedelta(minutes=iv.start_min)
                iv_end = day_start + timedelta(minutes=iv.end_min)
                seg_start = max(iv_start, local_now)
                seg_end = min(iv_end, local_until)
                if seg_end > seg_start:
                    total_minutes += int((seg_end - seg_start).total_seconds() // 60)
        cursor_date += timedelta(days=1)

    return round(total_minutes / 60.0, 2)
