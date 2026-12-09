# ig-autopost

Programmazione e pubblicazione automatica di post Instagram (foto, caroselli, reel, storie) su
più account, usando **solo le API ufficiali di Meta** (Instagram API con Instagram Login,
Content Publishing). Interfaccia web installabile come app sul telefono, con notifiche push.

- **Stack:** Python 3.12, FastAPI, Jinja2 + HTMX, SQLAlchemy 2 (SQLite), structlog, `uv`.
- **Deploy:** container Docker su kingwin dietro Traefik, autodeploy a ogni push su `main`.
  Vedi [`deploy/DEPLOY.md`](deploy/DEPLOY.md).
- **Progetto e decisioni:** [`PLAN.md`](PLAN.md).

## Cosa fa

- Post programmati, subito o in bozza; lo stesso contenuto su più account in un colpo solo.
- Stati `draft → scheduled → publishing → published | failed | cancelled`, con riprova
  automatica (backoff esponenziale) per gli errori temporanei.
- Limite di pubblicazione di Instagram letto dall'API: quando è pieno il post viene
  **rimandato**, non fallisce.
- Nessuna doppia pubblicazione: lock nel database, passi salvati, ripresa dopo un crash e
  riconciliazione con i media già pubblicati.
- Modalità prova (`DRY_RUN` o per singolo post): tutti i controlli, nessuna pubblicazione.
- Opzioni di Instagram:
  - **post in collaborazione**: fino a 3 collaboratori, per foto, caroselli e reel;
  - **tag delle persone**: si tocca la foto nel punto giusto; nei video e nelle storie basta
    lo username;
  - **testo alternativo** delle foto;
  - per i reel: **copertina** o fotogramma, nome dell'audio, **reel di prova**.
- Dopo la pubblicazione:
  - **primo commento** automatico e **commenti disattivati**;
  - **statistiche** (visualizzazioni, account raggiunti, like, salvataggi…), aggiornate da
    sole per 30 giorni.
- Import di calendari CSV/YAML con anteprima riga per riga ([`examples/`](examples/)).
- Token cifrati (Fernet) e rinnovati da soli; log JSON senza token né URL firmati.
- Orari inseriti e mostrati in ora italiana, salvati in UTC (gestiti i cambi d'ora).

## Sviluppo in locale

```bash
uv sync                                   # dipendenze (anche quelle di sviluppo)
cp .env.example .env                      # poi:
uv run python -m cli gen-keys             #   incolla i valori in .env
uv run python -m cli hash-password        #   e l'hash in ADMIN_PASSWORD_HASH='…'
# in .env per lo sviluppo: APP_HOST=localhost:8000, DRY_RUN=true, MEDIA_URL_CHECK=false,
# DATABASE_URL=sqlite+aiosqlite:///./data/app.db
mkdir -p data && uv run python -m cli migrate
uv run uvicorn app.main:app --reload
```

Instagram non può scaricare i media da `localhost`: per pubblicare davvero serve l'app online
(o lo storage S3/R2 configurato).

## Controlli

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy app cli
uv run pytest --cov=app --cov=cli
```

Sono gli stessi che esegue la CI prima di ogni deploy (con soglia di copertura dell'80% su
`app/domain` e `app/meta`).

## Comandi (CLI)

`uv run python -m cli --help` in locale, oppure sul server
`docker compose exec app python -m cli --help`:

| Comando | A cosa serve |
|---|---|
| `gen-keys` / `hash-password` | secret per `.env` e hash della password di accesso |
| `migrate` | aggiorna lo schema del database (lo fa anche il container all'avvio) |
| `import FILE [--apply]` | importa un calendario; senza `--apply` mostra solo il report |
| `list-posts`, `retry ID` | elenco dei post, riprova di un post fallito |
| `refresh-tokens`, `rotate-key` | rinnovo dei token, ricifratura con una chiave nuova |
| `purge-media`, `tick` | pulizia dei media, un giro manuale dello scheduler |
| `backup --out -` | copia consistente del database (usata dal backup notturno) |

## Struttura

```
app/        domain/ (stati, orari)  meta/ (client e publisher)  media/  scheduler/
            services/  db/ (modelli, migrazioni)  auth/  web/ (route, template, PWA)
cli/        comandi di manutenzione
deploy/     Dockerfile, docker-compose.yml, DEPLOY.md, hook di backup
tests/      unit/ e integration/ (Meta simulata con respx, nessuna chiamata reale)
```
