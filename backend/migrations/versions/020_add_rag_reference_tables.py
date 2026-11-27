"""Фаза 1: справочные таблицы RAG — game_rule, reference_build.

Revision ID: 020_add_rag_reference_tables
Revises: 019_add_skill_and_rag

**Идемпотентность обязательна** (см. комментарий в 019): миграции запускают
несколько воркеров, CREATE без IF NOT EXISTS упал бы на «already exists».

Таблицы наполняются вручную через CLI `seed_rag_bootstrap.py`:
  * game_rule      — 30–50 правил игры (слоты, сеты, качества, руны, медали)
  * reference_build — 5–10 эталонных билдов (проверенные сборки)

Обе публичные (user_id IS NULL, is_public=true): это справочные знания,
а не персональные данные игроков.
"""

from alembic import op
import sqlalchemy as sa

revision = '020_add_rag_reference_tables'
down_revision = '019_add_skill_and_rag'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'game_rule',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('category', sa.String(50), nullable=False),
        sa.Column('title', sa.String(200), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('extra', sa.JSON(), nullable=True),
        sa.Column('source_url', sa.String(500), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    op.create_index('ix_game_rule_category', 'game_rule', ['category'],
                    if_not_exists=True)

    op.create_table(
        'reference_build',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('category', sa.String(50), nullable=True),
        sa.Column('stats', sa.JSON(), nullable=True),
        sa.Column('equipment', sa.JSON(), nullable=True),
        sa.Column('progression', sa.JSON(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    op.create_index('ix_reference_build_category', 'reference_build',
                    ['category'], if_not_exists=True)


def downgrade():
    op.drop_index('ix_reference_build_category', table_name='reference_build',
                  if_exists=True)
    op.drop_table('reference_build', if_exists=True)

    op.drop_index('ix_game_rule_category', table_name='game_rule', if_exists=True)
    op.drop_table('game_rule', if_exists=True)
