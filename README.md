# Bot de Notícias do Telegram

Central de notícias via feeds RSS para o Telegram (**@noticiasoficialbot**),
com menu Inline Keyboard, notícias paginadas e painéis de fontes, filtros e
agendamentos. Visual minimalista, resumos curtos e sem inventar fatos:
o texto vem das próprias fontes.

## Menu

`/start` ou `/menu` abre a **Central de Notícias**:

- **Últimas notícias** — manchetes recentes, 3 por página, com Atualizar
- **Resumo de notícias** — só o que ainda não foi enviado (não repete)
- **Gerenciar fontes RSS** — adicionar, listar com status, remover com confirmação
- **Filtros e palavras-chave** — adicionar/remover, ativar/desativar, limpar
- **Agendamentos** — ativar/desativar e trocar o horário do resumo diário
- **Configurações** e **Ajuda**

Cada notícia: título em negrito, resumo curto, fonte e data/hora discretos
e link **Ler matéria** para o original. Duplicadas (mesmo link ou título)
são removidas, e toques repetidos durante uma busca são ignorados.

## Comandos (preservados)

| Comando | O que faz |
|---|---|
| `/start` · `/menu` | Central de notícias (cadastra as fontes padrão no 1º uso) |
| `/resumo` | Notícias novas agora, paginadas |
| `/add <url_rss>` | Valida e cadastra uma fonte RSS |
| `/list` | Painel de fontes |
| `/remove <id>` | Remove uma fonte pelo id |
| `/agendar <HH:MM>` | Resumo diário automático nesse horário |
| `/agendar off` | Pausa o agendamento (horário fica salvo) |
| `/filtro <palavra>` | Prioriza notícias com essa palavra (`listar`/`limpar` também) |
| `/cancelar` | Cancela o que o painel estiver pedindo |
| `/ajuda` | Lista de comandos |

Notícias já enviadas não repetem (histórico por chat no SQLite). Feed fora
do ar ou XML quebrado vira aviso discreto, sem travar o bot. Migrações do
banco são aditivas: fontes, histórico e agendamentos antigos são preservados.

Testes locais (sem polling): `.venv/bin/python -m unittest discover -s tests -v`

## Fontes padrão

BBC Brasil, CNN Brasil e Metrópoles (testadas nesta VM em 23/12/2026).
Alguns portais (G1, UOL, Folha, R7, Exame) retornaram **403 do proxy de
saída desta VM** — o bot avisa e segue com as outras fontes; rodando fora
daqui, esses feeds tendem a funcionar normalmente pelo `/add`.

## Resumo com IA (opcional)

Por padrão o resumo é **extrativo e grátis**: usa as frases da própria
descrição do feed, sem inventar fatos. Para usar IA, configure no `.env`:

```ini
AI_PROVIDER=openai   # ou gemini
AI_API_KEY=sua-chave
AI_MODEL=            # opcional: gpt-4o-mini / gemini-2.0-flash
```

As chamadas vão direto aos endpoints oficiais via `httpx` (sem SDK pesado).
Se a IA falhar, o bot cai para o resumo extrativo automaticamente.

## Como rodar

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # preencha TELEGRAM_BOT_TOKEN fora da VM do Muse
.venv/bin/python main.py
```

Nesta VM, o token vive no cofre do Muse (`custom.telegram-bot`) e nunca é
escrito em arquivo: deixe `TELEGRAM_BOT_TOKEN` vazio e use `./start.sh`.
O bot roda como processo `nohup` (sem systemd nesta VM), então **não
sobrevive a restart da VM** — rode `./start.sh` de novo depois.

## Render free + UptimeRobot (24h fora da VM)

Preparado, **sem deploy feito**: `render.yaml` (Blueprint), `app.py`
(Flask com health-check em `/` e o bot em thread com retry) e
`gunicorn.conf.py` (bind na `$PORT`, **1 worker** — dois workers = duas
threads de polling brigando com erro 409 no Telegram).

1. No Render: New → Blueprint/Web Service a partir do repo, plano Free.
2. Env var `TELEGRAM_TOKEN` preenchida **no painel** (no `render.yaml`
   está `sync: false`, nunca vai para o git).
3. Deploy → testar `https://<serviço>.onrender.com/` (JSON `status: ok`)
   e `/start` no Telegram. **Pare o bot da VM antes** — só uma instância
   pode fazer polling por vez.
4. UptimeRobot: monitor HTTP(s) na URL pública, intervalo de 5 min,
   para o free tier não hibernar (~15 min sem tráfego; cold start ~50s).

Limites honestos: disco efêmero — `bot.db` zera em restart/deploy
(fontes/agendamento voltam ao padrão; banco externo tipo Supabase/Neon
resolveria); ping anti-hibernação é área cinzenta dos termos do Render e
não garante 100% de uptime.

Teste local do health-check sem abrir polling:
`DISABLE_BOT=1 PORT=10000 .venv/bin/python app.py`

## Estrutura

- `main.py` — handlers, painéis, paginação, JobQueue, token do cofre
- `ui.py` — textos e Inline Keyboards (visual minimalista)
- `database.py` — SQLite assíncrono (`feeds`, `sent_articles`, `settings`)
- `rss_fetcher.py` — coleta RSS com httpx + feedparser, cache e anti-duplicadas
- `summarizer.py` — resumo curto: IA opcional (OpenAI/Gemini) + fallback extrativo
- `tests/` — testes locais da interface e dos fluxos
- `bot.db` — banco local (gerado na primeira execução)
