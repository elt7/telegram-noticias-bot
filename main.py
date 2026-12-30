#!/usr/bin/env python3
"""Bot de notícias do Telegram (@noticiasoficialbot).

Central de notícias com menu Inline Keyboard, notícias paginadas, painéis de
fontes RSS, filtros e agendamentos — e os comandos clássicos preservados
(/resumo, /add, /list, /remove, /agendar, /filtro, /ajuda).

Token: usa TELEGRAM_TOKEN/TELEGRAM_BOT_TOKEN do ambiente quando existir.
Nesta VM o token vive no cofre do Muse (custom.telegram-bot) e nunca é
escrito em arquivo: o bot pede um surrogate ao cofre a cada requisição e o
Sentinel troca pelo token real só na saída para api.telegram.org.
"""
from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import sys
import time as time_module
from datetime import datetime, time
from zoneinfo import ZoneInfo

# O no_proxy desta VM traz IPv6 sem colchetes e quebra o parser do httpx.
for _k in ("NO_PROXY", "no_proxy"):
    if _k in os.environ:
        os.environ[_k] = ",".join(p for p in os.environ[_k].split(",") if ":" not in p)

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

import database as db
import ui
from rss_fetcher import FALLBACK_MAX_AGE, Article, dedupe_articles, fetch_feed, fetch_many
from summarizer import summarize

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("telegram").setLevel(logging.WARNING)
log = logging.getLogger("noticias-bot")

TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "America/Porto_Velho"))
# Admin: aceita CHAT_ID_ADMIN (e aliases) em formatos tolerantes — ID puro,
# "Id: 123456", vários IDs separados por vírgula/espaço, ou @username.
# Comparação exata de string bloqueava o próprio dono quando o valor colado
# no painel vinha com rótulo, espaço, aspas ou como @usuário.
ADMIN_CHAT_ID = (
    os.getenv("CHAT_ID_ADMIN")
    or os.getenv("ADMIN_CHAT_ID")
    or os.getenv("TELEGRAM_ADMIN_ID")
    or ""
).strip().strip("\"'")


def _parse_admin(raw: str) -> tuple[set[int], set[str]]:
    ids = {int(n) for n in re.findall(r"-?\d{5,}", raw)}
    usernames = {
        t.lstrip("@").lower()
        for t in re.split(r"[\s,;]+", raw)
        if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,}", t or "")
    }
    return ids, usernames


ADMIN_IDS, ADMIN_USERNAMES = _parse_admin(ADMIN_CHAT_ID)
MAX_ARTICLES = int(os.getenv("MAX_ARTICLES", "8"))
TELEGRAM_LIMIT = 4096

DEFAULT_FEEDS = [
    ("https://feeds.bbci.co.uk/portuguese/rss.xml", "BBC Brasil"),
    ("https://www.cnnbrasil.com.br/feed/", "CNN Brasil"),
    ("https://www.metropoles.com/feed", "Metrópoles"),
]

HELP_TEXT = ui.HELP_TEXT


# ---------------------------------------------------------------- token/cofre
class VaultRequest(HTTPXRequest):
    """Troca o token placeholder pelo surrogate do cofre a cada requisição."""

    async def do_request(self, url, method, request_data=None, **kwargs):  # type: ignore[override]
        sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
        from dynamic_credentials import dynamic_credential_entry

        surrogate = dynamic_credential_entry("custom.telegram-bot")["surrogate"]
        url = re.sub(r"/bot[^/]+/", f"/bot{surrogate}/", url, count=1)
        return await super().do_request(url, method, request_data=request_data, **kwargs)


