# Deploy di ig-autopost su kingwin

Guida da seguire **dal Mac**, nell'ordine. I comandi che girano sul server sono preceduti da
`ssh …` oppure indicati con «sul server». Dove compare `<…>` va messo il valore reale.

Riepilogo di come funziona, una volta configurato:

```
push su main → GitHub Actions: controlli → immagine ghcr.io/braymix/igautopost:sha-xxxxxxx
             → ssh deploy@kingwin "/srv/platform/bin/deploy-app.sh igautopost sha-xxxxxxx"
             → verifica https://APP_HOST/health
```

`deploy-app.sh` aspetta che il container sia sano per 2 minuti e, se non lo diventa, torna da
solo alla versione precedente.

## 0. Preparazione sul Mac (una volta)

Alias SSH per kingwin, con la stessa chiave che usi già per l'utente `deploy`:

```bash
cat >> ~/.ssh/config <<'CFG'

Host kingwin
  HostName 185.91.127.214
  User deploy
  IdentityFile ~/.ssh/vikiland_deploy
  IdentitiesOnly yes
CFG
ssh kingwin 'whoami && docker ps --format "{{.Names}}" | head'
```

Variabili usate negli esempi (adattale se cambi qualcosa):

```bash
export KW=185.91.127.214                 # kingwin
export APP_HOST=igautopost.185-91-127-214.sslip.io   # sottodominio scelto al passo 1
export REPO=braymix/SMMTOnlyMoneyRecord
```

---

## 1. Dominio

Come le altre app di kingwin (`pellewallet`, `matrimonio`), il dominio è un sottodominio
**sslip.io** legato all'IP del server: `igautopost.185-91-127-214.sslip.io` risolve da solo in
`185.91.127.214`, senza account né configurazione DNS. Il certificato HTTPS lo prende Traefik.

```bash
ssh kingwin 'getent hosts igautopost.185-91-127-214.sslip.io'     # deve stampare 185.91.127.214
```

> Alcune reti (VPN, DNS filtrati) deviano i nomi sslip.io: se dal Mac `dig` restituisce un
> altro IP, controlla dal server come sopra.

Per passare in futuro a un dominio vero: record A verso `185.91.127.214`, poi `APP_HOST` nel
`.env` del server **e** in `gh variable set APP_HOST`, nuovo redirect URI nell'app Meta,
`docker compose up -d`.

## 2. App Meta (accesso unificato — le app create di recente non hanno più l'«API con Instagram Login» classica)

1. <https://developers.facebook.com/apps> → **Crea app** di tipo **Business** → caso d'uso
   «Gestisci messaggi e contenuti su Instagram».
2. Nel prodotto **Instagram → API Instagram (accesso unificato)**: seleziona la
   configurazione (mostra «ID della configurazione», es. `1600575968771330`).
   - in **URL di reindirizzamento** registra esattamente:

     ```
     https://igautopost.185-91-127-214.sslip.io/auth/meta/callback
     ```

   - aggiungi gli account Instagram da collegare in **Account Instagram** (sezione
     «Genera i token d'accesso»).
3. In **Impostazioni → Di base** copia **App ID** e **App secret** (pulsante «Mostra»):
   sono diversi dall'ID della configurazione Instagram.
4. Nel `.env` metti quindi:

   ```
   META_LOGIN=facebook
   META_APP_ID=<App ID Facebook>
   META_APP_SECRET=<App secret Facebook>
   META_IG_CONFIG_ID=<ID della configurazione Instagram>
   ```

   Il login va sul dialog `facebook.com/<versione>/dialog/oauth` con `client_id` +
   `config_id`; lo scambio del codice e le chiamate Graph avvengono su `graph.facebook.com`.
5. **Ruoli dell'app → Tester di Instagram** (se l'app è in sviluppo): aggiungi gli account e
   accetta l'invito da instagram.com → Impostazioni → App e siti web → Inviti per i tester.
   L'app può restare in **modalità sviluppo**: per pubblicare sui *propri* account tester non
   serve la revisione di Meta. Nel caso d'uso, in **Autorizzazioni**, attiva:
   - `instagram_business_basic` e `instagram_business_content_publish` (obbligatori);
   - `instagram_business_manage_comments` (primo commento e commenti disattivati);
   - `instagram_business_manage_insights` (statistiche dei post).

   Gli ultimi due sono facoltativi: se mancano l'app pubblica lo stesso e lo segnala nel
   post e nella pagina Account. Se li attivi dopo aver collegato gli account, ricollegali
   (Account → Collega) per concederli.

> App vecchie con il prodotto «API con Instagram Login» classico: `META_LOGIN=instagram`,
> `META_APP_ID` = Instagram App ID, nessun `META_IG_CONFIG_ID`; il dialog resta su
> `instagram.com/oauth/authorize`.

---

## 3. Secret (in locale, sul Mac)

Dalla cartella del progetto:

```bash
cd ~/Documents/smmo
umask 077
cp .env.example ~/igautopost.env

uv run python -m cli gen-keys                 # stampa SESSION_SECRET, TOKEN_ENCRYPTION_KEY,
                                              # MEDIA_SIGNING_KEY, VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY
uv run python -m cli hash-password            # chiede la password di accesso (min 12 caratteri)
```

