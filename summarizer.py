"""Resumo executivo por IA (OpenAI ou Gemini via env) com fallback extrativo sem custo.

Sem AI_API_KEY (padrão), o resumo é extrativo: usa as frases da própria
descrição do feed, sem inventar nada e sem gastar crédito. Para ligar a IA:
AI_PROVIDER=openai|gemini e AI_API_KEY=... no .env (AI_MODEL é opcional).
As chamadas usam httpx direto nos endpoints oficiais, sem SDK pesado.
"""
from __future__ import annotations

import html
import logging
import os
import re

import httpx

from rss_fetcher import Article

log = logging.getLogger(__name__)

AI_PROVIDER = os.getenv("AI_PROVIDER", "none").strip().lower()
AI_API_KEY = os.getenv("AI_API_KEY", "").strip()
AI_MODEL = os.getenv("AI_MODEL", "").strip()

_CATEGORIES: list[tuple[str, tuple[str, ...]]] = [
    ("⚽", ("futebol", "gol", "campeonato", "seleção", "libertadores", "brasileirão")),
    ("💰", ("economia", "mercado", "bolsa", "dólar", "inflação", "juros", "pix")),
    ("🏛️", ("governo", "presidente", "congresso", "senado", "ministro", "eleição", "stf")),
    ("🌍", ("guerra", "ucrânia", "rússia", "eua", "china", "israel", "gaza")),
    ("💻", ("tecnologia", "inteligência artificial", "celular", "android", "iphone", "app")),
    ("🏥", ("saúde", "vacina", "hospital", "doença", "sus")),
    ("🌧️", ("chuva", "clima", "enchente", "temperatura", "calor")),
    ("🚨", ("polícia", "preso", "crime", "operação", "morte", "acidente")),
]


def emoji_for(article: Article) -> str:
    text = f"{article.title} {article.description}".lower()
    for emoji, words in _CATEGORIES:
        if any(w in text for w in words):
            return emoji
    return "📰"


def _extractive_bullets(article: Article, max_bullets: int = 3) -> list[str]:
    text = article.description.strip()
    if not text or text.lower() == article.title.lower():
        return [f"Publicado por {article.source}. Abra o link para os detalhes."]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if len(s.strip()) > 25]
    bullets: list[str] = []
    for sentence in sentences:
        if sentence.lower() in article.title.lower():
            continue
        bullets.append(sentence[:240].rstrip() + ("…" if len(sentence) > 240 else ""))
        if len(bullets) >= max_bullets:
            break
    return bullets or [text[:240]]


_PROMPT = (
    "Resuma a notícia abaixo em português, sem inventar fatos que não estejam no texto. "
    "Responda só com 2 a 3 bullet points curtos e objetivos, um por linha, começando com '• '. "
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
    return bullets[:3] or None


async def summarize(article: Article) -> str:
    """Bloco HTML pronto para o Telegram (parse_mode=HTML)."""
    bullets = await _ai_bullets(article) or _extractive_bullets(article)
    lines = [f"{emoji_for(article)} <b>{html.escape(article.title)}</b>"]
    lines += [f"• {html.escape(b)}" for b in bullets]
    lines.append(f'🔗 <a href="{html.escape(article.link, quote=True)}">{html.escape(article.source)}</a>')
    return "\n".join(lines)
