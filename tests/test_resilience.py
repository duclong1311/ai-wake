"""One bad moment (no network yet, a late start, a broken account) must not cost the whole day."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from wake.adapters.antigravity import AntigravityAdapter, parse_agy_usage_json
from wake.adapters.base import AuthStatus, LimitSnapshot, PingResult, ToolType
from wake.adapters.claude import ClaudeAdapter
from wake.adapters.codex import CodexAdapter
from wake.adapters.runner import CmdOutput
from wake.cli import main
from wake.config import AccountConfig, AppConfig, parse_work_intervals
from wake.db import StateDB
from wake.engine import AlertEvent, ManualPingRefused, WakeEngine

TZ = ZoneInfo("Asia/Ho_Chi_Minh")
WORK = parse_work_intervals(["09:00-12:00", "13:30-18:00"])  # pings at 06:30, 11:30 and 16:30
MONDAY = "2026-12-28"
KEYRING_WARNING = (
    "W1229 18:37:46.022467       1 composite_token_storage.go:987] Failed to load stored token "
    "from keyring, falling back to file: dial unix /nonexistent: connect: no such file or directory\n"
)
# Real `agy login --status` output of a signed-in profile without a network connection
AGY_OFFLINE = KEYRING_WARNING + (
    'Error: could not verify saved credentials: Post "https://oauth2.googleapis.com/token": '
    "dial tcp: lookup oauth2.googleapis.com on 127.0.0.53:53: no such host"
)
AGY_SIGNED_OUT = KEYRING_WARNING + "Error: not signed in; run 'agy login' to sign in"


def at(hhmm: str, day: str = MONDAY) -> datetime:
    return datetime.fromisoformat(f"{day}T{hhmm}").replace(tzinfo=TZ).astimezone(UTC)


MIDNIGHT = at("00:00")


def local(moment: datetime) -> str:
    return moment.astimezone(TZ).strftime("%H:%M")


@dataclass
class World:
    """Fake CLI for every account. Like Claude's, it never reports the window a ping opened."""

    tool: ToolType = "claude"
    now: datetime = MIDNIGHT
    online_from: datetime = MIDNIGHT
    crash_in: dict[str, str] = field(default_factory=dict)  # account id -> method that raises
    pings: list[tuple[str, str]] = field(default_factory=list)
    alerts: list[AlertEvent] = field(default_factory=list)

    def _enter(self, account: AccountConfig, method: str) -> None:
        if self.crash_in.get(account.id) == method:
            raise AttributeError("'NoneType' object has no attribute 'get'")

    def check_auth(self, account: AccountConfig) -> AuthStatus:
        self._enter(account, "check_auth")
        if self.now < self.online_from:
            return AuthStatus(logged_in=False, error="dial tcp: no such host", check_failed=True)
        return AuthStatus(logged_in=True)

    def read_limits(self, account: AccountConfig) -> list[LimitSnapshot]:
        self._enter(account, "read_limits")
        return []

    def send_ping(self, account: AccountConfig) -> PingResult:
        self._enter(account, "send_ping")
        self.pings.append((account.id, local(self.now)))
        return PingResult(ok=True, exit_code=0, duration_ms=1, tokens_used=1)

    def send(self, event: AlertEvent) -> None:
        self.alerts.append(event)


def make(tmp_path: Path, *ids: str) -> tuple[WakeEngine, StateDB, World]:
    world = World()
    accounts = tuple(AccountConfig(id=i, tool="claude", home=tmp_path / i, work=WORK) for i in ids)
    db = StateDB(tmp_path / "state.db")
    engine = WakeEngine(
        config=AppConfig(timezone_name=str(TZ), timezone=TZ, accounts=accounts),
        db=db,
        adapters={"claude": world},
        locks_dir=tmp_path / "locks",
        alert_sink=world,
    )
    return engine, db, world


def run(engine: WakeEngine, world: World, start: str, end: str, day: str = MONDAY) -> None:
    """Tick every minute, like the timer does while the machine is on."""
    moment = at(start, day)
    while moment <= at(end, day):
        world.now = moment
        engine.tick(moment)
        moment += timedelta(minutes=1)


def slots(db: StateDB, account_id: str, day: str = MONDAY) -> list[tuple[str, str, str | None]]:
    return [(local(s.planned_at), s.status, s.reason) for s in db.get_slots_for_date(account_id, day)]


@pytest.mark.parametrize("opened", ["06:45", "06:59"])
def test_laptop_opened_before_wifi_is_up_still_pings(tmp_path: Path, opened: str) -> None:
    engine, db, world = make(tmp_path, "a")
    world.online_from = at(opened) + timedelta(minutes=1)
    run(engine, world, opened, "07:30")

    assert world.pings == [("a", local(at(opened) + timedelta(minutes=5)))]
    assert slots(db, "a")[0] == ("06:30", "sent", "ok")
    assert world.alerts == []


def test_login_that_can_never_be_checked_is_not_reported_as_a_sign_out(tmp_path: Path) -> None:
    engine, db, world = make(tmp_path, "a")
    world.online_from = at("23:00")
    run(engine, world, "06:30", "07:30")

    assert world.pings == []
    assert slots(db, "a")[0] == ("06:30", "failed", "dial tcp: no such host")
    assert [a.kind for a in world.alerts] == ["ping_failed"]
    with pytest.raises(ManualPingRefused, match="Could not check the login of a: dial tcp"):
        engine.ping_now(engine.config.accounts[0])


