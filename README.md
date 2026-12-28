# ai-wake

Open-source multi-account 5-hour quota wake-up scheduler, Telegram notifier, and unified 5h / weekly usage dashboard for **Claude Code (`claude`)**, **Codex (`codex`)**, and **Antigravity CLI (`agy`)**.

## Key Features

- **Official CLI Only & Zero Token Copying:** Isolates each account in its own profile directory (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, or isolated `HOME` + `--no-server` for `agy`) using official CLI sign-in once per profile. `accounts.yaml` never stores tokens or passwords.
- **Simulation-Based Wake-Up Optimizer:** Evaluates candidate wake times in 5-minute steps (`04:00` → work start) to maximize active working minutes across your actual work hours and `burn_hours`.
- **Weekly Quota Guard & Under-Use Warnings:**
  - Stops waking automatically when weekly remaining quota drops below `weekly_floor_percent` (default `15%`).
  - Alerts via **Telegram Bot** when you are under-utilizing your weekly quota before reset so you can burn remaining capacity in time.
  - Supports `mode: monitor_only` for plans without a 5h window (e.g., Codex Pro, Claude Ultra, Antigravity AI Plus) so they still appear on the weekly dashboard.
- **Unified Usage Dashboard (`wake status` & `wake serve`):** View 5h window reset countdowns and weekly usage bars across all configured accounts (including separate `gemini` and `3p` pools for Antigravity) on a single screen.

## Platform Support

- **Tier 1 (Officially supported & tested):** **Linux / Ubuntu** (`systemd` user timer; recommended always-on deployment on a lightweight Ubuntu VPS + Tailscale or always-on home mini-PC).
- **Tier 2 (Core compatible / community scheduler templates):** **macOS** (`launchd` + `pmset`) and **Windows** (Task Scheduler *Wake to run*). The Python core uses `pathlib` and `filelock` for cross-platform compatibility; PRs for native OS wrappers are welcome.

## Project Layout

```text
ai-wake/
├── accounts.example.yaml          # Sample multi-account config (no secrets)
├── .env.example                   # Telegram bot & dashboard bind settings
├── docs/phase0-spike.md           # Empirical CLI verification notes
├── scripts/
│   ├── claude-statusline.sh       # Passive status-line hook for Claude rate_limits
│   └── systemd/                   # Linux systemd user units (timer + web dashboard)
├── src/wake/                      # Core Python package
└── tests/                         # Pytest suite
```

## License

MIT © LongTD
