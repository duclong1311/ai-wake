"""Configuration loader & validator for accounts.yaml and environment settings."""

from __future__ import annotations

import itertools
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from wake.adapters.base import AccountMode, ToolType

WEEKDAY_MAP: dict[str, int] = {
    "mon": 0,
    "tue": 1,
    "wed": 2,
    "thu": 3,
    "fri": 4,
    "sat": 5,
    "sun": 6,
}
VALID_TOOLS: set[str] = {"claude", "codex", "antigravity"}
VALID_MODES: set[str] = {"wake", "monitor_only"}
FORBIDDEN_SECRET_KEYS: set[str] = {
    "token",
    "access_token",
    "refresh_token",
    "api_key",
    "password",
    "secret",
    "auth_token",
}
ACCOUNT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}$")
TIME_RANGE_RE = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


class ConfigError(ValueError):
    """Raised when accounts.yaml or runtime settings are invalid."""


@dataclass(frozen=True, slots=True)
class WorkInterval:
    """A working time interval within a day, expressed in minutes from 00:00."""

    start_min: int
    end_min: int

    @property
    def duration_minutes(self) -> int:
        return self.end_min - self.start_min

    def format_hhmm(self) -> str:
        sh, sm = divmod(self.start_min, 60)
        eh, em = divmod(self.end_min, 60)
        return f"{sh:02d}:{sm:02d}-{eh:02d}:{em:02d}"


@dataclass(frozen=True, slots=True)
class UnderuseWarningConfig:
    """Thresholds for weekly under-utilization warnings."""

    enabled: bool = True
    warn_48h_remaining_percent: float = 40.0
    warn_24h_remaining_percent: float = 20.0
    pacing_gap_percent: float = 25.0


