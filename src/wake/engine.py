"""Core minute-by-minute orchestration engine: 6-step check pipeline, retries, and alerts."""

from __future__ import annotations

import traceback
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol

from wake.adapters.base import LimitSnapshot, PingResult, ToolType, WakeAdapter
from wake.config import AccountConfig, AppConfig
from wake.db import AccountLockBusyError, SlotRecord, StateDB, WindowRecord, acquire_account_lock
from wake.scheduler import compute_remaining_work_hours, plan_account_day

AlertKind = Literal[
    "weekly_floor_reached",
    "weekly_underuse",
    "auth_expired",
    "auth_expiring_soon",
    "ping_failed",
    "window_opened",
]

MAX_RETRIES = 5
RETRY_INTERVAL = timedelta(minutes=5)
NEAR_RESET_THRESHOLD = timedelta(minutes=10)
WINDOW_DURATION = timedelta(hours=5)
CLI_VERIFY_TOLERANCE = timedelta(minutes=20)
# Right after a ping the CLI may still look unopened; trust our own estimate for this long
FRESH_ESTIMATE_GRACE = timedelta(minutes=5)
# An alert that could not be sent is tried again every tick, until it is too old to be useful
ALERT_RETRY_FOR = timedelta(hours=12)


@dataclass(frozen=True, slots=True)
class AlertEvent:
    """Structured notification event emitted by the engine."""

    kind: AlertKind
    account_id: str
    title: str
    message: str
    metadata: dict[str, object] = field(default_factory=dict)
    is_retry: bool = False


class AlertSink(Protocol):
    """Notification sink interface (implemented by Telegram / desktop notifier)."""

    def send(self, event: AlertEvent) -> bool | None:
        """Deliver the alert. Return False if that failed and it should be sent again later."""
        ...


class NullAlertSink:
    """Default no-op alert sink when no notifier is configured."""

    def send(self, event: AlertEvent) -> None:
        return None


@dataclass(slots=True)
class TickSummary:
    """Summary of actions performed during a single `wake tick` invocation."""

    evaluated_slots: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    retried: int = 0
    rescheduled: int = 0
    locked_busy: int = 0
    alerts_emitted: int = 0


class ManualPingRefused(RuntimeError):
    """A manual ping was not sent; the message says why."""


