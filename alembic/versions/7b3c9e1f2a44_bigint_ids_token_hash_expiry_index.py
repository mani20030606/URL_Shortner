"""bigint ids, management token hash, expires_at index

Revision ID: 7b3c9e1f2a44
Revises: 06ea7da41e77
Create Date: 2026-12-19 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "7b3c9e1f2a44"
down_revision: Union[str, Sequence[str], None] = "06ea7da41e77"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    is_postgres = op.get_bind().dialect.name == "postgresql"

    with op.batch_alter_table("urls", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("management_token_hash", sa.String(length=64), nullable=True)
        )
        batch_op.create_index("ix_urls_expires_at", ["expires_at"], unique=False)

    if is_postgres:
        # SQLite integers are already 64-bit; only Postgres needs widening.
        op.alter_column("urls", "id", type_=sa.BigInteger(), existing_nullable=False)
        op.alter_column("urls", "clicks", type_=sa.BigInteger(), existing_nullable=False)


def downgrade() -> None:
    is_postgres = op.get_bind().dialect.name == "postgresql"

    if is_postgres:
        op.alter_column("urls", "clicks", type_=sa.Integer(), existing_nullable=False)
        op.alter_column("urls", "id", type_=sa.Integer(), existing_nullable=False)

    with op.batch_alter_table("urls", schema=None) as batch_op:
        batch_op.drop_index("ix_urls_expires_at")
        batch_op.drop_column("management_token_hash")
