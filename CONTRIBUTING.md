# Contributing to `ai-wake`

Thank you for your interest in contributing! `ai-wake` aims to stay lightweight, auditable, and strictly respectful of official vendor CLIs and user credentials.

## Core Design Principles

Before opening a pull request, please ensure your change preserves these invariants (see [SECURITY.md](SECURITY.md)):
1. **Official CLIs only:** Never call undocumented private vendor HTTP APIs directly or extract/copy user OAuth tokens.
2. **Zero secrets in `accounts.yaml`:** Any API tokens (like notification webhooks or bot tokens) belong in environment variables / `.env`, and must be redacted from error logs.
3. **Defensive CLI parsing:** Vendor CLIs evolve rapidly. Quota and auth parsers should degrade gracefully (falling back to estimated windows) rather than crashing `wake tick`.

## Local Development Setup

```bash
git clone https://github.com/duclong1311/ai-wake.git
cd ai-wake

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Lint & run strict test suite (warnings treated as errors)
ruff check src tests
pytest -v -W error --cov=wake --cov-report=term-missing
```

## High-Impact Areas for Community PRs

- **macOS Native Installer (`launchd` + `pmset`):** Adding a `wake install-launchd` command tested on macOS 14+ that pairs `~/Library/LaunchAgents/com.aiwake.tick.plist` with `pmset repeat wakeorpoweron` aligned to `wake plan`.
- **Windows Task Scheduler Helper:** Tested PowerShell helper registering a 1-minute Task Scheduler job with *Wake the computer to run this task* enabled.
- **Additional Official CLI Adapters:** Implementing the `WakeAdapter` protocol in `src/wake/adapters/base.py` (`check_auth`, `read_limits`, `send_ping`) for new subscription coding agents with rolling quota windows.
- **Notification Sinks:** Implementing `AlertSink` (`DiscordWebhookNotifier`, `SlackWebhookNotifier`, `NtfyNotifier`) alongside `TelegramNotifier`.
