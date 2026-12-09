# PLAN — ig-autopost

Bot di autopublishing per Instagram (post, carousel, Reel, storie opzionali) con interfaccia web
FastAPI + Jinja2 + HTMX, deployato su **kingwin** dietro Traefik. Solo Instagram Graph API ufficiali.

> Stato: **rev. 2, con le decisioni D1–D9 prese** (§13). Nessun codice è stato scritto.

---

## Aggiornamenti dalla Fase 2 (verifica sulla documentazione Meta, dicembre 2026)

- **Versione API:** ora l'ultima è la **v27.0** ed è il default di `META_API_VERSION`.
- **Upload resumable dei Reel:** è documentato **solo con Facebook Login**. Con Instagram Login
  si usa `video_url` (Meta scarica il file dall'URL firmato). Ho tolto il flag
  `META_REELS_RESUMABLE`. Limiti dei Reel: 3 s–15 min, 300 MB.
- **Limite 24h:** la documentazione dice 100 in un punto e 50 in un altro, e
  `content_publishing_limit` oggi restituisce `quota_total: 50`. Il codice usa **il valore
  restituito dall'API**, non una costante.
- **Carousel:** la documentazione parla di 20 elementi, ma l'errore 2207028 dice "massimo 10".
  Il massimo resta a **10**, come nel brief.
- **`is_ai_generated`:** esiste. Si invia solo sul container padre (sui figli del carousel Meta
  dà errore).
- **Polling dei container:** Meta consiglia circa 1 richiesta al minuto per 5 minuti. Usiamo
  intervalli crescenti 2→60 s, fino a `META_CONTAINER_TIMEOUT_S`.

## Funzioni aggiunte dopo la Fase 6 (tag, collaborazioni, commenti, statistiche)

Verificate sul riferimento Meta v27.0 (`POST /<IG_ID>/media`, IG Media, Insights, Comments):

- **Tag delle persone (`user_tags`):**
  - foto (anche negli elementi di un carosello): username + x/y obbligatori;
  - storie: x/y facoltativi;
  - video e reel: solo username.
- **Collaboratori (`collaborators`):** fino a 3 username, per foto, caroselli e reel. Il
  riferimento li elenca senza dire se valgano con Instagram Login; la *lettura* dei
  collaboratori invece è indicata come «solo Facebook Login». Se Meta li rifiuta, il post
  fallisce con il messaggio di Meta e basta riprovarlo senza collaboratori. **Da verificare
  col primo post reale.**
- **Opzioni dei reel:** `cover_url` (foto caricata, JPEG; se c'è, `thumb_offset` non si
  invia), `thumb_offset`, `audio_name`, `trial_params.graduation_strategy`
  (`MANUAL` | `SS_PERFORMANCE`).
- **Testo alternativo (`alt_text`):** solo per le foto, non per storie e reel.
- **Primo commento e commenti disattivati:**
  - partono dopo la pubblicazione, nello stesso giro dello scheduler;
  - non rendono mai `failed` un post già pubblicato;
  - in caso di errore: 5 tentativi con attesa crescente, poi una notifica;
  - l'id del commento viene salvato subito, così il commento non si ripete.
- **Statistiche:**
  - `like_count` e `comments_count`, più gli insights per formato (feed, reel, storia);
  - aggiornate ogni 3 ore nelle prime 48, poi una volta al giorno, fino a 30 giorni;
  - per le storie solo nelle prime 24 ore;
  - se una metrica non è disponibile, si richiedono una alla volta e si tiene quello che c'è.
- **Permessi:**
  - `instagram_business_manage_comments` e `instagram_business_manage_insights` vengono
    richiesti al collegamento ma sono facoltativi;
  - se mancano, l'account NON diventa "da ricollegare".
- **Rimasto fuori:**
  - prodotti, partnership a pagamento, sondaggi: solo con Facebook Login;
  - luogo (`location_id`): serve la ricerca delle Pagine Facebook;
  - eliminazione dei post: con Instagram Login non è disponibile.
- **Asset statici:** la versione è un hash dei file, usato nelle pagine e nel service worker.
  Così telefoni e PWA scaricano subito JS e CSS nuovi dopo un deploy.

## Scelte prese in Fase 5

- **Immagine:** `python:3.12-slim-bookworm` con venv creato da `uv` (solo dipendenze di
  produzione), utente 10001, nessun pacchetto di sistema aggiuntivo (le wheel di `pymediainfo` e
  `pillow-heif` includono già le librerie). All'avvio: `cli migrate`, poi un solo worker uvicorn.
- **Compose:** come il template ma senza Postgres; in più `no-new-privileges`, `cap_drop: ALL`,
  limiti 768 MB / 1 CPU, rotazione dei log Docker, `stop_grace_period` di 30 s.
- **CI:** gira anche sulle pull request (solo controlli). Dopo il build l'immagine viene avviata
  nel runner per verificare `/health`, il backup e l'utente non root, *prima* del deploy.
- **Backup:** l'hook è un `backup.sh` nella cartella dell'app. Il `backup.sh` sul server
  aveva **già** un hook equivalente (aggiunto per pellewallet, file `<app>-<data>.dump.gz`),
  diverso dalla copia locale da cui era partito D5: la patch della piattaforma non serve e
  non è stata applicata.
- **SSH:** chiave dedicata `igautopost_deploy` per la CI (separata da quella di Viking Island).

## Scelte prese in Fase 4

- **Conferme:** le azioni distruttive (annulla, disattiva, pubblica ora) chiedono un secondo
  tocco sul pulsante invece di un popup del browser.
- **Nessuno script inline:** la CSP ammette solo i file dell'app (HTMX servito da noi, senza
  CDN); niente `hx-on` né `eval`.
- **Account e OAuth:** il callback è esente dal login, ma accetta solo lo `state` monouso salvato
  nella sessione di chi ha avviato il collegamento.
- **Sessioni:** cambiando la password, tutte le sessioni aperte decadono.
- **Offline:** il service worker mette in cache solo CSS, JS e icone, mai le pagine con i dati.

## Scelte di comportamento prese in Fase 3

- **Token scaduto durante una pubblicazione:** il post va in `failed`, l'account in
  `needs_reauth` e parte una notifica. Dopo aver ricollegato l'account basta premere "Riprova".
  Un retry automatico a vuoto finirebbe solo per esaurire i tentativi.
