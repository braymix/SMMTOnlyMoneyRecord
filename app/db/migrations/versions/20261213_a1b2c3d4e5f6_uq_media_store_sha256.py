"""indice unico parziale (store, sha256) su media_assets dove deleted_at IS NULL

Rende atomico il dedup dei file attivi: due upload simultanei dello stesso contenuto non
possono creare due asset vive. L'indice è PARZIALE (solo righe attive): gli asset
soft-deleted con sha256 riciclato non violano il vincolo, coerentemente con il dedup
runtime che ignora i deleted.

Robustezza:
- DROP della _alembic_tmp_* se un tentativo precedente è crashato a metà (batch mode
  SQLite ricrea la tabella e fallisce se la tmp esiste già);
- i duplicati ATTIVI eventualmente creati da una race vengono neutralizzati marcando
  sha256 (non è referenziato da FK), così il vincolo si può creare senza fallire.

Revision ID: a1b2c3d4e5f6
Revises: 147b7f69f14d
Create Date: 2026-12-13 22:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a1b2c3d4e5f6"
down_revision: str | None = "147b7f69f14d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_WHERE = "deleted_at IS NULL"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # batch_alter_table ricrea la tabella in _alembic_tmp_*: se esiste già (tentativo
        # precedente crashato), il CREATE fallisce. La tmp non è mai la tabella reale.
        op.execute("DROP TABLE IF EXISTS _alembic_tmp_media_assets")
    # Neutralizza eventuali duplicati attivi (race sul dedup): sha256 non è referenziato.
    op.execute(
        "UPDATE media_assets SET sha256 = sha256 || '#dup#' || id "
        "WHERE deleted_at IS NULL AND id NOT IN ("
        "  SELECT MIN(id) FROM media_assets WHERE deleted_at IS NULL "
        "  GROUP BY store, sha256"
        ")"
    )
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("media_assets", schema=None) as batch_op:
            batch_op.create_index(
                "uq_media_store_sha256",
                ["store", "sha256"],
                unique=True,
                sqlite_where=sa.text(_WHERE),
            )
    else:
        op.create_index(
            "uq_media_store_sha256",
            "media_assets",
            ["store", "sha256"],
            unique=True,
            postgresql_where=sa.text(_WHERE),
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("media_assets", schema=None) as batch_op:
            batch_op.drop_index("uq_media_store_sha256")
    else:
        op.drop_index("uq_media_store_sha256", table_name="media_assets")
