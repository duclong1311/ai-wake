"""Command-line entrypoint for ai-wake."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime

from wake import __version__
from wake.config import ConfigError, load_config, load_runtime_settings
from wake.db import StateDB
from wake.engine import WakeEngine
from wake.scheduler import plan_account_day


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

    sub.add_parser(
        "status", parents=[common], help="Display 5h & weekly quota status across all accounts"
    )
    sub.add_parser(
        "refresh", parents=[common], help="Actively refresh quota snapshots from CLIs"
    )

    serve_p = sub.add_parser(
        "serve", parents=[common], help="Start the unified Web Usage Dashboard"
    )
    serve_p.add_argument("--host", default=None, help="Bind host (default 127.0.0.1)")
    serve_p.add_argument("--port", type=int, default=None, help="Bind port (default 8787)")

    test_p = sub.add_parser(
        "test",
        parents=[common],
        help="Test auth, quota read, or dry-run ping for an account",
    )
    test_p.add_argument("account_id", help="Account ID from accounts.yaml")
    test_p.add_argument("--send", action="store_true", help="Also send a real wake-up ping")

    return parser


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
    db = StateDB(settings.db_path)
    engine = WakeEngine(
        config=app_cfg,
        db=db,
        adapters={},  # Concrete CLI adapters wired in Phase 2
        locks_dir=settings.locks_dir,
    )
    summary = engine.tick()
    print(
        f"[ai-wake tick] due={summary.evaluated_slots} sent={summary.sent} "
        f"skipped={summary.skipped} retried={summary.retried} "
        f"rescheduled={summary.rescheduled} failed={summary.failed}"
    )
    return 0


def _cmd_status(config_override: str | None) -> int:
    settings = load_runtime_settings(config_override=config_override)
    if not settings.config_path.is_file():
        print(
            f"[ai-wake v{__version__}] No config at {settings.config_path}. "
            f"Copy accounts.example.yaml to get started."
        )
        return 0
    app_cfg = load_config(settings.config_path)
    db = StateDB(settings.db_path)
    windows = {(w.account_id, w.model_pool): w for w in db.list_windows()}

    print(f"Accounts ({len(app_cfg.accounts)}) — timezone {app_cfg.timezone_name}:")
    for acc in app_cfg.accounts:
        win = windows.get((acc.id, acc.model_pool))
        state = "disabled" if not acc.enabled else acc.mode
        five_h = f"{win.used_percent:.1f}% ({win.source})" if win else "n/a"
        weekly = (
            f"{win.weekly_used_percent:.1f}%"
            if (win and win.weekly_used_percent is not None)
            else "n/a"
        )
        print(
            f"  - {acc.id:<22} [{acc.tool}:{acc.model_pool}] ({state}) | "
            f"5h used={five_h} | weekly used={weekly}"
        )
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
            return _cmd_status(config_arg)
        print(f"[ai-wake v{__version__}] Command '{args.command}' scheduled for Phase 2/3.")
        return 0
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