- **Media:** all'upload un file viene solo normalizzato (conversione JPEG, lettura dei metadati
  video). Le proporzioni si controllano per formato alla creazione del post e di nuovo prima di
  pubblicare. Due upload identici diventano un solo file.
- **Pulizia del disco:** vengono cancellati i media dei post pubblicati o annullati da più di
  `MEDIA_RETENTION_DAYS` e gli upload mai usati da più di 2 giorni. I media dei post falliti
  restano, così si possono riprovare.
- **Import:** dalla CLI accetta file locali e URL https; dall'interfaccia web solo URL https.
  L'import è tutto o niente: se un media non va bene, non viene creato nessun post.
- **Ripresa dopo un crash:** l'id del media viene salvato appena Meta conferma la
  pubblicazione, quindi un crash subito dopo non porta mai a ripubblicare.

## 0. Cosa ho verificato prima di scrivere il piano

Fonti lette: la copia locale della piattaforma nel repo di Viking Island
(`~/Desktop/vikingisland/vkiland/deploy/`: `apps/_template`, `platform/docker-compose.yml`,
`platform/bin/deploy-app.sh`, `platform/bin/backup.sh`, `.github/workflows/deploy.yml`) e la
documentazione Meta sul Content Publishing. Sul server non ho eseguito nessun comando.

| Tema | Cosa dice il brief | Cosa ho trovato | Scelta proposta |
|---|---|---|---|
| Cert resolver Traefik | `letsencrypt` | La piattaforma definisce `--certificatesresolvers.le…` e il template usa `tls.certresolver: le` | Uso **`le`**. In DEPLOY.md metto un `grep` sul server per controllarlo prima dell'`up` (la copia locale potrebbe non coincidere con quella sul server) |
| Reti | `edge` + `internal` | `edge` è `external: true` (creata dalla piattaforma), `internal` è `internal: true` (senza uscita verso internet) | L'app sta su `edge` (Traefik + uscita verso Meta) e su `internal`, come nel template. **Nessun servizio `db`**: con SQLite il DB è un file nel volume `/data` |
| Template | partire da `_template` | Il template contiene un servizio `db` Postgres e `POSTGRES_PASSWORD` | Tolgo `db`, `depends_on` e `POSTGRES_PASSWORD`. Il resto resta come nel template |
| Health check del deploy | `/health` | `deploy-app.sh` aspetta che **tutti i container** dello stack siano `healthy` (timeout 120 s) e fa rollback al `IMAGE_TAG` precedente | `HEALTHCHECK` nel compose che chiama `/health` dall'interno del container; la CI rifà la verifica in HTTPS da fuori |
| Backup | volume SQLite in `/srv/backups` | `backup.sh` salva solo le app con un servizio `db` (`pg_dumpall`) e la retention cancella solo `*.sql.gz` | Oggi **ig-autopost non verrebbe salvato**. Serve una modifica a `backup.sh`: da decidere insieme (§13, D5) |
| Versione API Meta | in config | La Graph API più recente documentata è la **v26.0** (29/07/2026). Un changelog cita una v27.0 non confermata | `META_API_VERSION=v26.0` di default in `.env.example`. La ricontrollo all'inizio della Fase 2 |
| Reel | upload resumable? | `upload_type=resumable` su `rupload.facebook.com` permette Reel più lunghi e l'upload diretto del file. Non è chiaro se funziona con *Instagram Login* (gli esempi usano host `graph.facebook.com`) | Percorso principale: **`video_url`** (Meta scarica dal nostro URL firmato). Il resumable resta dietro un flag e viene provato in Fase 2. Vedi §5.4 |
| Limite pubblicazioni | 100 / 24 h | Confermato: 100 post via API in una finestra mobile di 24 h, letto da `content_publishing_limit` | Come da brief |

---

## 1. Architettura

```
Browser (telefono / Mac)
   │ HTTPS
   ▼
Traefik (rete edge, cert resolver `le`)  ── router igautopost-web ──►  container igautopost-web
                                                                     ┌───────────────────────────────┐
                                                                     │ uvicorn --workers 1           │
                                                                     │  FastAPI                      │
                                                                     │   ├─ web (Jinja2 + HTMX)      │
                                                                     │   ├─ auth (login, OAuth Meta) │
                                                                     │   ├─ /media/* URL firmati ◄───┼── Meta scarica i media da qui
                                                                     │   └─ lifespan → scheduler     │
                                                                     │        (task asyncio, 30 s)   │
                                                                     │  SQLite WAL + media → /data   │
                                                                     └──────────────┬────────────────┘
                                                                                    │ httpx
                                                                                    ▼
                                                                       graph.instagram.com / graph.facebook.com
```

- **Un solo processo**: web, scheduler e serving dei media stanno nello stesso uvicorn. Nessun
  Redis, Celery o cron esterno.
- **Volume `/data`**: `app.db` (+ `-wal`/`-shm`) e `media/` (upload locali). Utente non root
  (uid 10001).
- **Nessuna chiamata a Meta dal browser.** Il browser parla solo con il backend.

---

## 2. Decisione chiave: quale login Meta usare

Ci sono due varianti dell'API:

| | **Instagram API con Instagram Login** (consigliata) | Instagram API con Facebook Login |
|---|---|---|
| Host | `graph.instagram.com` | `graph.facebook.com` |
| Pagina Facebook collegata | **non serve** | obbligatoria per ogni account |
| Tipi di account | Business e **Creator** | Business e Creator |
| Scope | `instagram_business_basic`, `instagram_business_content_publish` | `instagram_basic`, `instagram_content_publish`, `pages_show_list`, `pages_read_engagement`, `business_management` |
| Token | long-lived 60 giorni, rinnovabile con `ig_refresh_token` | token utente/pagina long-lived |

Scelta (D1): **Instagram Login**. È più semplice, non richiede di creare 4 pagine Facebook e copre tutti
i formati richiesti. Il client Meta è scritto con l'host e il flusso OAuth dietro un'interfaccia,
così Facebook Login si può aggiungere senza riscrivere il codice (per esempio se il resumable dei
Reel funzionasse solo lì).

