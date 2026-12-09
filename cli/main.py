"""CLI di manutenzione: `uv run python -m cli --help` (nel container: `python -m cli`)."""

from __future__ import annotations

import asyncio
import getpass
import sqlite3
import sys
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path

import typer
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.auth.keys import generate_env_secrets
from app.auth.passwords import hash_password
from app.services.container import Services

app = typer.Typer(
    name="ig-autopost",
    help="Comandi di manutenzione di ig-autopost.",
    no_args_is_help=True,
    add_completion=False,
)


@app.command("gen-keys")
def gen_keys() -> None:
    """Genera i secret per .env (sessione, cifratura token, firma media, chiavi VAPID).

    Stampa righe KEY=valore da incollare nel .env del server. Non salva nulla.
    """
    for key, value in generate_env_secrets().items():
        typer.echo(f"{key}={value}")


@app.command("hash-password")
def hash_password_cmd(
    stdin: bool = typer.Option(False, "--stdin", help="Legge la password da stdin (per script)."),
) -> None:
    """Calcola l'hash argon2 della password di accesso (ADMIN_PASSWORD_HASH)."""
    if stdin:
        password = sys.stdin.readline().rstrip("\n")
    else:
        password = getpass.getpass("Password (min 12 caratteri): ")
        if password != getpass.getpass("Ripeti la password: "):
            typer.echo("Le password non coincidono.", err=True)
            raise typer.Exit(1)
    try:
        hashed = hash_password(password)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    # Il valore contiene '$': nel .env va tra apici singoli.
    typer.echo(f"ADMIN_PASSWORD_HASH='{hashed}'")


@app.command("migrate")
def migrate(
    revision: str = typer.Argument("head", help="Revisione Alembic di destinazione."),
) -> None:
    """Applica le migrazioni del database (alembic upgrade)."""
    from app.db.migrate import upgrade

    upgrade(revision=revision)
    typer.echo(f"database aggiornato a {revision}")


def _run[T](fn: Callable[[Services], Awaitable[T]]) -> T:
    """Esegue una coroutine con tutti i servizi costruiti dalla configurazione (.env)."""
    from app.config import get_settings
    from app.logs import configure_logging
    from app.services.container import build_services

    settings = get_settings()
    configure_logging("WARNING", json=False)

    async def runner() -> T:
        services = build_services(settings)
        try:
            return await fn(services)
        finally:
            await services.aclose()

    return asyncio.run(runner())


@app.command("import")
def import_calendar(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="File .csv/.yaml/.yml"),
    apply: bool = typer.Option(
        False, "--apply", help="Crea davvero i post (senza: solo verifica)."
    ),
) -> None:
    """Importa un calendario. Senza --apply mostra solo il report riga per riga."""
    from app.domain.timeutil import format_local
    from app.services.importer import Importer, ImportFormatError

    async def go(sv: Services) -> int:
        importer = Importer(
            sv.db,
            sv.posts,
            sv.media,
            sv.http,
            default_timezone=sv.settings.default_timezone,
            allow_local_paths=True,
        )
        try:
            content = await asyncio.to_thread(file.read_text, encoding="utf-8")
            plan = await importer.plan(content, file.suffix, file.parent)
        except ImportFormatError as exc:
            typer.echo(f"✗ {exc}", err=True)
            return 1
        for row in plan.rows:
            mark = "✓" if row.ok else "✗"
            when = format_local(row.scheduled_at) if row.scheduled_at else "?"
            fmt = row.format.value if row.format else "?"
            typer.echo(f"{mark} riga {row.line}: {fmt} {when} → {', '.join(row.account_refs)}")
            for err in row.errors:
                typer.echo(f"    errore: {err}")
            for w in row.warnings:
                typer.echo(f"    avviso: {w}")
        if not plan.ok:
            typer.echo("Import non eseguito: correggi gli errori.", err=True)
            return 1
        if not apply:
            typer.echo(f"{len(plan.rows)} righe valide. Rilancia con --apply per crearle.")
            return 0
        try:
            result = await importer.apply(plan)
        except ImportFormatError as exc:
            typer.echo(f"✗ {exc}", err=True)
            return 1
        typer.echo(f"Creati {len(result.created_post_ids)} post.")
        return 0

    raise typer.Exit(_run(go))


