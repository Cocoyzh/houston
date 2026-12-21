"""add user credentials and api_keys (S5-D1)

Revision ID: d5a1c7e3f902
Revises: c3f8a1d6e2b4
Create Date: 2026-12-14 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd5a1c7e3f902'
down_revision: Union[str, Sequence[str], None] = 'c3f8a1d6e2b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # username 要 NOT NULL，但表里已经有行：直接加会失败。分三步：先允许 NULL → 回填旧行 → 再收紧
    op.add_column('users', sa.Column('username', sa.String(length=64), nullable=True))
    op.execute(
        "UPDATE users SET username = CASE"
        " WHEN id = '00000000-0000-0000-0000-000000000001' THEN 'dev'"
        " ELSE 'legacy-' || id::text END"
    )
    op.alter_column('users', 'username', nullable=False)
    op.create_unique_constraint('users_username_key', 'users', ['username'])
    # 允许 NULL：旧用户没有密码，也就不能用密码登录
    op.add_column('users', sa.Column('password_hash', sa.String(length=60), nullable=True))

    op.create_table(
        'api_keys',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('name', sa.String(length=64), nullable=False),
        sa.Column('prefix', sa.String(length=16), nullable=False),
        sa.Column('key_hash', sa.String(length=64), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('key_hash', name='api_keys_key_hash_key'),
    )
    op.create_index('ix_api_keys_user_id', 'api_keys', ['user_id'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_api_keys_user_id', table_name='api_keys')
    op.drop_table('api_keys')
    op.drop_column('users', 'password_hash')
    op.drop_constraint('users_username_key', 'users', type_='unique')
    op.drop_column('users', 'username')
