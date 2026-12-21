"""add tasks.cancel_requested (S3-D2 running cancellation)

Revision ID: a9d3b5e7c1f2
Revises: c4f1e8a2b6d7
Create Date: 2026-11-25 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a9d3b5e7c1f2'
down_revision: Union[str, Sequence[str], None] = 'c4f1e8a2b6d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 带常量默认值的 NOT NULL 列：PG 11+ 只改元数据，不重写表，已有行读出来就是 false
    op.add_column(
        'tasks',
        sa.Column('cancel_requested', sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('tasks', 'cancel_requested')
