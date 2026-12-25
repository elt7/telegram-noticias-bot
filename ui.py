"""Interface moderna do bot: textos e Inline Keyboards (visual minimalista).

Só apresentação — nenhuma regra de negócio aqui. Os callback_data seguem o
formato "area:acao:arg" e ficam bem abaixo do limite de 64 bytes do Telegram.
"""
from __future__ import annotations

import html
import math

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

PAGE_SIZE = 3  # notícias por página
SEPARATOR = "───────────────"


def _btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text, callback_data=data)


def back_button(target: str = "menu:home") -> list[InlineKeyboardButton]:
    return [_btn("‹ Voltar", target)]


# ------------------------------------------------------------------- menu
def home_text(feed_count: int, schedule: str | None, schedule_on: bool, filter_count: int) -> str:
    agenda = f"{schedule}" if schedule and schedule_on else "desativado"
    if schedule and not schedule_on:
        agenda = f"{schedule} (pausado)"
    filtros = f"{filter_count} ativo(s)" if filter_count else "nenhum"
    return (
        "📰 <b>CENTRAL DE NOTÍCIAS</b>\n"
        f"<i>{feed_count} fonte(s) · resumo automático: {agenda} · filtros: {filtros}</i>\n\n"
        "O que você quer ver?"
    )


def home_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [_btn("Últimas notícias", "news:latest")],
            [_btn("Resumo de notícias", "news:resumo")],
            [
                _btn("Gerenciar fontes RSS", "fontes"),
                _btn("Filtros e palavras-chave", "filtros"),
            ],
            [_btn("Agendamentos", "agenda"), _btn("Configurações", "config")],
            [_btn("Ajuda", "ajuda")],
        ]
    )


# ---------------------------------------------------------------- notícias
def news_page_text(header: str, blocks: list[str], footer: str = "") -> str:
    parts = [header, SEPARATOR, f"\n\n{SEPARATOR}\n\n".join(blocks)]
    if footer:
        parts.append(footer)
    return "\n\n".join(p for p in parts if p)


def news_keyboard(page: int, total_pages: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(_btn("‹ Anterior", f"news:page:{page - 1}"))
        nav.append(_btn(f"{page + 1} de {total_pages}", "noop"))
        if page < total_pages - 1:
            nav.append(_btn("Próxima ›", f"news:page:{page + 1}"))
        rows.append(nav)
    rows.append([_btn("Atualizar", "news:refresh"), _btn("Menu", "menu:home")])
    return InlineKeyboardMarkup(rows)


def page_count(total: int) -> int:
    return max(1, math.ceil(total / PAGE_SIZE))


def page_slice(blocks: list[str], page: int) -> list[str]:
    start = page * PAGE_SIZE
    return blocks[start : start + PAGE_SIZE]


# ------------------------------------------------------------------ fontes
def _feed_status(feed: dict) -> str:
    status = feed.get("last_status")
    if status == "ok":
        items = feed.get("item_count")
        return f"funcionando" + (f" · {items} itens" if items is not None else "")
    if status == "erro":
        return "sem resposta na última verificação"
    return "ainda não verificada"


def fontes_text(feeds: list[dict]) -> str:
    if not feeds:
        return (
            "<b>Fontes RSS</b>\n\nNenhuma fonte cadastrada.\n"
            "Toque em <b>Adicionar fonte</b> e envie o link do feed."
        )
    lines = [f"<b>Fontes RSS</b> · {len(feeds)} cadastrada(s)", ""]
    for feed in feeds:
        lines.append(
            f"<b>{html.escape(feed['title'] or feed['url'])}</b>\n"
            f"<i>{_feed_status(feed)}</i>"
        )
    return "\n\n".join(lines)


def fontes_keyboard(feeds: list[dict]) -> InlineKeyboardMarkup:
    rows = [[_btn("Adicionar fonte", "fontes:add")]]
    if feeds:
        rows.append(
            [_btn("Atualizar status", "fontes:status"), _btn("Remover fonte", "fontes:rm")]
        )
    rows.append(back_button())
    return InlineKeyboardMarkup(rows)


def fontes_remove_keyboard(feeds: list[dict]) -> InlineKeyboardMarkup:
    rows = [
        [_btn(f"Remover { (f['title'] or f['url'])[:32] }", f"fontes:rm:{f['id']}")]
        for f in feeds
    ]
    rows.append(back_button("fontes"))
    return InlineKeyboardMarkup(rows)


def confirm_keyboard(ok_data: str, back_data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[_btn("Sim, confirmar", ok_data), _btn("Cancelar", back_data)]]
    )


