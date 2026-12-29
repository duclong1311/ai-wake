"""Smoke tests for CLI commands and core adapter models."""

from __future__ import annotations

from pathlib import Path

import pytest

from wake import __version__
from wake.adapters import AuthStatus, WindowQuota
from wake.cli import main


def test_version_and_cli_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AI_WAKE_STATE_DIR", str(tmp_path / "state"))
    example_cfg = str(Path(__file__).resolve().parents[1] / "accounts.example.yaml")

    assert __version__ == "0.2.1"
    assert main(["plan", "-c", example_cfg, "--date", "2026-12-28"]) == 0
    assert main(["-c", example_cfg, "status"]) == 0
    assert main(["tick", "-c", example_cfg]) == 0


def test_adapter_models() -> None:
    auth = AuthStatus(logged_in=True, auth_method="claude.ai")
    quota = WindowQuota(window="5h", used_percent=8.6, remaining_percent=91.4, is_open=True)
    assert auth.logged_in is True
    assert quota.window == "5h"
