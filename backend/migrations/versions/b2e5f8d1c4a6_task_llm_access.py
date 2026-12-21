"""tasks: which LLM key and model, per-attempt proxy token; llm_keys: per-task token limit (P0)

Revision ID: b2e5f8d1c4a6
Revises: a1d4e7c9b3f2
Create Date: 2026-12-20 15:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b2e5f8d1c4a6'
down_revision: Union[str, Sequence[str], None] = 'a1d4e7c9b3f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 已经存过的 key 也带上默认上限，不留一批没有上限的
    op.add_column('llm_keys', sa.Column('max_tokens_per_task', sa.BigInteger(), server_default='5000000', nullable=True))
    # SET NULL：删掉 key 不该连任务一起删，也不该因为有任务用过就删不掉
    op.add_column('tasks', sa.Column('llm_key_id', sa.Uuid(), nullable=True))
    op.create_foreign_key('fk_tasks_llm_key_id', 'tasks', 'llm_keys', ['llm_key_id'], ['id'], ondelete='SET NULL')
    # 删 key 时 PG 要按它找引用它的任务，没有索引就得扫全表
    op.create_index('ix_tasks_llm_key_id', 'tasks', ['llm_key_id'])
    op.add_column('tasks', sa.Column('llm_model', sa.String(length=100), nullable=True))
    op.add_column('tasks', sa.Column('llm_fast_model', sa.String(length=100), nullable=True))
    op.add_column('tasks', sa.Column('llm_token_hash', sa.String(length=64), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    for c in ('llm_token_hash', 'llm_fast_model', 'llm_model'):
        op.drop_column('tasks', c)
    op.drop_index('ix_tasks_llm_key_id', table_name='tasks')
    op.drop_constraint('fk_tasks_llm_key_id', 'tasks', type_='foreignkey')
    op.drop_column('tasks', 'llm_key_id')
    op.drop_column('llm_keys', 'max_tokens_per_task')
