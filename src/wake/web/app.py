"""FastAPI backend for the unified multi-account 5h & weekly usage dashboard."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import HTMLResponse

from wake import __version__
from wake.adapters import WakeAdapter, build_default_adapters
from wake.adapters.base import ToolType
from wake.config import AccountConfig, AppConfig, ConfigError, RuntimeSettings, load_config
from wake.db import SlotRecord, StateDB, WindowRecord
from wake.engine import ManualPingRefused, WakeEngine
from wake.notifier import build_notifier
from wake.scheduler import compute_remaining_work_hours, plan_account_day
from wake.web.timeline import (
    account_status,
    build_windows,
    day_axis,
    describe_slots,
    failure_notice,
    find_next_ping,
    is_stalled,
    minute_of_day,
    short_error,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


def evaluate_pool_alerts(
    account: AccountConfig,
    win: WindowRecord,
    utc_now: datetime,
    app_cfg: AppConfig,
) -> dict[str, Any]:
    """Compute live UI warning state (weekly floor & weekly under-use) for a pool."""
    weekly_floor_active = False
    underuse: dict[str, Any] | None = None

    if win.weekly_used_percent is not None:
        wk_rem = max(0.0, 100.0 - win.weekly_used_percent)
        if account.mode == "wake" and wk_rem < account.weekly_floor_percent:
            weekly_floor_active = True

        u_cfg = account.underuse_warning
        if (
            u_cfg.enabled
            and win.weekly_resets_at is not None
            and win.weekly_resets_at > utc_now
        ):
            hours_left = (win.weekly_resets_at - utc_now).total_seconds() / 3600.0
            tier: str | None = None
            if 0 < hours_left <= 24.0 and wk_rem > u_cfg.warn_24h_remaining_percent:
                tier = "24h"
            elif 24.0 < hours_left <= 48.0 and wk_rem > u_cfg.warn_48h_remaining_percent:
                tier = "48h"
            elif 48.0 < hours_left <= 84.0:
                elapsed_pct = max(0.0, min(100.0, ((168.0 - hours_left) / 168.0) * 100.0))
                if (elapsed_pct - win.weekly_used_percent) >= u_cfg.pacing_gap_percent:
                    tier = "pacing"

            if tier is not None:
                work_left = compute_remaining_work_hours(
                    account, utc_now, win.weekly_resets_at, app_cfg.timezone
                )
                underuse = {
                    "tier": tier,
                    "remaining_percent": round(wk_rem, 1),
                    "hours_until_reset": round(hours_left, 1),
                    "scheduled_work_hours_left": work_left,
                }

    return {
        "weekly_floor_active": weekly_floor_active,
        "underuse": underuse,
    }


def build_dashboard_payload(
    app_cfg: AppConfig,
    db: StateDB,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Assemble full dashboard state from config and SQLite WAL."""
    utc_now = (now or datetime.now(UTC)).astimezone(UTC)
    local_now = utc_now.astimezone(app_cfg.timezone)
    today_str = local_now.date().isoformat()

    all_windows = db.list_windows()
    wins_by_acc: dict[str, list[WindowRecord]] = {}
    for w in all_windows:
        wins_by_acc.setdefault(w.account_id, []).append(w)

    open_5h_count = 0
    floor_alert_count = 0
    underuse_count = 0

    cards: list[dict[str, Any]] = []
    all_slots_today: list[dict[str, Any]] = []
    slots_by_account: dict[str, list[SlotRecord]] = {}
    paused_ids: set[str] = set()
    now_minute = minute_of_day(utc_now, local_now, app_cfg.timezone)
    axis_minutes: list[int] = [now_minute]
    urgent: list[dict[str, str]] = []
    tips: list[dict[str, str]] = []

    for acc in app_cfg.accounts:
        plan = plan_account_day(acc, local_now.date())
        slots = db.get_slots_for_date(acc.id, today_str)
        if not acc.enabled or acc.mode != "wake":
            # Left over from before the account was switched off: these will never be sent
            slots = [s for s in slots if s.status != "pending"]
        slots_by_account[acc.id] = slots

        acc_wins = [w for w in wins_by_acc.get(acc.id, []) if acc.tracks_pool(w.model_pool)]
        # Sort configured primary pool first
        acc_wins.sort(key=lambda w: (0 if w.model_pool == acc.model_pool else 1, w.model_pool))

        pools_payload: list[dict[str, Any]] = []
        if not acc_wins:
            pools_payload.append(
                {
                    "model_pool": acc.model_pool,
                    "is_primary": True,
                    "has_data": False,
                    "five_hour_open": False,
                    "five_hour_used_percent": None,
                    "five_hour_remaining_percent": None,
                    "five_hour_resets_at": None,
                    "five_hour_seconds_left": None,
                    "weekly_used_percent": None,
                    "weekly_remaining_percent": None,
                    "weekly_resets_at": None,
                    "weekly_seconds_left": None,
                    "source": None,
                    "updated_at": None,
                    "weekly_floor_active": False,
                    "underuse": None,
                }
            )
        else:
            for w in acc_wins:
                fh_open = w.resets_at is not None and w.resets_at > utc_now
                if fh_open and acc.enabled:
                    open_5h_count += 1
                fh_used = round(w.used_percent, 1) if fh_open else 0.0
                fh_rem = round(max(0.0, 100.0 - fh_used), 1)
                fh_secs = (
                    int((w.resets_at - utc_now).total_seconds())
                    if (fh_open and w.resets_at is not None)
                    else None
                )

                wk_open = w.weekly_resets_at is not None and w.weekly_resets_at > utc_now
                wk_used = (
                    round(w.weekly_used_percent, 1)
                    if (w.weekly_used_percent is not None and (wk_open or w.weekly_resets_at is None))
                    else (0.0 if w.weekly_used_percent is not None else None)
                )
                wk_rem = round(max(0.0, 100.0 - wk_used), 1) if wk_used is not None else None
                wk_secs = (
                    int((w.weekly_resets_at - utc_now).total_seconds())
                    if (wk_open and w.weekly_resets_at is not None)
                    else None
                )

                alerts = evaluate_pool_alerts(acc, w, utc_now, app_cfg)
                if acc.enabled and alerts["weekly_floor_active"]:
                    floor_alert_count += 1
                if acc.enabled and alerts["underuse"] is not None:
                    underuse_count += 1

                pools_payload.append(
                    {
                        "model_pool": w.model_pool,
                        "is_primary": w.model_pool == acc.model_pool,
                        "has_data": True,
                        "five_hour_open": fh_open,
                        "five_hour_used_percent": fh_used,
                        "five_hour_remaining_percent": fh_rem,
                        "five_hour_resets_at": w.resets_at.isoformat() if (fh_open and w.resets_at) else None,
                        "five_hour_resets_local": (
                            w.resets_at.astimezone(app_cfg.timezone).strftime("%H:%M")
                            if (fh_open and w.resets_at)
                            else None
                        ),
                        "five_hour_seconds_left": fh_secs,
                        "weekly_used_percent": wk_used,
                        "weekly_remaining_percent": wk_rem,
                        "weekly_resets_at": (
                            w.weekly_resets_at.isoformat()
                            if (wk_open and w.weekly_resets_at)
                            else None
                        ),
                        "weekly_resets_local": (
                            w.weekly_resets_at.astimezone(app_cfg.timezone).strftime("%a %d/%m %H:%M")
                            if (wk_open and w.weekly_resets_at)
                            else None
                        ),
                        "weekly_seconds_left": wk_secs,
                        "source": w.source,
                        "updated_at": w.updated_at.isoformat(),
                        "weekly_floor_active": alerts["weekly_floor_active"],
                        "underuse": alerts["underuse"],
                    }
                )

        primary = next((w for w in acc_wins if w.model_pool == acc.model_pool), None)
        primary_payload = next((p for p in pools_payload if p["is_primary"]), None)
        paused = bool(acc.enabled and primary_payload and primary_payload["weekly_floor_active"])
        if paused and primary_payload is not None:
            paused_ids.add(acc.id)
            urgent.append(
                {
                    "tone": "bad",
                    "title": f"{acc.id}: pings paused.",
                    "text": (
                        f"{primary_payload['weekly_remaining_percent']:g}% weekly left, "
                        f"below the {acc.weekly_floor_percent:g}% guard."
                    ),
                }
            )
        if acc.enabled:
            failure = failure_notice(acc, slots, app_cfg.timezone)
            if failure is not None:
                urgent.append(failure)
            tips.extend(_underuse_notice(acc, p) for p in pools_payload if p["underuse"])

        slot_items = [
            {
                **_serialize_slot(s, app_cfg),
                "minute": minute_of_day(s.planned_at, local_now, app_cfg.timezone),
                "label": label,
                "tone": tone,
            }
            for s, (label, tone) in zip(
                slots, describe_slots(slots, utc_now, paused=paused), strict=True
            )
        ]
        all_slots_today.extend(slot_items)
        midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        runs_today = [
            r for r in db.list_recent_runs(limit=50, account_id=acc.id) if r.started_at >= midnight
        ]
        windows = build_windows(
            slots, primary, utc_now, app_cfg.timezone, paused=paused, runs=runs_today
        )
        work = (
            [{"start": iv.start_min, "end": iv.end_min} for iv in acc.work]
            if local_now.weekday() in acc.days
            else []
        )
        axis_minutes += [s["minute"] for s in slot_items]
        axis_minutes += [m for span in (*windows, *work) for m in (span["start"], span["end"])]
        status_label, status_tone = account_status(
            acc,
            slots,
            utc_now,
            is_open=bool(primary_payload and primary_payload["five_hour_open"]),
            paused=paused,
        )

        cards.append(
            {
                "account_id": acc.id,
                "status": {"label": status_label, "tone": status_tone},
                "timeline": {"work": work, "windows": windows},
                "tool": acc.tool,
                "enabled": acc.enabled,
                "mode": acc.mode,
                "configured_pool": acc.model_pool,
                "burn_hours": acc.burn_hours,
                "weekly_floor_percent": acc.weekly_floor_percent,
                "work_intervals": [iv.format_hhmm() for iv in acc.work],
                "planned_gain_hours": round(plan.gained_minutes / 60.0, 2),
                "planned_slots_hhmm": [
                    f"{m // 60:02d}:{m % 60:02d}" for m in plan.slot_minutes
                ],
                "slots_today": slot_items,
                "pools": pools_payload,
            }
        )

    all_slots_today.sort(key=lambda s: str(s["planned_at"]))

    runs = [
        {
            "id": r.id,
            "account_id": r.account_id,
            "started_at": r.started_at.isoformat(),
            "started_local": r.started_at.astimezone(app_cfg.timezone).strftime("%Y-%m-%d %H:%M:%S"),
            "duration_ms": r.duration_ms,
            "exit_code": r.exit_code,
            "tokens_used": r.tokens_used,
            "error_summary": r.error_summary,
            "error_short": short_error(r.error_summary) if r.error_summary else None,
        }
        for r in db.list_recent_runs(limit=25)
    ]

    stalled = [s for slots in slots_by_account.values() for s in slots if is_stalled(s, utc_now)]
    if stalled:
        missed = max(s.planned_at for s in stalled).astimezone(app_cfg.timezone).strftime("%H:%M")
        urgent.insert(
            0,
            {
                "tone": "bad",
                "title": "Automatic pings are not running.",
                "text": (
                    f"The {missed} ping was not sent. wake tick must run every minute; "
                    "on Linux, turn it on with: wake install-systemd --enable"
                ),
            },
        )

    return {
        "version": __version__,
        "generated_at": utc_now.isoformat(),
        "local_time": local_now.strftime("%H:%M"),
        "now_minute": now_minute,
        "axis": day_axis(axis_minutes),
        "next_ping": find_next_ping(app_cfg, slots_by_account, paused_ids, utc_now),
        "scheduler_stalled": bool(stalled),
        "notices": urgent + tips,
        "local_date": today_str,
        "timezone": app_cfg.timezone_name,
        "summary": {
            "total_accounts": len(app_cfg.accounts),
            "enabled_accounts": sum(1 for a in app_cfg.accounts if a.enabled),
            "open_5h_windows": open_5h_count,
            "weekly_floor_alerts": floor_alert_count,
            "weekly_underuse_candidates": underuse_count,
        },
        "cards": cards,
        "slots_today": all_slots_today,
        "recent_runs": runs,
    }


