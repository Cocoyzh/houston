"""add task repo_url / commit_sha

Revision ID: b7e2c4a91d03
Revises: a3c51e9d2f40
Create Date: 2026-11-13 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b7e2c4a91d03'
down_revision: Union[str, Sequence[str], None] = 'a3c51e9d2f40'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # 可空列：已有的任务没有仓库，自动为 NULL，加列不需要回填
    op.add_column('tasks', sa.Column('repo_url', sa.Text(), nullable=True))
    op.add_column('tasks', sa.Column('commit_sha', sa.String(length=64), nullable=True))
    # 已有行两列都是 NULL，两个约束都成立，ADD CONSTRAINT 校验全表不会失败
    op.create_check_constraint(
        'ck_tasks_repo_url_commit_sha_paired',
        'tasks',
        '(repo_url IS NULL) = (commit_sha IS NULL)',
    )
    op.create_check_constraint(
        'ck_tasks_commit_sha_format',
        'tasks',
        "commit_sha ~ '^[0-9a-f]{40}([0-9a-f]{24})?$'",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_tasks_commit_sha_format', 'tasks', type_='check')
    op.drop_constraint('ck_tasks_repo_url_commit_sha_paired', 'tasks', type_='check')
    op.drop_column('tasks', 'commit_sha')
    op.drop_column('tasks', 'repo_url')