class WakeEngine:
    """Stateless-per-tick orchestrator driving adapters, SQLite state, and alerts."""

    def __init__(
        self,
        *,
        config: AppConfig,
        db: StateDB,
        adapters: dict[ToolType, WakeAdapter],
        locks_dir: str | Path,
        alert_sink: AlertSink | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.adapters = adapters
        self.locks_dir = Path(locks_dir).expanduser()
        self.alert_sink: AlertSink = alert_sink or NullAlertSink()

    def ensure_daily_slots(self, now: datetime | None = None) -> None:
        """Create today's scheduled slots for any account that does not have slots yet."""
        ts = (now or datetime.now(UTC)).astimezone(self.config.timezone)
        work_date_str = ts.date().isoformat()

        for account in self.config.accounts:
            if not account.enabled or account.mode == "monitor_only":
                continue
            existing = self.db.get_slots_for_date(account.id, work_date_str)
            if existing:
                continue
            plan = plan_account_day(account, ts.date())
            if plan.slot_minutes:
                planned_dts = [
                    dt.astimezone(UTC)
                    for dt in plan.to_datetimes(ts.date(), self.config.timezone)
                ]
                self.db.replace_pending_slots(
                    account_id=account.id,
                    work_date=work_date_str,
                    planned_times=planned_dts,
                    now=ts.astimezone(UTC),
                )

    def tick(self, now: datetime | None = None) -> TickSummary:
        """Execute one minute-tick across all configured accounts."""
        utc_now = (now or datetime.now(UTC)).astimezone(UTC)
        self.ensure_daily_slots(utc_now)
        self._resend_alerts(utc_now)

        summary = TickSummary()
        accounts_by_id = {acc.id: acc for acc in self.config.accounts}

        due_by_account: dict[str, list[SlotRecord]] = {}
        for slot in self.db.get_due_slots(utc_now):
            due_by_account.setdefault(slot.account_id, []).append(slot)

        for account_id, due_slots in due_by_account.items():
            account = accounts_by_id.get(account_id)
            if account is None:
                for slot in due_slots:
                    self.db.update_slot(
                        slot.id, status="skipped", reason="unknown_account", now=utc_now
                    )
                    summary.skipped += 1
                continue

            summary.evaluated_slots += len(due_slots)
            for slot in self._skip_missed_slots(account, due_slots, utc_now, summary):
                if self.db.get_slot(slot.id) != slot:
                    continue  # changed or deleted since the list was read, e.g. by another tick
                try:
                    self._process_due_slot(account, slot, utc_now, summary)
                except Exception as exc:  # noqa: BLE001 - one broken account must not stop the others
                    self._handle_slot_crash(account, slot, exc, utc_now, summary)

        # Evaluate weekly under-utilization warnings across all enabled accounts (incl. monitor_only)
        for account in self.config.accounts:
            if not account.enabled:
                continue
            win = self.db.get_window(account.id, account.model_pool)
            if win is not None:
                summary.alerts_emitted += self._check_underuse_warning(account, win, utc_now)

        return summary

    def refresh_all_limits(self, now: datetime | None = None) -> list[WindowRecord]:
        """Actively read quota limits from CLIs for all enabled accounts."""
        utc_now = (now or datetime.now(UTC)).astimezone(UTC)
        for account in self.config.accounts:
            if not account.enabled:
                continue
            adapter = self.adapters.get(account.tool)
            if adapter is None:
                continue
            self._refresh_account_limits(account, adapter, utc_now)
        return self.db.list_windows()

    def ping_now(self, account: AccountConfig) -> PingResult:
        """Send one ping on request, outside the schedule, if it can open a new 5h window.

        The weekly floor only pauses automatic pings, so it does not block this one.
        """
        if not account.enabled:
            raise ManualPingRefused(f"{account.id} is disabled in accounts.yaml.")
        if account.mode == "monitor_only":
            raise ManualPingRefused(f"{account.id} is set to monitor only.")
        adapter = self.adapters.get(account.tool)
        if adapter is None:
            raise ManualPingRefused(f"No adapter for {account.tool}.")

        try:
            # Check inside the lock, so a second request sees the window the first one opened
            with acquire_account_lock(self.locks_dir, account.id):
                win = self._refresh_account_limits(account, adapter, datetime.now(UTC))
                if win is not None and win.resets_at is not None and win.resets_at > datetime.now(UTC):
                    until = win.resets_at.astimezone(self.config.timezone).strftime("%H:%M")
                    raise ManualPingRefused(f"{account.id} already has a window open until {until}.")
                auth = adapter.check_auth(account)
                if auth.check_failed:
                    raise ManualPingRefused(f"Could not check the login of {account.id}: {auth.error}")
                if not auth.logged_in:
                    raise ManualPingRefused(f"{account.id} is signed out. Sign in with the official CLI.")

                started_at = datetime.now(UTC)
                ping = adapter.send_ping(account)
                self.db.record_run(
                    account_id=account.id,
                    slot_id=None,
                    started_at=started_at,
                    duration_ms=ping.duration_ms,
                    exit_code=ping.exit_code,
                    tokens_used=ping.tokens_used,
                    error_summary=ping.error_summary,
                )
                if ping.ok:
                    self._verify_or_estimate_window(account, adapter, started_at)
                else:
                    self._refresh_account_limits(account, adapter, datetime.now(UTC))
        except AccountLockBusyError as exc:
            raise ManualPingRefused(f"{account.id} is already being pinged.") from exc
        return ping

    def record_test_ping(self, account: AccountConfig, pinged_at: datetime) -> None:
        """Save the window opened by a successful `wake test --send`."""
        win = self.db.get_window(account.id, account.model_pool)
        if win is not None and win.resets_at is not None and win.resets_at > pinged_at:
            return  # a ping inside an open window does not open another one
        self._verify_or_estimate_window(account, self.adapters[account.tool], pinged_at)

    def _refresh_account_limits(
        self, account: AccountConfig, adapter: WakeAdapter, utc_now: datetime
    ) -> WindowRecord | None:
        try:
            snapshots = adapter.read_limits(account)
        except Exception:  # noqa: BLE001 - quota is optional, carry on with what is stored
            traceback.print_exc()
            snapshots = []

        self.store_snapshots(snapshots, utc_now)
        return self.db.get_window(account.id, account.model_pool)

    def store_snapshots(self, snapshots: list[LimitSnapshot], utc_now: datetime) -> None:
        """Save quota readings. Always use this for them: it keeps windows only we know about."""
        for snap in snapshots:
            # Preserve an active estimated 5h window if the CLI hasn't reported one (Claude), still
            # reports it as unopened moments after our ping (Antigravity), or was read before the
            # ping (Claude's status file is only rewritten during an interactive session)
            existing = self.db.get_window(snap.account_id, snap.model_pool)
            predates_ping = (
                existing is not None
                and existing.opened_at is not None
                and (
                    utc_now - existing.opened_at <= FRESH_ESTIMATE_GRACE
                    or (snap.fetched_at is not None and snap.fetched_at <= existing.opened_at)
                )
            )
            if (
                (snap.five_hour is None or (not snap.five_hour.is_open and predates_ping))
                and existing is not None
                and existing.source == "estimated"
                and existing.resets_at is not None
                and existing.resets_at > utc_now
            ):
                self.db.upsert_window(
                    account_id=snap.account_id,
                    model_pool=snap.model_pool,
                    opened_at=existing.opened_at,
                    resets_at=existing.resets_at,
                    used_percent=existing.used_percent,
                    weekly_used_percent=snap.weekly.used_percent if snap.weekly else None,
                    weekly_resets_at=snap.weekly.resets_at if snap.weekly else None,
                    source="estimated",
                    now=utc_now,
                )
            else:
                self.db.save_limit_snapshot(snap, now=utc_now)

    def _process_due_slot(
        self,
        account: AccountConfig,
        slot: SlotRecord,
        utc_now: datetime,
        summary: TickSummary,
    ) -> None:
        local_now = utc_now.astimezone(self.config.timezone)

        # Step 1: Account disabled, monitor_only, or today is not a scheduled work day
        if not self._is_scheduled_today(account, local_now):
            self.db.update_slot(
                slot.id,
                status="skipped",
                reason="off_day_or_disabled",
                clear_next_retry=True,
                now=utc_now,
            )
            summary.skipped += 1
            return

        # Step 2, slots delayed past catchup_minutes, is done by `_skip_missed_slots`

        adapter = self.adapters.get(account.tool)
        if adapter is None:
            self.db.update_slot(
                slot.id,
                status="failed",
                reason=f"missing_adapter:{account.tool}",
                clear_next_retry=True,
                now=utc_now,
            )
            summary.failed += 1
            return

        # Refresh quota snapshot before checking Steps 3 & 4
        win = self._refresh_account_limits(account, adapter, utc_now)

        # Step 3: 5-hour window is currently open
        if win is not None and win.resets_at is not None and win.resets_at > utc_now:
            remaining_time = win.resets_at - utc_now
            if remaining_time <= NEAR_RESET_THRESHOLD:
                new_time = win.resets_at + timedelta(minutes=1)
                if not self._has_nearby_pending_slot(account.id, slot.work_date, slot.id, new_time):
                    self.db.update_slot(
                        slot.id,
                        status="pending",
                        planned_at=new_time,
                        reason="rescheduled_after_reset",
                        clear_next_retry=True,
                        now=utc_now,
                    )
                    summary.rescheduled += 1
                    return
            self.db.update_slot(
                slot.id,
                status="skipped",
                reason="window_already_open",
                clear_next_retry=True,
                now=utc_now,
            )
            summary.skipped += 1
            return

        # Step 4: Weekly remaining quota below floor (default < 15%)
        weekly_used = win.weekly_used_at(utc_now) if win is not None else None
        if win is not None and weekly_used is not None:
            weekly_remaining = max(0.0, 100.0 - weekly_used)
            if weekly_remaining < account.weekly_floor_percent:
                self.db.update_slot(
                    slot.id,
                    status="skipped",
                    reason=f"weekly_floor_reached:{weekly_remaining:.1f}%",
                    clear_next_retry=True,
                    now=utc_now,
                )
                summary.skipped += 1
                cycle_tag = (
                    win.weekly_resets_at.date().isoformat()
                    if win.weekly_resets_at
                    else local_now.date().isoformat()
                )
                summary.alerts_emitted += self._emit_once(
                    alert_key=f"weekly_floor:{account.id}:{cycle_tag}",
                    event=AlertEvent(
                        kind="weekly_floor_reached",
                        account_id=account.id,
                        title=f"[Quota Guard] {account.id} chạm ngưỡng tuần",
                        message=(
                            f"Hạn mức tuần của {account.id} còn {weekly_remaining:.1f}% "
                            f"(< {account.weekly_floor_percent:.0f}%). Tạm dừng wake up tự động."
                        ),
                        metadata={"weekly_remaining_percent": round(weekly_remaining, 2)},
                    ),
                    utc_now=utc_now,
                )
                return

        # Step 5: Authentication check
        auth = adapter.check_auth(account)
        if auth.check_failed:
            self._retry_or_fail(
                account, slot, auth.error or "login check failed", utc_now, summary
            )
            return
        if not auth.logged_in or (auth.expires_at is not None and auth.expires_at <= utc_now):
            self.db.update_slot(
                slot.id,
                status="failed",
                reason="auth_expired",
                clear_next_retry=True,
                now=utc_now,
            )
            summary.failed += 1
            summary.alerts_emitted += self._emit_once(
                alert_key=f"auth_expired:{account.id}:{local_now.date().isoformat()}",
                event=AlertEvent(
                    kind="auth_expired",
                    account_id=account.id,
                    title=f"[Auth Expired] {account.id} hết hạn đăng nhập",
                    message=(
                        f"Tài khoản {account.id} ({account.tool}) chưa đăng nhập hoặc phiên đã hết hạn. "
                        f"Vui lòng đăng nhập lại bằng CLI chính hãng."
                    ),
                ),
                utc_now=utc_now,
            )
            return

        if auth.expires_at is not None and (auth.expires_at - utc_now) <= timedelta(hours=48):
            hours_left = max(0.1, (auth.expires_at - utc_now).total_seconds() / 3600.0)
            summary.alerts_emitted += self._emit_once(
                alert_key=f"auth_expiring:{account.id}:{local_now.date().isoformat()}",
                event=AlertEvent(
                    kind="auth_expiring_soon",
                    account_id=account.id,
                    title=f"[Auth Warning] {account.id} sắp hết hạn đăng nhập",
                    message=(
                        f"Phiên đăng nhập của {account.id} ({account.tool}) sẽ hết hạn sau "
                        f"~{hours_left:.1f}h. Hãy đăng nhập lại sớm để không lỡ lịch wake up."
                    ),
                ),
                utc_now=utc_now,
            )

        # Step 6: Acquire per-account lock, send minimal ping, record run, and post-verify
        try:
            with acquire_account_lock(self.locks_dir, account.id):
                ping = adapter.send_ping(account)
        except AccountLockBusyError:
            summary.locked_busy += 1
            return

        self.db.record_run(
            account_id=account.id,
            slot_id=slot.id,
            started_at=utc_now,
            duration_ms=ping.duration_ms,
            exit_code=ping.exit_code,
            tokens_used=ping.tokens_used,
            error_summary=ping.error_summary,
        )

        if ping.ok:
            self.db.update_slot(
                slot.id,
                status="sent",
                reason="ok",
                clear_next_retry=True,
                now=utc_now,
            )
            summary.sent += 1
            self._verify_or_estimate_window(account, adapter, utc_now)
            return

        if ping.is_rate_limited:
            self._refresh_account_limits(account, adapter, utc_now)
            self.db.update_slot(
                slot.id,
                status="skipped",
                reason="rate_limited",
                clear_next_retry=True,
                now=utc_now,
            )
            summary.skipped += 1
            return

        self._retry_or_fail(
            account, slot, ping.error_summary or "transient_error", utc_now, summary
        )

    @staticmethod
    def _is_scheduled_today(account: AccountConfig, local_now: datetime) -> bool:
        return (
            account.enabled
            and account.mode != "monitor_only"
            and local_now.date().weekday() in account.days
        )

    def _skip_missed_slots(
        self,
        account: AccountConfig,
        slots: list[SlotRecord],
        utc_now: datetime,
        summary: TickSummary,
    ) -> list[SlotRecord]:
        """Skip slots delayed past catchup_minutes (e.g. machine was asleep); return the others."""
        local_now = utc_now.astimezone(self.config.timezone)
        if not self._is_scheduled_today(account, local_now):
            return slots

        catchup = timedelta(minutes=account.catchup_minutes)
        missed = [s for s in slots if utc_now - (s.next_retry_at or s.planned_at) > catchup]
        for slot in missed:
            self.db.update_slot(
                slot.id,
                status="skipped",
                reason="missed_catchup",
                clear_next_retry=True,
                now=utc_now,
            )
            summary.skipped += 1

        on_time = [s for s in slots if s not in missed]
        # A slot that can still be sent keeps the rest of today's plan valid. Slots left over from
        # an earlier day say nothing about today.
        if not on_time and any(s.work_date == local_now.date().isoformat() for s in missed):
            self._replan_remaining_day(account, local_now, utc_now)
        return on_time

    def _handle_slot_crash(
        self,
        account: AccountConfig,
        slot: SlotRecord,
        exc: Exception,
        utc_now: datetime,
        summary: TickSummary,
    ) -> None:
        traceback.print_exc()
        current = self.db.get_slot(slot.id)
        # Not pending: the crash came after the slot was settled, so do not ping again
        if current is not None and current.status == "pending":
            self._retry_or_fail(account, slot, f"{type(exc).__name__}: {exc}", utc_now, summary)

    def _retry_or_fail(
        self,
        account: AccountConfig,
        slot: SlotRecord,
        error: str,
        utc_now: datetime,
        summary: TickSummary,
    ) -> None:
        """Try a slot again in 5 minutes, or give up on it after 5 retries."""
        new_retry = slot.retry_count + 1
        if new_retry <= MAX_RETRIES:
            self.db.update_slot(
                slot.id,
                status="pending",
                retry_count=new_retry,
                next_retry_at=utc_now + RETRY_INTERVAL,
                reason=f"retry_{new_retry}:{error}",
                now=utc_now,
            )
            summary.retried += 1
        else:
            self.db.update_slot(
                slot.id,
                status="failed",
                retry_count=new_retry,
                clear_next_retry=True,
                reason=error,
                now=utc_now,
            )
            summary.failed += 1
            summary.alerts_emitted += self._emit_once(
                alert_key=f"ping_failed:{account.id}:{slot.id}",
                event=AlertEvent(
                    kind="ping_failed",
                    account_id=account.id,
                    title=f"[Wake Failed] {account.id} gửi wake up thất bại",
                    message=f"Không thể gửi wake up cho {account.id} sau {new_retry} lần thử: {error}",
                ),
                utc_now=utc_now,
            )

    def _verify_or_estimate_window(
        self, account: AccountConfig, adapter: WakeAdapter, utc_now: datetime
    ) -> None:
        win = self._refresh_account_limits(account, adapter, utc_now)
        expected_reset = utc_now + WINDOW_DURATION
        if (
            win is not None
            and win.source == "cli"
            and win.resets_at is not None
            and abs((win.resets_at - expected_reset).total_seconds())
            <= CLI_VERIFY_TOLERANCE.total_seconds()
        ):
            return

        # Fallback to estimated +5h window until CLI confirms
        self.db.upsert_window(
            account_id=account.id,
            model_pool=account.model_pool,
            opened_at=utc_now,
            resets_at=expected_reset,
            used_percent=win.used_percent if (win and win.used_percent > 0) else 0.0,
            weekly_used_percent=win.weekly_used_percent if win else None,
            weekly_resets_at=win.weekly_resets_at if win else None,
            source="estimated",
            now=utc_now,
        )

    def _replan_remaining_day(
        self, account: AccountConfig, local_now: datetime, utc_now: datetime
    ) -> None:
        current_min = local_now.hour * 60 + local_now.minute
        plan = plan_account_day(account, local_now.date(), from_minute=current_min)
        planned_dts = [
            dt.astimezone(UTC)
            for dt in plan.to_datetimes(local_now.date(), self.config.timezone)
            if dt.astimezone(UTC) >= utc_now
        ]
        self.db.replace_pending_slots(
            account_id=account.id,
            work_date=local_now.date().isoformat(),
            planned_times=planned_dts,
            now=utc_now,
        )

    def _has_nearby_pending_slot(
        self, account_id: str, work_date: str, exclude_slot_id: int, target_time: datetime
    ) -> bool:
        for s in self.db.get_slots_for_date(account_id, work_date):
            if (
                s.id != exclude_slot_id
                and s.status == "pending"
                and abs((s.planned_at - target_time).total_seconds()) <= 300
            ):
                return True
        return False

    def _check_underuse_warning(
        self, account: AccountConfig, win: WindowRecord, utc_now: datetime
    ) -> int:
        cfg = account.underuse_warning
        if not cfg.enabled or win.weekly_used_percent is None or win.weekly_resets_at is None:
            return 0
        if win.weekly_resets_at <= utc_now:
            return 0

        hours_left = (win.weekly_resets_at - utc_now).total_seconds() / 3600.0
        remaining_pct = max(0.0, 100.0 - win.weekly_used_percent)
        cycle_id = win.weekly_resets_at.strftime("%Y%m%dT%H%M")

        tier: str | None = None
        if 0 < hours_left <= 24.0 and remaining_pct > cfg.warn_24h_remaining_percent:
            tier = "24h"
        elif 24.0 < hours_left <= 48.0 and remaining_pct > cfg.warn_48h_remaining_percent:
            tier = "48h"
        elif 48.0 < hours_left <= 84.0:
            elapsed_pct = max(0.0, min(100.0, ((168.0 - hours_left) / 168.0) * 100.0))
            if (elapsed_pct - win.weekly_used_percent) >= cfg.pacing_gap_percent:
                tier = "pacing"

        if tier is None:
            return 0

        work_left = compute_remaining_work_hours(
            account, utc_now, win.weekly_resets_at, self.config.timezone
        )
        return self._emit_once(
            alert_key=f"underuse:{account.id}:{account.model_pool}:{cycle_id}:{tier}",
            event=AlertEvent(
                kind="weekly_underuse",
                account_id=account.id,
                title=f"[Dư quota tuần - {tier}] {account.id}",
                message=(
                    f"Tài khoản {account.id} ({account.model_pool}) mới dùng "
                    f"{win.weekly_used_percent:.1f}% tuần (còn dư {remaining_pct:.1f}%), "
                    f"reset sau {hours_left:.1f}h (còn ~{work_left:.1f}h giờ làm theo lịch). "
                    f"Bạn có thể dồn task vào account này để tận dụng hết quota."
                ),
                metadata={
                    "tier": tier,
                    "weekly_used_percent": round(win.weekly_used_percent, 2),
                    "weekly_remaining_percent": round(remaining_pct, 2),
                    "hours_until_reset": round(hours_left, 2),
                    "scheduled_work_hours_left": work_left,
                },
            ),
            utc_now=utc_now,
        )

    def _emit_once(self, *, alert_key: str, event: AlertEvent, utc_now: datetime) -> int:
        if not self.db.should_send_alert(alert_key, event.account_id, now=utc_now):
            return 0
        if self.alert_sink.send(event) is False:
            self.db.save_unsent_alert(
                alert_key,
                kind=event.kind,
                account_id=event.account_id,
                title=event.title,
                message=event.message,
                now=utc_now,
            )
        return 1

    def _resend_alerts(self, utc_now: datetime) -> None:
        for alert_key, fields in self.db.list_unsent_alerts(since=utc_now - ALERT_RETRY_FOR):
            if self.alert_sink.send(AlertEvent(**fields, is_retry=True)) is False:
                return  # still unreachable: keep the rest for the next tick
            self.db.delete_unsent_alert(alert_key)
