"""Фаза 3: кэш страниц предметов dwar.ru — таблица dwar_cache.

Revision ID: 022_add_dwar_cache
Revises: 021_add_skill_parent_fk

**Идемпотентность обязательна** (см. комментарий в 019): миграции запускают
несколько воркеров, CREATE без IF NOT EXISTS упал бы на «already exists».

Таблица — кэш ответов краулера. Наполняется явно:
`python -m cli rag crawl` (краулер по умолчанию выключен флагом
DWAR_CRAWLER_ENABLED).

Внешний id — `artikul_id`, шаблон предмета в каталоге dwar.ru.
НЕ путать с `artifact_id`: это id конкретного экземпляра вещи у игрока
(10-значные номера), каталог же оперирует малыми id (37577, 40010).

Privacy: все записи публичные — это справочные данные игры, а не данные
игроков. Персональных полей (user_id, ник) в таблице нет вовсе.
"""

from alembic import op
import sqlalchemy as sa

revision = '022_add_dwar_cache'
down_revision = '021_add_skill_parent_fk'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'dwar_cache',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('external_id', sa.Integer(), nullable=False),
        sa.Column('url', sa.String(500), nullable=False),
        sa.Column('slot_type', sa.String(50), nullable=True),
        sa.Column('slot_kind_id', sa.Integer(), nullable=True),
        sa.Column('http_code', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('title', sa.String(255), nullable=True),
        sa.Column('quality', sa.String(10), nullable=True),
        sa.Column('trend', sa.String(50), nullable=True),
        sa.Column('set_name', sa.String(100), nullable=True),
        sa.Column('enchantment_level', sa.Integer(), nullable=True),
        sa.Column('required_level', sa.Integer(), nullable=True),
        sa.Column('parsed_data', sa.JSON(), nullable=True),
        sa.Column('discovered_via', sa.String(20), nullable=True),
        sa.Column('depth_from_seed', sa.Integer(), nullable=True),
        sa.Column('fetched_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    op.create_index('ix_dwar_cache_external_id', 'dwar_cache',
                    ['external_id'], if_not_exists=True)
    op.create_index('ix_dwar_cache_slot_type', 'dwar_cache',
                    ['slot_type'], if_not_exists=True)
    op.create_index('ix_dwar_cache_fetched_at', 'dwar_cache',
                    ['fetched_at'], if_not_exists=True)
    # Составной индекс (слот, внешний id) — по нему идёт выборка
    # «все предметы слота» и проверка «сменился ли слот».
    op.create_index('ix_dwar_cache_slot_id', 'dwar_cache',
                    ['slot_type', 'external_id'], if_not_exists=True)
    # URL уникален: повторный обход того же предмета не плодит дубли.
    op.create_index('ix_dwar_cache_url', 'dwar_cache', ['url'],
                    unique=True, if_not_exists=True)


def downgrade():
    op.drop_index('ix_dwar_cache_url', table_name='dwar_cache',
                  if_exists=True)
    op.drop_index('ix_dwar_cache_slot_id', table_name='dwar_cache',
                  if_exists=True)
    op.drop_index('ix_dwar_cache_fetched_at', table_name='dwar_cache',
                  if_exists=True)
    op.drop_index('ix_dwar_cache_slot_type', table_name='dwar_cache',
                  if_exists=True)
    op.drop_index('ix_dwar_cache_external_id', table_name='dwar_cache',
                  if_exists=True)
    op.drop_table('dwar_cache', if_exists=True)
