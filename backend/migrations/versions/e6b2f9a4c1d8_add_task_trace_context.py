"""add tasks.trace_context (S5-D4 tracing)

Revision ID: e6b2f9a4c1d8
Revises: d5a1c7e3f902
Create Date: 2026-12-16 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'e6b2f9a4c1d8'
down_revision: Union[str, Sequence[str], None] = 'd5a1c7e3f902'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 可为 NULL、没有默认值：只改元数据，不重写表；老任务读出来是 NULL，worker 按"新树的根"处理
    op.add_column('tasks', sa.Column('trace_context', postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('tasks', 'trace_context')
