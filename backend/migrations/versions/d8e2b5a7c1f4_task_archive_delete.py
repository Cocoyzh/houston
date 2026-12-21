"""tasks.archived_at + deletable tasks: task_events cascade, usage_records keep (task_id SET NULL) (P0.5)

Revision ID: d8e2b5a7c1f4
Revises: c4f1a9e2d7b3
Create Date: 2026-12-21
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d8e2b5a7c1f4"
down_revision: Union[str, None] = "c4f1a9e2d7b3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True))
    # 删任务时事件跟着删；用量记录留下（按用户统计的花费不能因为删了任务就变少），只断开和任务的关联
    op.drop_constraint("task_events_task_id_fkey", "task_events", type_="foreignkey")
    op.create_foreign_key("task_events_task_id_fkey", "task_events", "tasks", ["task_id"], ["id"],
                          ondelete="CASCADE")
    op.alter_column("usage_records", "task_id", nullable=True)
    op.drop_constraint("usage_records_task_id_fkey", "usage_records", type_="foreignkey")
    op.create_foreign_key("usage_records_task_id_fkey", "usage_records", "tasks", ["task_id"], ["id"],
                          ondelete="SET NULL")


def downgrade() -> None:
    # 已经删过任务的话，这里会因为 task_id 为 NULL 的用量记录失败：先决定那些记录怎么处理再回退
    op.drop_constraint("usage_records_task_id_fkey", "usage_records", type_="foreignkey")
    op.create_foreign_key("usage_records_task_id_fkey", "usage_records", "tasks", ["task_id"], ["id"])
    op.alter_column("usage_records", "task_id", nullable=False)
    op.drop_constraint("task_events_task_id_fkey", "task_events", type_="foreignkey")
    op.create_foreign_key("task_events_task_id_fkey", "task_events", "tasks", ["task_id"], ["id"])
    op.drop_column("tasks", "archived_at")
