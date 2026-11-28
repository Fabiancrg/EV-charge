"""Battery level of the car at the start and at the end of a charging session

Revision ID: 016
Revises: 015
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "016"
down_revision: str | None = "015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("charge_sessions", sa.Column("soc_start", sa.Integer()))
    op.add_column("charge_sessions", sa.Column("soc_end", sa.Integer()))


def downgrade() -> None:
    with op.batch_alter_table("charge_sessions") as batch:
        batch.drop_column("soc_end")
        batch.drop_column("soc_start")