# ----------------------------------------------------------------- filtros
def filtros_text(filters: list[str], enabled: bool) -> str:
    estado = "ativados" if enabled else "desativados"
    if not filters:
        corpo = "Nenhuma palavra-chave cadastrada.\nCom filtros, o resumo prioriza notícias com esses termos."
    else:
        corpo = "\n".join(f"• {html.escape(f)}" for f in filters)
    return f"<b>Filtros e palavras-chave</b> · {estado}\n\n{corpo}"


def filtros_keyboard(filters: list[str], enabled: bool) -> InlineKeyboardMarkup:
    rows = [[_btn("Adicionar palavra-chave", "filtros:add")]]
    if filters:
        rows.append(
            [
                _btn("Desativar filtros" if enabled else "Ativar filtros", "filtros:toggle"),
                _btn("Limpar tudo", "filtros:clear"),
            ]
        )
        rows += [
            [_btn(f"Remover “{f[:28]}”", f"filtros:rm:{i}")]
            for i, f in enumerate(filters)
        ]
    rows.append(back_button())
    return InlineKeyboardMarkup(rows)


# ------------------------------------------------------------- agendamentos
PRESET_TIMES = ["07:00", "08:00", "12:00", "18:00", "20:00"]


def agenda_text(schedule: str | None, enabled: bool, timezone_name: str) -> str:
    if not schedule:
        estado = "Nenhum resumo automático configurado."
    elif enabled:
        estado = f"Resumo diário às <b>{schedule}</b> ({timezone_name})."
    else:
        estado = f"Resumo diário às <b>{schedule}</b> ({timezone_name}), <b>pausado</b>."
    return f"<b>Agendamentos</b>\n\n{estado}"


def agenda_keyboard(schedule: str | None, enabled: bool) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if schedule:
        rows.append(
            [_btn("Desativar" if enabled else "Ativar", "agenda:toggle")]
        )
    rows.append([_btn(t, f"agenda:set:{t}") for t in PRESET_TIMES[:3]])
    rows.append([_btn(t, f"agenda:set:{t}") for t in PRESET_TIMES[3:]])
    rows.append([_btn("Outro horário…", "agenda:custom")])
    rows.append(back_button())
    return InlineKeyboardMarkup(rows)


# ------------------------------------------------------------- configurações
def config_text(
    feed_count: int,
    schedule: str | None,
    schedule_on: bool,
    filter_count: int,
    filters_on: bool,
    timezone_name: str,
    max_articles: int,
) -> str:
    agenda = schedule if schedule else "não configurado"
    if schedule and not schedule_on:
        agenda += " (pausado)"
    return (
        "<b>Configurações</b>\n\n"
        f"Fontes RSS: <b>{feed_count}</b>\n"
        f"Resumo automático: <b>{agenda}</b>\n"
        f"Filtros: <b>{filter_count}</b> ({'ativados' if filters_on else 'desativados'})\n"
        f"Notícias por resumo: <b>{max_articles}</b>\n"
        f"Fuso horário: <b>{timezone_name}</b>"
    )


def config_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [_btn("Fontes RSS", "fontes"), _btn("Filtros", "filtros")],
            [_btn("Agendamentos", "agenda")],
            back_button(),
        ]
    )


HELP_TEXT = (
    "<b>Ajuda</b>\n\n"
    "Use os botões do menu ou os comandos:\n\n"
    "/menu — central de notícias\n"
    "/resumo — notícias novas agora\n"
    "/add &lt;url_rss&gt; — adicionar fonte\n"
    "/list — suas fontes\n"
    "/remove &lt;id&gt; — remover fonte\n"
    "/agendar &lt;HH:MM&gt; — resumo diário (ou /agendar off)\n"
    "/filtro &lt;palavra&gt; — priorizar um assunto\n"
    "/filtro listar · /filtro limpar\n"
    "/cancelar — cancelar o que estiver pendente"
)


def ajuda_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([back_button()])


def pending_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[_btn("Cancelar", "pending:cancel")]])
