#!/usr/bin/env bash
# Supervisor: mantém o bot vivo, reiniciando se cair (backoff até 60s).
cd "$(dirname "$0")"
delay=3
while true; do
  echo "$(date '+%F %T') supervisor: iniciando bot" >> bot.log
  .venv/bin/python main.py >> bot.log 2>&1
  code=$?
  echo "$(date '+%F %T') supervisor: bot saiu (code=$code), reinicia em ${delay}s" >> bot.log
  sleep "$delay"
  delay=$(( delay < 60 ? delay * 2 : 60 ))
done
