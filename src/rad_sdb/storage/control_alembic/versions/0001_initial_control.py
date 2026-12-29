"""Initial RAD-SDB multi-project control plane schema.

Revision ID: 0001_initial_control
Revises:
Create Date: 2026-12-29
"""

from __future__ import annotations

from alembic import op

from rad_sdb.storage import control_models as _control_models  # noqa: F401
from rad_sdb.storage.control_models import ControlBase

revision: str = "0001_initial_control"
down_revision: str | None = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    ControlBase.metadata.create_all(bind=bind)


def downgrade() -> None:
    bind = op.get_bind()
    ControlBase.metadata.drop_all(bind=bind)
