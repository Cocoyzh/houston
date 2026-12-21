"""add per-task event sequence (task_events.seq / tasks.event_seq)

Revision ID: c4f1e8a2b6d7
Revises: b7e2c4a91d03
Create Date: 2026-11-24 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c4f1e8a2b6d7'
down_revision: Union[str, Sequence[str], None] = 'b7e2c4a91d03'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 带常量默认值的 NOT NULL 列：PG 11+ 只改元数据，不重写整张表
    op.add_column(
        'tasks',
        sa.Column('event_seq', sa.Integer(), server_default='0', nullable=False),
    )
    # 先可空，回填之后再收紧成 NOT NULL
    op.add_column('task_events', sa.Column('seq', sa.Integer(), nullable=True))

    # 回填：历史事件都是单个 worker 顺序写、逐条提交的，id 顺序就是提交顺序，按 id 编号即可
    op.execute(
        """
        UPDATE task_events e
        SET seq = r.rn
        FROM (
            SELECT id, row_number() OVER (PARTITION BY task_id ORDER BY id) AS rn
            FROM task_events
        ) r
        WHERE e.id = r.id
        """
    )
    # 计数器接上已有的最大序号，新事件从 max + 1 开始
    op.execute(
        """
        UPDATE tasks t
        SET event_seq = m.max_seq
        FROM (SELECT task_id, max(seq) AS max_seq FROM task_events GROUP BY task_id) m
        WHERE t.id = m.task_id
        """
    )

    op.alter_column('task_events', 'seq', nullable=False)
    # 开发库数据量小，直接建。线上大表应先 CREATE UNIQUE INDEX CONCURRENTLY，
    # 再 ADD CONSTRAINT ... UNIQUE USING INDEX，避免 SHARE 锁挡住写入（见 S3-D1 热身）
    op.create_unique_constraint(
        'uq_task_events_task_id_seq', 'task_events', ['task_id', 'seq']
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('uq_task_events_task_id_seq', 'task_events', type_='unique')
    op.drop_column('task_events', 'seq')
    op.drop_column('tasks', 'event_seq')