Apri `~/igautopost.env` e sostituisci **tutti** i `CAMBIAMI`:

- le 5 righe di `gen-keys`;
- `ADMIN_PASSWORD_HASH='…'` così come stampato (con gli apici singoli: l'hash contiene `$`);
- `META_APP_ID` / `META_APP_SECRET` dal passo 2;
- `APP_HOST` e, se vuoi, `VAPID_SUBJECT=mailto:<tua email>`.

Controllo che non sia rimasto nulla:

```bash
grep -n CAMBIAMI ~/igautopost.env || echo "ok, nessun segnaposto"
```

> Conserva una copia di `TOKEN_ENCRYPTION_KEY` nel tuo password manager: senza quella chiave i
> token degli account salvati non si possono più decifrare (bisognerebbe ricollegarli).

---

## 4. Preparazione del server

Controlli preliminari (devono stampare `le` ed `edge`):

```bash
ssh kingwin 'grep -o "certificatesresolvers\.[a-z]*" /srv/platform/docker-compose.yml | sort -u; docker network ls --format "{{.Name}}" | grep -x edge'
```

Se il resolver **non** si chiama `le`, correggi la riga
`traefik.http.routers.igautopost-web.tls.certresolver` in `deploy/docker-compose.yml` prima di
copiarlo.

Cartella dell'app e file:

```bash
ssh kingwin 'mkdir -p /srv/apps/igautopost && chmod 750 /srv/apps/igautopost'
scp deploy/docker-compose.yml kingwin:/srv/apps/igautopost/docker-compose.yml
scp deploy/backup.sh          kingwin:/srv/apps/igautopost/backup.sh
scp ~/igautopost.env          kingwin:/srv/apps/igautopost/.env
ssh kingwin 'cd /srv/apps/igautopost && chmod 600 .env && chmod 755 backup.sh && docker compose config --quiet && echo compose-ok'
rm ~/igautopost.env   # la copia buona ora è sul server (e i secret nel password manager)
```

---

## 5. GitHub

Chiave SSH dedicata al deploy di questo repo (consigliato: separata da quella di Viking Island):

```bash
ssh-keygen -t ed25519 -N '' -C 'gha-igautopost' -f ~/.ssh/igautopost_deploy
ssh kingwin 'cat >> ~/.ssh/authorized_keys' < ~/.ssh/igautopost_deploy.pub
ssh -i ~/.ssh/igautopost_deploy -o IdentitiesOnly=yes deploy@$KW true && echo chiave-ok

gh secret set DEPLOY_SSH_KEY --repo $REPO < ~/.ssh/igautopost_deploy
gh secret set DEPLOY_HOST    --repo $REPO --body "$KW"
gh variable set APP_HOST     --repo $REPO --body "$APP_HOST"
```

Facoltative, solo se diverse dai valori predefiniti: `gh variable set DEPLOY_USER` (default
`deploy`) e `gh variable set DEPLOY_PORT` (default `22`).

---

## 6. Primo deploy

1. Fai il push su `main` (o fai partire il workflow da GitHub → Actions → deploy → Run
   workflow). I job `controlli` e `immagine Docker` devono diventare verdi.
2. **Solo la prima volta**: il pacchetto su GHCR nasce privato, quindi il job `deploy`
   fallisce perché il server non riesce a scaricare l'immagine (nessun danno: lo script lascia
   tutto com'era). Rendilo pubblico (decisione D7; l'immagine non contiene secret):
   GitHub → profilo → **Packages → igautopost → Package settings → Change visibility → Public**.
3. Rilancia solo il deploy con il tag appena costruito:

   ```bash
   gh run list --repo $REPO --workflow deploy.yml --limit 1      # prendi l'ID dell'ultima run
   gh run rerun <ID> --failed --repo $REPO
   ```

4. Verifica:

   ```bash
   curl -fsS "https://$APP_HOST/health"; echo
   ssh kingwin 'cd /srv/apps/igautopost && docker compose ps && docker compose logs --tail 30'
   ```

---

## 7. Primo accesso

1. Apri `https://igautopost.185-91-127-214.sslip.io` ed entra con la password scelta al passo 3.
2. **Account → Collega account**: si apre Instagram. Entra con il profilo da collegare e
   conferma i permessi. Ripeti per ogni profilo: per cambiare profilo, esci prima da
   instagram.com nello stesso browser.
3. Per ogni account premi **Verifica permessi**: deve dire «Tutto a posto» e mostrare il
   contatore delle pubblicazioni nelle ultime 24 h.
4. Telefono: apri il sito, poi
   - iPhone: Condividi → **Aggiungi alla schermata Home**, apri l'app da lì;
   - Android: menu ⋮ → **Installa app**.

   Poi **Altro → Attiva notifiche → Invia una prova**.
5. Primo post consigliato: un post con l'opzione **Prova** attiva (fa tutti i controlli,
   compreso il download dei media da parte di Instagram, ma non pubblica). Poi uno vero.

---

## 8. Backup

