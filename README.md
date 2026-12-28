# ai-wake

[![CI](https://github.com/duclong1311/ai-wake/actions/workflows/ci.yml/badge.svg)](https://github.com/duclong1311/ai-wake/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Agents](https://img.shields.io/badge/agents-Claude%20Code%20%7C%20Codex%20%7C%20Antigravity-6B46C1)](#supported-agents--isolation)
[![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20macOS*-informational)](#platform-support)
[![Security Policy](https://img.shields.io/badge/security-official%20CLIs%20only-2EA44F)](SECURITY.md)

Open-source multi-account **5-hour quota wake-up scheduler**, **Telegram quota alert bot**, and **unified 5h / weekly usage dashboard** for **Claude Code (`claude`)**, **Codex (`codex`)**, and **Antigravity CLI (`agy`)**.

---

## Why `ai-wake`?

Subscription coding agents with a rolling **5-hour quota window** start their 5-hour countdown on your **first prompt**. Starting your window at `09:00` when you sit down to work often leaves you rate-limited mid-morning and mid-afternoon—whereas sending a 1-token wake ping at an optimal early time (e.g. `06:30`) aligns resets right when your active session exhausts a window, unlocking **+1 to +2 extra working hours per day** without increasing weekly spend.

At the same time, **weekly quota is the real ceiling**—waking blindly every 5 hours will burn through your weekly allowance in 2 days. `ai-wake` solves both sides:

- **Simulation-Based Wake Optimizer:** Simulates every candidate start time in 5-minute steps (`04:00` → work start) against your actual `work` intervals and `burn_hours` to maximize active unblocked minutes (and sends **zero pings** when waking gives no benefit).
- **Weekly Quota Guard & Under-Use Warnings:**
  - Automatically pauses wake-ups when weekly remaining quota drops below `weekly_floor_percent` (default `15%`).
  - Sends **Telegram Bot** warnings when you have large unused weekly quota remaining `48h` / `24h` before weekly reset so you can put spare capacity to work before it expires.
  - Supports `mode: monitor_only` for plans without a 5h window (e.g., Codex Pro, Claude Ultra, Antigravity AI Plus) so all accounts still appear on one dashboard.
- **Unified Multi-Account Dashboard (`wake status` & `wake serve`):** Track 5h reset countdowns and weekly usage bars across all your personal & work accounts (including separate `gemini` and `3p` model pools for Antigravity).

---

## Security & Terms Boundaries

See [SECURITY.md](SECURITY.md) for full details:

- **Official CLIs only** — invokes unmodified `claude`, `codex`, and `agy` binaries locally.
- **Zero token copying** — never reads, extracts, or forwards OAuth tokens or keychains; `accounts.yaml` rejects any secret-like fields (`api_key`, `token`, `password`).
- **API-key safety** — strips `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, and `CODEX_API_KEY` on wake pings so subscription windows open cleanly instead of billing pay-as-you-go API keys.
- **Per-account concurrency locks** — non-blocking `filelock` per account prevents overlapping token refreshes.

---

## Supported Agents & Isolation

| Agent | Plans Benefiting from 5h Wake | Profile Isolation | Auth & Quota Mechanism |
| --- | --- | --- | --- |
| **Claude Code** (`claude`) | Pro, Max, Team *(Ultra: `monitor_only`)* | `CLAUDE_CONFIG_DIR` per account | `claude auth status` + passive `statusLine` JSON hook |
| **Codex** (`codex`) | Plus, Business Standard *(Pro: `monitor_only`)* | `CODEX_HOME` per account | `codex exec` + `codex app-server` (`account/rateLimits/read`) |
| **Antigravity** (`agy`) | Google AI Pro, AI Ultra, Team *(Free/Plus: `monitor_only`)* | Isolated `HOME` + `--no-server` *(or optional `os_user`)* | `agy login --status` + zero-token `agy usage --json` (`gemini` & `3p` pools) |

---

## Quickstart

```bash
git clone https://github.com/duclong1311/ai-wake.git
cd ai-wake

python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# Preview simulated optimal wake-up times for your schedule
wake plan -c accounts.example.yaml

# Check current quota status table
wake status -c accounts.example.yaml
```

### Configuration (`accounts.yaml`)

Copy [`accounts.example.yaml`](accounts.example.yaml) to `~/.config/ai-wake/accounts.yaml` and sign in once per profile using the vendor's official CLI:

```bash
# Claude Code profile sign-in
CLAUDE_CONFIG_DIR=~/.wake/claude/personal claude auth login --claudeai

# Antigravity profile sign-in (works over headless SSH via --no-browser)
HOME=~/.wake/agy/personal agy login --no-browser

# Codex profile sign-in
CODEX_HOME=~/.wake/codex/work codex login
```

---

## Platform Support

- **Tier 1 (Officially supported & tested):** **Linux / Ubuntu** via `systemd` user timer (`scripts/systemd/`). Since Linux `systemd` timers do not wake a sleeping laptop, running on an always-on lightweight Ubuntu VPS (paired with **Tailscale** or SSH tunneling for private dashboard access) or a home mini-PC/Raspberry Pi is recommended.
- **Tier 2 (Cross-platform Python core / community templates):** **macOS** (`scripts/launchd/` + `pmset`) and **Windows** (Task Scheduler *Wake to run*). Pull requests for native OS service installers are welcome.

---

## Development

```bash
ruff check src tests
pytest -v -W error --cov=wake
```

## License

[MIT](LICENSE) © LongTD
