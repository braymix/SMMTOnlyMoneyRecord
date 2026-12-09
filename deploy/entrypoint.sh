#!/bin/sh
# Avvio del container: migrazioni del database, poi un solo worker uvicorn
# (lo scheduler e il rate limit del login vivono nel processo: mai più di un worker).
set -eu
mkdir -p "${DATA_DIR:-/data}/media" "${DATA_DIR:-/data}/tmp"
python -m cli migrate
# Il container non pubblica porte: gli header X-Forwarded-* arrivano solo da Traefik.
exec uvicorn app.main:app \
  --host 0.0.0.0 --port 8000 --workers 1 \
  --proxy-headers --forwarded-allow-ips '*' \
  --timeout-graceful-shutdown 20 \
  --no-server-header --log-level warning
