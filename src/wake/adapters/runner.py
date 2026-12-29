"""Safe subprocess execution helpers and error classification for official vendor CLIs."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

RATE_LIMIT_KEYWORDS: tuple[str, ...] = (
    "rate limit",
    "rate_limit",
    "ratelimit",
    "usage limit",
    "quota exceeded",
    "quota exhausted",
    "limit reached",
    "hit your",  # Claude: "You've hit your session limit", "You've hit your limit", ...
    "too many requests",
    "http 429",
    "status 429",
    "out of quota",
    "quota reached",
    "resource_exhausted",
    "code 429",
)

NETWORK_ERROR_KEYWORDS: tuple[str, ...] = (
    "timed out",
    "timeout",
    "connection reset",
    "connection refused",
    "network is unreachable",
    "temporary failure in name resolution",
    "name or service not known",
    "econnreset",
    "econnrefused",
    "enotfound",
    "etimedout",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "dial tcp",
)


@dataclass(slots=True)
class CmdOutput:
    """Captured result of running an official CLI subprocess."""

    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    binary_missing: bool = False

    @property
    def combined_text(self) -> str:
        parts = [p.strip() for p in (self.stdout, self.stderr) if p and p.strip()]
        return "\n".join(parts)


def build_clean_env(
    *,
    unset_vars: tuple[str, ...] = (),
    overrides: dict[str, str] | None = None,
) -> dict[str, str]:
    """Copy current environment, strip conflicting API-key variables, and apply overrides."""
    env = os.environ.copy()
    for key in unset_vars:
        env.pop(key, None)
    if overrides:
        env.update(overrides)
    return env


def run_cli(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout_sec: float = 120.0,
    stdin_text: str | None = None,
    cwd: str | Path | None = None,
) -> CmdOutput:
    """Run a CLI command safely without shell interpolation."""
    if not cmd:
        raise ValueError("cmd must not be empty")

    binary = cmd[0]
    if "/" not in binary and shutil.which(binary, path=(env or os.environ).get("PATH")) is None:
        return CmdOutput(
            exit_code=127,
            stdout="",
            stderr=f"binary_not_found:{binary}",
            duration_ms=0,
            binary_missing=True,
        )

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env,
            cwd=str(cwd) if cwd else None,
            timeout=timeout_sec,
            check=False,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return CmdOutput(
            exit_code=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            duration_ms=elapsed_ms,
        )
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return CmdOutput(
            exit_code=124,
            stdout=out,
            stderr=err or f"timeout_after_{int(timeout_sec)}s",
            duration_ms=elapsed_ms,
            timed_out=True,
        )
    except FileNotFoundError:
        return CmdOutput(
            exit_code=127,
            stdout="",
            stderr=f"binary_not_found:{binary}",
            duration_ms=0,
            binary_missing=True,
        )


def classify_failure(out: CmdOutput) -> tuple[bool, bool, str]:
    """Return (is_rate_limited, is_network_error, concise_error_summary)."""
    if out.binary_missing:
        return False, False, out.stderr or "binary_not_found"
    if out.timed_out:
        return False, True, f"timeout ({out.duration_ms}ms)"

    haystack = out.combined_text.lower()
    is_rate = any(kw in haystack for kw in RATE_LIMIT_KEYWORDS)
    if is_rate:
        return True, False, _summarize_error(out.combined_text, fallback="rate_limited")

    is_net = any(kw in haystack for kw in NETWORK_ERROR_KEYWORDS)
    summary = _summarize_error(out.combined_text, fallback=f"exit_{out.exit_code}")
    return False, is_net, summary


def failed_before_answering(out: CmdOutput) -> bool:
    """True if a failed command never got to its answer, e.g. a login check while offline."""
    is_rate, is_net, _ = classify_failure(out)
    return out.binary_missing or is_rate or is_net


def _summarize_error(text: str, *, fallback: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return fallback
    last = lines[-1]
    return last[:180] if len(last) > 180 else last


def parse_timestamp(raw: object) -> datetime | None:
    """Parse ISO-8601 string or Unix epoch seconds/milliseconds into UTC datetime."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts <= 0:
            return None
        # Heuristic: values > 1e11 are epoch milliseconds
        if ts > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=UTC)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if s.isdigit():
            return parse_timestamp(int(s))
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    return None
