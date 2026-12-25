"""Config do gunicorn para o Render free.

- bind na $PORT que o Render injeta (default local 10000);
- workers=1 OBRIGATÓRIO: cada worker subiria uma thread de polling e duas
  instâncias do mesmo bot brigam no getUpdates (erro 409 do Telegram);
- threads>1 só para o Flask responder health-check sem travar.
"""
import os

bind = f"0.0.0.0:{os.getenv('PORT', '10000')}"
workers = 1
threads = 4
timeout = 120
accesslog = "-"
errorlog = "-"