@dataclass(frozen=True, slots=True)
class AccountConfig:
    """Validated per-account configuration."""

    id: str
    tool: ToolType
    enabled: bool = True
    mode: AccountMode = "wake"
    home: Path | None = None
    os_user: str | None = None
    model_pool: str = "default"
    model: str | None = None
    burn_hours: float = 2.5
    days: tuple[int, ...] = (0, 1, 2, 3, 4)
    work: tuple[WorkInterval, ...] = ()
    weekly_floor_percent: float = 15.0
    catchup_minutes: int = 30
    underuse_warning: UnderuseWarningConfig = field(default_factory=UnderuseWarningConfig)
    track_other_pools: bool = True

    def tracks_pool(self, pool: str) -> bool:
        """Whether to store and show quota for `pool` (the configured pool always counts)."""
        return self.track_other_pools or pool == self.model_pool


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Top-level configuration parsed from accounts.yaml."""

    timezone_name: str
    timezone: ZoneInfo
    accounts: tuple[AccountConfig, ...]

    def get_account(self, account_id: str) -> AccountConfig:
        for acc in self.accounts:
            if acc.id == account_id:
                return acc
        raise ConfigError(f"Unknown account id: {account_id!r}")


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """Environment-driven runtime paths & secrets (kept outside accounts.yaml)."""

    config_path: Path
    state_dir: Path
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    dashboard_host: str = "127.0.0.1"
    dashboard_port: int = 8787

    @property
    def db_path(self) -> Path:
        return self.state_dir / "state.db"

    @property
    def locks_dir(self) -> Path:
        return self.state_dir / "locks"

    @property
    def claude_limits_dir(self) -> Path:
        return self.state_dir / "claude-limits"


def parse_work_intervals(raw_list: Any) -> tuple[WorkInterval, ...]:
    if not isinstance(raw_list, list) or not raw_list:
        raise ConfigError("'work' must be a non-empty list of 'HH:MM-HH:MM' strings")

    intervals: list[WorkInterval] = []
    for item in raw_list:
        if not isinstance(item, str):
            raise ConfigError(f"Invalid work interval {item!r}: expected 'HH:MM-HH:MM'")
        m = TIME_RANGE_RE.match(item.strip())
        if not m:
            raise ConfigError(f"Invalid work interval {item!r}: expected 'HH:MM-HH:MM'")
        sh, sm, eh, em = (int(x) for x in m.groups())
        if sh > 23 or sm > 59 or (eh == 24 and em > 0) or eh > 24 or em > 59:
            raise ConfigError(f"Out-of-range time in work interval {item!r}")
        start_min = sh * 60 + sm
        end_min = eh * 60 + em
        if start_min >= end_min:
            raise ConfigError(f"Work interval start must be before end: {item!r}")
        intervals.append(WorkInterval(start_min=start_min, end_min=end_min))

    intervals.sort(key=lambda iv: iv.start_min)
    for prev, curr in itertools.pairwise(intervals):
        if curr.start_min < prev.end_min:
            raise ConfigError(
                f"Overlapping work intervals: {prev.format_hhmm()} and {curr.format_hhmm()}"
            )
    return tuple(intervals)


def parse_days(raw_days: Any) -> tuple[int, ...]:
    if not isinstance(raw_days, list) or not raw_days:
        raise ConfigError("'days' must be a non-empty list of weekday names (mon..sun)")
    result: list[int] = []
    for d in raw_days:
        key = str(d).strip().lower()
        if key not in WEEKDAY_MAP:
            raise ConfigError(f"Invalid weekday {d!r}; expected one of {list(WEEKDAY_MAP)}")
        day_num = WEEKDAY_MAP[key]
        if day_num not in result:
            result.append(day_num)
    return tuple(sorted(result))


def _number(values: dict[str, Any], key: str, default: float, *, owner: str = "") -> float:
    raw = values.get(key, default)
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{owner}{key} must be a number, got {raw!r}") from exc


def parse_underuse_warning(
    raw: Any, base: UnderuseWarningConfig | None = None
) -> UnderuseWarningConfig:
    b = base or UnderuseWarningConfig()
    if raw is None:
        return b
    if not isinstance(raw, dict):
        raise ConfigError("'underuse_warning' must be a mapping")
    w48 = _number(raw, "warn_48h_remaining_percent", b.warn_48h_remaining_percent)
    w24 = _number(raw, "warn_24h_remaining_percent", b.warn_24h_remaining_percent)
    gap = _number(raw, "pacing_gap_percent", b.pacing_gap_percent)
    for name, val in (
        ("warn_48h_remaining_percent", w48),
        ("warn_24h_remaining_percent", w24),
        ("pacing_gap_percent", gap),
    ):
        if not (0.0 <= val <= 100.0):
            raise ConfigError(f"{name} must be between 0 and 100")
    return UnderuseWarningConfig(
        enabled=bool(raw.get("enabled", b.enabled)),
        warn_48h_remaining_percent=w48,
        warn_24h_remaining_percent=w24,
        pacing_gap_percent=gap,
    )


def _parse_track_other_pools(raw: Any) -> bool:
    if not isinstance(raw, bool):
        raise ConfigError(f"track_other_pools must be true or false, got {raw!r}")
    return raw


def _normalize_model_pool(tool: ToolType, raw_pool: Any) -> str:
    if tool == "antigravity":
        pool = str(raw_pool or "gemini").strip().lower()
        if pool in ("claude", "gpt", "3p"):
            return "3p"
        if pool == "gemini":
            return "gemini"
        raise ConfigError(f"Invalid antigravity model_pool {raw_pool!r}; use 'gemini' or '3p'")
    return str(raw_pool or "default").strip().lower()


def load_config(path: str | Path) -> AppConfig:
    cfg_path = Path(path).expanduser()
    if not cfg_path.is_file():
        raise ConfigError(f"Configuration file not found: {cfg_path}")

    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {cfg_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError("Top-level YAML must be a mapping")

    for k in raw:
        if str(k).lower() in FORBIDDEN_SECRET_KEYS:
            raise ConfigError(f"Secret key {k!r} is forbidden in accounts.yaml; use .env instead")

    tz_name = str(raw.get("timezone", "Asia/Ho_Chi_Minh")).strip()
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Invalid IANA timezone: {tz_name!r}") from exc

    defaults = raw.get("defaults") or {}
    if not isinstance(defaults, dict):
        raise ConfigError("'defaults' must be a mapping")

    default_mode = str(defaults.get("mode", "wake")).strip().lower()
    if default_mode not in VALID_MODES:
        raise ConfigError(f"Invalid defaults.mode: {default_mode!r}")

    default_days = parse_days(defaults.get("days", ["mon", "tue", "wed", "thu", "fri"]))
    default_work = parse_work_intervals(
        defaults.get("work", ["09:00-12:00", "13:30-18:00"])
    )
    default_floor = _number(defaults, "weekly_floor_percent", 15.0)
    if not (0.0 <= default_floor <= 100.0):
        raise ConfigError("weekly_floor_percent must be between 0 and 100")

    default_catchup = int(_number(defaults, "catchup_minutes", 30))
    if default_catchup < 1:
        raise ConfigError("catchup_minutes must be >= 1")

    default_underuse = parse_underuse_warning(defaults.get("underuse_warning"))

    default_track_other = _parse_track_other_pools(defaults.get("track_other_pools", True))

    raw_accounts = raw.get("accounts")
    if not isinstance(raw_accounts, list) or not raw_accounts:
        raise ConfigError("'accounts' must be a non-empty list")

    seen_ids: set[str] = set()
    accounts: list[AccountConfig] = []

    for idx, item in enumerate(raw_accounts):
        if not isinstance(item, dict):
            raise ConfigError(f"accounts[{idx}] must be a mapping")

        secret_hits = FORBIDDEN_SECRET_KEYS.intersection(str(k).lower() for k in item)
        if secret_hits:
            raise ConfigError(
                f"accounts[{idx}] contains forbidden secret field(s) {sorted(secret_hits)}; "
                "authenticate via official CLI inside the profile directory instead."
            )

        acc_id = str(item.get("id", "")).strip()
        if not ACCOUNT_ID_RE.match(acc_id):
            raise ConfigError(
                f"Invalid account id {acc_id!r}; use 1-64 chars of letters, digits, '_', '.', '-'"
            )
        if acc_id in seen_ids:
            raise ConfigError(f"Duplicate account id: {acc_id!r}")
        seen_ids.add(acc_id)

        tool_raw = str(item.get("tool", "")).strip().lower()
        if tool_raw not in VALID_TOOLS:
            raise ConfigError(f"Account {acc_id!r} has invalid tool {tool_raw!r}")
        tool: ToolType = tool_raw  # type: ignore[assignment]

        mode_raw = str(item.get("mode", default_mode)).strip().lower()
        if mode_raw not in VALID_MODES:
            raise ConfigError(f"Account {acc_id!r} has invalid mode {mode_raw!r}")
        mode: AccountMode = mode_raw  # type: ignore[assignment]

        enabled = bool(item.get("enabled", True))
        home_raw = item.get("home")
        home = Path(str(home_raw)).expanduser() if home_raw else None
        os_user = str(item["os_user"]).strip() if item.get("os_user") else None

        if home is None and not (tool == "antigravity" and os_user):
            raise ConfigError(
                f"Account {acc_id!r} must specify 'home' (or 'os_user' for antigravity)"
            )

        owner = f"Account {acc_id!r}: "
        burn_hours = _number(item, "burn_hours", 2.5, owner=owner)
        if burn_hours <= 0:
            raise ConfigError(f"Account {acc_id!r}: burn_hours must be > 0")

        days = parse_days(item["days"]) if "days" in item else default_days
        work = parse_work_intervals(item["work"]) if "work" in item else default_work
        floor = _number(item, "weekly_floor_percent", default_floor, owner=owner)
        if not (0.0 <= floor <= 100.0):
            raise ConfigError(f"Account {acc_id!r}: weekly_floor_percent must be 0..100")

        catchup = int(_number(item, "catchup_minutes", default_catchup, owner=owner))
        if catchup < 1:
            raise ConfigError(f"Account {acc_id!r}: catchup_minutes must be >= 1")

        underuse = parse_underuse_warning(item.get("underuse_warning"), base=default_underuse)
        track_other = _parse_track_other_pools(item.get("track_other_pools", default_track_other))
        model_pool = _normalize_model_pool(tool, item.get("model_pool"))
        model = str(item["model"]).strip() if item.get("model") else None

        accounts.append(
            AccountConfig(
                id=acc_id,
                tool=tool,
                enabled=enabled,
                mode=mode,
                home=home,
                os_user=os_user,
                model_pool=model_pool,
                model=model,
                burn_hours=burn_hours,
                days=days,
                work=work,
                weekly_floor_percent=floor,
                catchup_minutes=catchup,
                underuse_warning=underuse,
                track_other_pools=track_other,
            )
        )

    return AppConfig(timezone_name=tz_name, timezone=tz, accounts=tuple(accounts))


def _load_dotenv_file(dotenv_path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not dotenv_path.is_file():
        return values
    for line in dotenv_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = stripped.split("=", 1)
        key = k.strip()
        val = v.strip().strip("'").strip('"')
        if key:
            values[key] = val
    return values


def load_runtime_settings(
    config_override: str | Path | None = None,
    env_file: str | Path | None = None,
) -> RuntimeSettings:
    file_env: dict[str, str] = {}
    candidates = (
        [Path(env_file).expanduser()]
        if env_file
        else [Path.cwd() / ".env", Path("~/.config/ai-wake/.env").expanduser()]
    )
    for cand in candidates:
        if cand.is_file():
            file_env = _load_dotenv_file(cand)
            break

    def get_var(name: str, default: str | None = None) -> str | None:
        val = os.environ.get(name)
        if val is not None and val != "":
            return val
        fval = file_env.get(name)
        if fval is not None and fval != "":
            return fval
        return default

    cfg_str = (
        str(config_override)
        if config_override
        else get_var("AI_WAKE_CONFIG", "~/.config/ai-wake/accounts.yaml")
    )
    assert cfg_str is not None
    state_str = get_var("AI_WAKE_STATE_DIR", "~/.local/share/ai-wake")
    assert state_str is not None

    host = get_var("AI_WAKE_DASHBOARD_HOST", "127.0.0.1") or "127.0.0.1"
    port_raw = get_var("AI_WAKE_DASHBOARD_PORT", "8787") or "8787"
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise ConfigError(f"Invalid AI_WAKE_DASHBOARD_PORT: {port_raw!r}") from exc

    return RuntimeSettings(
        config_path=Path(cfg_str).expanduser(),
        state_dir=Path(state_str).expanduser(),
        telegram_bot_token=get_var("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=get_var("TELEGRAM_CHAT_ID"),
        dashboard_host=host,
        dashboard_port=port,
    )
