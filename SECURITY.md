# Security Policy & Terms-of-Service Boundaries

`ai-wake` is built around strict local-first security and vendor Terms-of-Service boundaries:

## Core Security Guarantees

1. **Official Vendor CLIs Only:** `ai-wake` never reverse-engineers private vendor HTTP endpoints. Every wake ping and quota query invokes the unmodified official CLI installed on your machine (`claude`, `codex`, `agy`).
2. **Zero Token Extraction or Copying:** `ai-wake` never reads, parses, decrypts, logs, or transmits OAuth tokens, keychains, or `auth.json` files. Each account authenticates once via its official CLI inside an isolated profile directory (`CLAUDE_CONFIG_DIR`, `CODEX_HOME`, or isolated `HOME`).
   - **Antigravity on Linux:** the desktop keyring holds one `agy` login per OS user, so `ai-wake` hides it from `agy` for `home` profiles and `agy` falls back to file storage inside the profile. Treat `~/.wake/agy/` as sensitive: restrict it with `chmod 700 ~/.wake`, and do not commit, sync, or share it. Use `os_user` if you need separation at the OS-user level.
3. **Hard Secret Rejection in Config:** `src/wake/config.py` explicitly rejects `accounts.yaml` files containing secret-like keys (`api_key`, `token`, `password`, `secret`, `auth_token`). Notification tokens (such as `TELEGRAM_BOT_TOKEN`) live strictly in environment variables or an untracked `.env` file.
4. **Local-Only Dashboard Binding by Default:** The Web Usage Dashboard (`wake serve`) binds to `127.0.0.1:8787` by default. For remote access on an always-on VPS, use a private mesh network (such as Tailscale) or an SSH port-forward rather than exposing the port publicly.
5. **No Automatic Account Failover / Quota Evasion:** `ai-wake` shifts the 5-hour reset alignment for accounts you legitimately own (e.g., personal vs. company accounts) and stops waking when weekly quota drops below `weekly_floor_percent`. It does **not** pool or rotate multiple accounts behind a proxy to evade vendor rate limits.

## Reporting a Vulnerability

If you discover a security issue (for example, unintended credential exposure in logs, dashboard endpoints, or subprocess environments), please open a private security advisory on GitHub (`Security` → `Report a vulnerability`) rather than a public issue.
