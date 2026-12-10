"""Reimbursement documents received by e-mail, waiting for approval

Revision ID: 017
Revises: 016
Create Date: 2026-12-10
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "017"
down_revision: str | None = "016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "inbox_documents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("message_id", sa.String(300), nullable=False),
        sa.Column("sender", sa.String(300)),
        sa.Column("subject", sa.String(500)),
        sa.Column("received_at", sa.DateTime(timezone=True)),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("content", sa.LargeBinary()),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("error", sa.Text()),
        sa.Column("source", sa.String(30)),
        sa.Column("number", sa.String(100)),
        sa.Column("issuer", sa.String(200)),
        sa.Column("amount", sa.Float()),
        sa.Column("document_id", sa.Integer(), sa.ForeignKey("reimbursement_documents.id", ondelete="SET NULL")),
        sa.Column("decided_by_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("message_id", "filename", name="uq_inbox_documents_message_filename"),
    )


def downgrade() -> None:
    op.drop_table("inbox_documents")