`/srv/platform/bin/backup.sh` (cron notturno di root) salva già, oltre ai database Postgres,
ogni app che ha un `./backup.sh` eseguibile nella sua cartella: lo stdout finisce compresso in
`/srv/backups/<app>-<data>.dump.gz`, tenuto 14 giorni. Il nostro hook è
`/srv/apps/igautopost/backup.sh` (copiato al passo 4): una copia consistente del database con
l'API di backup online di SQLite, sicura anche durante una pubblicazione. Non serve modificare
la piattaforma.

Prova di backup e controllo di integrità (senza scrivere in `/srv/backups`):

```bash
ssh kingwin 'cd /srv/apps/igautopost && ./backup.sh | docker compose exec -T app \
  python -c "import sys,sqlite3,tempfile; p=tempfile.mktemp(); open(p,\"wb\").write(sys.stdin.buffer.read()); c=sqlite3.connect(p); print(c.execute(\"pragma integrity_check\").fetchone()[0], c.execute(\"select count(*) from posts\").fetchone()[0], \"post\")"'
```

Deve stampare `ok <numero> post`. Dal giorno dopo trovi `igautopost-<data>.dump.gz` in
`/srv/backups`.

### Ripristino (solo se serve davvero)

```bash
ssh kingwin
cd /srv/apps/igautopost
f=/srv/backups/igautopost-<data>.dump.gz            # quello da ripristinare
docker compose stop app
gunzip -c "$f" | docker compose run --rm --no-deps -T --entrypoint sh app \
  -c 'cp /data/app.db /data/app.db.prima-del-ripristino 2>/dev/null; cat > /data/app.db && rm -f /data/app.db-wal /data/app.db-shm'
docker compose up -d
```

Il backup contiene solo il database (account, token cifrati, post, storico). I media sono
temporanei e vengono cancellati qualche giorno dopo la pubblicazione.

---

## 9. Operazioni comuni

Tutti i comandi dell'app si lanciano nel container:

```bash
ssh kingwin 'cd /srv/apps/igautopost && docker compose exec app python -m cli <comando>'
```

| Cosa | Comando / azione |
|---|---|
| Log dell'app | `docker compose logs -f --tail 100` (JSON, senza token né URL firmati) |
| Elenco post | `python -m cli list-posts` |
| Rimettere in coda un post fallito | pulsante **Riprova**, oppure `python -m cli retry <id>` |
| Rinnovo token adesso | `python -m cli refresh-tokens` (lo fa già da solo ogni 6 ore) |
| Rollback | GitHub → Actions → deploy → Run workflow con `image_tag=sha-xxxxxxx` (lo trovi in `gh run list` o nei tag del pacchetto) |
| Mettere tutto in prova | `DRY_RUN=true` nel `.env`, poi `docker compose up -d` |
| Cambiare password | `uv run python -m cli hash-password` sul Mac, nuovo `ADMIN_PASSWORD_HASH` nel `.env`, `docker compose up -d`. Tutte le sessioni aperte decadono |
| Ruotare la chiave dei token | genera una chiave nuova con `gen-keys`, nel `.env` metti `TOKEN_ENCRYPTION_KEY=<nuova>,<vecchia>`, `docker compose up -d`, poi `python -m cli rotate-key`; quando ha finito puoi togliere la vecchia |
| Cambiare dominio | DNS del nuovo host, `APP_HOST` nel `.env` **e** in `gh variable set APP_HOST`, nuovo redirect URI nell'app Meta, `docker compose up -d` |

---

## 10. Se qualcosa non va

| Sintomo | Causa probabile | Cosa fare |
|---|---|---|
| Il deploy torna indietro da solo | il container non diventa sano in 2 min | `docker compose logs --tail 80`: di solito un secret mancante (in produzione l'app elenca cosa manca e non parte) |
| Certificato non valido | resolver diverso da `le` o nome non risolto | `ssh kingwin 'getent hosts $APP_HOST'`, poi i log di Traefik in `/srv/platform` |
| «Instagram non riesce a scaricare il file» | Meta non raggiunge `https://APP_HOST/media/…` | prova `curl -I` su un URL di anteprima; controlla che il dominio risolva da fuori |
| Tutti i post falliscono con «media non raggiungibile» ma `curl -I` dal Mac funziona | prima di pubblicare l'app controlla l'URL del media chiamando il proprio dominio *dall'interno del server*; alcune reti non permettono questo giro (hairpin) | `ssh kingwin 'cd /srv/apps/igautopost && docker compose exec app python -c "import urllib.request as u; print(u.urlopen(\"https://igautopost.185-91-127-214.sslip.io/health\").status)"'`: se fallisce, metti `MEDIA_URL_CHECK=false` nel `.env` e `docker compose up -d` (Instagram scarica comunque da fuori) |
| Account «da ricollegare» | token scaduto o revocato, o password Instagram cambiata | **Account → Ricollega** |
| Post rimandato «limite raggiunto» | 50 pubblicazioni API nelle ultime 24 h per quell'account | nessuna: riparte da solo appena si libera posto |
| Notifiche push assenti su iPhone | sito aperto da Safari invece che dall'app installata | installa sulla Home e riattiva da **Altro** |