Le API di pubblicazione non funzionano sugli account personali. Tutti e 4 gli account sono già
**Business** (D2), quindi va bene, storie comprese.

**App Meta in modalità Development:** dato che gli account sono tuoi, basta aggiungerli come
*Instagram tester* dell'app e accettare l'invito. Non serve l'App Review finché l'app pubblica solo
sui tuoi profili. Lo documento nel README.

---

## 3. Modello dati (SQLAlchemy 2.x, portabile su Postgres)

Regole di portabilità: solo tipi generici (`String`, `Text`, `Integer`, `DateTime(timezone=True)`,
`JSON`, `Enum` come stringa). Nessun SQL specifico di SQLite. Migrazioni Alembic con
`render_as_batch=True` (serve per gli `ALTER` su SQLite e non ha effetto su Postgres). Il WAL e
`busy_timeout` si impostano con un listener `connect` solo quando il dialetto è SQLite. Tutti gli
orari sono **UTC** nel DB.

```
accounts
  id, name, ig_user_id (unique), username, account_type (BUSINESS|CREATOR),
  token_encrypted (Fernet), token_expires_at, token_refreshed_at,
  scopes (JSON), timezone (default Europe/Rome),
  status (active|needs_reauth|disabled), last_checked_at, created_at

media_assets
  id, kind (image|video), store (local|s3), storage_key, original_filename,
  mime, size_bytes, width, height, duration_s, codec, sha256, created_at
  -- risultato della validazione salvato in JSON (validation)

posts                                  -- un post = un account (vedi nota sotto)
  id, batch_id (UUID: post creati insieme su più account), account_id FK,
  format (photo|carousel|reel|story), caption, is_ai_generated (default false),
  scheduled_at (UTC), status, dry_run (bool),
  attempts, next_attempt_at, last_error_code, last_error_message,
  lock_token, locked_until,             -- lock di pubblicazione
  container_id, children_container_ids (JSON), publish_step,   -- per riprendere dopo un riavvio
  ig_media_id, permalink, published_at, created_at, updated_at

post_media (post_id, media_asset_id, position)     -- ordine degli elementi del carousel

publish_attempts                       -- storico completo dei tentativi
  id, post_id, started_at, finished_at, outcome (ok|transient_error|permanent_error|deferred_quota),
  step, meta_error_code, meta_error_subcode, meta_fbtrace_id, request_id, message

push_subscriptions                     -- dispositivi iscritti alle notifiche push (PWA)
  id, endpoint (unique), p256dh, auth, user_agent, created_at, last_success_at, failures

events                                 -- log della pagina "Log" e delle notifiche
  id, ts, level, kind (scheduler|publish|token|quota|auth), account_id, post_id, message, data (JSON)

scheduler_state (singleton)            -- heartbeat per la dashboard
  last_tick_at, last_tick_duration_ms, instance_id
```

**Selezione multipla di account:** "Nuovo post" con 3 account crea **3 righe `posts`** con lo
stesso `batch_id` e gli stessi media. Ogni account ha il suo stato, i suoi retry e il suo limite:
se un account fallisce, gli altri non ne risentono. L'interfaccia raggruppa le righe per
`batch_id`.

---

## 4. State machine

```
draft ──► scheduled ──► publishing ──► published
  │          │  ▲            │
  │          │  └────────────┤  errore transitorio o limite 24h raggiunto:
  │          │               │  torna a `scheduled` con next_attempt_at (backoff o fine finestra)
  │          ▼               └──► failed   (errore permanente, validazione, tentativi esauriti)
  └──────► cancelled
```

- Le transizioni sono definite **in un solo posto** (`domain/state.py`). Una transizione non
  ammessa solleva `InvalidTransition`, ed è testata in modo esaustivo su tutte le coppie di stati.
- **Modifica e annullamento** sono permessi solo in `scheduled` (e `draft`). Un post `publishing`
  non è modificabile.
- `failed → scheduled` resta possibile solo con un'azione esplicita "riprova" nella UI, che azzera
  i tentativi. Non è automatico.
- Rimandato per limite ≠ fallito: lo stato torna `scheduled` e l'evento `deferred_quota` viene
  salvato nei tentativi.

---

## 5. Integrazione Meta (`app/meta/`)

### 5.1 Client
- `MetaClient` asincrono su `httpx.AsyncClient`, con base URL e versione da config
  (`META_GRAPH_HOST`, `META_API_VERSION`).
- Il token passa come header `Authorization: Bearer …`, mai nella query string, così non finisce
  nei log di accesso.
- Ogni chiamata genera un `request_id` (uuid4) e lo logga con metodo, path *senza* query, status,
  durata, `x-fb-trace-id`, `x-app-usage` e `x-business-use-case-usage`.
- Timeout espliciti (connect 5 s, read 30 s). Gli errori di rete diventano `MetaTransientError`.

### 5.2 Classificazione degli errori (`meta/errors.py`)
| Classe | Casi (codice/subcode Meta) | Comportamento |
|---|---|---|
| `TokenExpiredError` | 190 (e subcode 463/467) | niente retry, account → `needs_reauth`, notifica |
| `PermissionError` | 10, 200-299 | niente retry, post `failed` con messaggio chiaro |
| `RateLimitError` | 4, 17, 32, 613, 80002 | retry con backoff (minimo indicato da `x-app-usage`) |
| `MediaFetchError` | errori 2207xxx di download o formato del media | niente retry se il formato è sbagliato; 1 retry se l'URL non era raggiungibile |
| `ContainerError` | `status_code=ERROR` | niente retry, messaggio di Meta salvato |
| `ContainerExpired` | `status_code=EXPIRED` | ricrea il container (1 volta) |
| `MetaTransientError` | 1, 2, `is_transient=true`, 5xx, timeout | retry con backoff |
| `ValidationError` (nostro) | validazione locale fallita | niente retry, nessuna chiamata a Meta |

La tabella definitiva dei codici viene ricontrollata sulla documentazione della v26 in Fase 2.

### 5.3 Flusso di pubblicazione (`meta/publisher.py`)
1. **Verifica permessi**: `GET /me?fields=user_id,username,account_type` + scope del token.
   La risposta viene tenuta in cache 10 minuti per account.
