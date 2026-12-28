"""Unit tests for Telegram Bot notifier and token redaction on error."""

from __future__ import annotations

import json

import httpx
import pytest

from wake.engine import AlertEvent
from wake.notifier import CompositeNotifier, TelegramNotifier


def test_telegram_notifier_posts_message() -> None:
    received: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        received["url"] = str(request.url)
        received["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"ok": True})

    notifier = TelegramNotifier(
        bot_token="999999:SECRET_TOKEN_XYZ",
        chat_id="-100123456",
        transport=httpx.MockTransport(handler),
    )
    event = AlertEvent(
        kind="weekly_underuse",
        account_id="agy-1",
        title="[Dư quota tuần - 24h] agy-1",
        message="Mới dùng 35%, còn 18h nữa reset.",
    )
    CompositeNotifier([notifier]).send(event)

    assert received["url"] == "https://api.telegram.org/bot999999:SECRET_TOKEN_XYZ/sendMessage"
    body = received["body"]
    assert isinstance(body, dict)
    assert body["chat_id"] == "-100123456"
    assert "🔵 [Dư quota tuần - 24h] agy-1" in body["text"]


def test_telegram_notifier_redacts_token_on_error(capsys: pytest.CaptureFixture[str]) -> None:
    secret = "888888:SUPER_SECRET_BOT_TOKEN"

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"Failed connecting to {request.url}", request=request)

    notifier = TelegramNotifier(
        bot_token=secret,
        chat_id="12345",
        transport=httpx.MockTransport(failing_handler),
    )
    ok = notifier.send_result(
        AlertEvent(
            kind="auth_expired",
            account_id="claude-1",
            title="Auth Expired",
            message="Please sign in again.",
        )
    )
    assert ok is False
    err_output = capsys.readouterr().err
    assert secret not in err_output
    assert "<REDACTED>" in err_output
