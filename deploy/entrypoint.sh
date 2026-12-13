#!/bin/sh
# Avvio del container: migrazioni del database, poi un solo worker uvicorn
# (lo scheduler e il rate limit del login vivono nel processo: mai più di un worker).
set -eu
mkdir -p "${DATA_DIR:-/data}/media" "${DATA_DIR:-/data}/tmp"
python -m cli migrate
# Il container non pubblica porte: l'unico peer HTTP è Traefik. Niente --proxy-headers:
# l'IP del client si legge dall'ultimo hop di X-Forwarded-For (app.web.security.client_ip),
# così con --forwarded-allow-ips '*' un client non può falsificare il proprio IP.
exec uvicorn app.main:app \
  --host 0.0.0.0 --port 8000 --workers 1 \
  --timeout-graceful-shutdown 20 \
  --no-server-header --log-level warning
