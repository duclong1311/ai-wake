"""Turn slots, windows and alerts into what the dashboard shows (labels, day timeline, notices)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from wake.config import AccountConfig, AppConfig
from wake.db import RunRecord, SlotRecord, WindowRecord
from wake.engine import CLI_VERIFY_TOLERANCE, NEAR_RESET_THRESHOLD, WINDOW_DURATION
from wake.scheduler import plan_account_day

DAY_MINUTES = 24 * 60
# `wake tick` runs every minute, so a slot still pending this long after it was due means no timer
STALLED_AFTER = timedelta(minutes=5)
# Reported window times can differ a little from the moment the ping went out
VERIFY_SLACK = CLI_VERIFY_TOLERANCE

_SKIP_LABELS = {
    "window_already_open": "already open",
    "missed_catchup": "missed",
    "rate_limited": "quota reached",
}


def short_error(text: str) -> str:
    """Readable one-liner from a raw CLI error (agy wraps its message in, often cut-off, JSON)."""
    match = re.search(r'"short_error":\s*"([^"]+)', text)
    line = " ".join((match.group(1) if match else text).split())
    return line if len(line) <= 140 else line[:139].rstrip() + "…"


def slot_due_at(slot: SlotRecord) -> datetime:
    return max(slot.planned_at, slot.next_retry_at) if slot.next_retry_at else slot.planned_at


def is_stalled(slot: SlotRecord, now: datetime) -> bool:
    return slot.status == "pending" and now - slot_due_at(slot) > STALLED_AFTER


def describe_slots(slots: Sequence[SlotRecord], now: datetime, *, paused: bool) -> list[tuple[str, str]]:
    """Return a short (label, tone) per slot; tone is `done`, `next`, `muted` or `bad`."""
    out: list[tuple[str, str]] = []
    next_seen = False
    for slot in slots:
        reason = slot.reason or ""
        if slot.status == "sent":
            out.append(("sent", "done"))
        elif slot.status == "failed":
            out.append(("failed", "bad"))
        elif slot.status == "skipped":
            label = "paused" if reason.startswith("weekly_floor") else _SKIP_LABELS.get(reason, "skipped")
            out.append((label, "bad" if reason == "rate_limited" else "muted"))
        elif is_stalled(slot, now):
            out.append(("not sent", "bad"))
        elif paused:
            out.append(("paused", "muted"))
        elif slot.retry_count > 0:
            next_seen = True
            out.append(("retrying", "bad"))
        else:
            out.append(("planned", "muted") if next_seen else ("next", "next"))
            next_seen = True
    return out


def minute_of_day(dt: datetime, local_now: datetime, tz: ZoneInfo) -> int:
    """Wall-clock minute within today's local date, clamped to 0..1440."""
    local = dt.astimezone(tz)
    if local.date() < local_now.date():
        return 0
    if local.date() > local_now.date():
        return DAY_MINUTES
    return local.hour * 60 + local.minute


def build_windows(
    slots: Sequence[SlotRecord],
    window: WindowRecord | None,
    now: datetime,
    tz: ZoneInfo,
    *,
    paused: bool,
    runs: Sequence[RunRecord] = (),
) -> list[dict[str, Any]]:
    """5-hour windows touching today: `past`, `open` (from the CLI reading) and `planned`."""
    spans: list[tuple[datetime, datetime, str]] = []
    open_start = open_end = None
    if window is not None and window.resets_at is not None and window.resets_at > now:
        open_end = window.resets_at
        open_start = open_end - WINDOW_DURATION

    # updated_at is when the ping really went out, which may be later than planned
    pings = [s.updated_at for s in slots if s.status == "sent"]
    pings += [
        r.started_at for r in runs if r.slot_id is None and r.exit_code == 0 and not r.error_summary
    ]
    sent: list[datetime] = []
    for ping in sorted(pings):
        # A ping sent while the previous window was still open did not open another one
        if not sent or ping - sent[-1] >= WINDOW_DURATION - VERIFY_SLACK:
            sent.append(ping)
    for i, start in enumerate(sent):
        if open_start is not None and start >= open_start - VERIFY_SLACK:
            continue  # this ping opened the window that is open now
        limits = [start + WINDOW_DURATION, now, *sent[i + 1 : i + 2]]
        if open_start is not None:
            limits.append(open_start)
        spans.append((start, min(limits), "past"))

    if open_start is not None and open_end is not None:
        spans.append((open_start, open_end, "open"))

    if not paused:
        busy_until = open_end
        for slot in slots:
            start = slot_due_at(slot)
            if slot.status != "pending" or is_stalled(slot, now):
                continue
            if busy_until is not None and start < busy_until:
                if busy_until - start > NEAR_RESET_THRESHOLD:
                    continue  # the engine will skip it: a window is still open then
                start = busy_until
            busy_until = start + WINDOW_DURATION
            spans.append((start, busy_until, "planned"))

    local_now = now.astimezone(tz)
    out = [
        {
            "start": minute_of_day(start, local_now, tz),
            "end": minute_of_day(end, local_now, tz),
            "kind": kind,
        }
        for start, end, kind in spans
    ]
    return [w for w in out if w["end"] > w["start"]]


