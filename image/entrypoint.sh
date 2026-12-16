#!/usr/bin/env bash
set -e

mkdir -p "$HOME/.gemini/antigravity-cli"
if [ -w "$HOME/.gemini/antigravity-cli" ]; then
  chmod 700 "$HOME/.gemini/antigravity-cli" 2>/dev/null || true
fi

exec "$@"
