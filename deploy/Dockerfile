# syntax=docker/dockerfile:1.7
# Immagine di ig-autopost. Build dalla radice del repo:
#   docker build -f deploy/Dockerfile -t igautopost .
# Nessun secret dentro l'immagine: tutto arriva dal .env sul server.

# --- builder: venv con le sole dipendenze di produzione -----------------------------------
FROM python:3.12-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:0.9.21 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# --- runtime ------------------------------------------------------------------------------
FROM python:3.12-slim-bookworm
LABEL org.opencontainers.image.source="https://github.com/braymix/SMMTOnlyMoneyRecord" \
      org.opencontainers.image.description="ig-autopost: pubblicazione programmata su Instagram"
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    APP_ENV=prod \
    DATA_DIR=/data \
    DATABASE_URL=sqlite+aiosqlite:////data/app.db
# Utente senza privilegi; /data è il volume con database e media.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app \
 && mkdir -p /data && chown app:app /data
COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY --chown=root:root alembic.ini ./
COPY --chown=root:root app ./app
COPY --chown=root:root cli ./cli
COPY --chown=root:root --chmod=0755 deploy/entrypoint.sh /usr/local/bin/entrypoint
USER app
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
  CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]
ENTRYPOINT ["/usr/local/bin/entrypoint"]
