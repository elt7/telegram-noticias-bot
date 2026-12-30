"""Resumo curto por IA (OpenAI ou Gemini via env) com fallback extrativo sem custo.

Sem AI_API_KEY (padrão), o resumo é extrativo: usa as frases da própria
descrição do feed, sem inventar nada e sem gastar crédito. Para ligar a IA:
AI_PROVIDER=openai|gemini e AI_API_KEY=... no .env (AI_MODEL é opcional).
As chamadas usam httpx direto nos endpoints oficiais, sem SDK pesado.

Visual minimalista: título em negrito, até 2 linhas de resumo e rodapé
discreto com fonte, data/hora e link para a matéria original.
"""
from __future__ import annotations

import html
import logging
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

from rss_fetcher import Article

log = logging.getLogger(__name__)

AI_PROVIDER = os.getenv("AI_PROVIDER", "none").strip().lower()
AI_API_KEY = os.getenv("AI_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "").strip()
TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "America/Porto_Velho"))

MAX_BULLETS = 2
MAX_BULLET_CHARS = 200


def _extractive_bullets(article: Article, max_bullets: int = MAX_BULLETS) -> list[str]:
    text = article.description.strip()
    if not text or text.lower() == article.title.lower():
        return []
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if len(s.strip()) > 25]
    bullets: list[str] = []
    for sentence in sentences:
        if sentence.lower() in article.title.lower():
            continue
        bullets.append(
            sentence[:MAX_BULLET_CHARS].rstrip()
            + ("…" if len(sentence) > MAX_BULLET_CHARS else "")
        )
        if len(bullets) >= max_bullets:
            break
    return bullets or [text[:MAX_BULLET_CHARS]]


_PROMPT = (
    "Resuma a notícia abaixo em português, sem inventar fatos que não estejam no texto. "
    "Responda só com 1 a 2 frases curtas e objetivas, uma por linha, começando com '• '. "
    "Nada de título, nada de link.\n\nTítulo: {title}\nTexto: {description}"
)


async def _ai_bullets(article: Article) -> list[str] | None:
    if AI_PROVIDER not in {"openai", "gemini"} or not AI_API_KEY:
        return None
    prompt = _PROMPT.format(title=article.title, description=article.description[:1500])
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            if AI_PROVIDER == "openai":
                resp = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {AI_API_KEY}"},
                    json={
                        "model": AI_MODEL or "gpt-4o-mini",
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.2,
                    },
                )
                resp.raise_for_status()
                text = resp.json()["choices"][0]["message"]["content"]
            else:
                model = AI_MODEL or "gemini-2.0-flash"
                resp = await client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                    headers={"x-goog-api-key": AI_API_KEY},
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                )
                resp.raise_for_status()
                text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
    except Exception as exc:  # IA fora do ar nunca trava o bot
        log.warning("IA falhou (%s), usando resumo extrativo", type(exc).__name__)
        return None
    bullets = [
        line.lstrip("•-* ").strip()
        for line in text.splitlines()
        if line.strip().lstrip("•-* ").strip()
    ]
    return bullets[:MAX_BULLETS] or None


def _when(article: Article, tz: ZoneInfo) -> str:
    if not article.published:
        return ""
    local: datetime = article.published.astimezone(tz)
    return local.strftime("%d/%m às %H:%M")


async def summarize(article: Article, tz: ZoneInfo | None = None) -> str:
    """Bloco HTML de uma notícia (parse_mode=HTML), visual minimalista."""
    tz = tz or TIMEZONE
    bullets = await _ai_bullets(article) or _extractive_bullets(article)
    lines = [f"<b>{html.escape(article.title)}</b>"]
    lines += [html.escape(b) for b in bullets]
    when = _when(article, tz)
    meta = html.escape(article.source) + (f" · {when}" if when else "")
    if article.fallback_at is not None:
        minutes = int((time.monotonic() - article.fallback_at) // 60)
        meta += f" · ⚠️ Fonte indisponível — cache de {minutes} min ao gerar a lista"
    lines.append(
        f'<i>{meta}</i> — <a href="{html.escape(article.link, quote=True)}">Ler matéria</a>'
    )
    return "\n".join(lines)