2. **Limite 24h**: `GET /{ig-user-id}/content_publishing_limit?fields=quota_usage,config`. Se
   `quota_usage >= quota_total`, il post viene rimandato (§6.3).
3. **Container**:
   - foto: `POST /{ig}/media` con `image_url`, `caption`
   - carousel: un figlio per elemento (`is_carousel_item=true`, `image_url` o
     `video_url`+`media_type=VIDEO`), poi il padre con `media_type=CAROUSEL` e
     `children=id1,id2,…`
   - Reel: `media_type=REELS`, `video_url`, `caption`, `share_to_feed`
   - storia: `media_type=STORIES` con `image_url` o `video_url`
   - `is_ai_generated` viene inviato solo se attivo (e solo se il campo è supportato nella
     versione configurata)
4. **Polling** di `GET /{container}?fields=status_code,status` ogni 5→10→20 s (massimo
   `META_CONTAINER_TIMEOUT_S`, default 600 s per i video) finché arriva `FINISHED`.
   `ERROR` e `EXPIRED` sono gestiti come in tabella.
5. **Pubblicazione**: `POST /{ig}/media_publish?creation_id=…`.
6. **Risultato**: `GET /{media-id}?fields=permalink` (se fallisce, il post resta comunque
   `published`).

Ogni passo salva `publish_step` e `container_id` nel DB **prima** di andare avanti. Serve a
riprendere dopo un riavvio (§6.2).

### 5.4 Reel e upload resumable
- Percorso di default: `video_url` puntato al nostro URL firmato. Meta scarica il file, il server
  non fa upload in uscita e usa pochissima CPU.
- `META_REELS_RESUMABLE=false` (flag): in Fase 2 provo `upload_type=resumable` con
  Instagram Login. Se funziona, lo attivo per i video oltre il limite del `video_url`. Se non
  funziona, lo documento come limite noto.

### 5.5 OAuth (Instagram Login)
- `GET /auth/meta/start` (con login): genera `state` casuale, lo salva in sessione e fa redirect a
  `https://www.instagram.com/oauth/authorize?client_id…&redirect_uri=https://{APP_HOST}/auth/meta/callback&scope=…&state=…`
- `GET /auth/meta/callback` (pubblica, ma accetta solo uno `state` valido legato alla sessione):
  scambia il `code` con un token short-lived, poi con un long-lived (`ig_exchange_token`), legge
  `/me`, cifra il token e salva l'account. Se `ig_user_id` esiste già, aggiorna il token.
- **Refresh**: un job interno allo scheduler (una volta ogni 6 h) rinnova i token che scadono entro
  `TOKEN_REFRESH_DAYS_BEFORE` (default 10) con `GET /refresh_access_token?grant_type=ig_refresh_token`.
  Se il rinnovo fallisce, l'account passa a `needs_reauth` e la dashboard lo segnala.

### 5.6 Test del client
Tutti con `respx`: casi di successo per ciascun formato, ogni classe di errore, polling
`IN_PROGRESS→FINISHED`, `ERROR`, `EXPIRED`, rate limit con header, refresh del token, e un test che
verifica che **il token non compaia mai** nei log catturati né nei messaggi di eccezione.

---

## 6. Scheduler (`app/scheduler/`)

### 6.1 Loop
- Viene avviato nel `lifespan` come `asyncio.Task` e fermato con un `Event` allo shutdown (il
  passo in corso finisce, poi il loop esce).
- A ogni tick (`SCHEDULER_INTERVAL_S=30`) seleziona i candidati:
  `status='scheduled' AND scheduled_at<=now AND (next_attempt_at IS NULL OR next_attempt_at<=now)`
  più i lock scaduti: `status='publishing' AND locked_until<now`.
- I post vengono pubblicati **in sequenza**, al massimo `SCHEDULER_BATCH=5` per tick. Con 1 vCPU
  il parallelismo non serve e un riavvio interrompe meno lavoro.
- Il job di refresh dei token gira nello stesso loop, ogni 6 ore.
- Ogni tick aggiorna l'heartbeat in `scheduler_state`. La dashboard mostra "ultimo tick N s fa" e
  diventa rossa oltre i 2 minuti.

### 6.2 Lock senza doppie pubblicazioni
- **Acquisizione atomica** con una sola `UPDATE` condizionale, che funziona allo stesso modo su
  SQLite e Postgres:
  ```sql
  UPDATE posts SET status='publishing', lock_token=:t, locked_until=:now+:ttl
  WHERE id=:id AND (status='scheduled' OR (status='publishing' AND locked_until<:now))
  ```
  Il lock è acquisito solo se `rowcount == 1`. Un secondo worker ottiene 0 e passa oltre.
- Ogni scrittura successiva include `WHERE lock_token=:t`. Se un altro worker ha preso il post
  dopo un timeout, le scritture del primo non hanno effetto.
- Il `locked_until` viene rinnovato durante il polling dei container lunghi.
- **Recupero dopo un riavvio** (lock scaduto con `container_id` già salvato):
  1. se `publish_step=publish_sent` o il container risulta `status_code=PUBLISHED`, **non
     ripubblica**: recupera `ig_media_id` dai media recenti dell'account (confronto per
     `creation_id` o timestamp e didascalia) e chiude come `published`;
  2. se il container è `FINISHED` ma non pubblicato, salta direttamente a `media_publish`;
  3. se è `IN_PROGRESS`, riprende il polling; se è `EXPIRED`, lo ricrea.
- Test: due "worker" concorrenti sullo stesso DB (due sessioni o task) non pubblicano mai due
  volte, con `media_publish` mockato chiamato esattamente una volta; poi un "crash" simulato dopo
  ogni passo seguito dal riavvio del loop.

### 6.3 Retry e limite
- Backoff esponenziale con jitter: `base 60 s × 2^(n-1)`, massimo 1 h, al massimo
  `PUBLISH_MAX_ATTEMPTS=5`, poi `failed`.
- Gli errori permanenti (validazione, permessi, token, container `ERROR`) vanno subito a `failed`.
- **Limite raggiunto**: il post torna `scheduled` con `next_attempt_at` = momento in cui si libera
  il primo slot. Se l'API non dà l'informazione, si usa +30 min, oltre a un controllo locale
  (pubblicati nelle ultime 24 h dal nostro DB). Non consuma tentativi.
