"""Command-line entrypoint for ai-wake."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from wake import __version__
from wake.adapters import build_default_adapters
from wake.config import AppConfig, ConfigError, RuntimeSettings, load_config, load_runtime_settings
from wake.db import AccountLockBusyError, StateDB, WindowRecord, acquire_account_lock
from wake.engine import AlertEvent, WakeEngine
from wake.installer import install_claude_hooks, install_systemd_units
from wake.notifier import TelegramNotifier, build_notifier
from wake.scheduler import plan_account_day
from wake.web import create_app


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c",
        "--config",
        default=argparse.SUPPRESS,
        help="Path to accounts.yaml (defaults to $AI_WAKE_CONFIG or ~/.config/ai-wake/accounts.yaml)",
    )

    parser = argparse.ArgumentParser(
        prog="wake",
        parents=[common],
        description="Multi-account 5-hour quota wake-up scheduler & usage dashboard",
    )
    parser.add_argument("--version", action="version", version=f"ai-wake {__version__}")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("tick", parents=[common], help="Run minute check & send due wake-up pings")

    plan_p = sub.add_parser(
        "plan", parents=[common], help="Simulate & preview optimal wake-up slots for a date"
    )
    plan_p.add_argument(
        "--date",
        default=None,
        help="Target YYYY-MM-DD date in configured timezone (defaults to today)",
    )

    status_p = sub.add_parser(
        "status", parents=[common], help="Display 5h & weekly quota status across all accounts"
    )
    status_p.add_argument("--json", action="store_true", help="Output status as JSON")

    refresh_p = sub.add_parser(
        "refresh", parents=[common], help="Actively refresh quota snapshots from CLIs"
    )
    refresh_p.add_argument("--json", action="store_true", help="Output refreshed status as JSON")

    serve_p = sub.add_parser(
        "serve", parents=[common], help="Start the unified Web Usage Dashboard"
    )
    serve_p.add_argument("--host", default=None, help="Bind host (default 127.0.0.1)")
    serve_p.add_argument("--port", type=int, default=None, help="Bind port (default 8787)")

    test_p = sub.add_parser(
        "test",
        parents=[common],
        help="Test auth, quota read, Telegram notification, or live ping for an account",
    )
    test_p.add_argument("account_id", help="Account ID from accounts.yaml")
    test_p.add_argument("--send", action="store_true", help="Also send a real wake ping (uses quota)")
    test_p.add_argument(
        "--notify",
        action="store_true",
        help="Send a test alert to configured Telegram Bot",
    )

    hooks_p = sub.add_parser(
        "install-claude-hooks",
        parents=[common],
        help="Install passive statusLine quota hooks into configured Claude profile directories",
    )
    hooks_p.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing custom statusLine setting if already present",
    )

    sysd_p = sub.add_parser(
        "install-systemd",
        parents=[common],
        help="Generate (and optionally enable) Linux systemd user timer & dashboard service",
    )
    sysd_p.add_argument(
        "--enable",
        action="store_true",
        help="Also run `systemctl --user daemon-reload && enable --now`",
    )
    sysd_p.add_argument(
        "--no-web",
        action="store_true",
        help="Skip generating ai-wake-web.service",
    )

    return parser


def _make_engine(settings: RuntimeSettings, app_cfg: AppConfig) -> tuple[WakeEngine, StateDB]:
    db = StateDB(settings.db_path)
    adapters = build_default_adapters(settings.claude_limits_dir)
    notifier = build_notifier(settings)
    engine = WakeEngine(
        config=app_cfg,
        db=db,
        adapters=adapters,
        locks_dir=settings.locks_dir,
        alert_sink=notifier,
    )
    return engine, db


def _format_countdown(target: datetime | None, utc_now: datetime, tz: ZoneInfo) -> str:
    if target is None or target <= utc_now:
        return "closed"
    secs = int((target - utc_now).total_seconds())
    hours, rem = divmod(secs, 3600)
    mins = rem // 60
    local_str = target.astimezone(tz).strftime("%H:%M")
    if hours >= 24:
        days, rem_h = divmod(hours, 24)
        return f"in {days}d{rem_h}h ({target.astimezone(tz).strftime('%a %H:%M')})"
    return f"in {hours}h{mins:02d}m ({local_str})"


def _collect_status_rows(
    app_cfg: AppConfig, db: StateDB, utc_now: datetime
) -> list[dict[str, object]]:
    all_windows = db.list_windows()
    by_account: dict[str, list[WindowRecord]] = {}
    for w in all_windows:
        by_account.setdefault(w.account_id, []).append(w)

    rows: list[dict[str, object]] = []
    for acc in app_cfg.accounts:
        acc_wins = [w for w in by_account.get(acc.id, []) if acc.tracks_pool(w.model_pool)]
        if not acc_wins:
            rows.append(
                {
                    "account_id": acc.id,
                    "tool": acc.tool,
                    "model_pool": acc.model_pool,
                    "enabled": acc.enabled,
                    "mode": acc.mode,
                    "five_hour_used_percent": None,
                    "five_hour_resets_at": None,
                    "five_hour_countdown": "n/a",
                    "weekly_used_percent": None,
                    "weekly_remaining_percent": None,
                    "weekly_resets_at": None,
                    "weekly_countdown": "n/a",
                    "source": None,
                }
            )
            continue

        for w in acc_wins:
            fh_open = w.resets_at is not None and w.resets_at > utc_now
            fh_used = round(w.used_percent, 1) if fh_open else 0.0
            weekly_used = w.weekly_used_at(utc_now)
            wk_used = round(weekly_used, 1) if weekly_used is not None else None
            wk_rem = round(max(0.0, 100.0 - wk_used), 1) if wk_used is not None else None
            rows.append(
                {
                    "account_id": acc.id,
                    "tool": acc.tool,
                    "model_pool": w.model_pool,
                    "enabled": acc.enabled,
                    "mode": acc.mode,
                    "five_hour_used_percent": fh_used,
                    "five_hour_resets_at": w.resets_at.isoformat() if fh_open and w.resets_at else None,
                    "five_hour_countdown": _format_countdown(
                        w.resets_at if fh_open else None, utc_now, app_cfg.timezone
                    ),
                    "weekly_used_percent": wk_used,
                    "weekly_remaining_percent": wk_rem,
                    "weekly_resets_at": w.weekly_resets_at.isoformat() if w.weekly_resets_at else None,
                    "weekly_countdown": _format_countdown(
                        w.weekly_resets_at, utc_now, app_cfg.timezone
                    ),
                    "source": w.source,
                }
            )
    return rows


def _render_status(app_cfg: AppConfig, db: StateDB, *, as_json: bool = False) -> int:
    utc_now = datetime.now(UTC)
    rows = _collect_status_rows(app_cfg, db, utc_now)
    if as_json:
        print(json.dumps({"timezone": app_cfg.timezone_name, "accounts": rows}, indent=2))
        return 0

    print(f"Accounts ({len(app_cfg.accounts)}) — timezone {app_cfg.timezone_name}:")
    header = (
        f"  {'ACCOUNT':<22} {'TOOL:POOL':<19} {'STATE':<12} "
        f"{'5H USED':<10} {'5H RESET':<20} {'WEEKLY USED':<12} {'WEEKLY RESET':<22}"
    )
    print(header)
    print("  " + "-" * (len(header) - 2))
    for r in rows:
        state = "disabled" if not r["enabled"] else str(r["mode"])
        tool_pool = f"{r['tool']}:{r['model_pool']}"
        fh = (
            f"{r['five_hour_used_percent']:.1f}%"
            if r["five_hour_used_percent"] is not None
            else "n/a"
        )
        wk = (
            f"{r['weekly_used_percent']:.1f}%"
            if r["weekly_used_percent"] is not None
            else "n/a"
        )
        print(
            f"  {r['account_id']!s:<22} {tool_pool:<19} {state:<12} "
            f"{fh:<10} {r['five_hour_countdown']!s:<20} "
            f"{wk:<12} {r['weekly_countdown']!s:<22}"
        )
    return 0


def _cmd_plan(config_override: str | None, date_str: str | None) -> int:
    settings = load_runtime_settings(config_override=config_override)
    app_cfg = load_config(settings.config_path)
    local_now = datetime.now(UTC).astimezone(app_cfg.timezone)
    target_date = (
        datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else local_now.date()
    )

    print(f"Schedule simulation for {target_date.isoformat()} ({app_cfg.timezone_name}):")
    for acc in app_cfg.accounts:
        if not acc.enabled:
            print(f"  - {acc.id:<22} [disabled]")
            continue
        if acc.mode == "monitor_only":
            print(f"  - {acc.id:<22} [monitor_only] (no wake pings)")
            continue
        plan = plan_account_day(acc, target_date)
        if not plan.slot_minutes and plan.total_work_minutes == 0:
            print(f"  - {acc.id:<22} [off-day]")
            continue
        slots_fmt = (
            ", ".join(f"{m // 60:02d}:{m % 60:02d}" for m in plan.slot_minutes)
            if plan.slot_minutes
            else "none needed"
        )
        print(
            f"  - {acc.id:<22} slots=[{slots_fmt}] | "
            f"work={plan.active_work_minutes / 60:.1f}h/{plan.total_work_minutes / 60:.1f}h "
            f"(+{plan.gained_minutes / 60:.1f}h vs no-wake)"
        )
    return 0


def _cmd_tick(config_override: str | None) -> int:
    settings = load_runtime_settings(config_override=config_override)
    app_cfg = load_config(settings.config_path)
    engine, _ = _make_engine(settings, app_cfg)
    summary = engine.tick()
    print(
        f"[ai-wake tick] due={summary.evaluated_slots} sent={summary.sent} "
        f"skipped={summary.skipped} retried={summary.retried} "
        f"rescheduled={summary.rescheduled} failed={summary.failed} "
        f"alerts={summary.alerts_emitted}"
    )
    return 0


def _cmd_status(config_override: str | None, *, as_json: bool = False) -> int:
    settings = load_runtime_settings(config_override=config_override)
    if not settings.config_path.is_file():
        print(
            f"[ai-wake v{__version__}] No config at {settings.config_path}. "
            f"Copy accounts.example.yaml to get started."
        )
        return 0
    app_cfg = load_config(settings.config_path)
    db = StateDB(settings.db_path)
    return _render_status(app_cfg, db, as_json=as_json)


def _cmd_refresh(config_override: str | None, *, as_json: bool = False) -> int:
    settings = load_runtime_settings(config_override=config_override)
    app_cfg = load_config(settings.config_path)
    engine, db = _make_engine(settings, app_cfg)
    engine.refresh_all_limits()
    return _render_status(app_cfg, db, as_json=as_json)


def _cmd_test(
    config_override: str | None,
    account_id: str,
    *,
    send: bool = False,
    notify: bool = False,
) -> int:
    settings = load_runtime_settings(config_override=config_override)
    app_cfg = load_config(settings.config_path)
    account = app_cfg.get_account(account_id)
    engine, db = _make_engine(settings, app_cfg)
    adapter = engine.adapters[account.tool]

    print(f"Testing account {account.id!r} ({account.tool}, pool={account.model_pool}):")
    auth = adapter.check_auth(account)
    exp = f", expires={auth.expires_at.isoformat()}" if auth.expires_at else ""
    tier = f", plan={auth.plan_tier}" if auth.plan_tier else ""
    err = f", error={auth.error}" if auth.error else ""
    print(f"  1. Auth check:  logged_in={auth.logged_in} (method={auth.auth_method}{tier}{exp}{err})")

    snaps = adapter.read_limits(account)
    if snaps:
        engine.store_snapshots(snaps, datetime.now(UTC))
        for s in snaps:
            fh_str = (
                f"{s.five_hour.used_percent:.1f}% used (open={s.five_hour.is_open})"
                if s.five_hour
                else "n/a"
            )
            wk_str = (
                f"{s.weekly.used_percent:.1f}% used ({s.weekly.remaining_percent:.1f}% left)"
                if s.weekly
                else "n/a"
            )
            print(f"  2. Quota [{s.model_pool}]: 5h={fh_str} | weekly={wk_str}")
    else:
        print("  2. Quota read:  no CLI snapshot yet (passive hook or sign-in needed)")

    if notify:
        if not (settings.telegram_bot_token and settings.telegram_chat_id):
            print("  3. Telegram:    SKIPPED (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID not set)")
        else:
            tg = TelegramNotifier(
                bot_token=settings.telegram_bot_token,
                chat_id=settings.telegram_chat_id,
            )
            ok = tg.send_result(
                AlertEvent(
                    kind="window_opened",
                    account_id=account.id,
                    title=f"[Test] Kết nối Telegram cho {account.id}",
                    message="Tin nhắn kiểm tra từ ai-wake CLI.",
                )
            )
            print(f"  3. Telegram:    sent={ok}")

    if send:
        if not auth.logged_in:
            print("  4. Live ping:   ABORTED (account is not logged in)", file=sys.stderr)
            return 1
        started_at = datetime.now(UTC)
        try:
            with acquire_account_lock(settings.locks_dir, account.id):
                res = adapter.send_ping(account)
        except AccountLockBusyError as exc:
            print(f"  4. Live ping:   LOCKED ({exc})", file=sys.stderr)
            return 1
        db.record_run(
            account_id=account.id,
            slot_id=None,
            started_at=started_at,
            duration_ms=res.duration_ms,
            exit_code=res.exit_code,
            tokens_used=res.tokens_used,
            error_summary=res.error_summary,
        )
        print(
            f"  4. Live ping:   ok={res.ok} exit={res.exit_code} "
            f"duration={res.duration_ms}ms tokens={res.tokens_used} "
            f"err={res.error_summary}"
        )
        if res.ok:
            engine.record_test_ping(account, started_at)
        return 0 if res.ok else 1

    return 0


def _cmd_serve(
    config_override: str | None,
    host_override: str | None,
    port_override: int | None,
) -> int:
    import uvicorn

    settings = load_runtime_settings(config_override=config_override)
    host = host_override or settings.dashboard_host
    port = port_override or settings.dashboard_port
    if host == "0.0.0.0":
        print(
            "[ai-wake warning] Binding to 0.0.0.0 exposes quota stats on all interfaces. "
            "Prefer 127.0.0.1 or your private Tailscale IP.",
            file=sys.stderr,
        )
    print(f"[ai-wake v{__version__}] Starting Usage Dashboard at http://{host}:{port}")
    app = create_app(settings)
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def _cmd_install_claude_hooks(config_override: str | None, *, force: bool = False) -> int:
    settings = load_runtime_settings(config_override=config_override)
    app_cfg = load_config(settings.config_path)
    results = install_claude_hooks(app_cfg, settings, force=force)
    if not results:
        print("No Claude accounts configured in accounts.yaml.")
        return 0
    for r in results:
        print(f"  - {r.account_id:<22} {r.status:<16} ({r.settings_path})")
    if any(r.status == "invalid_json" for r in results):
        print(
            "Files marked invalid_json were left unchanged: fix their JSON, then run this again.",
            file=sys.stderr,
        )
        return 1
    return 0


def _cmd_install_systemd(
    config_override: str | None, *, enable: bool = False, include_web: bool = True
) -> int:
    settings = load_runtime_settings(config_override=config_override)
    written = install_systemd_units(
        settings,
        include_web=include_web,
        enable_now=enable,
    )
    print("Generated systemd user units:")
    for p in written:
        print(f"  - {p}")
    if enable:
        print("Enabled & started ai-wake.timer" + (" and ai-wake-web.service." if include_web else "."))
    else:
        print("\nTo activate:")
        print("  systemctl --user daemon-reload")
        print("  systemctl --user enable --now ai-wake.timer" + (" ai-wake-web.service" if include_web else ""))
    print("Tip (Always-on VPS): run `sudo loginctl enable-linger $USER` so timers keep running after SSH logout.")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    config_arg: str | None = getattr(args, "config", None)
    try:
        if args.command == "plan":
            return _cmd_plan(config_arg, args.date)
        if args.command == "tick":
            return _cmd_tick(config_arg)
        if args.command == "status":
            return _cmd_status(config_arg, as_json=bool(args.json))
        if args.command == "refresh":
            return _cmd_refresh(config_arg, as_json=bool(args.json))
        if args.command == "test":
            return _cmd_test(
                config_arg,
                args.account_id,
                send=bool(args.send),
                notify=bool(args.notify),
            )
        if args.command == "serve":
            return _cmd_serve(config_arg, args.host, args.port)
        if args.command == "install-claude-hooks":
            return _cmd_install_claude_hooks(config_arg, force=bool(args.force))
        if args.command == "install-systemd":
            return _cmd_install_systemd(
                config_arg,
                enable=bool(args.enable),
                include_web=not bool(args.no_web),
            )
        return 0
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
