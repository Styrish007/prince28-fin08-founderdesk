"""add chunk kind and page range metadata

Revision ID: 8d6a4c2b9f10
Revises: 0ac5b031d659
Create Date: 2026-12-01 20:38:44.603000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "8d6a4c2b9f10"
down_revision: Union[str, Sequence[str], None] = "0ac5b031d659"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "chunks",
        sa.Column("kind", sa.String(length=20), server_default="text", nullable=False),
    )
    op.add_column("chunks", sa.Column("page_end", sa.Integer(), nullable=True))
    op.execute("UPDATE chunks SET page_end = page_no")
    op.alter_column("chunks", "page_end", nullable=False)


def downgrade() -> None:
    op.drop_column("chunks", "page_end")
    op.drop_column("chunks", "kind")
