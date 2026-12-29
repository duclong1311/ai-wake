"""Telegram Bot (primary) and desktop (`notify-send`) alert sinks."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Sequence

import httpx

from wake.config import RuntimeSettings
from wake.engine import AlertEvent, AlertKind, AlertSink

KIND_ICONS: dict[AlertKind, str] = {
    "auth_expired": "🔴",
    "ping_failed": "🔴",
    "weekly_floor_reached": "🟡",
    "auth_expiring_soon": "🟡",
    "weekly_underuse": "🔵",
    "window_opened": "🟢",
}


def format_alert_text(event: AlertEvent) -> str:
    icon = KIND_ICONS.get(event.kind, "🔔")
    return f"{icon} {event.title}\n{event.message}"


class TelegramNotifier:
    """Sends alert notifications via Telegram Bot HTTP API (`sendMessage`)."""

    def __init__(
        self,
        *,
        bot_token: str,
        chat_id: str,
        api_base: str = "https://api.telegram.org",
        timeout_sec: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        if not bot_token or not chat_id:
            raise ValueError("TelegramNotifier requires non-empty bot_token and chat_id")
        self._bot_token = bot_token
        self.chat_id = chat_id
        self.api_base = api_base.rstrip("/")
        self.timeout_sec = timeout_sec
        self._transport = transport

    def send(self, event: AlertEvent) -> bool:
        return self.send_result(event)

    def send_result(self, event: AlertEvent) -> bool:
        url = f"{self.api_base}/bot{self._bot_token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": format_alert_text(event),
            "disable_web_page_preview": True,
        }
        try:
            with httpx.Client(timeout=self.timeout_sec, transport=self._transport) as client:
                resp = client.post(url, json=payload)
                if resp.status_code >= 400:
                    safe_body = resp.text[:160].replace(self._bot_token, "<REDACTED>")
                    print(
                        f"[ai-wake telegram] HTTP {resp.status_code}: {safe_body}",
                        file=sys.stderr,
                    )
                    return False
                return True
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # Never leak bot token in URL error strings
            safe_err = str(exc).replace(self._bot_token, "<REDACTED>")
            print(f"[ai-wake telegram] send failed: {safe_err}", file=sys.stderr)
            return False


class DesktopNotifier:
    """Optional Linux desktop notification fallback via `notify-send`."""

    def is_available(self) -> bool:
        if shutil.which("notify-send") is None:
            return False
        return any(
            os.environ.get(var)
            for var in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")
        )

    def send(self, event: AlertEvent) -> None:
        # A retry is for Telegram: this alert was already shown here the first time
        if event.is_retry or not self.is_available():
            return
        urgency = "critical" if event.kind in ("auth_expired", "ping_failed") else "normal"
        try:
            subprocess.run(
                ["notify-send", "-u", urgency, f"ai-wake: {event.title}", event.message],
                check=False,
                timeout=5.0,
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError):
            return


class CompositeNotifier:
    """Dispatches an AlertEvent to one or more underlying sinks."""

    def __init__(self, sinks: Sequence[AlertSink]) -> None:
        self.sinks = list(sinks)

    def send(self, event: AlertEvent) -> bool:
        results = [sink.send(event) for sink in self.sinks]
        return False not in results


def build_notifier(settings: RuntimeSettings, *, include_desktop: bool = True) -> AlertSink:
    """Construct configured notifier (Telegram primary, desktop optional)."""
    sinks: list[AlertSink] = []
    if settings.telegram_bot_token and settings.telegram_chat_id:
        sinks.append(
            TelegramNotifier(
                bot_token=settings.telegram_bot_token,
                chat_id=settings.telegram_chat_id,
            )
        )
    if include_desktop:
        desktop = DesktopNotifier()
        if desktop.is_available():
            sinks.append(desktop)
    return CompositeNotifier(sinks)
