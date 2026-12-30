"""Coleta assíncrona de feeds RSS/Atom com httpx + feedparser, tolerante a falhas."""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone

import feedparser
import httpx

log = logging.getLogger(__name__)

# O no_proxy desta VM traz IPv6 sem colchetes e quebra o parser do httpx.
for _k in ("NO_PROXY", "no_proxy"):
    if _k in os.environ:
        os.environ[_k] = ",".join(p for p in os.environ[_k].split(",") if ":" not in p)

USER_AGENT = "Mozilla/5.0 (compatible; NoticiasBot/1.0; +https://t.me/noticiasoficialbot)"
_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


@dataclass
class Article:
    title: str
    link: str
    description: str
    source: str
    published: datetime | None = None
    fallback_at: float | None = None  # instante monotônico da última leitura boa


def clean_text(raw: str, limit: int = 1200) -> str:
    text = html.unescape(_TAG_RE.sub(" ", raw or ""))
    return _SPACE_RE.sub(" ", text).strip()[:limit]


def _parse_date(entry) -> datetime | None:
    for attr in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, attr, None)
        if parsed:
            try:
                return datetime(*parsed[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError):
                pass
    return None


# Os dois prazos contam da última leitura boa. Falhas nunca renovam a validade.
_CACHE: dict[str, tuple[float, str, list[Article]]] = {}
CACHE_TTL = 600.0
FALLBACK_MAX_AGE = 3600.0


async def fetch_feed(
    url: str, timeout: float = 6.0, force: bool = False
) -> tuple[str, list[Article]]:
    """Retorna (título do portal, artigos). Levanta ValueError se não for RSS válido.

    force=True ignora o cache (usado no "atualizar status" das fontes).
    """
    cached = _CACHE.get(url)
    if not force and cached and time.monotonic() - cached[0] < CACHE_TTL:
        return cached[1], cached[2]
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout, connect=3.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        content = resp.content

    parsed = await asyncio.to_thread(feedparser.parse, content)
    entries = getattr(parsed, "entries", []) or []
    feed_title = clean_text(getattr(parsed.feed, "title", "") or "", 120)
    if not entries and not feed_title:
        raise ValueError("o link não retornou um feed RSS/Atom válido")

    articles: list[Article] = []
    for entry in entries:
        link = (getattr(entry, "link", "") or "").strip()
        title = clean_text(getattr(entry, "title", "") or "", 300)
        if not link or not title:
            continue
        description = clean_text(
            getattr(entry, "summary", "") or getattr(entry, "description", "") or ""
        )
        articles.append(
            Article(
                title=title,
                link=link,
                description=description,
                source=feed_title or url,
                published=_parse_date(entry),
            )
        )
    _CACHE[url] = (time.monotonic(), feed_title or url, articles)
    return feed_title or url, articles


async def fetch_many(
    feeds: list[dict], per_feed: int = 6
) -> tuple[list[Article], list[str]]:
    """Busca todos os feeds em paralelo; falhas viram aviso, não exceção."""
    results = await asyncio.gather(
        *(fetch_feed(f["url"]) for f in feeds), return_exceptions=True
    )
    articles: list[Article] = []
    warnings: list[str] = []
    for feed, result in zip(feeds, results):
        if isinstance(result, Exception):
            cached = _CACHE.get(feed["url"])
            if cached and time.monotonic() - cached[0] < FALLBACK_MAX_AGE:
                log.warning("feed falhou, usando cache: %s (%s)", feed["url"], type(result).__name__)
                articles.extend(replace(a, fallback_at=cached[0]) for a in cached[2][:per_feed])
            else:
                _CACHE.pop(feed["url"], None)
                log.warning("feed falhou: %s (%s)", feed["url"], type(result).__name__)
                warnings.append(feed.get("title") or feed["url"])
            continue
        _, items = result
        articles.extend(items[:per_feed])
    # Mais recentes primeiro; sem data vai para o fim, mantendo a ordem do feed.
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    articles.sort(key=lambda a: a.published or epoch, reverse=True)
    return dedupe_articles(articles), warnings


def _normalize_link(link: str) -> str:
    link = link.strip().lower()
    link = re.sub(r"[?&](utm_[^=&]+|fbclid|gclid)=[^&]*", "", link)
    return link.rstrip("/").rstrip("?&")


def dedupe_articles(articles: list[Article]) -> list[Article]:
    """Remove duplicadas por link (sem parâmetros de rastreio) ou título igual."""
    seen_links: set[str] = set()
    seen_titles: set[str] = set()
    unique: list[Article] = []
    for article in articles:
        link_key = _normalize_link(article.link)
        title_key = _SPACE_RE.sub(" ", article.title.lower()).strip()
        if link_key in seen_links or title_key in seen_titles:
            continue
        seen_links.add(link_key)
        seen_titles.add(title_key)
        unique.append(article)
    return unique
