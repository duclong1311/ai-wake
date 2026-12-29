"""SQLite WAL state persistence and cross-platform per-account file locking."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from filelock import FileLock, Timeout

from wake.adapters.base import LimitSnapshot, QuotaSource

SlotStatus = Literal["pending", "sent", "skipped", "failed"]


class AccountLockBusyError(RuntimeError):
    """Raised when another wake process already holds the lock for an account."""


@dataclass(slots=True)
class WindowRecord:
    account_id: str
    model_pool: str
    opened_at: datetime | None
    resets_at: datetime | None
    used_percent: float
    weekly_used_percent: float | None
    weekly_resets_at: datetime | None
    source: QuotaSource
    updated_at: datetime

    def weekly_used_at(self, now: datetime) -> float | None:
        """Weekly usage at `now`: nothing is used yet once the stored week is over."""
        if self.weekly_resets_at is not None and self.weekly_resets_at <= now:
            return None if self.weekly_used_percent is None else 0.0
        return self.weekly_used_percent


@dataclass(slots=True)
class SlotRecord:
    id: int
    account_id: str
    work_date: str
    planned_at: datetime
    status: SlotStatus
    reason: str | None
    retry_count: int
    next_retry_at: datetime | None
    updated_at: datetime


@dataclass(slots=True)
class RunRecord:
    id: int
    account_id: str
    slot_id: int | None
    started_at: datetime
    duration_ms: int
    exit_code: int
    tokens_used: int
    error_summary: str | None


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS windows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    model_pool TEXT NOT NULL DEFAULT 'default',
    opened_at TEXT,
    resets_at TEXT,
    used_percent REAL NOT NULL DEFAULT 0.0,
    weekly_used_percent REAL,
    weekly_resets_at TEXT,
    source TEXT NOT NULL DEFAULT 'cli',
    updated_at TEXT NOT NULL,
    UNIQUE(account_id, model_pool)
);

CREATE TABLE IF NOT EXISTS slots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    work_date TEXT NOT NULL,
    planned_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    reason TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    next_retry_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_slots_account_date ON slots(account_id, work_date);
CREATE INDEX IF NOT EXISTS idx_slots_status_planned ON slots(status, planned_at);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    slot_id INTEGER REFERENCES slots(id),
    started_at TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    exit_code INTEGER NOT NULL,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    error_summary TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_account_started ON runs(account_id, started_at DESC);

CREATE TABLE IF NOT EXISTS alert_log (
    alert_key TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    sent_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS unsent_alerts (
    alert_key TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    account_id TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def _to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _from_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    dt = datetime.fromisoformat(val)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class StateDB:
    """Thread/process-safe SQLite WAL state store."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def upsert_window(
        self,
        *,
        account_id: str,
        model_pool: str = "default",
        opened_at: datetime | None = None,
        resets_at: datetime | None = None,
        used_percent: float = 0.0,
        weekly_used_percent: float | None = None,
        weekly_resets_at: datetime | None = None,
        source: QuotaSource = "cli",
        now: datetime | None = None,
    ) -> None:
        ts = _to_iso(now or datetime.now(UTC))
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO windows (
                    account_id, model_pool, opened_at, resets_at,
                    used_percent, weekly_used_percent, weekly_resets_at,
                    source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, model_pool) DO UPDATE SET
                    opened_at = excluded.opened_at,
                    resets_at = excluded.resets_at,
                    used_percent = excluded.used_percent,
                    weekly_used_percent = COALESCE(excluded.weekly_used_percent, windows.weekly_used_percent),
                    weekly_resets_at = COALESCE(excluded.weekly_resets_at, windows.weekly_resets_at),
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                (
                    account_id,
                    model_pool,
                    _to_iso(opened_at),
                    _to_iso(resets_at),
                    float(used_percent),
                    float(weekly_used_percent) if weekly_used_percent is not None else None,
                    _to_iso(weekly_resets_at),
                    source,
                    ts,
                ),
            )

    def save_limit_snapshot(self, snap: LimitSnapshot, now: datetime | None = None) -> None:
        ts = now or snap.fetched_at or datetime.now(UTC)
        fh = snap.five_hour
        wk = snap.weekly
        self.upsert_window(
            account_id=snap.account_id,
            model_pool=snap.model_pool,
            opened_at=fh.opened_at if fh else None,
            resets_at=fh.resets_at if fh else None,
            used_percent=fh.used_percent if fh else 0.0,
            weekly_used_percent=wk.used_percent if wk else None,
            weekly_resets_at=wk.resets_at if wk else None,
            source=fh.source if fh else (wk.source if wk else "cli"),
            now=ts,
        )

    def get_window(self, account_id: str, model_pool: str = "default") -> WindowRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM windows WHERE account_id = ? AND model_pool = ?",
                (account_id, model_pool),
            ).fetchone()
        return self._row_to_window(row) if row else None

    def list_windows(self) -> list[WindowRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM windows ORDER BY account_id, model_pool"
            ).fetchall()
        return [self._row_to_window(r) for r in rows]

    @staticmethod
    def _row_to_window(row: sqlite3.Row) -> WindowRecord:
        updated = _from_iso(row["updated_at"])
        assert updated is not None
        return WindowRecord(
            account_id=row["account_id"],
            model_pool=row["model_pool"],
            opened_at=_from_iso(row["opened_at"]),
            resets_at=_from_iso(row["resets_at"]),
            used_percent=float(row["used_percent"]),
            weekly_used_percent=(
                float(row["weekly_used_percent"])
                if row["weekly_used_percent"] is not None
                else None
            ),
            weekly_resets_at=_from_iso(row["weekly_resets_at"]),
            source=row["source"],
            updated_at=updated,
        )

    def get_slots_for_date(self, account_id: str, work_date: str) -> list[SlotRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM slots WHERE account_id = ? AND work_date = ? ORDER BY planned_at",
                (account_id, work_date),
            ).fetchall()
        return [self._row_to_slot(r) for r in rows]

    def get_slot(self, slot_id: int) -> SlotRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM slots WHERE id = ?", (slot_id,)).fetchone()
        return self._row_to_slot(row) if row else None

    def replace_pending_slots(
        self,
        *,
        account_id: str,
        work_date: str,
        planned_times: list[datetime],
        now: datetime | None = None,
    ) -> list[SlotRecord]:
        ts = _to_iso(now or datetime.now(UTC))
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM slots WHERE account_id = ? AND work_date = ? AND status = 'pending'",
                (account_id, work_date),
            )
            for dt in planned_times:
                conn.execute(
                    """
                    INSERT INTO slots (account_id, work_date, planned_at, status, updated_at)
                    VALUES (?, ?, ?, 'pending', ?)
                    """,
                    (account_id, work_date, _to_iso(dt), ts),
                )
        return self.get_slots_for_date(account_id, work_date)

    def get_due_slots(self, now: datetime) -> list[SlotRecord]:
        now_iso = _to_iso(now)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM slots
                WHERE status = 'pending'
                  AND COALESCE(next_retry_at, planned_at) <= ?
                ORDER BY COALESCE(next_retry_at, planned_at) ASC
                """,
                (now_iso,),
            ).fetchall()
        return [self._row_to_slot(r) for r in rows]

    def update_slot(
        self,
        slot_id: int,
        *,
        status: SlotStatus | None = None,
        planned_at: datetime | None = None,
        reason: str | None = None,
        retry_count: int | None = None,
        next_retry_at: datetime | None = None,
        clear_next_retry: bool = False,
        now: datetime | None = None,
    ) -> None:
        ts = _to_iso(now or datetime.now(UTC))
        fields: list[str] = ["updated_at = ?"]
        params: list[object] = [ts]

        if status is not None:
            fields.append("status = ?")
            params.append(status)
        if planned_at is not None:
            fields.append("planned_at = ?")
            params.append(_to_iso(planned_at))
        if reason is not None:
            fields.append("reason = ?")
            params.append(reason)
        if retry_count is not None:
            fields.append("retry_count = ?")
            params.append(retry_count)
        if clear_next_retry:
            fields.append("next_retry_at = NULL")
        elif next_retry_at is not None:
            fields.append("next_retry_at = ?")
            params.append(_to_iso(next_retry_at))

        params.append(slot_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE slots SET {', '.join(fields)} WHERE id = ?", params)

    @staticmethod
    def _row_to_slot(row: sqlite3.Row) -> SlotRecord:
        planned = _from_iso(row["planned_at"])
        updated = _from_iso(row["updated_at"])
        assert planned is not None and updated is not None
        return SlotRecord(
            id=int(row["id"]),
            account_id=row["account_id"],
            work_date=row["work_date"],
            planned_at=planned,
            status=row["status"],
            reason=row["reason"],
            retry_count=int(row["retry_count"]),
            next_retry_at=_from_iso(row["next_retry_at"]),
            updated_at=updated,
        )

    def record_run(
        self,
        *,
        account_id: str,
        slot_id: int | None,
        started_at: datetime,
        duration_ms: int,
        exit_code: int,
        tokens_used: int = 0,
        error_summary: str | None = None,
    ) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO runs (
                    account_id, slot_id, started_at, duration_ms,
                    exit_code, tokens_used, error_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    slot_id,
                    _to_iso(started_at),
                    int(duration_ms),
                    int(exit_code),
                    int(tokens_used),
                    error_summary,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_recent_runs(self, limit: int = 50, account_id: str | None = None) -> list[RunRecord]:
        with self._connect() as conn:
            if account_id:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE account_id = ? ORDER BY started_at DESC LIMIT ?",
                    (account_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        result: list[RunRecord] = []
        for r in rows:
            started = _from_iso(r["started_at"])
            assert started is not None
            result.append(
                RunRecord(
                    id=int(r["id"]),
                    account_id=r["account_id"],
                    slot_id=int(r["slot_id"]) if r["slot_id"] is not None else None,
                    started_at=started,
                    duration_ms=int(r["duration_ms"]),
                    exit_code=int(r["exit_code"]),
                    tokens_used=int(r["tokens_used"]),
                    error_summary=r["error_summary"],
                )
            )
        return result

    def should_send_alert(self, alert_key: str, account_id: str, now: datetime | None = None) -> bool:
        """Return True and record alert_key if not yet sent; False if already recorded."""
        ts = _to_iso(now or datetime.now(UTC))
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO alert_log (alert_key, account_id, sent_at) VALUES (?, ?, ?)",
                (alert_key, account_id, ts),
            )
            return cur.rowcount == 1

    def save_unsent_alert(
        self,
        alert_key: str,
        *,
        kind: str,
        account_id: str,
        title: str,
        message: str,
        now: datetime,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO unsent_alerts (
                    alert_key, kind, account_id, title, message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (alert_key, kind, account_id, title, message, _to_iso(now)),
            )

    def list_unsent_alerts(self, *, since: datetime) -> list[tuple[str, dict[str, str]]]:
        """Return (alert_key, event fields), oldest first, and forget those from before `since`."""
        with self._connect() as conn:
            conn.execute("DELETE FROM unsent_alerts WHERE created_at < ?", (_to_iso(since),))
            rows = conn.execute(
                "SELECT * FROM unsent_alerts ORDER BY created_at, rowid"
            ).fetchall()
        fields = ("kind", "account_id", "title", "message")
        return [(r["alert_key"], {name: r[name] for name in fields}) for r in rows]

    def delete_unsent_alert(self, alert_key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM unsent_alerts WHERE alert_key = ?", (alert_key,))


@contextmanager
def acquire_account_lock(locks_dir: str | Path, account_id: str) -> Iterator[None]:
    """Non-blocking cross-platform advisory file lock per account."""
    base = Path(locks_dir).expanduser()
    base.mkdir(parents=True, exist_ok=True)
    lock_file = base / f"{account_id}.lock"
    lock = FileLock(str(lock_file))
    try:
        lock.acquire(timeout=0)
    except Timeout as exc:
        raise AccountLockBusyError(f"Account {account_id!r} is currently locked") from exc
    try:
        yield
    finally:
        lock.release()
