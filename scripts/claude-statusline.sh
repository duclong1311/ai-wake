#!/usr/bin/env bash
# Passive Claude Code statusLine hook: captures stdin JSON (containing rate_limits)
# into a per-account state file for ai-wake without extra API calls.
# Usage in <CLAUDE_CONFIG_DIR>/settings.json:
#   { "statusLine": { "type": "command", "command": "/path/to/claude-statusline.sh <account_id>" } }

set -euo pipefail

ACCOUNT_ID="${1:-default}"
STATE_DIR="${AI_WAKE_STATE_DIR:-$HOME/.local/share/ai-wake}/claude-limits"
mkdir -p "$STATE_DIR"

PAYLOAD="$(cat)"
if [ -n "$PAYLOAD" ]; then
  TMP_FILE="$STATE_DIR/${ACCOUNT_ID}.json.tmp.$$"
  printf '%s\n' "$PAYLOAD" > "$TMP_FILE"
  mv -f "$TMP_FILE" "$STATE_DIR/${ACCOUNT_ID}.json"
fi