@pytest.mark.parametrize(
    ("stderr", "timed_out", "check_failed"),
    [(AGY_OFFLINE, False, True), (AGY_SIGNED_OUT, False, False), ("", True, True)],
)
def test_agy_login_check_tells_offline_from_signed_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stderr: str,
    timed_out: bool,
    check_failed: bool,
) -> None:
    out = CmdOutput(exit_code=1, stdout="", stderr=stderr, duration_ms=1, timed_out=timed_out)
    monkeypatch.setattr("wake.adapters.antigravity.run_cli", lambda cmd, **kwargs: out)
    account = AccountConfig(id="agy", tool="antigravity", home=tmp_path / "agy")
    auth = AntigravityAdapter().check_auth(account)
    assert (auth.logged_in, auth.check_failed) == (False, check_failed)


def test_claude_and_codex_login_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    account = AccountConfig(id="c", tool="claude", home=tmp_path / "c")
    signed_out = CmdOutput(exit_code=1, stdout='{"loggedIn": false}', stderr="", duration_ms=1)
    hung = CmdOutput(exit_code=124, stdout="", stderr="", duration_ms=1, timed_out=True)
    for out, check_failed in ((signed_out, False), (hung, True)):
        monkeypatch.setattr("wake.adapters.claude.run_cli", lambda cmd, out=out, **kwargs: out)
        auth = ClaudeAdapter(claude_limits_dir=tmp_path).check_auth(account)
        assert (auth.logged_in, auth.check_failed) == (False, check_failed)

    # An uninstalled CLI is not a sign-out either
    assert CodexAdapter(binary="nonexistent-codex-bin-xyz").check_auth(account).check_failed


def test_late_start_with_another_slot_due_pings_every_account(tmp_path: Path) -> None:
    """The 06:30 slot is missed, but 11:30 can still be sent: it used to be deleted mid-tick."""
    engine, db, world = make(tmp_path, "a", "b", "c", "d")
    run(engine, world, "11:35", "18:00")

    for account_id in ("a", "b", "c", "d"):
        assert [p[1] for p in world.pings if p[0] == account_id] == ["11:35", "16:36"]
        assert len(db.list_recent_runs(account_id=account_id)) == 2
        assert slots(db, account_id) == [
            ("06:30", "skipped", "missed_catchup"),
            ("11:30", "sent", "ok"),
            ("16:36", "sent", "ok"),
        ]


def test_slots_left_over_from_yesterday_do_not_touch_todays_plan(tmp_path: Path) -> None:
    engine, db, world = make(tmp_path, "a", "b")
    engine.ensure_daily_slots(at("05:00"))  # switched off again before the first ping
    tuesday = "2026-12-29"
    run(engine, world, "06:35", "18:00", tuesday)

    assert {s[1:] for s in slots(db, "a")} == {("skipped", "missed_catchup")}
    for account_id in ("a", "b"):
        assert [p[1] for p in world.pings if p[0] == account_id] == ["06:35", "11:36", "16:37"]
        assert [s[1] for s in slots(db, account_id, tuesday)] == ["sent", "sent", "sent"]


def test_retry_that_is_long_overdue_counts_as_missed(tmp_path: Path) -> None:
    engine, db, world = make(tmp_path, "a")
    world.online_from = at("06:31")
    run(engine, world, "06:30", "06:30")
    run(engine, world, "10:00", "10:05")  # slept from the first try until 10:00

    assert slots(db, "a")[0] == ("06:30", "skipped", "missed_catchup")
    assert world.pings == []


@pytest.mark.parametrize("method", ["check_auth", "send_ping"])
def test_one_broken_account_does_not_stop_the_others(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], method: str
) -> None:
    engine, db, world = make(tmp_path, "broken", "ok")
    world.crash_in = {"broken": method}
    run(engine, world, "06:00", "18:00")

    assert world.pings == [("ok", "06:30"), ("ok", "11:30"), ("ok", "16:30")]
    assert {s[1] for s in slots(db, "broken")} == {"failed"}
    assert "NoneType" in (slots(db, "broken")[0][2] or "")
    assert "AttributeError" in capsys.readouterr().err  # full traceback for journalctl


def test_unreadable_quota_does_not_stop_the_ping(tmp_path: Path) -> None:
    engine, db, world = make(tmp_path, "a")
    world.crash_in = {"a": "read_limits"}
    run(engine, world, "06:30", "06:40")

    assert world.pings == [("a", "06:30")]
    window = db.get_window("a")
    assert window is not None and window.source == "estimated"


@pytest.mark.parametrize("raw", ['{"command": {"data": null}}', '{"command": null}', "[]"])
def test_agy_usage_without_data_is_no_reading(raw: str) -> None:
    assert parse_agy_usage_json(raw, account_id="a") == []


@pytest.mark.parametrize("content", ['{"theme": "dark",}', "[]"])
def test_claude_settings_that_cannot_be_read_are_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, content: str
) -> None:
    monkeypatch.setenv("AI_WAKE_STATE_DIR", str(tmp_path / "state"))
    accounts = ""
    for name, text in (("bad", content), ("good", '{"theme": "dark"}')):
        home = tmp_path / name
        home.mkdir()
        (home / "settings.json").write_text(text, encoding="utf-8")
        (home / "settings.json").chmod(0o600)
        accounts += f"  - {{id: {name}, tool: claude, home: {home}}}\n"
    config = tmp_path / "accounts.yaml"
    config.write_text(f"accounts:\n{accounts}", encoding="utf-8")

    assert main(["-c", str(config), "install-claude-hooks", "--force"]) == 1
    assert "left unchanged" in capsys.readouterr().err
    assert (tmp_path / "bad" / "settings.json").read_text(encoding="utf-8") == content

    good = tmp_path / "good" / "settings.json"
    merged = json.loads(good.read_text(encoding="utf-8"))
    assert merged["theme"] == "dark" and "statusLine" in merged
    assert good.stat().st_mode & 0o777 == 0o600
