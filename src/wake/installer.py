"""Automated installers for Claude statusLine hooks and Linux systemd user timers."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from wake.config import AppConfig, RuntimeSettings

STATUSLINE_SCRIPT = """#!/usr/bin/env bash
# Auto-installed by ai-wake: captures Claude Code statusLine JSON (rate_limits)
# into a per-account state file without extra API calls.
set -euo pipefail

ACCOUNT_ID="${1:-default}"
STATE_DIR="${AI_WAKE_STATE_DIR:-__DEFAULT_STATE_DIR__}/claude-limits"
mkdir -p "$STATE_DIR"

PAYLOAD="$(cat)"
if [ -n "$PAYLOAD" ]; then
  TMP_FILE="$STATE_DIR/${ACCOUNT_ID}.json.tmp.$$"
  printf '%s\\n' "$PAYLOAD" > "$TMP_FILE"
  mv -f "$TMP_FILE" "$STATE_DIR/${ACCOUNT_ID}.json"
fi
"""


@dataclass(frozen=True, slots=True)
class HookInstallResult:
    account_id: str
    settings_path: Path
    status: str  # "installed" | "updated" | "already_present" | "invalid_json"


def ensure_statusline_script(state_dir: Path) -> Path:
    """Write executable `claude-statusline.sh` inside `<state_dir>/bin/`."""
    bin_dir = state_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script_path = bin_dir / "claude-statusline.sh"
    rendered = STATUSLINE_SCRIPT.replace("__DEFAULT_STATE_DIR__", str(state_dir))
    script_path.write_text(rendered, encoding="utf-8")
    script_path.chmod(0o755)
    return script_path


def install_claude_hooks(
    app_cfg: AppConfig,
    settings: RuntimeSettings,
    *,
    force: bool = False,
) -> list[HookInstallResult]:
    """Merge passive `statusLine` command hook into each Claude account's `settings.json`."""
    script_path = ensure_statusline_script(settings.state_dir)
    results: list[HookInstallResult] = []

    for acc in app_cfg.accounts:
        if acc.tool != "claude" or acc.home is None:
            continue
        acc.home.mkdir(parents=True, exist_ok=True)
        settings_file = acc.home / "settings.json"

        existing: dict[str, object] = {}
        if settings_file.is_file():
            try:
                loaded = json.loads(settings_file.read_text(encoding="utf-8"))
            except ValueError:  # invalid JSON or not UTF-8
                loaded = None
            if not isinstance(loaded, dict):
                # Writing our own file here would throw away the user's settings
                results.append(HookInstallResult(acc.id, settings_file, "invalid_json"))
                continue
            existing = loaded

        desired_cmd = f'"{script_path}" {acc.id}'
        desired_block = {"type": "command", "command": desired_cmd}

        current_block = existing.get("statusLine")
        if current_block == desired_block:
            results.append(HookInstallResult(acc.id, settings_file, "already_present"))
            continue

        if current_block is not None and not force:
            results.append(HookInstallResult(acc.id, settings_file, "already_present"))
            continue

        action = "updated" if current_block is not None else "installed"
        existing["statusLine"] = desired_block

        tmp_file = settings_file.with_suffix(".json.tmp")
        tmp_file.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        if settings_file.exists():
            shutil.copymode(settings_file, tmp_file)
        tmp_file.replace(settings_file)
        results.append(HookInstallResult(acc.id, settings_file, action))

    return results


def resolve_wake_binary() -> Path:
    """Resolve the absolute path to the installed `wake` CLI entrypoint."""
    # Do not resolve symlinks: a venv's python links to /usr/bin, and `wake` is not installed there
    sibling = Path(sys.executable).absolute().parent / "wake"
    if sibling.is_file() and os.access(sibling, os.X_OK):
        return sibling
    found = shutil.which("wake")
    if found:
        return Path(found).resolve()
    raise RuntimeError("Could not locate 'wake' executable; ensure package is installed (`pip install -e .`).")


def _service_path() -> str:
    """PATH for the units: the installing shell's, so they find the vendor CLIs.

    A user service started at boot, before any login, does not get `~/.local/bin` and similar.
    """
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(d)]
    return os.pathsep.join(dict.fromkeys(dirs)) or os.defpath


def _quote_unit_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def install_systemd_units(
    settings: RuntimeSettings,
    *,
    systemd_user_dir: str | Path | None = None,
    wake_bin: str | Path | None = None,
    include_web: bool = True,
    enable_now: bool = False,
) -> list[Path]:
    """Generate systemd user service & timer units with exact resolved paths."""
    target_dir = (
        Path(systemd_user_dir).expanduser()
        if systemd_user_dir
        else Path("~/.config/systemd/user").expanduser()
    )
    target_dir.mkdir(parents=True, exist_ok=True)

    binary = Path(wake_bin).expanduser() if wake_bin else resolve_wake_binary()
    env_file = settings.config_path.parent / ".env"
    service_path = _quote_unit_value(_service_path())

    tick_service = f"""[Unit]
Description=ai-wake minute tick (multi-account AI agent quota scheduler)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
Environment="AI_WAKE_STATE_DIR={settings.state_dir}"
Environment="PATH={service_path}"
EnvironmentFile=-{env_file}
ExecStart="{binary}" -c "{settings.config_path}" tick
"""

    tick_timer = """[Unit]
Description=Run ai-wake tick every minute

[Timer]
OnCalendar=*-*-* *:*:00
AccuracySec=5s
Persistent=true

[Install]
WantedBy=timers.target
"""

    written: list[Path] = []
    svc_path = target_dir / "ai-wake.service"
    tmr_path = target_dir / "ai-wake.timer"
    svc_path.write_text(tick_service, encoding="utf-8")
    tmr_path.write_text(tick_timer, encoding="utf-8")
    written.extend([svc_path, tmr_path])

    if include_web:
        web_service = f"""[Unit]
Description=ai-wake unified 5h & weekly usage web dashboard
After=network.target

[Service]
Type=simple
Environment="AI_WAKE_STATE_DIR={settings.state_dir}"
Environment="PATH={service_path}"
EnvironmentFile=-{env_file}
ExecStart="{binary}" -c "{settings.config_path}" serve
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
"""
        web_path = target_dir / "ai-wake-web.service"
        web_path.write_text(web_service, encoding="utf-8")
        written.append(web_path)

    if enable_now:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(
            ["systemctl", "--user", "enable", "--now", "ai-wake.timer"],
            check=True,
        )
        if include_web:
            subprocess.run(
                ["systemctl", "--user", "enable", "--now", "ai-wake-web.service"],
                check=True,
            )

    return written
