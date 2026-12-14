from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import StatementError

from app.config import Settings
from app.db import migrate
from app.db.models import Account, Base, MediaAsset, Post, PostMedia
from app.db.session import Database
from app.domain.enums import MediaKind, PostFormat, PostStatus


def test_migrations_match_models(migrated_url: str) -> None:
    sync_url = migrated_url.replace("+aiosqlite", "")
    engine = create_engine(sync_url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == []


def test_downgrade_and_upgrade_again(settings: Settings) -> None:
    migrate.upgrade(settings.database_url)
    migrate.downgrade(settings.database_url)
    migrate.upgrade(settings.database_url)
    # `alembic check`: nessuna migrazione mancante rispetto ai modelli.
    command.check(migrate.alembic_config(settings.database_url))


async def test_sqlite_runs_in_wal_with_foreign_keys(db: Database) -> None:
    async with db.session() as s:
        assert (await s.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await s.execute(text("PRAGMA foreign_keys"))).scalar() == 1


async def _account(db: Database) -> Account:
    async with db.session() as s:
        acc = Account(name="Gruppo", ig_user_id="1789", token_encrypted="gAAAA-cifrato")
        s.add(acc)
        await s.commit()
        return acc


async def test_datetimes_are_stored_and_returned_in_utc(db: Database) -> None:
    acc = await _account(db)
    rome_summer = timezone(timedelta(hours=2))
    async with db.session() as s:
        post = Post(
            account_id=acc.id,
            format=PostFormat.PHOTO,
            status=PostStatus.SCHEDULED,
            scheduled_at=datetime(2026, 7, 1, 20, 0, tzinfo=rome_summer),
        )
        s.add(post)
        await s.commit()
        pid = post.id
    async with db.session() as s:
        loaded = await s.get(Post, pid)
        assert loaded is not None
        assert loaded.scheduled_at == datetime(2026, 7, 1, 18, 0, tzinfo=UTC)
        assert loaded.scheduled_at.tzinfo is UTC
        assert loaded.status is PostStatus.SCHEDULED
        raw = (await s.execute(text("SELECT scheduled_at, status FROM posts"))).one()
        assert str(raw[0]).startswith("2026-07-01 18:00")
        assert raw[1] == "scheduled"


async def test_naive_datetime_rejected(db: Database) -> None:
    acc = await _account(db)
    async with db.session() as s:
        s.add(Post(account_id=acc.id, format=PostFormat.PHOTO, scheduled_at=datetime(2026, 1, 1)))
        with pytest.raises(StatementError, match="naive"):
            await s.commit()


async def test_post_media_ordering_and_fk(db: Database) -> None:
    acc = await _account(db)
    async with db.session() as s:
        post = Post(account_id=acc.id, format=PostFormat.CAROUSEL)
        assets = [
            MediaAsset(
                kind=MediaKind.IMAGE,
                storage_key=f"k{i}",
                mime="image/jpeg",
                size_bytes=10,
                sha256=f"hash-{i}",
            )
            for i in range(3)
        ]
        s.add_all([post, *assets])
        await s.flush()
        for pos, a in zip([2, 0, 1], assets, strict=True):
            s.add(PostMedia(post_id=post.id, media_asset_id=a.id, position=pos))
        await s.commit()
        pid = post.id
    async with db.session() as s:
        from sqlalchemy.orm import selectinload

        p = (
            await s.execute(
                select(Post).options(selectinload(Post.media_links)).where(Post.id == pid)
            )
        ).scalar_one()
        assert [link.media.storage_key for link in p.media_links] == ["k1", "k2", "k0"]
        assert "token" not in repr(acc).lower()


async def test_foreign_keys_enforced(db: Database) -> None:
    from sqlalchemy.exc import IntegrityError

    async with db.session() as s:
        s.add(Post(account_id=999, format=PostFormat.PHOTO))
        with pytest.raises(IntegrityError):
            await s.commit()
