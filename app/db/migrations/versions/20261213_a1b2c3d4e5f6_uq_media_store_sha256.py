"""vincolo unico (store, sha256) su media_assets

Rende atomico il dedup dei file: due upload simultanei dello stesso contenuto non possono
creare due asset. Le righe esistenti sono già uniche per sha256 dentro uno store (il dedup
lo garantiva lato applicativo), quindi il vincolo si crea senza conflicts.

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


def upgrade() -> None:
    with op.batch_alter_table("media_assets", schema=None) as batch_op:
        batch_op.create_unique_constraint("uq_media_store_sha256", ["store", "sha256"])


def downgrade() -> None:
    with op.batch_alter_table("media_assets", schema=None) as batch_op:
        batch_op.drop_constraint("uq_media_store_sha256", type_="unique")
