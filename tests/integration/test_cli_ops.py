from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.config import Settings, get_settings
from cli.main import app

runner = CliRunner()


@pytest.fixture
def cli_env(settings: Settings, migrated_url: str, monkeypatch: pytest.MonkeyPatch) -> Settings:
    for key, value in {
        "DATABASE_URL": settings.database_url,
        "DATA_DIR": settings.data_dir,
        "TOKEN_ENCRYPTION_KEY": settings.fernet_keys[0],
        "MEDIA_SIGNING_KEY": "m" * 48,
        "APP_HOST": "test.example.org",
    }.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    yield settings
    get_settings.cache_clear()


def test_backup_to_file_and_stdout(cli_env: Settings, tmp_path: Path) -> None:
    out = tmp_path / "copy.db"
    result = runner.invoke(app, ["backup", "--out", str(out)])
    assert result.exit_code == 0, result.output
    con = sqlite3.connect(out)
    tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    assert {"accounts", "posts", "media_assets"} <= tables
    assert con.execute("pragma integrity_check").fetchone()[0] == "ok"
    con.close()
    # stdout binario, come lo usa l'hook di backup sul server
    proc = subprocess.run(
        [sys.executable, "-m", "cli", "backup", "--out", "-"],
        capture_output=True,
        check=True,
        timeout=60,
    )
    assert proc.stdout.startswith(b"SQLite format 3\x00")


def test_backup_refuses_non_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@db/x")
    get_settings.cache_clear()
    try:
        result = runner.invoke(app, ["backup"])
        assert result.exit_code == 1
    finally:
        get_settings.cache_clear()


def test_ops_commands_run(cli_env: Settings, tmp_path: Path) -> None:
    for cmd in (["list-posts"], ["refresh-tokens"], ["purge-media"], ["tick"], ["rotate-key"]):
        result = runner.invoke(app, cmd)
        assert result.exit_code == 0, (cmd, result.output)
    assert runner.invoke(app, ["retry", "999"]).exit_code == 1
    bad = tmp_path / "cal.yaml"
    bad.write_text(
        "posts: [{account: nessuno, format: photo, at: '2030-01-01 10:00', media: [x.jpg]}]"
    )
    result = runner.invoke(app, ["import", str(bad)])
    assert result.exit_code == 1
    assert "non trovato" in result.output
