#!/usr/bin/env python3
"""Bot de notícias do Telegram (@noticiasoficialbot).

Agregador RSS com resumo executivo, compilado sob demanda (/resumo) e
agendamento diário (/agendar HH:MM) via JobQueue.

Token: usa TELEGRAM_BOT_TOKEN do ambiente/.env quando existir. Nesta VM o
token vive no cofre do Muse (custom.telegram-bot) e nunca é escrito em
arquivo: o bot pede um surrogate ao cofre a cada requisição e o Sentinel
troca pelo token real só na saída para api.telegram.org.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from datetime import datetime, time
from zoneinfo import ZoneInfo

# O no_proxy desta VM traz IPv6 sem colchetes e quebra o parser do httpx.
for _k in ("NO_PROXY", "no_proxy"):
    if _k in os.environ:
        os.environ[_k] = ",".join(p for p in os.environ[_k].split(",") if ":" not in p)

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)
from telegram.request import HTTPXRequest

import database as db
from rss_fetcher import fetch_feed, fetch_many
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
ADMIN_CHAT_ID = os.getenv("CHAT_ID_ADMIN", "").strip()
MAX_ARTICLES = int(os.getenv("MAX_ARTICLES", "8"))
TELEGRAM_LIMIT = 4096

DEFAULT_FEEDS = [
    ("https://feeds.bbci.co.uk/portuguese/rss.xml", "BBC Brasil"),
    ("https://www.cnnbrasil.com.br/feed/", "CNN Brasil"),
    ("https://www.metropoles.com/feed", "Metrópoles"),
]

HELP_TEXT = (
    "📰 <b>Bot de Notícias</b>\n\n"
    "/resumo — compilado de notícias novas agora\n"
    "/add &lt;url_rss&gt; — adicionar uma fonte RSS\n"
    "/list — suas fontes (com botão de remover)\n"
    "/remove &lt;id&gt; — remover uma fonte\n"
    "/agendar &lt;HH:MM&gt; — resumo diário automático (ex.: /agendar 08:00)\n"
    "/agendar off — desligar o agendamento\n"
    "/filtro &lt;palavra&gt; — priorizar notícias com essa palavra\n"
    "/filtro listar | /filtro limpar\n"
    "/ajuda — esta mensagem"
)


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


def is_admin(chat_id: int) -> bool:
    return not ADMIN_CHAT_ID or str(chat_id) == ADMIN_CHAT_ID


async def build_resumo(chat_id: int) -> tuple[list[str], list[str]]:
    """Retorna (mensagens prontas, urls incluídas). Não envia nem marca nada."""
    await ensure_chat(chat_id)
    feeds = await db.list_feeds(chat_id)
    if not feeds:
        return ["Nenhuma fonte cadastrada. Use /add &lt;url_rss&gt; para começar."], []

    articles, warnings = await fetch_many(feeds)
    if not articles:
        return ["Não consegui ler nenhuma fonte agora. Tente de novo em alguns minutos."], []

    settings = await db.get_settings(chat_id)
    filters = [f.lower() for f in settings["filters"]]
    if filters:
        matched = [
            a for a in articles
            if any(f in f"{a.title} {a.description}".lower() for f in filters)
        ]
        if matched:
            articles = matched

    sent = await db.already_sent(chat_id, [a.link for a in articles])
    fresh_all = [a for a in articles if a.link not in sent]
    fresh = fresh_all[:MAX_ARTICLES]
    if not fresh:
        return ["✅ Nenhuma notícia nova desde o último resumo. Volte mais tarde!"], []

    blocks = await asyncio.gather(*(summarize(a) for a in fresh))
    now = datetime.now(TIMEZONE).strftime("%d/%m às %H:%M")
    header = f"🗞️ <b>Resumo de notícias</b> — {now}"
    footer = ""
    if warnings:
        footer = "⚠️ Não consegui ler: " + ", ".join(warnings[:4])
    # Marca todos os candidatos vistos: o próximo resumo traz só o que
    # foi publicado depois deste, sem repetir o restante da lista.
    return chunk_messages(header, list(blocks), footer), [a.link for a in fresh_all]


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


def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🗞️ Resumo agora", callback_data="resumo")],
            [
                InlineKeyboardButton("📡 Minhas fontes", callback_data="list"),
                InlineKeyboardButton("❓ Ajuda", callback_data="ajuda"),
            ],
        ]
    )


# ---------------------------------------------------------------- handlers
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await ensure_chat(chat_id)
    await update.message.reply_text(
        "Olá! Sou o <b>Bot de Notícias</b> 📰\n"
        "Junto as manchetes das suas fontes RSS e mando um resumo direto ao ponto.\n\n"
        + HELP_TEXT,
        parse_mode=ParseMode.HTML,
        reply_markup=main_keyboard(),
    )


async def cmd_ajuda(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        HELP_TEXT, parse_mode=ParseMode.HTML, reply_markup=main_keyboard()
    )


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        await update.message.reply_text("Só o administrador pode alterar as fontes.")
        return
    if not context.args:
        await update.message.reply_text("Uso: /add <url_rss>\nEx.: /add https://feeds.bbci.co.uk/portuguese/rss.xml")
        return
    url = context.args[0].strip()
    if not url.startswith(("http://", "https://")):
        await update.message.reply_text("Isso não parece uma URL. Manda o link completo do feed RSS.")
        return
    await update.message.reply_text("Validando o feed…")
    try:
        title, articles = await fetch_feed(url)
    except Exception:
        await update.message.reply_text(
            "❌ Não consegui validar esse link como RSS (fora do ar, bloqueado ou XML inválido)."
        )
        return
    feed_id = await db.add_feed(chat_id, url, title)
    if feed_id is None:
        await update.message.reply_text(f"Essa fonte já estava cadastrada: <b>{title}</b>", parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(
            f"✅ Fonte adicionada: <b>{title}</b> (id {feed_id}, {len(articles)} itens no feed)",
            parse_mode=ParseMode.HTML,
        )


async def send_list(bot, chat_id: int) -> None:
    await ensure_chat(chat_id)
    feeds = await db.list_feeds(chat_id)
    if not feeds:
        await bot.send_message(chat_id=chat_id, text="Nenhuma fonte cadastrada. Use /add <url_rss>.")
        return
    lines = ["📡 <b>Suas fontes</b>"]
    keyboard = []
    for feed in feeds:
        lines.append(f"<b>{feed['id']}.</b> {feed['title']}\n{feed['url']}")
        keyboard.append(
            [InlineKeyboardButton(f"🗑️ Remover {feed['title'][:30]}", callback_data=f"rm:{feed['id']}")]
        )
    await bot.send_message(
        chat_id=chat_id,
        text="\n\n".join(lines),
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_list(context.bot, update.effective_chat.id)


async def cmd_remove(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        await update.message.reply_text("Só o administrador pode alterar as fontes.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Uso: /remove <id> (veja os ids em /list)")
        return
    removed = await db.remove_feed(chat_id, int(context.args[0]))
    await update.message.reply_text("🗑️ Fonte removida." if removed else "Não achei fonte com esse id.")


async def cmd_resumo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await update.message.reply_text("Buscando as notícias… 🔎")
    try:
        await send_resumo(context.bot, chat_id)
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


async def scheduled_resumo(context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = context.job.data
    try:
        await send_resumo(context.bot, chat_id)
    except Exception:
        log.exception("falha no resumo agendado chat=%s", chat_id)


async def cmd_agendar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not is_admin(chat_id):
        await update.message.reply_text("Só o administrador pode agendar.")
        return
    if not context.args:
        settings = await db.get_settings(chat_id)
        atual = settings["schedule_time"] or "nenhum"
        await update.message.reply_text(
            f"Agendamento atual: <b>{atual}</b> ({TIMEZONE})\nUso: /agendar 08:00 ou /agendar off",
            parse_mode=ParseMode.HTML,
        )
        return
    settings = await db.get_settings(chat_id)
    if context.args[0].lower() in {"off", "desligar", "cancelar"}:
        for job in context.application.job_queue.get_jobs_by_name(f"resumo-{chat_id}"):
            job.schedule_removal()
        await db.save_settings(chat_id, None, settings["filters"])
        await update.message.reply_text("⏰ Agendamento desligado.")
        return
    at = parse_hhmm(context.args[0])
    if at is None:
        await update.message.reply_text("Horário inválido. Use HH:MM, ex.: /agendar 08:00")
        return
    schedule_job(context.application, chat_id, at)
    await db.save_settings(chat_id, at.strftime("%H:%M"), settings["filters"])
    await update.message.reply_text(
        f"⏰ Resumo diário agendado para <b>{at.strftime('%H:%M')}</b> ({TIMEZONE}).",
        parse_mode=ParseMode.HTML,
    )


async def cmd_filtro(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    settings = await db.get_settings(chat_id)
    filters: list[str] = settings["filters"]
    if not context.args:
        await update.message.reply_text(
            "Uso: /filtro <palavra> para adicionar, /filtro listar, /filtro limpar"
        )
        return
    arg = " ".join(context.args).strip()
    if arg.lower() == "listar":
        text = ", ".join(filters) if filters else "nenhum filtro ativo"
        await update.message.reply_text(f"🔎 Filtros: {text}")
        return
    if arg.lower() == "limpar":
        await db.save_settings(chat_id, settings["schedule_time"], [])
        await update.message.reply_text("🔎 Filtros limpos. O resumo volta a trazer tudo.")
        return
    if arg.lower() not in [f.lower() for f in filters]:
        filters.append(arg)
        await db.save_settings(chat_id, settings["schedule_time"], filters)
    await update.message.reply_text(
        f"🔎 Filtro ativo: <b>{arg}</b>. O /resumo prioriza notícias com esse termo.",
        parse_mode=ParseMode.HTML,
    )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    chat_id = query.message.chat_id
    if query.data == "resumo":
        await send_resumo(context.bot, chat_id)
    elif query.data == "list":
        await send_list(context.bot, chat_id)
    elif query.data == "ajuda":
        await context.bot.send_message(
            chat_id=chat_id, text=HELP_TEXT, parse_mode=ParseMode.HTML,
            reply_markup=main_keyboard(),
        )
    elif query.data and query.data.startswith("rm:"):
        if not is_admin(chat_id):
            await context.bot.send_message(chat_id=chat_id, text="Só o administrador pode remover fontes.")
            return
        removed = await db.remove_feed(chat_id, int(query.data[3:]))
        await context.bot.send_message(
            chat_id=chat_id, text="🗑️ Fonte removida." if removed else "Essa fonte já não existia."
        )
        if removed:
            await send_list(context.bot, chat_id)


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.exception("erro no handler", exc_info=context.error)


async def post_init(app: Application) -> None:
    await db.init_db()
    await app.bot.set_my_commands(
        [
            BotCommand("resumo", "Compilado de notícias novas agora"),
            BotCommand("add", "Adicionar fonte RSS"),
            BotCommand("list", "Listar fontes"),
            BotCommand("remove", "Remover fonte pelo id"),
            BotCommand("agendar", "Resumo diário automático HH:MM"),
            BotCommand("filtro", "Filtrar por palavra-chave"),
            BotCommand("ajuda", "Ajuda"),
        ]
    )
    for row in await db.all_schedules():
        at = parse_hhmm(row["schedule_time"] or "")
        if at:
            schedule_job(app, row["chat_id"], at)
            log.info("agendamento restaurado chat=%s %s", row["chat_id"], row["schedule_time"])
    me = await app.bot.get_me()
    log.info("bot pronto: @%s", me.username)


def create_application() -> Application:
    """Monta a Application com todos os handlers (sem iniciar polling)."""
    app = build_application()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler(["ajuda", "help"], cmd_ajuda))
    app.add_handler(CommandHandler("add", cmd_add))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("remove", cmd_remove))
    app.add_handler(CommandHandler("resumo", cmd_resumo))
    app.add_handler(CommandHandler("agendar", cmd_agendar))
    app.add_handler(CommandHandler("filtro", cmd_filtro))
    app.add_handler(CallbackQueryHandler(on_callback))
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
