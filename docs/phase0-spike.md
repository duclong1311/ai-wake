# Phase 0: Empirical CLI Verification Report

Verified on Ubuntu Linux (`Python 3.14.4`, `sqlite3`, `systemd`) against installed official CLIs on 2026-12-28.

## 1. Antigravity CLI (`agy` v1.6.4)

### Key Findings (Upgrades over Paper Design)
1. **No OS-user (`useradd` / `sudo`) required by default:**
   - Running `HOME=/path/to/profile agy ...` isolates all state under `/path/to/profile/.gemini/antigravity-cli` and `/path/to/profile/.gemini/config`.
   - When `longtd` was signed in globally, running `HOME=/tmp/empty agy usage` cleanly reported `Please sign in to view account usage` without leaking or touching the host user's credentials.
   - **Correction (2026-12-28):** `HOME` alone does **not** isolate logins when a desktop keyring is reachable. `agy` stores one token per OS user there, so two signed-in profiles both resolved to the most recent account. The empty-`HOME` check above missed this because it never signed in to a second profile. Set `DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent` for both login and later calls; unsetting the variable is not enough, because `agy` still finds the bus.
   - Always pass `--no-server` on `agy -p` calls so `agy` uses an embedded language server rather than attaching to a shared background server process across accounts.
   - *(Optional `os_user` support can still be retained for users who prefer strict UID-level separation).*
2. **Headless VPS Sign-In Supported Out-of-the-Box:**
   - `HOME=~/.wake/agy/<account> DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent agy login --no-browser` prints an OAuth URL and accepts the pasted authorization code in SSH without needing X11 or port forwarding.
3. **Zero-Token Auth Check:**
   - `HOME=~/.wake/agy/<account> DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent agy login --status` exits `0` when signed in and `1` otherwise.
4. **Zero-Token Structured Quota API (`agy usage --json`):**
   - Native subcommand `agy usage --json` executes in `<1s` with `total_tokens: 0` (superior to `agy -p /usage`).
   - Returns structured buckets under `command.data.groups[].buckets[]`:
     - **Gemini pool (`model_pool: gemini`):** bucket IDs `gemini-5h` (`window: "5h"`) and `gemini-weekly` (`window: "weekly"`).
       - Cheapest wake model slug: `gemini-helium-low` (fallback: `gemini-4-hydrogen-low`).
     - **Claude/GPT pool (`model_pool: 3p`):** bucket IDs `3p-5h` (`window: "5h"`) and `3p-weekly` (`window: "weekly"`).
       - Cheapest wake model slug: `claude-sonnet-5-5-low`.
   - Each bucket includes:
     - `remaining_fraction`: float in `[0.0, 1.0]` (`used_percent = (1 - remaining_fraction) * 100`).
     - `reset_time`: ISO-8601 UTC string (e.g. `"2026-12-28T08:12:43Z"`). **Omitted when the window has not been opened yet** (`remaining_fraction == 1`).
       - **Correction (2026-12-29):** it is not always omitted. For an unopened 5h window `agy` also returned `remaining_fraction: 1` with a `reset_time` that keeps moving at "now + 5h". `ai-wake` treats that combination as unopened, otherwise it would skip every wake ping.

### Verified Wake Command (`agy`)
```bash
HOME="$PROFILE_DIR" DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent \
  agy --no-server --disable-slash-commands --agent wake-ping \
  --model "$MODEL_SLUG" --effort low \
  -p "Reply only: OK" --output-format json --print-timeout 2m
```

`wake-ping` is a custom agent that `ai-wake` writes to `$PROFILE_DIR/.gemini/config/agents/`. It sets `excludeDefaultComponents: true`, which cut a ping from 11,622 to 406 tokens. A ping with this agent also opened an unopened 5h window (tested on the `3p` pool: `reset_time` became fixed at ping time + 5h).

---

## 2. Claude Code (`claude` v2.1.358)

### Key Findings
1. **Profile Isolation (`CLAUDE_CONFIG_DIR`):**
   - Setting `CLAUDE_CONFIG_DIR=/path/to/profile` cleanly isolates `.claude.json`, projects, settings, and OAuth login.
   - Sign-in command: `CLAUDE_CONFIG_DIR=/path/to/profile claude auth login --claudeai`
2. **CRITICAL Flag Caveat — Never Use `--bare`:**
   - `--bare` explicitly disables OAuth/keychain reads and forces `ANTHROPIC_API_KEY` only. Using `--bare` breaks subscription wake-up.
   - Always strip `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` from the subprocess environment so `-p` bills the subscription 5h window instead of API credits.
3. **Zero-Token Auth & Expiry Check (`claude auth status`):**
   - `env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN CLAUDE_CONFIG_DIR=... claude auth status` outputs JSON:
     - `loggedIn`: `bool`
     - `authMethod`: `"claude.ai"` (or `"none"`)
     - `loginExpiresAt`: ISO-8601 UTC timestamp (or `null`) — allows proactive expiry warnings!
     - `subscriptionType`: `"team"` | `"pro"` | `"max"` | ...
4. **Quota Reading:**
   - Passive `statusLine` script writes `rate_limits` (5h + 7d windows) to `~/.local/state/ai-wake/claude-limits/<account_id>.json` during normal usage.
   - Immediately after a successful wake ping, `ai-wake` records `resets_at = now + 5h` (`source = "estimated"`) until confirmed by `statusLine`.

### Verified Wake Command (`claude`)
```bash
env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN \
  CLAUDE_CONFIG_DIR="$PROFILE_DIR" \
  claude -p "Reply only: OK" --model haiku --effort low \
  --no-session-persistence --setting-sources "" --tools "" \
  --disable-slash-commands --strict-mcp-config --mcp-config '{"mcpServers":{}}' \
  --output-format json
```

---

## 3. Codex CLI (`codex`)

- Not currently installed on the development machine (`which codex` empty), so the adapter will:
  1. Follow the documented `CODEX_HOME` + `env -u CODEX_API_KEY` contract (`codex exec` for wake ping, `codex app-server` `account/rateLimits/read` over JSON-RPC stdio for 5h/weekly quota).
  2. Fail gracefully with a clear `binary_not_found` diagnostic if a user enables a `codex` account without `codex` in `PATH`.
