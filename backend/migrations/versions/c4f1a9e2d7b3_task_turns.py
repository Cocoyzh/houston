"""task_turns + tasks.turn / turn_start_attempt: multi-turn conversations (P0.5)

Revision ID: c4f1a9e2d7b3
Revises: b2e5f8d1c4a6
Create Date: 2026-12-21 16:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'c4f1a9e2d7b3'
down_revision: Union[str, Sequence[str], None] = 'b2e5f8d1c4a6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 已有任务都算第 1 轮，第 1 轮开始前 attempt 是 0
    op.add_column('tasks', sa.Column('turn', sa.Integer(), server_default='1', nullable=False))
    op.add_column('tasks', sa.Column('turn_start_attempt', sa.Integer(), server_default='0', nullable=False))
    op.create_table(
        'task_turns',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('task_id', sa.Uuid(), nullable=False),
        sa.Column('turn', sa.Integer(), nullable=False),
        sa.Column('prompt', sa.Text(), nullable=False),
        sa.Column('test_command', sa.Text(), nullable=True),
        sa.Column('llm_key_id', sa.Uuid(), nullable=True),
        sa.Column('llm_model', sa.String(length=100), nullable=True),
        sa.Column('first_attempt', sa.Integer(), nullable=False),
        # 枚举类型 task_status 已经存在，不再建
        sa.Column('status', postgresql.ENUM(name='task_status', create_type=False), nullable=True),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('idempotency_key', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['task_id'], ['tasks.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['llm_key_id'], ['llm_keys.id'], name='fk_task_turns_llm_key_id', ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('task_id', 'turn', name='uq_task_turns_task_turn'),
        sa.UniqueConstraint('task_id', 'idempotency_key', name='uq_task_turns_task_idempotency_key'),
    )
    op.create_index('ix_task_turns_llm_key_id', 'task_turns', ['llm_key_id'])
    # 给已有的任务补第 1 轮。终态任务的 status/finished_at 留空：当前轮的状态看 tasks 表
    op.execute("""
        INSERT INTO task_turns (task_id, turn, prompt, test_command, llm_key_id, llm_model, first_attempt, created_at)
        SELECT id, 1, prompt, test_command, llm_key_id, llm_model, 1, created_at FROM tasks
    """)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_task_turns_llm_key_id', table_name='task_turns')
    op.drop_table('task_turns')
    op.drop_column('tasks', 'turn_start_attempt')
    op.drop_column('tasks', 'turn')
