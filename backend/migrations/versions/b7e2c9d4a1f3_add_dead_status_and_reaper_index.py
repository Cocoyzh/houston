"""add task_status DEAD + partial index for the reaper (S4-D2)

Revision ID: b7e2c9d4a1f3
Revises: a9d3b5e7c1f2
Create Date: 2026-12-06 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b7e2c9d4a1f3'
down_revision: Union[str, Sequence[str], None] = 'a9d3b5e7c1f2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 新的枚举值要等添加它的事务提交之后才能用（PG 报 "unsafe use of new value"）。
    # env.py 把一次 upgrade 的所有迁移放在同一个事务里，所以单独提交它：以后哪个迁移要用 'DEAD'
    # （建 WHERE status='DEAD' 的索引、回填数据），和这个迁移一起跑也不会失败。
    # 大写：SAEnum 存的是枚举名，库里现有的值是 PENDING/RUNNING/...
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE task_status ADD VALUE IF NOT EXISTS 'DEAD'")

    op.create_index(
        'ix_tasks_running_lease_expires_at',
        'tasks',
        ['lease_expires_at'],
        unique=False,
        postgresql_where="status = 'RUNNING'",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_tasks_running_lease_expires_at', table_name='tasks')
    # 不撤销 'DEAD'：PG 没有 ALTER TYPE ... DROP VALUE，要删只能重建整个类型。
    # 留着一个没人用的枚举值无害；降级前若有 DEAD 的行，旧代码读到它会报错，需要先手工处理这些行