def build_application() -> Application:
    # Render/externo: TELEGRAM_TOKEN (env var do painel, nunca em arquivo).
    # Compat: TELEGRAM_BOT_TOKEN (.env local). Sem nenhum dos dois, nesta VM
    # cai no surrogate do cofre (VaultRequest abaixo).
    token = (os.getenv("TELEGRAM_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    builder = Application.builder()
    if token:
        builder = builder.token(token)
    else:
        # Placeholder válido só para montar URLs; o VaultRequest troca pelo
        # surrogate do cofre antes de qualquer chamada sair.
        builder = (
            builder.token("123456789:AAEplaceholderplaceholderplaceholde")
            .request(VaultRequest(connect_timeout=10.0, read_timeout=20.0, write_timeout=20.0, pool_timeout=10.0))
            .get_updates_request(VaultRequest(connection_pool_size=1, connect_timeout=10.0, read_timeout=35.0, pool_timeout=10.0))
        )
    return builder.post_init(post_init).build()


# ---------------------------------------------------------------- utilidades
def chunk_messages(header: str, blocks: list[str], footer: str = "") -> list[str]:
    """Monta mensagens respeitando o limite de 4096 caracteres do Telegram."""
    messages: list[str] = []
    current = header
    for block in blocks:
        if len(block) > TELEGRAM_LIMIT - 200:
            block = block[: TELEGRAM_LIMIT - 200].rstrip() + "…"
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > TELEGRAM_LIMIT:
            messages.append(current)
            current = block
        else:
            current = candidate
    if footer:
        candidate = f"{current}\n\n{footer}"
        if len(candidate) > TELEGRAM_LIMIT:
            messages.append(current)
            current = footer
        else:
            current = candidate
    if current:
        messages.append(current)
    return messages


async def ensure_chat(chat_id: int) -> None:
    """Primeiro contato: cadastra as fontes padrão para o /resumo já funcionar."""
    if not await db.list_feeds(chat_id):
        for url, title in DEFAULT_FEEDS:
            await db.add_feed(chat_id, url, title)


def is_admin(chat_id: int, user_id: int | None = None, username: str | None = None) -> bool:
    """Sem admin configurado, libera (comportamento antigo).

    Com admin configurado, aceita o ID do chat OU o ID do usuário (no
    privado são iguais; em grupo diferem) OU o @username configurado.
    """
    if not ADMIN_IDS and not ADMIN_USERNAMES:
        return True
    if chat_id in ADMIN_IDS or (user_id is not None and user_id in ADMIN_IDS):
        return True
    return bool(username) and username.lstrip("@").lower() in ADMIN_USERNAMES


def _is_admin_update(update: Update) -> bool:
    user = update.effective_user
    return is_admin(
        update.effective_chat.id,
        user.id if user else None,
        user.username if user else None,
    )


def _admin_denied(action: str, chat_id: int) -> str:
    return (
        f"Só o administrador pode {action}.\n"
        f"Seu ID neste chat é {chat_id} — confira o CHAT_ID_ADMIN no Render."
    )


# Proteção contra toque/comando duplicado enquanto uma busca está rodando.
_busy: dict[int, float] = {}
BUSY_TIMEOUT = 90.0


def _acquire(chat_id: int) -> bool:
    now = time_module.monotonic()
    started = _busy.get(chat_id)
    if started is not None and now - started < BUSY_TIMEOUT:
        return False
    _busy[chat_id] = now
    return True


def _release(chat_id: int) -> None:
    _busy.pop(chat_id, None)


async def show(
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    keyboard: InlineKeyboardMarkup | None = None,
    query=None,
) -> None:
    """Edita a mensagem do botão quando possível; senão envia uma nova."""
    if query is not None and query.message is not None:
        try:
            await query.edit_message_text(
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=keyboard,
            )
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
    await context.bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=keyboard,
    )


async def show_home(context, chat_id: int, query=None) -> None:
    await ensure_chat(chat_id)
    feeds = await db.list_feeds(chat_id)
    settings = await db.get_settings(chat_id)
    await show(
        context,
        chat_id,
        ui.home_text(
            len(feeds),
            settings["schedule_time"],
            settings["schedule_enabled"],
            len(settings["filters"]) if settings["filters_enabled"] else 0,
        ),
        ui.home_keyboard(),
        query,
    )


# ------------------------------------------------------------------ notícias
async def _collect(chat_id: int) -> tuple[list[Article], list[str], dict]:
    """Artigos das fontes do chat, sem duplicadas, filtros aplicados se ativos."""
    await ensure_chat(chat_id)
    feeds = await db.list_feeds(chat_id)
    settings = await db.get_settings(chat_id)
    if not feeds:
        return [], [], settings
    articles, warnings = await fetch_many(feeds)
    articles = dedupe_articles(articles)
    if settings["filters_enabled"] and settings["filters"]:
        terms = [f.lower() for f in settings["filters"]]
        matched = [
            a for a in articles
            if any(t in f"{a.title} {a.description}".lower() for t in terms)
        ]
        if matched:
            articles = matched
    return articles, warnings, settings


async def build_news(
    chat_id: int, only_fresh: bool
) -> tuple[str, list[str], str, list[str], float]:
    """Retorna (cabeçalho, blocos formatados, rodapé, urls para marcar enviadas, validade da página).

    only_fresh=True é o Resumo (só o que ainda não foi enviado);
    False é Últimas notícias (não marca nada como enviado).
    """
    articles, warnings, _ = await _collect(chat_id)
    expires = float("inf")
    now = datetime.now(TIMEZONE).strftime("%d/%m às %H:%M")
    titulo = "Resumo de notícias" if only_fresh else "Últimas notícias"
    header = f"<b>{titulo}</b> · atualizado em {now}"

    if not articles:
        return header, [], "Não consegui ler nenhuma fonte agora. Tente de novo em alguns minutos.", [], expires

    urls_to_mark: list[str] = []
    if only_fresh:
        sent = await db.already_sent(chat_id, [a.link for a in articles])
        fresh_all = [a for a in articles if a.link not in sent]
        selected = fresh_all[:MAX_ARTICLES]
        # Marca todos os candidatos vistos: o próximo resumo traz só o que
        # foi publicado depois deste, sem repetir o restante da lista.
        urls_to_mark = [a.link for a in fresh_all]
        if not selected:
            return header, [], "Nenhuma notícia nova desde o último resumo.", [], expires
    else:
        selected = articles[:MAX_ARTICLES]

    fallback_times = [a.fallback_at for a in selected if a.fallback_at is not None]
    if fallback_times:
        header = f"<b>{titulo}</b> · gerado em {now}"
        expires = min(fallback_times) + FALLBACK_MAX_AGE
    blocks = list(await asyncio.gather(*(summarize(a, TIMEZONE) for a in selected)))
    if time_module.monotonic() >= expires:
        return header, [], "A lista expirou. Atualize as notícias.", [], expires
    footer = ""
    if warnings:
        footer = f"<i>Sem resposta agora: {html.escape(', '.join(warnings[:4]))}</i>"
    return header, blocks, footer, urls_to_mark, expires


async def build_resumo(chat_id: int) -> tuple[list[str], list[str]]:
    """Compatibilidade: mensagens prontas do resumo (usado no agendado)."""
    header, blocks, footer, urls, _ = await build_news(chat_id, only_fresh=True)
    if not blocks:
        return [footer or "Nenhuma notícia nova desde o último resumo."], []
    return chunk_messages(header, blocks, footer), urls


async def send_resumo(bot, chat_id: int) -> int:
    messages, urls = await build_resumo(chat_id)
    for message in messages:
        await bot.send_message(
            chat_id=chat_id,
            text=message,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    if urls:
        await db.mark_sent(chat_id, urls)
    return len(urls)


async def show_news(
    context, chat_id: int, kind: str, query=None, page: int = 0, refresh: bool = False
) -> None:
    """kind: 'latest' ou 'resumo'. Paginação guarda os blocos em user_data."""
    if refresh or page == 0 and context.user_data.get("news_kind") != kind:
        if not _acquire(chat_id):
            if query is not None:
                await query.answer("Já estou buscando as notícias…")
            return
        try:
            await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
            await show(context, chat_id, "Buscando as notícias…", None, query)
            header, blocks, footer, urls, expires = await build_news(
                chat_id, only_fresh=(kind == "resumo")
            )
        finally:
            _release(chat_id)
        context.user_data["news_expires"] = expires
        context.user_data["news_kind"] = kind
        context.user_data["news_header"] = header
        context.user_data["news_blocks"] = blocks
        context.user_data["news_footer"] = footer
        if urls:
            await db.mark_sent(chat_id, urls)
        page = 0

    if time_module.monotonic() >= context.user_data.get("news_expires", 0):
        context.user_data.pop("news_blocks", None)
        await show(context, chat_id, "A lista expirou. Atualize as notícias.", ui.news_keyboard(0, 1), query)
        return
    blocks: list[str] = context.user_data.get("news_blocks", [])
    header = context.user_data.get("news_header", "<b>Notícias</b>")
    footer = context.user_data.get("news_footer", "")
    if not blocks:
        await show(
            context,
            chat_id,
            f"{header}\n\n{footer or 'Nada por aqui agora.'}",
            ui.news_keyboard(0, 1),
            query,
        )
        return
    total = ui.page_count(len(blocks))
    page = max(0, min(page, total - 1))
    text = ui.news_page_text(header, ui.page_slice(blocks, page), footer if page == total - 1 else "")
    await show(context, chat_id, text, ui.news_keyboard(page, total), query)


# -------------------------------------------------------------------- painéis
async def show_fontes(context, chat_id: int, query=None) -> None:
    await ensure_chat(chat_id)
    feeds = await db.list_feeds(chat_id)
    await show(context, chat_id, ui.fontes_text(feeds), ui.fontes_keyboard(feeds), query)


async def show_filtros(context, chat_id: int, query=None) -> None:
    settings = await db.get_settings(chat_id)
    await show(
        context,
        chat_id,
        ui.filtros_text(settings["filters"], settings["filters_enabled"]),
        ui.filtros_keyboard(settings["filters"], settings["filters_enabled"]),
        query,
    )


async def show_agenda(context, chat_id: int, query=None) -> None:
    settings = await db.get_settings(chat_id)
    await show(
        context,
        chat_id,
        ui.agenda_text(settings["schedule_time"], settings["schedule_enabled"], str(TIMEZONE)),
        ui.agenda_keyboard(settings["schedule_time"], settings["schedule_enabled"]),
        query,
    )


async def show_config(context, chat_id: int, query=None) -> None:
    await ensure_chat(chat_id)
    feeds = await db.list_feeds(chat_id)
    settings = await db.get_settings(chat_id)
    await show(
        context,
        chat_id,
        ui.config_text(
            len(feeds),
            settings["schedule_time"],
            settings["schedule_enabled"],
            len(settings["filters"]),
            settings["filters_enabled"],
            str(TIMEZONE),
            MAX_ARTICLES,
        ),
        ui.config_keyboard(),
        query,
    )


def _set_pending(context, action: str) -> None:
    context.user_data["pending"] = action


async def _ask_pending(context, chat_id: int, action: str, prompt: str, query=None) -> None:
    _set_pending(context, action)
    await show(context, chat_id, prompt, ui.pending_keyboard(), query)


# ------------------------------------------------------------------- comandos
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_home(context, update.effective_chat.id)


async def cmd_menu(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_home(context, update.effective_chat.id)


async def cmd_ajuda(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show(context, update.effective_chat.id, HELP_TEXT, ui.ajuda_keyboard())


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    await update.message.reply_text(
        f"Chat ID: {update.effective_chat.id}\n"
        f"Seu ID: {user.id if user else '-'}\n"
        f"Administrador: {'sim' if _is_admin_update(update) else 'não'}"
    )


async def cmd_cancelar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("pending", None)
    await show_home(context, update.effective_chat.id)


async def _add_feed_from_url(context, chat_id: int, url: str, query=None) -> None:
    if not url.startswith(("http://", "https://")):
        await show(
            context, chat_id,
            "Isso não parece um link. Envie o endereço completo do feed RSS.",
            ui.fontes_keyboard(await db.list_feeds(chat_id)), query,
        )
        return
    await show(context, chat_id, "Validando a fonte…", None, query)
    try:
        title, articles = await fetch_feed(url)
    except Exception:
        await show(
            context, chat_id,
            "Não consegui validar esse link como RSS (fora do ar, bloqueado ou inválido).",
            ui.fontes_keyboard(await db.list_feeds(chat_id)), query,
        )
        return
    feed_id = await db.add_feed(chat_id, url, title)
    if feed_id is not None:
        await db.update_feed_status(chat_id, feed_id, "ok", len(articles))
    feeds = await db.list_feeds(chat_id)
    aviso = (
        f"Essa fonte já estava cadastrada: <b>{html.escape(title)}</b>"
        if feed_id is None
        else f"Fonte adicionada: <b>{html.escape(title)}</b> ({len(articles)} itens)"
    )
    await show(
        context, chat_id, f"{aviso}\n\n{ui.fontes_text(feeds)}",
        ui.fontes_keyboard(feeds), query,
    )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not _is_admin_update(update):
        await update.message.reply_text(_admin_denied("alterar as fontes", chat_id))
        return
    if not context.args:
        await _ask_pending(
            context, chat_id, "add_feed",
            "Envie o link do feed RSS que você quer adicionar.",
        )
        return
    await _add_feed_from_url(context, chat_id, context.args[0].strip())


async def send_list(bot, chat_id: int) -> None:
    """Compatibilidade com o /list antigo."""
    await ensure_chat(chat_id)
    feeds = await db.list_feeds(chat_id)
    await bot.send_message(
        chat_id=chat_id,
        text=ui.fontes_text(feeds),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=ui.fontes_keyboard(feeds),
    )


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await show_fontes(context, update.effective_chat.id)


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not _is_admin_update(update):
        await update.message.reply_text(_admin_denied("alterar as fontes", chat_id))
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Uso: /remove <id> (veja as fontes em /list)")
        return
    removed = await db.remove_feed(chat_id, int(context.args[0]))
    await update.message.reply_text("Fonte removida." if removed else "Não achei fonte com esse id.")


async def cmd_resumo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # /resumo nunca é restrito ao admin.
    context.user_data.pop("pending", None)
    chat_id = update.effective_chat.id
    try:
        await show_news(context, chat_id, "resumo", refresh=True)
    except Exception:
        log.exception("falha no /resumo")
        await update.message.reply_text("Deu erro ao montar o resumo. Tente de novo em instantes.")


def parse_hhmm(text: str) -> time | None:
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", text.strip())
    if not match:
        return None
    return time(int(match.group(1)), int(match.group(2)), tzinfo=TIMEZONE)


def schedule_job(app: Application, chat_id: int, at: time) -> None:
    name = f"resumo-{chat_id}"
    for job in app.job_queue.get_jobs_by_name(name):
        job.schedule_removal()
    app.job_queue.run_daily(
        scheduled_resumo, time=at, chat_id=chat_id, name=name, data=chat_id
    )


def unschedule_job(app: Application, chat_id: int) -> None:
    for job in app.job_queue.get_jobs_by_name(f"resumo-{chat_id}"):
        job.schedule_removal()


async def scheduled_resumo(context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = context.job.data
    try:
        await send_resumo(context.bot, chat_id)
    except Exception:
        log.exception("falha no resumo agendado chat=%s", chat_id)


async def _set_schedule(context, chat_id: int, at: time) -> None:
    settings = await db.get_settings(chat_id)
    schedule_job(context.application, chat_id, at)
    await db.save_settings(
        chat_id, at.strftime("%H:%M"), settings["filters"], schedule_enabled=True
    )


async def cmd_agendar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("pending", None)
    chat_id = update.effective_chat.id
    if not _is_admin_update(update):
        await update.message.reply_text(_admin_denied("agendar", chat_id))
        return
    if not context.args:
        await show_agenda(context, chat_id)
        return
    settings = await db.get_settings(chat_id)
    if context.args[0].lower() in {"off", "desligar", "cancelar"}:
        unschedule_job(context.application, chat_id)
        # Preserva o horário salvo; só pausa (dá para reativar no painel).
        await db.save_settings(
            chat_id, settings["schedule_time"], settings["filters"], schedule_enabled=False
        )
        await update.message.reply_text("Resumo automático desativado.")
        return
    at = parse_hhmm(context.args[0])
    if at is None:
        await update.message.reply_text("Horário inválido. Use HH:MM, ex.: /agendar 08:00")
        return
    await _set_schedule(context, chat_id, at)
    await update.message.reply_text(
        f"Resumo diário agendado para <b>{at.strftime('%H:%M')}</b> ({TIMEZONE}).",
        parse_mode=ParseMode.HTML,
    )


async def cmd_filtro(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    settings = await db.get_settings(chat_id)
    filters_list: list[str] = settings["filters"]
    if not context.args:
        await show_filtros(context, chat_id)
        return
    arg = " ".join(context.args).strip()
    if arg.lower() == "listar":
        await show_filtros(context, chat_id)
        return
    if arg.lower() == "limpar":
        await db.save_settings(chat_id, settings["schedule_time"], [])
        await update.message.reply_text("Filtros limpos. O resumo volta a trazer tudo.")
        return
    if arg.lower() not in [f.lower() for f in filters_list]:
        filters_list.append(arg)
        await db.save_settings(
            chat_id, settings["schedule_time"], filters_list, filters_enabled=True
        )
    await update.message.reply_text(
        f"Filtro ativo: <b>{html.escape(arg)}</b>. O resumo prioriza notícias com esse termo.",
        parse_mode=ParseMode.HTML,
    )


# ------------------------------------------------------- texto livre (painéis)
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Recebe o que o painel pediu (link RSS, palavra-chave ou horário)."""
    pending = context.user_data.pop("pending", None)
    if not pending or not update.message or not update.message.text:
        return
    chat_id = update.effective_chat.id
    text = update.message.text.strip()

    if pending == "add_feed":
        if not _is_admin_update(update):
            await update.message.reply_text(_admin_denied("alterar as fontes", chat_id))
            return
        await _add_feed_from_url(context, chat_id, text)
    elif pending == "add_filter":
        settings = await db.get_settings(chat_id)
        filters_list = settings["filters"]
        if text.lower() not in [f.lower() for f in filters_list]:
            filters_list.append(text)
            await db.save_settings(
                chat_id, settings["schedule_time"], filters_list, filters_enabled=True
            )
        await show_filtros(context, chat_id)
    elif pending == "set_schedule":
        if not _is_admin_update(update):
            await update.message.reply_text(_admin_denied("agendar", chat_id))
            return
        at = parse_hhmm(text)
        if at is None:
            _set_pending(context, "set_schedule")
            await show(
                context, chat_id,
                "Horário inválido. Envie no formato HH:MM, ex.: 08:00",
                ui.pending_keyboard(),
            )
            return
        await _set_schedule(context, chat_id, at)
        await show_agenda(context, chat_id)


# ------------------------------------------------------------------ callbacks
async def _refresh_feed_status(context, chat_id: int, query) -> None:
    if not _acquire(chat_id):
        await query.answer("Já estou verificando as fontes…")
        return
    try:
        await show(context, chat_id, "Verificando as fontes…", None, query)
        feeds = await db.list_feeds(chat_id)

        async def check(feed: dict) -> None:
            try:
                _, articles = await fetch_feed(feed["url"], force=True)
                await db.update_feed_status(chat_id, feed["id"], "ok", len(articles))
            except Exception:
                await db.update_feed_status(chat_id, feed["id"], "erro", None)

        await asyncio.gather(*(check(f) for f in feeds))
    finally:
        _release(chat_id)
    await show_fontes(context, chat_id, query)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    data = query.data or ""
    chat_id = query.message.chat_id

    # Compatibilidade com botões de mensagens antigas.
    legacy = {"resumo": "news:resumo", "list": "fontes", "ajuda": "ajuda"}
    if data in legacy:
        data = legacy[data]
    elif data.startswith("rm:"):
        data = f"fontes:rm:{data[3:]}"

    await query.answer()

    try:
        if data == "noop":
            return
        if data == "menu:home":
            context.user_data.pop("pending", None)
            await show_home(context, chat_id, query)
        elif data == "news:latest":
            await show_news(context, chat_id, "latest", query, refresh=True)
        elif data == "news:resumo":
            await show_news(context, chat_id, "resumo", query, refresh=True)
        elif data == "news:refresh":
            kind = context.user_data.get("news_kind", "latest")
            await show_news(context, chat_id, kind, query, refresh=True)
        elif data.startswith("news:page:"):
            kind = context.user_data.get("news_kind", "latest")
            await show_news(context, chat_id, kind, query, page=int(data.rsplit(":", 1)[1]))
        elif data == "fontes":
            await show_fontes(context, chat_id, query)
        elif data == "fontes:add":
            if not is_admin(chat_id, getattr(getattr(query, 'from_user', None), 'id', None), getattr(getattr(query, 'from_user', None), 'username', None)):
                await show(context, chat_id, _admin_denied("alterar as fontes", chat_id), ui.fontes_keyboard(await db.list_feeds(chat_id)), query)
            else:
                await _ask_pending(context, chat_id, "add_feed", "Envie o link do feed RSS que você quer adicionar.", query)
        elif data == "fontes:status":
            await _refresh_feed_status(context, chat_id, query)
        elif data == "fontes:rm":
            feeds = await db.list_feeds(chat_id)
            await show(context, chat_id, "<b>Remover fonte</b>\n\nQual fonte você quer remover?", ui.fontes_remove_keyboard(feeds), query)
        elif data.startswith("fontes:rmok:"):
            if not is_admin(chat_id, getattr(getattr(query, 'from_user', None), 'id', None), getattr(getattr(query, 'from_user', None), 'username', None)):
                await show(context, chat_id, _admin_denied("remover fontes", chat_id), None, query)
                return
            removed = await db.remove_feed(chat_id, int(data.rsplit(":", 1)[1]))
            feeds = await db.list_feeds(chat_id)
            aviso = "Fonte removida." if removed else "Essa fonte já não existia."
            await show(context, chat_id, f"{aviso}\n\n{ui.fontes_text(feeds)}", ui.fontes_keyboard(feeds), query)
        elif data.startswith("fontes:rm:"):
            feed = await db.get_feed(chat_id, int(data.rsplit(":", 1)[1]))
            if feed is None:
                await show_fontes(context, chat_id, query)
            else:
                await show(
                    context, chat_id,
                    f"Remover <b>{html.escape(feed['title'] or feed['url'])}</b>?\n"
                    "As notícias dela param de aparecer no resumo.",
                    ui.confirm_keyboard(f"fontes:rmok:{feed['id']}", "fontes"),
                    query,
                )
        elif data == "filtros":
            await show_filtros(context, chat_id, query)
        elif data == "filtros:add":
            await _ask_pending(context, chat_id, "add_filter", "Envie a palavra-chave que você quer priorizar (ex.: futebol).", query)
        elif data == "filtros:toggle":
            settings = await db.get_settings(chat_id)
            await db.save_settings(
                chat_id, settings["schedule_time"], settings["filters"],
                filters_enabled=not settings["filters_enabled"],
            )
            await show_filtros(context, chat_id, query)
        elif data == "filtros:clear":
            await show(
                context, chat_id,
                "Remover <b>todas</b> as palavras-chave?",
                ui.confirm_keyboard("filtros:clearok", "filtros"),
                query,
            )
        elif data == "filtros:clearok":
            settings = await db.get_settings(chat_id)
            await db.save_settings(chat_id, settings["schedule_time"], [])
            await show_filtros(context, chat_id, query)
        elif data.startswith("filtros:rm:"):
            settings = await db.get_settings(chat_id)
            idx = int(data.rsplit(":", 1)[1])
            if 0 <= idx < len(settings["filters"]):
                settings["filters"].pop(idx)
                await db.save_settings(chat_id, settings["schedule_time"], settings["filters"])
            await show_filtros(context, chat_id, query)
        elif data == "agenda":
            await show_agenda(context, chat_id, query)
        elif data == "agenda:toggle":
            if not is_admin(chat_id, getattr(getattr(query, 'from_user', None), 'id', None), getattr(getattr(query, 'from_user', None), 'username', None)):
                await show(context, chat_id, _admin_denied("agendar", chat_id), None, query)
                return
            settings = await db.get_settings(chat_id)
            enabled = not settings["schedule_enabled"]
            await db.save_settings(
                chat_id, settings["schedule_time"], settings["filters"],
                schedule_enabled=enabled,
            )
            at = parse_hhmm(settings["schedule_time"] or "")
            if enabled and at:
                schedule_job(context.application, chat_id, at)
            else:
                unschedule_job(context.application, chat_id)
            await show_agenda(context, chat_id, query)
        elif data.startswith("agenda:set:"):
            if not is_admin(chat_id, getattr(getattr(query, 'from_user', None), 'id', None), getattr(getattr(query, 'from_user', None), 'username', None)):
                await show(context, chat_id, _admin_denied("agendar", chat_id), None, query)
                return
            at = parse_hhmm(data.rsplit(":", 2)[-2] + ":" + data.rsplit(":", 1)[-1])
            if at:
                await _set_schedule(context, chat_id, at)
            await show_agenda(context, chat_id, query)
        elif data == "agenda:custom":
            if not is_admin(chat_id, getattr(getattr(query, 'from_user', None), 'id', None), getattr(getattr(query, 'from_user', None), 'username', None)):
                await show(context, chat_id, _admin_denied("agendar", chat_id), None, query)
            else:
                await _ask_pending(context, chat_id, "set_schedule", "Envie o horário no formato HH:MM (ex.: 08:00).", query)
        elif data == "config":
            await show_config(context, chat_id, query)
        elif data == "ajuda":
            await show(context, chat_id, HELP_TEXT, ui.ajuda_keyboard(), query)
        elif data == "pending:cancel":
            context.user_data.pop("pending", None)
            await show_home(context, chat_id, query)
    except Exception:
        log.exception("falha no callback %s", data)
        await show(
            context, chat_id,
            "Deu erro aqui. Tente de novo em instantes.",
            ui.home_keyboard(), query,
        )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("erro no handler", exc_info=context.error)


async def post_init(app: Application) -> None:
    await db.init_db()
    await app.bot.set_my_commands(
        [
            BotCommand("menu", "Central de notícias"),
            BotCommand("resumo", "Notícias novas agora"),
            BotCommand("add", "Adicionar fonte RSS"),
            BotCommand("list", "Gerenciar fontes"),
            BotCommand("remove", "Remover fonte pelo id"),
            BotCommand("agendar", "Resumo diário automático"),
            BotCommand("filtro", "Filtrar por palavra-chave"),
            BotCommand("ajuda", "Ajuda"),
        ]
    )
    for row in await db.all_schedules():
        at = parse_hhmm(row["schedule_time"] or "")
        if at:
            schedule_job(app, row["chat_id"], at)
            log.info("agendamento restaurado chat=%s %s", row["chat_id"], row["schedule_time"])
    log.info(
        "restrição de admin: %s (%d id(s), %d username(s))",
        "ativa" if (ADMIN_IDS or ADMIN_USERNAMES) else "desativada",
        len(ADMIN_IDS), len(ADMIN_USERNAMES),
    )
    me = await app.bot.get_me()
    log.info("bot pronto: @%s", me.username)


def create_application() -> Application:
    """Monta a Application com todos os handlers (sem iniciar polling)."""
    app = build_application()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler(["ajuda", "help"], cmd_ajuda))
    app.add_handler(CommandHandler("cancelar", cmd_cancelar))
    app.add_handler(CommandHandler(["id", "meuid"], cmd_id))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("resumo", cmd_resumo))
    app.add_handler(CommandHandler("agendar", cmd_agendar))
    app.add_handler(CommandHandler("filtro", cmd_filtro))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    return app


def run_bot(in_thread: bool = False) -> None:
    """Polling bloqueante. Em thread (Render/Flask), sem signal handlers:
    sinais só podem ser registrados na thread principal."""
    app = create_application()
    log.info("iniciando polling%s", " (thread)" if in_thread else "")
    if in_thread:
        app.run_polling(
            allowed_updates=Update.ALL_TYPES,
            drop_pending_updates=False,
            stop_signals=None,
            close_loop=False,
        )
    else:
        app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=False)


def main() -> None:
    run_bot(in_thread=False)


if __name__ == "__main__":
    main()
