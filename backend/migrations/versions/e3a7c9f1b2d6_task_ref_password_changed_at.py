"""tasks.ref + users.password_changed_at (P0.5)

Revision ID: e3a7c9f1b2d6
Revises: d8e2b5a7c1f4
Create Date: 2026-12-21
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "e3a7c9f1b2d6"
down_revision: Union[str, None] = "d8e2b5a7c1f4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 用户填的分支名（NULL = 默认分支）。已有的任务不知道当时填的什么，留 NULL
    op.add_column("tasks", sa.Column("ref", sa.String(255), nullable=True))
    op.add_column("users", sa.Column("password_changed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "password_changed_at")
    op.drop_column("tasks", "ref")
