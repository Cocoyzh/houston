"""usage_records: cumulative per attempt/model with price snapshot; add model_prices (S5-D5)

Revision ID: f7c3a8b2d5e9
Revises: e6b2f9a4c1d8
Create Date: 2026-12-19 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f7c3a8b2d5e9'
down_revision: Union[str, Sequence[str], None] = 'e6b2f9a4c1d8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PRICE_COLUMNS = ('input_price', 'cache_read_price', 'cache_write_price', 'output_price')

# 美元 / 百万 token，2026-12-19 查自官方价格页。之后调价直接 UPDATE model_prices，不改这里。
#   https://platform.claude.com/docs/en/about-claude/pricing （缓存写入按 5 分钟档）
#   https://api-docs.deepseek.com/quick_start/pricing
# DeepSeek 分峰谷价，这里一律填高峰价（谷时的两倍）：一行只有一份单价，分不出时段，宁可估高。
#   它没有单独的缓存写入价，也总是上报 0，按未命中价填。
# 没有 claude-haiku-5-5：它按单次 prompt 长短分两档，累计值里看不出每次多长，留作未定价，不猜。
PRICES = [
    # model,                   input, cache_read, cache_write, output
    ('claude-fable-5-2',       '8',    '0.20',  '10',    '40'),
    ('claude-opus-5-5',        '4',    '0.20',  '5',     '20'),
    ('claude-opus-5',          '5',    '0.50',  '6.25',  '25'),
    ('claude-sonnet-5-5',      '2',    '0.10',  '2.50',  '10'),
    ('claude-sonnet-5',        '2',    '0.20',  '2.50',  '10'),
    ('claude-haiku-4-5',       '1',    '0.10',  '1.25',  '5'),
    ('deepseek-flash',         '0.3',  '0.006', '0.3',   '1.2'),
    ('deepseek-flash[1M]',     '0.3',  '0.006', '0.3',   '1.2'),
    ('deepseek-v4-pro',        '1.32', '0.044', '1.32',  '3.96'),
]


def upgrade() -> None:
    """Upgrade schema."""
    prices = op.create_table(
        'model_prices',
        sa.Column('model', sa.String(length=100), primary_key=True),
        *(sa.Column(c, sa.Numeric(12, 6), nullable=False) for c in PRICE_COLUMNS),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    )
    op.bulk_insert(prices, [dict(zip(('model', *PRICE_COLUMNS), row)) for row in PRICES])

    # 在此之前没有任何代码写过 usage_records。新列 NOT NULL 又不给默认值：万一表里有数据，
    # 迁移会直接失败，而不是编一个 attempt 或模型名填进去
    op.add_column('usage_records', sa.Column('attempt', sa.Integer(), nullable=False))
    op.add_column('usage_records', sa.Column('model', sa.String(length=100), nullable=False))
    for c in ('calls', 'cache_read_tokens', 'cache_write_tokens'):
        op.add_column('usage_records', sa.Column(c, sa.BigInteger(), nullable=False))
    for c in ('input_tokens', 'output_tokens'):
        op.alter_column('usage_records', c, type_=sa.BigInteger(), existing_type=sa.Integer(), existing_nullable=False)
    for c in PRICE_COLUMNS:
        op.add_column('usage_records', sa.Column(c, sa.Numeric(12, 6), nullable=True))
    op.add_column('usage_records', sa.Column('cost_usd', sa.Numeric(), sa.Computed(
        '(input_tokens * input_price + cache_read_tokens * cache_read_price'
        ' + cache_write_tokens * cache_write_price + output_tokens * output_price) * 0.000001',
        persisted=True), nullable=True))
    op.add_column('usage_records', sa.Column(
        'updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False))
    op.create_unique_constraint(
        'uq_usage_records_task_attempt_model', 'usage_records', ['task_id', 'attempt', 'model'])
    op.create_index('ix_usage_records_user_created', 'usage_records', ['user_id', 'created_at'])


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_usage_records_user_created', table_name='usage_records')
    op.drop_constraint('uq_usage_records_task_attempt_model', 'usage_records', type_='unique')
    for c in ('cost_usd', 'updated_at', *PRICE_COLUMNS, 'cache_write_tokens', 'cache_read_tokens', 'calls',
              'model', 'attempt'):
        op.drop_column('usage_records', c)
    for c in ('input_tokens', 'output_tokens'):
        op.alter_column('usage_records', c, type_=sa.Integer(), existing_type=sa.BigInteger(), existing_nullable=False)
    op.drop_table('model_prices')