def _underuse_notice(account: AccountConfig, pool: dict[str, Any]) -> dict[str, str]:
    name = account.id if pool["is_primary"] else f"{account.id} ({pool['model_pool']})"
    info = pool["underuse"]
    days, hours = divmod(int(info["hours_until_reset"]), 24)
    left = f"{days}d {hours}h" if days else f"{hours}h"
    return {
        "tone": "info",
        "title": f"{name}: {info['remaining_percent']:g}% weekly left to use.",
        "text": (
            f"Resets in {left}, with about {info['scheduled_work_hours_left']:.0f}h "
            "of work hours before then."
        ),
    }


def _serialize_slot(slot: SlotRecord, app_cfg: AppConfig) -> dict[str, Any]:
    return {
        "id": slot.id,
        "account_id": slot.account_id,
        "planned_at": slot.planned_at.isoformat(),
        "planned_local": slot.planned_at.astimezone(app_cfg.timezone).strftime("%H:%M"),
        "status": slot.status,
        "reason": slot.reason,
        "retry_count": slot.retry_count,
    }


def create_app(
    settings: RuntimeSettings,
    *,
    adapters_override: dict[ToolType, WakeAdapter] | None = None,
) -> FastAPI:
    """Create the FastAPI web dashboard application."""
    app = FastAPI(
        title="ai-wake Usage Dashboard",
        version=__version__,
        docs_url="/api/docs",
    )

    def _load_ctx() -> tuple[AppConfig, StateDB, WakeEngine]:
        if not settings.config_path.is_file():
            raise HTTPException(
                status_code=503,
                detail=f"Configuration file not found: {settings.config_path}",
            )
        app_cfg = load_config(settings.config_path)
        db = StateDB(settings.db_path)
        adapters = adapters_override or build_default_adapters(settings.claude_limits_dir)
        engine = WakeEngine(
            config=app_cfg,
            db=db,
            adapters=adapters,
            locks_dir=settings.locks_dir,
            alert_sink=build_notifier(settings),
        )
        return app_cfg, db, engine

    @app.get("/api/health")
    def get_health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/dashboard")
    def get_dashboard() -> dict[str, Any]:
        app_cfg, db, engine = _load_ctx()
        engine.ensure_daily_slots()
        return build_dashboard_payload(app_cfg, db)

    @app.post("/api/refresh")
    def post_refresh(
        account_id: str | None = Query(default=None, description="Optional single account ID")
    ) -> dict[str, Any]:
        app_cfg, db, engine = _load_ctx()
        utc_now = datetime.now(UTC)
        if account_id:
            acc = app_cfg.get_account(account_id)
            adapter = engine.adapters.get(acc.tool)
            if adapter is not None:
                for snap in adapter.read_limits(acc):
                    db.save_limit_snapshot(snap, now=utc_now)
        else:
            engine.refresh_all_limits(now=utc_now)
        engine.ensure_daily_slots(now=utc_now)
        return build_dashboard_payload(app_cfg, db, now=utc_now)

    @app.post("/api/ping")
    def post_ping(
        account_id: str = Query(description="Account to ping now"),
        x_ai_wake: str | None = Header(default=None),
    ) -> dict[str, Any]:
        # Browsers do not let another site send a custom header here, so it cannot spend quota
        if x_ai_wake is None:
            raise HTTPException(status_code=403, detail="Missing X-AI-Wake header")
        app_cfg, db, engine = _load_ctx()
        try:
            account = app_cfg.get_account(account_id)
        except ConfigError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            ping = engine.ping_now(account)
        except ManualPingRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        error = None if ping.ok else short_error(ping.error_summary or f"exit code {ping.exit_code}")
        return {
            "ping": {"ok": ping.ok, "error": error, "tokens_used": ping.tokens_used},
            "dashboard": build_dashboard_payload(app_cfg, db),
        }

    @app.get("/", response_class=HTMLResponse)
    def get_index() -> HTMLResponse:
        index_file = STATIC_DIR / "index.html"
        return HTMLResponse(content=index_file.read_text(encoding="utf-8"))

    return app
