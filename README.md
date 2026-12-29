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

Subscription coding agents with a rolling **5-hour quota window** start their 5-hour countdown on your **first prompt**. Opening your first window at `09:00` when you sit down to work often leaves you rate-limited mid-morning and mid-afternoon—whereas sending a short wake ping at an optimal early time (e.g., `06:30`) aligns resets right when your active coding session exhausts a window, unlocking **+1 to +2 extra working hours per day** for a small token cost (see [What a wake ping costs](#what-a-wake-ping-costs)).

At the same time, **weekly quota is the real ceiling**—waking blindly every 5 hours burns through your weekly allowance in 1–2 days. `ai-wake` solves both sides:

| Continuous hours to exhaust one 5h window (`burn_hours`) | Without `ai-wake` *(09:00–12:00, 13:30–18:00)* | Optimal simulated wake schedule (`wake plan`) | Gained active hours |
| --- | --- | --- | --- |
| **2.0 h** | 4.0 h | **6.0 h** (`06:00, 11:00, 16:00`) | **+2.0 h / day** |
| **2.5 h** | 5.0 h | **6.5 h** (`06:30, 11:30, 16:30`) | **+1.5 h / day** |
| **3.0 h** | 6.0 h | **7.0 h** (`07:00, 12:00, 17:00`) | **+1.0 h / day** |
| **3.5 h** | 7.0 h | **7.5 h** (`07:00, 12:00, 17:00`) | **+0.5 h / day** |
| **4.0 h** | 7.5 h | **7.5 h** *(0 pings — automatically sends nothing)* | Optimal as-is |

### What a wake ping costs

The prompt is only `Reply only: OK`, but coding CLIs send their own instructions and tool definitions along with every prompt, and those count as input tokens. With `agy`'s default agent that means about 15 KB of system instructions plus about 33 KB of definitions for 15 tools.

To avoid this, `ai-wake` pings Antigravity with a small [custom agent](https://antigravity.google/docs/subagents.md) that has neither. Measured with `agy` 1.6.4 on the `gemini` pool (2026-12-29, one ping each):

| Agent used for the ping | Input | Output | Total tokens |
| --- | --- | --- | --- |
| `agy` default | 11,611 | 11 | 11,622 |
| `wake-ping` (used by `ai-wake`) | 404 | 2 | **406** |

At 3 pings a day, 5 days a week, that is roughly 6,000 tokens per account instead of 174,000. Token counts vary with the model and CLI version, and Claude Code and Codex have not been measured.

`ai-wake` writes the agent to `.gemini/config/agents/wake-ping.md` inside each Antigravity `home` profile. Your normal `agy` sessions do not use it. If `agy` rejects the agent, or the account uses `os_user`, the ping falls back to the default agent and its higher token count.

---

## Architecture

`ai-wake` runs as a short stateless minute-tick triggered by your OS timer (no heavy background daemon required for scheduling), backed by SQLite (`WAL` mode) and per-account cross-platform `filelock` isolation:

```mermaid
flowchart TD
    Timer["OS Timer (systemd / launchd)"] -->|"wake tick (every 1m)"| Engine["WakeEngine (6-step guard + retry)"]
    Config["accounts.yaml (no secrets)"] --> Engine
    Engine <--> DB[("SQLite WAL (windows, slots, runs)")]
    Engine --> Notifier["Telegram Bot & Desktop Alerts"]
    DB --> Web["Web Dashboard (wake serve :8787)"]

    Engine -->|"CLAUDE_CONFIG_DIR"| Claude["Claude Code (claude -p / auth status)"]
    Engine -->|"CODEX_HOME"| Codex["Codex (codex exec / app-server)"]
    Engine -->|"Isolated HOME --no-server"| Agy["Antigravity (agy -p / agy usage --json)"]
```

### 6-Step Pre-Send Guard Pipeline
Before sending any wake ping, `wake tick` checks in strict order:
1. **Workday & Mode Check:** Skips disabled accounts, off-days, and `mode: monitor_only` accounts.
2. **Sleep Catch-Up Guard:** If delayed `> catchup_minutes` (default `30m`), skips the stale slot and re-simulates the remaining work day.
3. **Active 5h Window Check:** Skips if a 5h window is already open (or reschedules to `resets_at + 1m` if `< 10m` left).
4. **Weekly Floor Guard:** Pauses wake-ups and alerts Telegram when weekly remaining drops below `weekly_floor_percent` (default `15%`).
5. **Zero-Token Auth Check:** Verifies login validity (and warns 48h *before* session expiry when `loginExpiresAt` is available).
6. **Per-Account Lock & Minimal Ping:** Acquires non-blocking `filelock`, strips pay-as-you-go API key env vars (`ANTHROPIC_API_KEY`, `CODEX_API_KEY`), sends a one-line prompt (`Reply only: OK`), verifies the new 5h window, and retries transient errors (including a login check that fails because the network is not up yet) up to 5 times, 5 minutes apart.

---

## Supported Agents & Isolation

| Agent | Plans Benefiting from 5h Wake | Plans Best on `mode: monitor_only` | Profile Isolation | Auth & Quota Mechanism |
| --- | --- | --- | --- | --- |
| **Claude Code** (`claude`) | Pro, Max, Team | Ultra | `CLAUDE_CONFIG_DIR` per account | `claude auth status` + passive `statusLine` JSON hook |
| **Codex** (`codex`) | Plus, Business Standard | Pro, Business Premium *(weekly only)* | `CODEX_HOME` per account | `codex exec` + `codex app-server` (`account/rateLimits/read`) |
| **Antigravity** (`agy`) | Google AI Pro, AI Ultra, Team | Free, AI Plus *(weekly only)* | Isolated `HOME` + keyring bypass + `--no-server` *(or `os_user`)* | `agy login --status` + zero-token `agy usage --json` (`gemini` & `3p` pools) |

---

## Installation & Quickstart

### 1. Install `ai-wake`

```bash
git clone https://github.com/duclong1311/ai-wake.git
cd ai-wake

python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### 2. Configure `accounts.yaml` & `.env`

```bash
mkdir -p ~/.config/ai-wake
cp accounts.example.yaml ~/.config/ai-wake/accounts.yaml
cp .env.example ~/.config/ai-wake/.env
```

Edit `~/.config/ai-wake/accounts.yaml` with your accounts, work hours, and `burn_hours` (never put passwords or tokens in `accounts.yaml`). Optionally add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` to `~/.config/ai-wake/.env`.

Antigravity reports two quota pools per account (`gemini` and `3p`). To track only the one set in `model_pool`, add `track_other_pools: false` under `defaults` or to a single account.

### 3. Sign In Once per Isolated Profile (Official CLIs)

```bash
# Claude Code accounts
CLAUDE_CONFIG_DIR=~/.wake/claude/personal claude auth login --claudeai
CLAUDE_CONFIG_DIR=~/.wake/claude/work claude auth login --claudeai

# Install passive Claude statusLine quota hooks into each Claude profile
wake install-claude-hooks

# Antigravity accounts (--no-browser works seamlessly over headless SSH!)
# Keep the DBUS_SESSION_BUS_ADDRESS override: see "Antigravity & the system keyring" below
HOME=~/.wake/agy/personal DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent agy login --no-browser
HOME=~/.wake/agy/work DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent agy login --no-browser

# Codex accounts (if used)
CODEX_HOME=~/.wake/codex/work codex login
```

**Antigravity & the system keyring (Linux):** by default `agy` saves its login in the desktop keyring, which is shared by your whole OS user. A separate `HOME` alone therefore does not separate accounts: each new login replaces the previous one. Pointing `DBUS_SESSION_BUS_ADDRESS` at a path that does not exist hides the keyring, so `agy` falls back to file storage in that profile. `ai-wake` sets the same override whenever it runs `agy` with a `home`. Profiles that were signed in without it must sign in again. To check which account a profile uses:

```bash
HOME=~/.wake/agy/personal DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent agy login --status
```

#### macOS: check that accounts stay separate

Using several accounts of the same tool has not been tested on macOS. Claude Code stores its login in the system Keychain there, instead of a file inside the profile as on Linux. The `DBUS_SESSION_BUS_ADDRESS` override above targets the Linux keyring, so do not rely on it to separate Antigravity accounts on macOS.

After signing in to **all** profiles, check that each one reports its own email before you enable automatic pings:

```bash
CLAUDE_CONFIG_DIR=~/.wake/claude/personal claude auth status
CLAUDE_CONFIG_DIR=~/.wake/claude/work claude auth status

HOME=~/.wake/agy/personal agy login --status
HOME=~/.wake/agy/work agy login --status
```

If two profiles show the same email, they share one login: keep only one of them in `accounts.yaml`.

### 4. Verify & Preview Schedule (0 Tokens)

```bash
# Preview optimal simulated wake-up times
wake plan

# Test auth & quota reading (add --notify to test Telegram, --send for a live ping, which uses quota)
wake test agy-personal-gemini --notify

# Refresh all CLI quotas and print terminal table
wake refresh
```

### 5. Launch the Unified Web Usage Dashboard

```bash
wake serve
# Open http://127.0.0.1:8787
```

An account whose 5-hour window is closed has a **Ping now** button. It opens the window right away, so a later automatic ping that falls inside that window is skipped. The dashboard has no login: anyone who can open it can use this button, so keep it on `127.0.0.1` or a private network.

---

## Always-On Deployment: Ubuntu VPS + Tailscale (Recommended for Linux)

Because Linux `systemd` timers do not wake a suspended laptop from sleep, running `ai-wake` on a small always-on Ubuntu VPS (1 vCPU, 1 GB RAM — e.g. Oracle Cloud Always Free, Hetzner, DigitalOcean, Lightsail) or a home Raspberry Pi/mini-PC guarantees early-morning wake pings fire on time while keeping all tokens strictly local to the machine running the official CLIs.

1. **Install official CLIs (`claude`, `agy`, `codex`) and `ai-wake`** on the Ubuntu VPS and sign in once per profile via SSH (use the commands from step 3 above; `agy login --no-browser` supports copy-paste OAuth in headless terminals).
2. **Install [Tailscale](https://tailscale.com/)** on the VPS and your laptop/phone so you can view the dashboard privately without opening any public firewall port:
   ```bash
   # In ~/.config/ai-wake/.env, bind the dashboard strictly to your private Tailscale IP:
   AI_WAKE_DASHBOARD_HOST=100.x.y.z
   AI_WAKE_DASHBOARD_PORT=8787
   ```
3. **Install & enable `systemd` user timer + web dashboard service:**
   ```bash
   wake install-systemd --enable

   # Crucial on headless VPS: keep user systemd timers running after SSH logout
   sudo loginctl enable-linger "$USER"
   ```
4. Access your unified 5h & weekly usage dashboard anytime at `http://100.x.y.z:8787` and receive automatic **Quota Guard** & **Weekly Spare Quota (Under-use)** alerts in Telegram.

---

## CLI Reference

| Command | Description |
| --- | --- |
| `wake plan [--date YYYY-MM-DD]` | Simulate and display optimal wake-up slots and gained active hours |
| `wake tick` | Run the 1-minute orchestration check across due slots and under-use alerts |
| `wake status [--json]` | Print cached 5h & weekly quota usage and reset countdowns |
| `wake refresh [--json]` | Actively poll CLIs (0 tokens) and display updated quota table |
| `wake test <account_id> [--notify] [--send]` | Verify profile login, quota read, Telegram bot, or live wake ping |
| `wake serve [--host HOST] [--port PORT]` | Start the unified Web Usage Dashboard (default `127.0.0.1:8787`) |
| `wake install-claude-hooks [--force]` | Install passive `statusLine` quota capture hooks into Claude profiles |
| `wake install-systemd [--enable] [--no-web]` | Generate (and optionally enable) Linux `systemd` user timer & web service |

---

## Platform Support & Contributing

- **Tier 1 (Officially supported & tested):** **Linux / Ubuntu** (`systemd` user timer & dashboard service).
- **Tier 2 (Cross-platform Python core / community templates):** **macOS** (`scripts/launchd/` + `pmset`; [check account separation first](#macos-check-that-accounts-stay-separate)) and **Windows** (Task Scheduler *Wake to run*).

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup and guidelines, and [SECURITY.md](SECURITY.md) for security & Terms-of-Service boundaries.

## License

[MIT](LICENSE) © LongTD
