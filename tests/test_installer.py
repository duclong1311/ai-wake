"""Unit tests for Claude statusLine hook installer and systemd user unit generator."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from wake.cli import main
from wake.config import RuntimeSettings, load_config
from wake.installer import install_claude_hooks, install_systemd_units, resolve_wake_binary


def test_install_claude_hooks_preserves_existing_settings(tmp_path: Path) -> None:
    claude_dir = tmp_path / "claude-p1"
    claude_dir.mkdir()
    settings_json = claude_dir / "settings.json"
    settings_json.write_text(
        json.dumps({"theme": "dark", "alwaysThinkingEnabled": True}),
        encoding="utf-8",
    )

    cfg_path = tmp_path / "accounts.yaml"
    cfg_path.write_text(
        f"""
timezone: UTC
accounts:
  - id: claude-p1
    tool: claude
    home: {claude_dir}
  - id: agy-p1
    tool: antigravity
    home: {tmp_path / 'agy-p1'}
""",
        encoding="utf-8",
    )

    runtime = RuntimeSettings(config_path=cfg_path, state_dir=tmp_path / "state")
    app_cfg = load_config(cfg_path)

    res1 = install_claude_hooks(app_cfg, runtime)
    assert len(res1) == 1
    assert res1[0].account_id == "claude-p1"
    assert res1[0].status == "installed"

    merged = json.loads(settings_json.read_text(encoding="utf-8"))
    assert merged["theme"] == "dark"
    assert merged["alwaysThinkingEnabled"] is True
    assert merged["statusLine"]["type"] == "command"

    script_file = runtime.state_dir / "bin" / "claude-statusline.sh"
    assert script_file.is_file()
    assert os.access(script_file, os.X_OK)

    # Second run is idempotent ("already_present")
    res2 = install_claude_hooks(app_cfg, runtime)
    assert res2[0].status == "already_present"

    # Respects user's custom statusLine unless force=True
    merged["statusLine"] = {"type": "command", "command": "/custom/my-status.sh"}
    settings_json.write_text(json.dumps(merged), encoding="utf-8")
    res3 = install_claude_hooks(app_cfg, runtime, force=False)
    assert res3[0].status == "already_present"
    res4 = install_claude_hooks(app_cfg, runtime, force=True)
    assert res4[0].status == "updated"


def test_wake_is_found_in_a_venv_that_is_not_activated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    system_python = tmp_path / "usr" / "python3"
    venv_bin = tmp_path / "venv" / "bin"
    for directory in (system_python.parent, venv_bin):
        directory.mkdir(parents=True)
    system_python.touch()
    (venv_bin / "python").symlink_to(system_python)
    (venv_bin / "wake").touch(mode=0o755)

    monkeypatch.setattr("sys.executable", str(venv_bin / "python"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert resolve_wake_binary() == venv_bin / "wake"


def test_units_carry_the_installing_shell_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "/home/u/.local/bin:/usr/bin:/home/u/.local/bin:.:/opt/100%")
    runtime = RuntimeSettings(config_path=tmp_path / "accounts.yaml", state_dir=tmp_path / "state")
    install_systemd_units(runtime, systemd_user_dir=tmp_path / "units", wake_bin="/x/wake")
    for unit in ("ai-wake.service", "ai-wake-web.service"):
        text = (tmp_path / "units" / unit).read_text(encoding="utf-8")
        assert 'Environment="PATH=/home/u/.local/bin:/usr/bin:/opt/100%%"\n' in text


def test_install_systemd_units_generates_timer_and_services(tmp_path: Path) -> None:
    cfg_path = tmp_path / "cfg" / "accounts.yaml"
    cfg_path.parent.mkdir()
    cfg_path.write_text(
        "timezone: UTC\naccounts:\n  - id: a1\n    tool: claude\n    home: /tmp/a1\n",
        encoding="utf-8",
    )
    runtime = RuntimeSettings(config_path=cfg_path, state_dir=tmp_path / "state")
    sysd_dir = tmp_path / "systemd-user"
    fake_wake = tmp_path / "bin" / "wake"
    fake_wake.parent.mkdir()
    fake_wake.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_wake.chmod(0o755)

    written = install_systemd_units(
        runtime,
        systemd_user_dir=sysd_dir,
        wake_bin=fake_wake,
        include_web=True,
        enable_now=False,
    )
    assert len(written) == 3
    svc_text = (sysd_dir / "ai-wake.service").read_text(encoding="utf-8")
    tmr_text = (sysd_dir / "ai-wake.timer").read_text(encoding="utf-8")
    web_text = (sysd_dir / "ai-wake-web.service").read_text(encoding="utf-8")

    assert str(fake_wake) in svc_text
    assert str(cfg_path) in svc_text
    assert "OnCalendar=*-*-* *:*:00" in tmr_text
    assert "serve" in web_text


def test_cli_install_claude_hooks_subcommand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_WAKE_STATE_DIR", str(tmp_path / "state"))
    cfg_path = tmp_path / "accounts.yaml"
    cfg_path.write_text(
        f"timezone: UTC\naccounts:\n  - id: c1\n    tool: claude\n    home: {tmp_path / 'c1'}\n",
        encoding="utf-8",
    )
    assert main(["install-claude-hooks", "-c", str(cfg_path)]) == 0
