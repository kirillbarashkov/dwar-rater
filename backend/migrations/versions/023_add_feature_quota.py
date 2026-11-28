"""Фаза 4: квоты фич и журнал использования.

Revision ID: 023_add_feature_quota
Revises: 022_add_dwar_cache

**Идемпотентность обязательна** (см. комментарий в 019): миграции запускают
несколько воркеров, CREATE без IF NOT EXISTS упал бы на «already exists».

Таблицы:
* `feature_quota` — настройка лимита (по фиче и по пользователю);
* `usage_event` — журнал попыток использования.

Подробный разбор семантики (скользящее окно, почему пишем ДО вызова
LLM, advisory-lock) — в `backend/shared/models/feature_quota.py`.
"""

from alembic import op
import sqlalchemy as sa

revision = '023_add_feature_quota'
down_revision = '022_add_dwar_cache'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'feature_quota',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('feature', sa.String(50), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('limit_value', sa.Integer(), nullable=True),
        sa.Column('window_seconds', sa.Integer(), nullable=False, server_default='86400'),
        sa.Column('description', sa.String(255), nullable=True),
        sa.Column('is_enabled', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['app_user.id']),
        sa.UniqueConstraint('feature', 'user_id', name='uq_feature_quota_feature_user'),
    )
    op.create_index('ix_feature_quota_feature', 'feature_quota', ['feature'],
                    if_not_exists=True)
    op.create_index('ix_feature_quota_user_id', 'feature_quota', ['user_id'],
                    if_not_exists=True)

    op.create_table(
        'usage_event',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('feature', sa.String(50), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('action', sa.String(50), nullable=False, server_default=''),
        sa.Column('outcome', sa.String(20), nullable=False,
                  server_default='allowed'),
        sa.Column('target_type', sa.String(30), nullable=True),
        sa.Column('target_id', sa.Integer(), nullable=True),
        sa.Column('meta', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
    )
    op.create_index('ix_usage_event_feature', 'usage_event', ['feature'],
                    if_not_exists=True)
    op.create_index('ix_usage_event_user_id', 'usage_event', ['user_id'],
                    if_not_exists=True)
    op.create_index('ix_usage_event_outcome', 'usage_event', ['outcome'],
                    if_not_exists=True)
    op.create_index('ix_usage_event_created_at', 'usage_event', ['created_at'],
                    if_not_exists=True)
    # Составной индекс под выборку «сколько попыток за последние N часов».
    op.create_index('ix_usage_event_feature_user_time', 'usage_event',
                    ['feature', 'user_id', 'created_at'], if_not_exists=True)


def downgrade():
    op.drop_index('ix_usage_event_feature_user_time', table_name='usage_event',
                  if_exists=True)
    op.drop_index('ix_usage_event_created_at', table_name='usage_event',
                  if_exists=True)
    op.drop_index('ix_usage_event_outcome', table_name='usage_event',
                  if_exists=True)
    op.drop_index('ix_usage_event_user_id', table_name='usage_event',
                  if_exists=True)
    op.drop_index('ix_usage_event_feature', table_name='usage_event',
                  if_exists=True)
    op.drop_table('usage_event', if_exists=True)

    op.drop_index('ix_feature_quota_user_id', table_name='feature_quota',
                  if_exists=True)
    op.drop_index('ix_feature_quota_feature', table_name='feature_quota',
                  if_exists=True)
    op.drop_table('feature_quota', if_exists=True)
