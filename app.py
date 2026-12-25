#!/usr/bin/env python3
"""Entrada web para o Render free (Web Service).

O Render free só mantém acordado um Web Service que escuta numa porta HTTP
($PORT). Então: Flask serve o health-check em "/" (é o que o UptimeRobot
pinga a cada 5 min para não hibernar) e o bot de notícias roda em polling
numa thread separada, com retry/backoff se cair.

Uso:
- Render:  gunicorn -c gunicorn.conf.py app:app   (1 worker, ver conf)
- Local:   PORT=10000 python app.py
- Teste sem bot (não abre polling): DISABLE_BOT=1 python app.py

Token: somente da variável de ambiente TELEGRAM_TOKEN (painel do Render,
sync: false no render.yaml) ou TELEGRAM_BOT_TOKEN. Nunca gravado em arquivo.
"""
from __future__ import annotations

import logging
import os
import threading
import time

from flask import Flask, jsonify

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("noticias-bot-web")

app = Flask(__name__)

_STARTED_AT = time.time()
_bot_thread: threading.Thread | None = None
_bot_lock = threading.Lock()
_bot_disabled = os.getenv("DISABLE_BOT", "").strip().lower() in ("1", "true", "yes")


def _bot_loop() -> None:
    """Polling com retry: se cair (rede, 409 transitório etc.), volta sozinho."""
    from main import run_bot

    backoff = 3
    while True:
        try:
            run_bot(in_thread=True)
            log.warning("polling encerrou sem erro; reiniciando em %ss", backoff)
        except Exception:
            log.exception("polling caiu; reiniciando em %ss", backoff)
        time.sleep(backoff)
        backoff = min(backoff * 2, 60)


def start_bot_thread() -> None:
    """Sobe a thread do bot uma única vez (gunicorn roda com 1 worker)."""
    global _bot_thread
    if _bot_disabled:
        log.warning("DISABLE_BOT ativo: thread do bot NÃO iniciada (modo teste)")
        return
    with _bot_lock:
        if _bot_thread is not None and _bot_thread.is_alive():
            return
        _bot_thread = threading.Thread(target=_bot_loop, name="telegram-bot", daemon=True)
        _bot_thread.start()
        log.info("thread do bot iniciada")


def _health():
    alive = _bot_thread is not None and _bot_thread.is_alive()
    body = {
        "status": "ok" if (alive or _bot_disabled) else "degraded",
        "service": "telegram-noticias-bot",
        "bot_thread_alive": alive,
        "bot_disabled": _bot_disabled,
        "uptime_seconds": round(time.time() - _STARTED_AT, 1),
    }
    # Sempre 200: o Render usa "/" como health-check para marcar Live;
    # 503 aqui derruba o deploy mesmo com o processo web de pé.
    # O estado real do bot vai no JSON (status/bot_thread_alive).
    return jsonify(body), 200


@app.get("/")
def index():
    return _health()


@app.get("/healthz")
def healthz():
    return _health()


start_bot_thread()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)
