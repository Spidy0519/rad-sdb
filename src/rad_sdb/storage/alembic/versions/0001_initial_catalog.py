"""Initial UDIP metadata and Reference Model catalog schema.

Revision ID: 0001_initial_catalog
Revises:
Create Date: 2026-12-25
"""

from __future__ import annotations

from alembic import op

from rad_sdb.storage import models as _models  # noqa: F401
from rad_sdb.storage.base import Base

revision: str = "0001_initial_catalog"
down_revision: str | None = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    Base.metadata.drop_all(bind=bind)
