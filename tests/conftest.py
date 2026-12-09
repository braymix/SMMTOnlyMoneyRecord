from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.config import Settings
from app.db import migrate
from app.db.session import Database


@pytest.fixture
def fernet_key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
def settings(tmp_path: Path, fernet_key: str) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        app_env="test",
        app_host="test.example.org",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'app.db'}",
        data_dir=str(tmp_path),
        session_secret="s" * 48,
        token_encryption_key=fernet_key,
        media_signing_key="m" * 48,
        meta_app_id="123",
        meta_app_secret="appsecret",
        scheduler_enabled=False,
    )


@pytest.fixture
def migrated_url(settings: Settings) -> str:
    migrate.upgrade(settings.database_url)
    return settings.database_url


@pytest.fixture
async def db(migrated_url: str) -> AsyncIterator[Database]:
    database = Database(migrated_url)
    yield database
    await database.dispose()
