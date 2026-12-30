"""Testes locais da modernização (sem polling, sem rede, DB temporário).

Rodar: .venv/bin/python -m unittest discover -s tests -v
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

# DB temporário ANTES de importar database/main.
_TMP = tempfile.mkdtemp(prefix="noticias-bot-test-")
os.environ["DATABASE_PATH"] = os.path.join(_TMP, "bot.db")
os.environ.pop("TELEGRAM_TOKEN", None)
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
os.environ.pop("CHAT_ID_ADMIN", None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database as db  # noqa: E402
import main  # noqa: E402
import ui  # noqa: E402
import rss_fetcher as rss  # noqa: E402
from rss_fetcher import Article, dedupe_articles  # noqa: E402
from summarizer import summarize  # noqa: E402

CHAT = 424242


def article(i: int, **kw) -> Article:
    base = dict(
        title=f"Notícia número {i} sobre o Brasil",
        link=f"https://exemplo.com/noticia-{i}",
        description=(
            "O governo anunciou a medida nesta terça-feira em Brasília. "
            "A decisão vale para todo o país a partir do próximo mês. "
            "Especialistas avaliam o impacto nos próximos dias."
        ),
        source="Portal Exemplo",
        published=datetime(2026, 12, 24, 21, 30, tzinfo=timezone.utc),
    )
    base.update(kw)
    return Article(**base)


class FakeQuery:
    def __init__(self, data: str):
        self.data = data
        self.message = MagicMock()
        self.message.chat_id = CHAT
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


def fake_context() -> MagicMock:
    ctx = MagicMock()
    ctx.user_data = {}
    ctx.bot = MagicMock()
    ctx.bot.send_message = AsyncMock()
    ctx.bot.send_chat_action = AsyncMock()
    ctx.application.job_queue.get_jobs_by_name.return_value = []
    ctx.application.job_queue.run_daily = MagicMock()
    return ctx


def fake_update(data: str) -> MagicMock:
    upd = MagicMock()
    upd.callback_query = FakeQuery(data)
    upd.effective_chat.id = CHAT
    return upd


def last_text(ctx) -> str:
    if ctx.bot.send_message.await_args_list:
        return ctx.bot.send_message.await_args_list[-1].kwargs.get("text", "")
    return ""


class TestInterface(unittest.TestCase):
    def test_menu_principal_layout(self):
        rows = ui.home_keyboard().inline_keyboard
        labels = [[b.text for b in row] for row in rows]
        self.assertEqual(labels[0], ["Últimas notícias"])
        self.assertEqual(labels[1], ["Resumo de notícias"])
        self.assertEqual(labels[2], ["Gerenciar fontes RSS", "Filtros e palavras-chave"])
        self.assertEqual(labels[3], ["Agendamentos", "Configurações"])
        self.assertEqual(labels[4], ["Ajuda"])
        for row in rows:
            for b in row:
                self.assertLessEqual(len(b.callback_data.encode()), 64)

    def test_submenus_tem_voltar(self):
        for kb in (
            ui.fontes_keyboard([]),
            ui.filtros_keyboard([], True),
            ui.agenda_keyboard("08:00", True),
            ui.config_keyboard(),
            ui.ajuda_keyboard(),
        ):
            datas = [b.callback_data for row in kb.inline_keyboard for b in row]
            self.assertIn("menu:home", datas)

    def test_paginacao(self):
        self.assertEqual(ui.page_count(0), 1)
        self.assertEqual(ui.page_count(3), 1)
        self.assertEqual(ui.page_count(8), 3)
        blocks = [f"b{i}" for i in range(8)]
        self.assertEqual(ui.page_slice(blocks, 2), ["b6", "b7"])
        kb = ui.news_keyboard(1, 3).inline_keyboard
        datas = [b.callback_data for row in kb for b in row]
        self.assertIn("news:page:0", datas)
        self.assertIn("news:page:2", datas)
        self.assertIn("news:refresh", datas)

    def test_dedupe_link_e_titulo(self):
        arts = [
            article(1),
            article(2, link="https://exemplo.com/noticia-1?utm_source=x"),
            article(3, title="Notícia número 1 sobre o Brasil"),
            article(4),
        ]
        self.assertEqual(len(dedupe_articles(arts)), 2)

    def test_resumo_curto_sem_inventar(self):
        bloco = asyncio.run(summarize(article(1), main.TIMEZONE))
        self.assertIn("<b>Notícia número 1", bloco)
        self.assertIn("Portal Exemplo", bloco)
        self.assertIn("24/12 às 17:30", bloco)  # UTC-4
        self.assertIn("Ler matéria", bloco)
        # no máximo título + 2 frases + rodapé
        self.assertLessEqual(len(bloco.splitlines()), 4)
        self.assertNotIn("📰", bloco)


class TestBancoEFluxos(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await db.init_db()
        async with __import__("aiosqlite").connect(db.DB_PATH) as conn:
            await conn.executescript(
                "DELETE FROM feeds; DELETE FROM settings; DELETE FROM sent_articles;"
            )
            await conn.commit()
        main._busy.clear()

    async def test_migracao_preserva_dados_antigos(self):
        # Simula banco da v1 (sem as colunas novas) com agendamento 08:00.
        path = os.path.join(_TMP, "legado.db")
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE feeds (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL,
                url TEXT NOT NULL, title TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
                UNIQUE(chat_id, url));
            CREATE TABLE settings (chat_id INTEGER PRIMARY KEY, schedule_time TEXT,
                filters TEXT NOT NULL DEFAULT '[]', updated_at TEXT NOT NULL);
            INSERT INTO feeds VALUES (1, 99, 'https://x/rss', 'X', '2026-01-01');
            INSERT INTO settings VALUES (99, '08:00', '["futebol"]', '2026-01-01');
            """
        )
        conn.commit(); conn.close()
        with patch.object(db, "DB_PATH", path):
            await db.init_db()
            settings = await db.get_settings(99)
            feeds = await db.list_feeds(99)
            schedules = await db.all_schedules()
        self.assertEqual(settings["schedule_time"], "08:00")
        self.assertEqual(settings["filters"], ["futebol"])
        self.assertTrue(settings["filters_enabled"])
        self.assertTrue(settings["schedule_enabled"])
        self.assertEqual(len(feeds), 1)
        self.assertEqual(schedules[0]["schedule_time"], "08:00")

    async def test_fontes_status_e_remocao_com_confirmacao(self):
        ctx = fake_context()
        await main.ensure_chat(CHAT)
        feeds = await db.list_feeds(CHAT)
        self.assertEqual(len(feeds), 3)  # padrão preservado

        # remover pede confirmação, não remove direto
        upd = fake_update(f"fontes:rm:{feeds[0]['id']}")
        await main.on_callback(upd, ctx)
        self.assertEqual(len(await db.list_feeds(CHAT)), 3)
        texto = upd.callback_query.edit_message_text.await_args.kwargs["text"]
        self.assertIn("Remover", texto)

        upd = fake_update(f"fontes:rmok:{feeds[0]['id']}")
        await main.on_callback(upd, ctx)
        self.assertEqual(len(await db.list_feeds(CHAT)), 2)

        # status atualiza e grava no banco
        with patch.object(main, "fetch_feed", new=AsyncMock(return_value=("T", [article(1)]))):
            await main.on_callback(fake_update("fontes:status"), ctx)
        restantes = await db.list_feeds(CHAT)
        self.assertTrue(all(f["last_status"] == "ok" for f in restantes))

    async def test_filtros_toggle_e_remover(self):
        ctx = fake_context()
        await db.save_settings(CHAT, "08:00", ["futebol", "economia"])
        await main.on_callback(fake_update("filtros:toggle"), ctx)
        s = await db.get_settings(CHAT)
        self.assertFalse(s["filters_enabled"])
        self.assertEqual(s["schedule_time"], "08:00")  # preservado
        await main.on_callback(fake_update("filtros:rm:0"), ctx)
        s = await db.get_settings(CHAT)
        self.assertEqual(s["filters"], ["economia"])

    async def test_agenda_toggle_preserva_horario_e_preset(self):
        ctx = fake_context()
        await db.save_settings(CHAT, "08:00", [])
        await main.on_callback(fake_update("agenda:toggle"), ctx)
        s = await db.get_settings(CHAT)
        self.assertFalse(s["schedule_enabled"])
        self.assertEqual(s["schedule_time"], "08:00")
        self.assertEqual(await db.all_schedules(), [])
        await main.on_callback(fake_update("agenda:set:18:00"), ctx)
        s = await db.get_settings(CHAT)
        self.assertEqual(s["schedule_time"], "18:00")
        self.assertTrue(s["schedule_enabled"])
        ctx.application.job_queue.run_daily.assert_called()

    async def test_cache_fresco_sem_aviso_ou_requisicao(self):
        url = "https://exemplo.com/feed"
        with patch.dict(rss._CACHE, {url: (rss.time.monotonic(), "Portal", [article(1)])}), \
                patch.object(rss.httpx, "AsyncClient") as client:
            items, warnings = await rss.fetch_many([{"url": url}])
            client.assert_not_called()
        self.assertFalse(warnings)
        self.assertNotIn("cache", await summarize(items[0]))

    async def test_fallback_fonte_idade_e_validade_sem_renovacao(self):
        url = "https://exemplo.com/feed"
        original = article(1, source="Portal & Cia")
        cached = (100.0, "Portal", [original])
        feeds = [{"url": url, "title": "Portal"}]
        with patch.dict(rss._CACHE, {url: cached}), patch.object(rss, "time") as clock, \
                patch.object(rss, "fetch_feed", side_effect=TimeoutError):
            clock.monotonic.return_value = 100 + rss.FALLBACK_MAX_AGE - 1
            items, warnings = await rss.fetch_many(feeds)
            self.assertFalse(warnings)
            self.assertIsNone(original.fallback_at)
            self.assertEqual(items[0].fallback_at, 100)
            with patch.object(main, "_collect", return_value=(items, [], {})), \
                    patch.object(main, "time_module", clock), patch("summarizer.time", clock):
                header, blocks, _, _, expires = await main.build_news(CHAT, False)
                self.assertIn("gerado em", header)
                self.assertNotIn("atualizado em", header)
                self.assertIn("Portal &amp; Cia", blocks[0])
                self.assertIn("cache de 59 min", blocks[0])
                self.assertEqual(expires, 100 + rss.FALLBACK_MAX_AGE)
            clock.monotonic.return_value = expires
            self.assertEqual(await rss.fetch_many(feeds), ([], ["Portal"]))
            self.assertNotIn(url, rss._CACHE)

    async def test_paginacao_nao_reexibe_fallback_expirado(self):
        ctx = fake_context()
        ctx.user_data.update(news_blocks=["velha"] * 6, news_expires=0, news_kind="latest")
        with patch.object(main, "show") as show:
            await main.show_news(ctx, CHAT, "latest", page=1)
            self.assertIn("expirou", show.await_args.args[2])
            self.assertNotIn("news_blocks", ctx.user_data)

    async def test_noticias_paginadas_e_resumo_sem_repetir(self):
        ctx = fake_context()
        await main.ensure_chat(CHAT)
        arts = [article(i) for i in range(8)]
        with patch.object(main, "fetch_many", new=AsyncMock(return_value=(arts, []))):
            await main.on_callback(fake_update("news:latest"), ctx)
            self.assertEqual(len(ctx.user_data["news_blocks"]), 8)
            # página 2 sem nova busca
            upd = fake_update("news:page:1")
            await main.on_callback(upd, ctx)
            texto = upd.callback_query.edit_message_text.await_args.kwargs["text"]
            self.assertIn("Notícia número 3", texto)
            # últimas não marca enviado; resumo marca e depois não repete
            self.assertEqual(await db.already_sent(CHAT, [a.link for a in arts]), set())
            await main.on_callback(fake_update("news:resumo"), ctx)
            self.assertEqual(len(await db.already_sent(CHAT, [a.link for a in arts])), 8)
            await main.on_callback(fake_update("news:resumo"), ctx)
            self.assertEqual(ctx.user_data["news_blocks"], [])
            self.assertIn("Nenhuma notícia nova", ctx.user_data["news_footer"])

    async def test_anti_duplicado(self):
        ctx = fake_context()
        self.assertTrue(main._acquire(CHAT))
        upd = fake_update("news:latest")
        await main.on_callback(upd, ctx)
        upd.callback_query.answer.assert_awaited()  # avisou, não buscou de novo
        main._release(CHAT)
        self.assertTrue(main._acquire(CHAT))
        main._release(CHAT)

    async def test_texto_pendente_adiciona_filtro_e_horario(self):
        ctx = fake_context()
        ctx.user_data["pending"] = "add_filter"
        upd = MagicMock()
        upd.effective_chat.id = CHAT
        upd.message.text = "tecnologia"
        upd.message.reply_text = AsyncMock()
        await main.on_text(upd, ctx)
        self.assertIn("tecnologia", (await db.get_settings(CHAT))["filters"])

        ctx.user_data["pending"] = "set_schedule"
        upd.message.text = "25:99"
        await main.on_text(upd, ctx)
        self.assertEqual(ctx.user_data.get("pending"), "set_schedule")  # pede de novo
        upd.message.text = "07:30"
        await main.on_text(upd, ctx)
        self.assertEqual((await db.get_settings(CHAT))["schedule_time"], "07:30")

    async def test_comandos_antigos_registrados(self):
        app = main.create_application()
        comandos = set()
        for handlers in app.handlers.values():
            for h in handlers:
                comandos |= set(getattr(h, "commands", []) or [])
        for esperado in ("start", "resumo", "add", "list", "remove", "agendar", "filtro", "ajuda"):
            self.assertIn(esperado, comandos)


