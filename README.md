# Bot de Notícias do Telegram

Agregador e resumidor de notícias via feeds RSS para o Telegram
(**@noticiasoficialbot**). Compilado sob demanda e agendamento diário.

## Comandos

| Comando | O que faz |
|---|---|
| `/start` | Boas-vindas, cadastra as fontes padrão e mostra os botões |
| `/resumo` | Busca notícias novas nas suas fontes e manda o compilado |
| `/add <url_rss>` | Valida e cadastra uma fonte RSS |
| `/list` | Lista as fontes com botão inline de remover |
| `/remove <id>` | Remove uma fonte pelo id |
| `/agendar <HH:MM>` | Resumo diário automático nesse horário |
| `/agendar off` | Desliga o agendamento |
| `/filtro <palavra>` | Prioriza notícias com essa palavra (`listar`/`limpar` também) |
| `/ajuda` | Lista de comandos |

Notícias já enviadas não repetem (histórico por chat no SQLite). Mensagens
respeitam o limite de 4096 caracteres do Telegram, dividindo o compilado
quando necessário. Feed fora do ar ou XML quebrado vira aviso no fim do
resumo, sem travar o bot.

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

- `main.py` — handlers, JobQueue, botões inline, token do cofre
- `database.py` — SQLite assíncrono (`feeds`, `sent_articles`, `settings`)
- `rss_fetcher.py` — coleta RSS com httpx + feedparser
- `summarizer.py` — IA opcional (OpenAI/Gemini) + fallback extrativo
- `bot.db` — banco local (gerado na primeira execução)
