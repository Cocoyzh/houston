"""llm_keys: per-user named LLM keys, encrypted (P0)

Revision ID: a1d4e7c9b3f2
Revises: f7c3a8b2d5e9
Create Date: 2026-12-20 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a1d4e7c9b3f2'
down_revision: Union[str, Sequence[str], None] = 'f7c3a8b2d5e9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'llm_keys',
        sa.Column('id', sa.Uuid(), primary_key=True),
        sa.Column('user_id', sa.Uuid(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('name', sa.String(length=32), nullable=False),
        sa.Column('provider', sa.String(length=32), nullable=False),
        sa.Column('model', sa.String(length=100), nullable=False),
        sa.Column('fast_model', sa.String(length=100), nullable=True),
        sa.Column('key_ciphertext', sa.LargeBinary(), nullable=False),
        sa.Column('key_hint', sa.String(length=4), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.UniqueConstraint('user_id', 'name', name='uq_llm_keys_user_name'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('llm_keys')