if __name__ == "__main__":
    unittest.main()


class TestAdmin(unittest.TestCase):
    def test_parse_tolerante(self):
        self.assertEqual(main._parse_admin("123456789"), ({123456789}, set()))
        self.assertEqual(main._parse_admin("Id: 123456789"), ({123456789}, set()))
        self.assertEqual(main._parse_admin(" 123456789, 987654321 "), ({123456789, 987654321}, set()))
        self.assertEqual(main._parse_admin("@DiegoRicarte"), (set(), {"diegoricarte"}))
        self.assertEqual(main._parse_admin(""), (set(), set()))

    def test_is_admin_chat_user_username(self):
        with patch.object(main, "ADMIN_IDS", {111222333}), patch.object(main, "ADMIN_USERNAMES", set()):
            self.assertTrue(main.is_admin(111222333))
            self.assertTrue(main.is_admin(-100999, user_id=111222333))  # grupo
            self.assertFalse(main.is_admin(555666777, user_id=555666777))
        with patch.object(main, "ADMIN_IDS", set()), patch.object(main, "ADMIN_USERNAMES", {"diegoricarte"}):
            self.assertTrue(main.is_admin(555666777, username="DiegoRicarte"))
            self.assertTrue(main.is_admin(555666777, username="@diegoricarte"))
            self.assertFalse(main.is_admin(555666777, username="outro"))
        with patch.object(main, "ADMIN_IDS", set()), patch.object(main, "ADMIN_USERNAMES", set()):
            self.assertTrue(main.is_admin(555666777))  # sem config: aberto

    def test_resumo_nao_bloqueia_admin_e_limpa_pending(self):
        ctx = fake_context()
        ctx.user_data["pending"] = "set_schedule"
        upd = MagicMock()
        upd.effective_chat.id = CHAT
        upd.message.reply_text = AsyncMock()
        with patch.object(main, "ADMIN_IDS", {111222333}), \
             patch.object(main, "show_news", new=AsyncMock()) as show_news:
            asyncio.run(main.cmd_resumo(upd, ctx))
        show_news.assert_awaited_once()
        self.assertNotIn("pending", ctx.user_data)
        upd.message.reply_text.assert_not_awaited()
