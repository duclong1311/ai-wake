"""Unit tests for accounts.yaml and .env configuration parsing & validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from wake.config import ConfigError, load_config, load_runtime_settings


def test_load_example_accounts_yaml() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    cfg = load_config(repo_root / "accounts.example.yaml")
    assert cfg.timezone_name == "Asia/Ho_Chi_Minh"
    assert len(cfg.accounts) >= 4

    claude_acc = cfg.get_account("claude-personal")
    assert claude_acc.tool == "claude"
    assert claude_acc.mode == "wake"
    assert claude_acc.burn_hours == 2.5

    agy_acc = cfg.get_account("agy-personal-gemini")
    assert agy_acc.tool == "antigravity"
    assert agy_acc.model_pool == "gemini"

    mon_acc = cfg.get_account("codex-pro-monitor")
    assert mon_acc.mode == "monitor_only"


def test_reject_secrets_in_accounts_yaml(tmp_path: Path) -> None:
    bad = tmp_path / "accounts.yaml"
    bad.write_text(
        """
timezone: Asia/Ho_Chi_Minh
accounts:
  - id: bad-acc
    tool: claude
    home: ~/.wake/claude/bad
    api_key: sk-ant-secret
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="forbidden secret"):
        load_config(bad)


def test_reject_overlapping_work_intervals(tmp_path: Path) -> None:
    bad = tmp_path / "accounts.yaml"
    bad.write_text(
        """
timezone: UTC
defaults:
  work: ["09:00-13:00", "12:30-18:00"]
accounts:
  - id: acc1
    tool: claude
    home: ~/.wake/claude/acc1
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="Overlapping work intervals"):
        load_config(bad)


def test_antigravity_pool_normalization_and_os_user(tmp_path: Path) -> None:
    cfg_file = tmp_path / "accounts.yaml"
    cfg_file.write_text(
        """
timezone: UTC
accounts:
  - id: agy-claude
    tool: antigravity
    os_user: agy1
    model_pool: claude
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    acc = cfg.get_account("agy-claude")
    assert acc.os_user == "agy1"
    assert acc.home is None
    assert acc.model_pool == "3p"


def test_track_other_pools_default_override_and_validation(tmp_path: Path) -> None:
    cfg_file = tmp_path / "accounts.yaml"
    accounts = """
accounts:
  - {id: a, tool: antigravity, home: /tmp/a}
  - {id: b, tool: antigravity, home: /tmp/b, track_other_pools: true}
"""
    cfg_file.write_text(accounts, encoding="utf-8")
    assert load_config(cfg_file).get_account("a").tracks_pool("3p") is True

    cfg_file.write_text("defaults: {track_other_pools: false}" + accounts, encoding="utf-8")
    cfg = load_config(cfg_file)
    assert cfg.get_account("a").tracks_pool("3p") is False
    assert cfg.get_account("a").tracks_pool("gemini") is True
    assert cfg.get_account("b").tracks_pool("3p") is True

    cfg_file.write_text("defaults: {track_other_pools: 'false'}" + accounts, encoding="utf-8")
    with pytest.raises(ConfigError, match="track_other_pools"):
        load_config(cfg_file)


def test_load_runtime_settings_from_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("AI_WAKE_DASHBOARD_PORT", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=12345:ABC\nTELEGRAM_CHAT_ID=-100999\nAI_WAKE_DASHBOARD_PORT=9090\n",
        encoding="utf-8",
    )
    settings = load_runtime_settings(
        config_override=tmp_path / "accounts.yaml",
        env_file=env_file,
    )
    assert settings.telegram_bot_token == "12345:ABC"
    assert settings.telegram_chat_id == "-100999"
    assert settings.dashboard_port == 9090