- **Dry-run** (`DRY_RUN=true` globale, oppure per singolo post): esegue validazione, controllo
  permessi e controllo del limite in sola lettura, poi simula container, polling e pubblicazione
  con id finti (`dryrun_…`). Nessuna `POST` verso Meta. Stato `published` con badge "dry-run".

---

## 7. Media (`app/media/`)

### 7.1 Store
```python
class MediaStore(Protocol):
    async def save(self, stream, filename, mime) -> StoredMedia
    def public_url(self, key, ttl_s) -> str     # URL che Meta può scaricare
    async def open(self, key) -> AsyncIterator[bytes]
    async def delete(self, key) -> None
```
- `LocalMediaStore`: file in `/data/media/<yyyy>/<mm>/<uuid>.<ext>`. Gli URL hanno la forma
  `https://{APP_HOST}/media/<key>?exp=…&sig=…`, con HMAC-SHA256 calcolato su `MEDIA_SIGNING_KEY`.
  La route `/media/*` è **esente dal login ma richiede la firma** (scadenza default 24 h, quanto
  dura un container). Supporta `HEAD` e `Range` (Meta li usa per i video).
- `S3CompatibleMediaStore` (R2, S3, B2): presigned GET URL. La dipendenza S3 (`aioboto3`) è un
  extra opzionale (`uv sync --extra s3`), con import lazy: se il backend è `local`, l'immagine non
  la carica.
- **Retention**: i media dei post `published` o `cancelled` vengono cancellati dopo
  `MEDIA_RETENTION_DAYS` (default 7). Il disco del server è da 30 GB condivisi.

### 7.2 Validazione (`media/validate.py`) prima di ogni pubblicazione
- **Foto** (D8: **massima qualità**): le leggo con Pillow (formato, dimensioni, rapporto).
  - Un JPEG già conforme viene pubblicato **così com'è, byte per byte**, senza ricompressione.
  - PNG, HEIC (iPhone, tramite `pillow-heif`) o WebP vengono convertiti **una sola volta** in JPEG
    con qualità 95, chroma **4:4:4** (nessun sottocampionamento del colore), conversione in sRGB
    dal profilo ICC e rotazione EXIF applicata.
  - Si ridimensiona solo se il lato lungo supera 1440 px (Instagram scalerebbe comunque), con
    Lanczos. Così il ridimensionamento è di qualità e non lo lascia fare a Instagram.
  - Rapporto 4:5–1.91:1 per il feed, massimo 8 MB. Un rapporto fuori range viene rifiutato con
    l'indicazione del crop: nessun ritaglio automatico che tagli la foto a sorpresa.
- **Video**: le leggo con **`pymediainfo` (libmediainfo)**, che pesa pochi MB contro i circa
  300 MB di ffmpeg. Contenitore MP4/MOV, video H.264 (o HEVC), audio AAC, durata e rapporto:
  Reel 3 s–(15 min con resumable / limite `video_url`), 9:16 consigliato; video nel carousel
  ≤ 60 s. Dimensione sotto il limite configurato. **Nessuna transcodifica sul server**: con
  1 vCPU sarebbe troppo pesante e ogni ricodifica perde qualità. Il video originale arriva a Meta
  intatto. Un file non conforme viene rifiutato con un messaggio chiaro che indica le impostazioni
  di export consigliate (H.264, 1080×1920, 30 fps, AAC 48 kHz).
- **URL raggiungibile**: `HEAD` (fallback a `GET` con `Range: bytes=0-0`) sull'URL pubblico,
  con controllo di 200/206, `Content-Type` e `Content-Length`.
- I limiti numerici stanno in una tabella in `media/limits.py`, ricontrollata sulla
  documentazione in Fase 2, e non sparsi nel codice.
- Se la validazione fallisce, il post va a `failed` con il motivo e **zero chiamate a Meta**
  (verificato con `respx` in modalità `assert_all_called=False` e nessuna route registrata).

---

## 8. Interfaccia web (`app/web/`)

**Tecnologia**: Jinja2 + HTMX (vendorizzato in `static/`, nessuna CDN), più un unico `app.js` di
circa 3 KB per anteprima, contatore caratteri e barra di avanzamento dell'upload (evento
`htmx:xhr:progress`). CSS scritto a mano, mobile-first, con tema chiaro e scuro tramite
`prefers-color-scheme`. Nessun framework JS né build step.

### 8.1 Web app installabile (PWA) e notifiche push (D9)
- **Installabile** sulla home del telefono e sul Mac: `manifest.webmanifest` (nome, icone
  192/512 e maskable, `display: standalone`, colore del tema) e navigazione a tutto schermo
  senza barra del browser. Su iPhone si installa da Safari con *Condividi → Aggiungi alla
  schermata Home*.
- **Service worker** (`/sw.js`, scope `/`, circa 2 KB):
  - cache solo degli **asset statici** (CSS, JS, icone), per un avvio istantaneo;
  - le **pagine autenticate non vengono mai salvate in cache**, così niente dati sensibili sul
    dispositivo e niente dati vecchi;
  - pagina "offline" minimale quando manca la rete;
  - gestione di `push` e `notificationclick`, che apre il post o la dashboard.
- **Web Push** standard (VAPID), senza servizi terzi. Il backend invia con `pywebpush`, eseguito
  in un thread per non bloccare il loop asyncio.
  - Notifiche: ✅ pubblicato (account + link al permalink), ❌ fallito (motivo breve),
    ⚠️ token in scadenza o da riautorizzare, ⏸ post rimandato per il limite 24h.
  - Il payload contiene solo testo breve e l'id del post: niente token né URL firmati.
  - Pagina **Impostazioni → Notifiche**: "Attiva su questo dispositivo", "Invia notifica di prova"
    ed elenco dei dispositivi iscritti, revocabili. Le iscrizioni che rispondono 404/410 vengono
    rimosse da sole.
  - iPhone: le notifiche push funzionano **solo con l'app installata sulla Home** (iOS 16.4+).
    Lo indico nella pagina stessa.
- Telegram resta un canale **opzionale** in aggiunta, attivo solo se configurato.