def day_axis(minutes: Iterable[int]) -> dict[str, int]:
    """Whole-hour range (in minutes) that covers every given minute, at least 12 hours long."""
    values = list(minutes)
    start = min(values) // 60 * 60
    end = min(DAY_MINUTES, -(-max(values) // 60) * 60)
    if end - start < 12 * 60:
        end = min(DAY_MINUTES, start + 12 * 60)
        start = max(0, end - 12 * 60)
    return {"start": start, "end": end}


def account_status(
    account: AccountConfig, slots: Sequence[SlotRecord], now: datetime, *, is_open: bool, paused: bool
) -> tuple[str, str]:
    """One (label, tone) summing up the account; tone `bad` means it needs attention."""
    if not account.enabled:
        return "Disabled", "muted"
    if paused:
        return "Pings paused", "bad"
    if any(is_stalled(s, now) for s in slots):
        return "Ping not sent", "bad"
    if is_open:
        return "Window open", "open"
    last = last_processed(slots)
    if last is not None and (last.status == "failed" or last.reason == "rate_limited"):
        return "Ping failed", "bad"
    return "Window closed", "muted"


def last_processed(slots: Sequence[SlotRecord]) -> SlotRecord | None:
    return next((s for s in reversed(slots) if s.status != "pending"), None)


def failure_notice(
    account: AccountConfig, slots: Sequence[SlotRecord], tz: ZoneInfo
) -> dict[str, str] | None:
    last = last_processed(slots)
    if last is None:
        return None
    if last.reason == "rate_limited":
        text = "Quota reached, no window opened."
    elif last.reason == "auth_expired":
        text = "Sign in again with the official CLI."
    elif last.status == "failed":
        text = short_error(last.reason or "Unknown error.")
    else:
        return None
    at = last.planned_at.astimezone(tz).strftime("%H:%M")
    return {"tone": "bad", "title": f"{account.id}: {at} ping failed.", "text": text}


def find_next_ping(
    app_cfg: AppConfig,
    slots_by_account: dict[str, Sequence[SlotRecord]],
    paused_ids: set[str],
    now: datetime,
) -> dict[str, Any] | None:
    """Earliest upcoming automatic ping: a pending slot today, else the first planned day ahead."""
    tz = app_cfg.timezone
    today = now.astimezone(tz).date()
    active = [
        a for a in app_cfg.accounts if a.enabled and a.mode == "wake" and a.id not in paused_ids
    ]
    due = [
        slot_due_at(s)
        for a in active
        for s in slots_by_account.get(a.id, ())
        if s.status == "pending" and not is_stalled(s, now)
    ]
    if due:
        return {"local": min(due).astimezone(tz).strftime("%H:%M"), "date": today.isoformat(), "days_ahead": 0}
    for ahead in range(1, 8):
        day = today + timedelta(days=ahead)
        minutes = [m for a in active for m in plan_account_day(a, day).slot_minutes]
        if minutes:
            hh, mm = divmod(min(minutes), 60)
            return {"local": f"{hh:02d}:{mm:02d}", "date": day.isoformat(), "days_ahead": ahead}
    return None
