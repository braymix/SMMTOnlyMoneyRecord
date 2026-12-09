#!/usr/bin/env bash
# Hook di backup di ig-autopost: va copiato in /srv/apps/igautopost/backup.sh (chmod +x).
# Lo chiama ogni notte /srv/platform/bin/backup.sh, che ne comprime lo stdout in
# /srv/backups/igautopost-<data>.dump.gz (stessa retention dei dump Postgres).
#
# Copia consistente del database con l'API di backup online di SQLite: sicura anche mentre
# lo scheduler sta pubblicando. I media non sono inclusi (sono temporanei).
set -euo pipefail
cd "$(dirname "$0")"
docker compose exec -T app python -m cli backup --out -