@app.command("list-posts")
def list_posts(
    status: str | None = typer.Option(None, help="Filtra per stato (scheduled, failed, ...)."),
    limit: int = typer.Option(30, min=1, max=500),
) -> None:
    """Elenca i post (più recenti per data di pubblicazione)."""
    from app.db.models import Account, Post
    from app.domain.enums import PostStatus
    from app.domain.timeutil import format_local

    async def go(sv: Services) -> None:
        async with sv.db.session() as s:
            q = (
                select(Post, Account.name)
                .join(Account)
                .order_by(Post.scheduled_at.desc())
                .limit(limit)
            )
            if status:
                q = q.where(Post.status == PostStatus(status))
            for post, name in (await s.execute(q)).all():
                err = f"  ← {post.last_error_message}" if post.last_error_message else ""
                typer.echo(
                    f"#{post.id:<5} {post.status.value:<10} {format_local(post.scheduled_at)}  "
                    f"{name:<20} {post.format.value:<8}{err}"
                )

    _run(go)


@app.command("retry")
def retry(post_id: int) -> None:
    """Rimette in coda subito un post fallito."""
    from app.services.posts import PostError

    async def go(sv: Services) -> int:
        try:
            await sv.posts.retry(post_id)
        except PostError as exc:
            typer.echo(f"✗ {exc}", err=True)
            return 1
        typer.echo(f"Post #{post_id} rimesso in coda.")
        return 0

    raise typer.Exit(_run(go))


@app.command("refresh-tokens")
def refresh_tokens() -> None:
    """Rinnova i token in scadenza (lo fa anche lo scheduler ogni 6 ore)."""

    async def go(sv: Services) -> None:
        r = await sv.accounts.refresh_expiring()
        typer.echo(f"rinnovati {r.refreshed}, falliti {r.failed}, saltati {r.skipped}")

    _run(go)


@app.command("rotate-key")
def rotate_key() -> None:
    """Ricifra i token con la PRIMA chiave di TOKEN_ENCRYPTION_KEY.

    Procedura: aggiungi la chiave nuova IN TESTA (nuova,vecchia), lancia questo comando,
    poi togli la vecchia dal .env.
    """

    async def go(sv: Services) -> None:
        n = await sv.accounts.rotate_encryption()
        typer.echo(f"{n} token ricifrati con la chiave primaria.")

    _run(go)


@app.command("purge-media")
def purge_media_cmd() -> None:
    """Cancella i media non più necessari (lo fa anche lo scheduler ogni giorno)."""
    from app.domain.timeutil import utcnow
    from app.services.media import purge_media

    async def go(sv: Services) -> None:
        n = await purge_media(
            sv.db, sv.store, now=utcnow(), retention_days=sv.settings.media_retention_days
        )
        typer.echo(f"{n} media cancellati.")

    _run(go)


@app.command("tick")
def tick() -> None:
    """Esegue un solo giro dello scheduler (debug)."""

    async def go(sv: Services) -> None:
        report = await sv.scheduler.tick()
        for r in report.results:
            typer.echo(f"#{r.post_id}: {r.outcome.value} {r.message}")
        typer.echo(
            f"saltati (presi da altri): {report.skipped}; job: {', '.join(report.jobs) or '-'}"
        )

    _run(go)


@app.command("backup")
def backup(
    out: str = typer.Option("-", "--out", help="File di destinazione, '-' = stdout."),
) -> None:
    """Copia consistente del database SQLite (API di backup online, sicura a caldo).

    Usata dall'hook di backup sul server: `python -m cli backup --out - | gzip > ...`.
    """
    from app.config import get_settings

    url = make_url(get_settings().database_url)
    if url.get_backend_name() != "sqlite" or not url.database:
        typer.echo("backup disponibile solo per SQLite (per Postgres usa pg_dump)", err=True)
        raise typer.Exit(1)
    src = sqlite3.connect(url.database)
    try:
        if out == "-":
            with tempfile.TemporaryDirectory() as tmp:
                dest_path = Path(tmp) / "backup.db"
                _sqlite_backup(src, dest_path)
                with dest_path.open("rb") as f:
                    while chunk := f.read(1024 * 1024):
                        sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
        else:
            _sqlite_backup(src, Path(out))
            typer.echo(f"backup scritto in {out}", err=True)
    finally:
        src.close()


def _sqlite_backup(src: sqlite3.Connection, dest_path: Path) -> None:
    dest = sqlite3.connect(dest_path)
    try:
        src.backup(dest)
        dest.execute("PRAGMA journal_mode=DELETE")
    finally:
        dest.close()


def main() -> None:
    app()
