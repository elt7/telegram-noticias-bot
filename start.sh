#!/usr/bin/env bash
# Sobe o bot de notícias sob supervisor (reinicia sozinho se cair).
set -euo pipefail
cd "$(dirname "$0")"
pkill -f "telegram.py poll" 2>/dev/null || true
pkill -f "supervisor\.sh" 2>/dev/null || true
pkill -f "^\.venv/bin/python main\.py" 2>/dev/null || true
sleep 1
nohup bash supervisor.sh >/dev/null 2>&1 &
echo "bot iniciado sob supervisor (pid $!), log em bot.log"