| Pagina | Route | Note |
|---|---|---|
| Login | `GET/POST /login`, `POST /logout` | password singola, hash argon2 in `ADMIN_PASSWORD_HASH` |
| Dashboard | `GET /` | prossimi in coda, ultimi pubblicati, fallimenti con motivo, stato dello scheduler, barra del limite 24h per account. Si aggiorna con `hx-trigger="every 30s"` |
| Calendario | `GET /calendar?view=week\|month&date=…&account=…` | griglia server-side in ora di Roma, colori per stato, filtro per account; il click apre la modifica |
| Nuovo post | `GET/POST /posts/new` | account a scelta multipla, formato, upload con avanzamento (`POST /media` → id dell'asset), anteprima, didascalia con contatore (2200 caratteri, 30 hashtag), data e ora, pulsanti "Programma", "Pubblica ora" e "Salva bozza" |
| Modifica/annulla | `GET/POST /posts/{id}/edit`, `POST /posts/{id}/cancel`, `POST /posts/{id}/retry` | modifica solo in `scheduled` o `draft` (controllo lato server, non solo in UI) |
| Account | `GET /accounts`, `POST /accounts/{id}/verify`, `GET /auth/meta/start` | stato del token, scadenza, scope, pulsante "verifica permessi" |
| Log | `GET /logs?account=…&status=…&kind=…` | eventi paginati, filtri via HTMX |
| Import | `GET/POST /import` | upload di un file CSV o YAML, anteprima delle righe valide e non valide, poi conferma |
| Impostazioni | `GET /settings`, `POST /push/subscribe`, `POST /push/unsubscribe`, `POST /push/test` | notifiche push per dispositivo, stato di dry-run, info sulla versione |
| Health | `GET /health` | pubblica; controlla il DB (`SELECT 1`) e l'heartbeat dello scheduler. Restituisce JSON senza dati sensibili |

**"Pubblica ora"** crea il post con `scheduled_at=now` e sveglia lo scheduler tramite un
`asyncio.Event`, senza aspettare il tick successivo. La pubblicazione passa sempre dal lock: non
esiste una seconda strada.

---

## 9. Sicurezza

- **Login obbligatorio** su tutto, con tre eccezioni: `/health`, `/auth/meta/callback` (protetta da
  `state`) e `/media/*` (protetta da firma HMAC). C'è un test che enumera tutte le route
  dell'app e verifica che rispondano 303 o 401 senza sessione, tranne quelle tre.
- **Sessione**: cookie firmato (`itsdangerous`, `SESSION_SECRET`) con `HttpOnly`, `Secure`,
  `SameSite=Lax`, scadenza 7 giorni e rotazione al login.
- **CSRF**: token per sessione. Nei form è un campo hidden, per HTMX l'header `X-CSRF-Token`
  (impostato con `hx-headers` sul `<body>`). Viene verificato su ogni POST/PUT/DELETE con
  `hmac.compare_digest`.
- **Header** (middleware): `Strict-Transport-Security`, `Content-Security-Policy`
  (`default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; script-src 'self';
  style-src 'self'; frame-ancestors 'none'`), `X-Frame-Options: DENY`,
  `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`. Niente script inline, perché
  la CSP li bloccherebbe.
- **Rate limit sul login**: in memoria (va bene perché c'è un solo worker). 5 tentativi ogni
  15 min per IP e 20 all'ora globali. L'IP reale arriva da `X-Forwarded-For` con
  `--proxy-headers`, e ci si fida solo di Traefik sulla rete `edge`.
- **Token**: cifrati con Fernet (`TOKEN_ENCRYPTION_KEY`). Il modello espone solo
  `token_last4`/scadenza. Un filtro di structlog oscura i campi `access_token`, `token`,
  `client_secret`, `sig`, `code` e qualsiasi query string. Gli URL firmati sono loggati solo come
  `/media/<key>`.
- **Rotazione della chiave Fernet** con `MultiFernet` e un comando CLI `rotate-key`.
- Verifica dei permessi prima di ogni pubblicazione (§5.3, passo 1).
- `is_ai_generated` è opzionale e falso di default.

---

## 10. Configurazione (`.env`, pydantic-settings)

```
APP_HOST, APP_ENV (dev|prod), LOG_LEVEL
ADMIN_PASSWORD_HASH            # generato con: uv run cli hash-password
SESSION_SECRET, TOKEN_ENCRYPTION_KEY, MEDIA_SIGNING_KEY
DATABASE_URL=sqlite:////data/app.db
META_APP_ID, META_APP_SECRET, META_API_VERSION=v26.0, META_LOGIN=instagram
META_REELS_RESUMABLE=false, META_CONTAINER_TIMEOUT_S=600
SCHEDULER_INTERVAL_S=30, SCHEDULER_BATCH=5, PUBLISH_MAX_ATTEMPTS=5, LOCK_TTL_S=900
TOKEN_REFRESH_DAYS_BEFORE=10, DRY_RUN=false, DEFAULT_TIMEZONE=Europe/Rome
MEDIA_BACKEND=local|s3, MEDIA_RETENTION_DAYS=7, MAX_UPLOAD_MB=300
S3_ENDPOINT_URL, S3_BUCKET, S3_ACCESS_KEY_ID, S3_SECRET_ACCESS_KEY, S3_REGION
VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, VAPID_SUBJECT   # Web Push, generate con: uv run cli gen-keys
TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID    # facoltativi
IMAGE_TAG=latest                        # gestito da deploy-app.sh
```
In produzione, all'avvio l'app si rifiuta di partire se mancano i secret o se sono ancora
quelli d'esempio.

**Notifiche**: ogni esito finisce in `events` e nella dashboard, e viene inviato come **push
alla PWA** (§8.1). Telegram (`sendMessage`) viene usato solo se configurato. Lascio fuori l'email per non aggiungere SMTP: se ti serve, si aggiunge
con lo stesso hook.

**Import del calendario** (`/import` e `cli import`): YAML o CSV con
`account, format, scheduled_at (ora di Roma), caption, media (path o URL, più valori separati da |), is_ai_generated, dry_run`.
Validazione completa prima di salvare, con un report riga per riga. L'import è transazionale:
o passano tutte le righe valide confermate o nessuna. Esempio in `examples/calendar.yaml`.

**Fuso orario**: `zoneinfo("Europe/Rome")`. L'input viene convertito in UTC con il controllo di
DST: un orario inesistente (es. 02:30 del giorno del cambio a marzo) viene rifiutato, un orario
ambiguo (ottobre) usa `fold=0` e lo dichiara. In output, UTC viene convertito in ora di Roma.
Ci sono test dedicati sui due cambi d'ora.

**CLI (typer)**: `hash-password`, `gen-keys`, `migrate`, `import FILE [--dry-run]`,
`list-posts`, `retry POST_ID`, `refresh-tokens`, `rotate-key`, `backup --out -` (copia
consistente del DB con l'API `sqlite3.backup`, utile per `backup.sh`), `purge-media`.

---

## 11. Struttura del repo, test, CI e deploy

Propongo di mettere il progetto **alla radice di questo repo** (`braymix/SMMTOnlyMoneyRecord`),
non in una sottocartella `ig-autopost/`, perché `.github/workflows` deve stare comunque alla
radice (§13, D6).

```
app/{main.py,config.py,logging.py,web/,auth/,db/,domain/,meta/,media/,scheduler/,services/}
cli/  tests/{unit,integration}/  deploy/{Dockerfile,docker-compose.yml,DEPLOY.md}
.github/workflows/deploy.yml  examples/calendar.yaml  .env.example  README.md  PLAN.md
pyproject.toml  uv.lock  alembic.ini
```

**Strumenti**: `uv`, `pytest`, `pytest-asyncio`, `respx`, `pytest-cov`, `ruff` (lint +
format), `mypy --strict` su `app/domain`, `app/meta`, `app/scheduler` e `app/services` (normale
sul resto). Copertura **≥ 80%** imposta con `--cov-fail-under` su `domain` e `meta`.

**Dockerfile** multi-stage: lo stage `builder` usa `ghcr.io/astral-sh/uv` per creare un venv con
`uv sync --frozen --no-dev`; il runtime è `python:3.12-slim` + `libmediainfo0v5`, con utente
`app` (uid 10001), `/data` come volume e nessun secret.
`CMD alembic upgrade head && uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips='*'`.
L'header viene accettato solo da Traefik perché il container non ha porte pubblicate.
Stima: immagine ~150 MB, RAM a riposo ~80–120 MB.

**docker-compose.yml** (derivato da `_template`):
```yaml
services:
  app:
    image: ghcr.io/braymix/igautopost:${IMAGE_TAG:-latest}
    restart: unless-stopped
    env_file: .env
    volumes: [data:/data]
    networks: [edge, internal]
    healthcheck: { test: ["CMD","python","-c","import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/health')"], interval: 15s, timeout: 5s, retries: 5, start_period: 20s }
    deploy: { resources: { limits: { memory: 512m, cpus: '0.50' } } }
    labels:
      traefik.enable: 'true'
      traefik.docker.network: edge
      traefik.http.routers.igautopost-web.rule: Host(`${APP_HOST}`)
      traefik.http.routers.igautopost-web.entrypoints: websecure
      traefik.http.routers.igautopost-web.tls.certresolver: le
      traefik.http.services.igautopost-web.loadbalancer.server.port: '8000'
networks: { edge: { external: true }, internal: { internal: true } }
volumes: { data: {} }
```
Niente `ports:`. I limiti di CPU e memoria proteggono le altre app.

**CI** (`.github/workflows/deploy.yml`), stesso schema di Viking Island. **Deploy automatico a
ogni push sul branch principale `main`** (il repo non ha un `master`: `main` è il suo
equivalente)
(ignorando `**.md`) o `workflow_dispatch` con `image_tag` per il rollback → job `check`
(`uv sync`, `ruff check`, `ruff format --check`, `mypy`, `pytest --cov`) → `build` (controllo
di `vars.APP_HOST`, push su GHCR di `sha-<7>` e `latest`, cache gha) → `deploy` (SSH con
`DEPLOY_SSH_KEY`/`DEPLOY_HOST`, poi `/srv/platform/bin/deploy-app.sh igautopost <tag>`, che fa
rollback da solo) → verifica di `https://APP_HOST/health` con 10 tentativi.
`concurrency: deploy-igautopost`.

**DEPLOY.md**: i comandi esatti dal Mac, nell'ordine:
1. DNS (D3, **DuckDNS**): accesso a duckdns.org (con GitHub o Google), creazione del
   sottodominio (es. `igautopost`) e IP impostato a `185.91.127.214`. Basta farlo una volta:
   l'IP del server è statico, quindi non serve il client di aggiornamento. Verifica con
   `dig +short igautopost.duckdns.org`. Il certificato lo emette Traefik con la challenge
   TLS-ALPN, già configurata. In futuro, per passare a un dominio comprato basta cambiare
   `APP_HOST` (variabile GitHub + `.env`) e il redirect nell'app Meta.
2. `ssh -i ~/.ssh/vikiland_deploy deploy@185.91.127.214`, poi
   `cp -r /srv/apps/_template /srv/apps/igautopost`, il controllo di resolver e reti
   (`grep certresolver /srv/platform/docker-compose.yml`, `docker network ls`), e la copia del
   nostro `docker-compose.yml` con `scp` al posto di quello del template
3. generazione dei secret in locale (`uv run cli gen-keys`, `uv run cli hash-password`),
   `.env` sul server con `chmod 600`
4. secret e variabili GitHub (`gh secret set DEPLOY_SSH_KEY / DEPLOY_HOST`,
   `gh variable set APP_HOST`), pacchetto GHCR reso pubblico (come Viking Island)
5. primo deploy (push o `deploy-app.sh igautopost sha-…`), `curl https://APP_HOST/health`
6. app Meta: redirect `https://APP_HOST/auth/meta/callback`, tester Instagram, primo account
   dalla UI
7. backup (D5): applicare come `root` la patch `deploy/platform/backup-hook.patch` a
   `/srv/platform/bin/backup.sh` (con un `cp` di backup dello script prima), poi
   `chmod +x /srv/apps/igautopost/backup.sh`, un backup manuale e la prova di ripristino su una
   copia
8. aggiornamento della skill kingwin con la sezione "ig-autopost" (lo fai tu o lo faccio io in
   locale)

---

## 12. Fasi di lavoro (stop per il tuo check dopo ognuna)

| Fase | Contenuto | Test a fine fase |
|---|---|---|
| **1. Fondamenta** | `pyproject` + `uv`, config, logging structlog con redaction, modelli DB + prima migrazione Alembic, SQLite WAL, state machine, utility per fuso e DST, crypto Fernet, CLI `gen-keys`/`hash-password`/`migrate` | unit: state machine, fuso/DST, crypto, redaction dei log; `ruff` + `mypy` |
| **2. Meta e media** | ricontrollo di versione, limiti e codici di errore sulla documentazione; `MetaClient`, errori, publisher (foto, carousel, Reel, storie), OAuth e refresh; `LocalMediaStore` con URL firmati + `S3CompatibleMediaStore`; validazione | `respx` per ogni formato ed errore; validazione con file di prova generati nei test; copertura `meta` ≥ 80% |
| **3. Scheduler e servizi** | services (posts, accounts, quota), loop, lock, recupero dopo crash, retry, limite, dry-run, notifiche, import CSV/YAML, CLI completa | integration: flusso end-to-end con mock, retry, limite, **doppio worker e crash a ogni step**; import |
| **4. Interfaccia** | auth, sessione, CSRF, header, rate limit sul login, tutte le pagine, upload con avanzamento, calendario, log, **PWA (manifest, service worker) e Web Push** | `TestClient`: login, CSRF, protezione di tutte le route, flussi principali; controllo manuale dal browser (anche viewport mobile) con screenshot |
| **5. Deploy e documentazione** | Dockerfile, compose, CI, `DEPLOY.md`, `README.md`, `.env.example`, `examples/calendar.yaml`; build locale dell'immagine e `docker compose` di prova in dry-run se Docker è disponibile sul Mac | build dell'immagine, `/health` nel container, CI verde su un branch |
| **6. Consegna** | riepilogo finale: cosa è fatto, cosa resta manuale e rischi | — |

---

## 13. Decisioni prese

| # | Decisione | Note |
|---|---|---|
| D1 | **Instagram Login** | §2 |
| D2 | Tutti gli account sono **aziendali (Business)** | Nessuna conversione necessaria; le **storie** sono abilitate per tutti gli account |
| D3 | **Sottodominio sslip.io del server** (`igautopost.185-91-127-214.sslip.io`) | Come le altre app di kingwin; inizialmente DuckDNS, cambiato al deploy su tua indicazione. `APP_HOST` resta configurabile |
| D4 | Resolver **`le`** (scelto da me) | È quello definito dalla piattaforma; `letsencrypt` non esiste e il certificato non verrebbe emesso. DEPLOY.md lo ricontrolla sul server |
| D5 | **Hook generico in `backup.sh`** (scelto da me) | Superata: sul server l'hook esiste già (vedi «Scelte prese in Fase 5») |
| D6 | Progetto **alla radice del repo**, deploy automatico su **`main`** (scelto da me) | Hai scritto "master": nel repo il branch principale è `main` |
| D7 | Immagine GHCR **pubblica** (scelto da me) | Come Viking Island: il server la scarica senza credenziali e non contiene secret. Il codice resta comunque visibile solo nel repo |
| D8 | **Massima qualità** | Originali intatti quando conformi, conversione di alta qualità solo se serve, nessuna transcodifica video (§7.2). Storage locale per partire, R2/S3 pronto ma spento |
| D9 | **PWA installabile + Web Push**, Telegram opzionale | Niente email (§8.1) |

**D5 nel dettaglio.** `backup.sh` è condiviso da tutte le app, quindi la modifica è solo
**additiva**: le app con il servizio `db` continuano a essere salvate esattamente come oggi.
1. In `backup.sh`, dopo il ramo Postgres: *se `/srv/apps/<app>/backup.sh` esiste ed è
   eseguibile*, viene lanciato dalla cartella dell'app e il suo stdout finisce compresso in
   `/srv/backups/<app>-<stamp>.db.gz`. Un errore viene segnalato come per i dump Postgres.
2. La retention viene estesa da `*.sql.gz` a `*.sql.gz` **e** `*.db.gz` (sempre 14 giorni).
3. L'hook di ig-autopost è `docker compose exec -T app python -m cli backup --out -`: una copia
   consistente con l'API di backup online di SQLite, sicura anche durante una pubblicazione.
4. Il backup include solo il **database**. I media sono temporanei e vengono cancellati dopo
   `MEDIA_RETENTION_DAYS`.

Io preparo la patch (`deploy/platform/backup-hook.patch`) e lo script hook. Li applichi tu come
`root` seguendo DEPLOY.md, perché da questa sessione non tocco il server.

## 14. Rischi noti (già ora)

- **sslip.io** (prima DuckDNS): è un servizio gratuito. Se ha un disservizio DNS, l'interfaccia e il fetch dei
  media da parte di Meta non funzionano finché non torna. Per la produzione stabile conviene un
  dominio comprato (bastano pochi euro l'anno e serve solo cambiare `APP_HOST`).
- **Notifiche push su iPhone**: arrivano solo con la PWA installata sulla Home (iOS 16.4+).
- **Reel lunghi**: se il resumable non funziona con Instagram Login, il limite è quello del
  `video_url`.
- **Media serviti da kingwin**: Meta deve poter scaricare da `APP_HOST`. Se Traefik o il server
  sono giù nel momento del fetch, la pubblicazione fallisce (con retry). Con R2 il rischio sparisce.
- **Recupero dopo un crash tra `media_publish` e il salvataggio dell'id**: è gestito con lo stato
  del container (`PUBLISHED`) e la riconciliazione sui media recenti. Il rischio residuo è minimo
  ma non è zero: se Meta non restituisce lo stato aggiornato, il post finisce in `failed` con
  "verifica manuale" invece di essere ripubblicato.
- **Token**: un account non usato per oltre 60 giorni senza refresh richiede un nuovo login OAuth.
- **Risorse condivise**: CPU e RAM sono limitate dal compose. Upload grandi da telefono più
  pubblicazioni contemporanee restano il momento di carico massimo.
- **Versioni API**: Meta ritira una versione circa ogni 2 anni. `META_API_VERSION` va aggiornata,
  e lo segnalo nel README.
