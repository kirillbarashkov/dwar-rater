"""Фаза 0.5 + Skills/RAG: pgvector extension, rag_document, skill, skill_run,
parser_signal, improvement_track.source_skill_id.

Revision ID: 019_add_skill_and_rag
Revises: 018_treasury_operation_indexes

**Идемпотентность обязательна.** При старте бэкенда миграции запускают несколько
воркеров, файловый лок разводит их не всегда (см. комментарий в 018). Повторный
CREATE без IF NOT EXISTS упал бы на «already exists» и откатил транзакцию
вместе с записью версии. Поэтому: CREATE EXTENSION IF NOT EXISTS, все индексы —
с if_not_exists, таблицы — с if_not_exists=True в create_table.

**CREATE EXTENSION vector требует pgvector в образе PostgreSQL.** Официального
alpine-образа с pgvector не существует, поэтому расширение собирается из
исходников в Dockerfile.postgres (см. PGVECTOR_VERSION там).
"""

from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

revision = '019_add_skill_and_rag'
down_revision = '018_treasury_operation_indexes'
branch_labels = None
depends_on = None

# BAAI/bge-m3 → 1024 измерения. Менять при смене модели эмбеддингов.
EMBEDDING_DIM = 1024


def upgrade():
    # 1) Расширение pgvector. Идемпотентно; если расширения нет в образе —
    #    миграция упадёт, и это правильно: STRICT_MIGRATIONS на проде превращает
    #    провал в остановку контейнера, а не в тихую порчу схемы.
    op.execute('CREATE EXTENSION IF NOT EXISTS vector')

    # 2) Связь трека с навыком, который породил его шаги.
    op.add_column(
        'improvement_track',
        sa.Column('source_skill_id', sa.Integer(), nullable=True),
    )
    op.create_index(
        'ix_improvement_track_source_skill_id',
        'improvement_track',
        ['source_skill_id'],
        if_not_exists=True,
    )

    # 3) RAG-документы. embedding — vector(1024); HNSW-индекс на cosine.
    op.create_table(
        'rag_document',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('collection', sa.String(50), nullable=False),
        sa.Column('source_id', sa.Integer(), nullable=True),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('is_public', sa.Boolean(), nullable=False,
                  server_default=sa.true()),
        sa.Column('chunk_text', sa.Text(), nullable=False),
        sa.Column('chunk_meta', sa.JSON(), nullable=True),
        sa.Column('embedding', Vector(EMBEDDING_DIM), nullable=False),
        sa.Column('embedding_model', sa.String(100), nullable=False),
        sa.Column('embedded_at', sa.DateTime(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    op.create_index('ix_rag_document_collection', 'rag_document',
                    ['collection'], if_not_exists=True)
    op.create_index('ix_rag_document_source_id', 'rag_document',
                    ['source_id'], if_not_exists=True)
    op.create_index('ix_rag_document_user_id', 'rag_document',
                    ['user_id'], if_not_exists=True)
    op.create_index('ix_rag_document_is_public', 'rag_document',
                    ['is_public'], if_not_exists=True)
    # HNSW (pgvector >= 0.5) — сублинейный поиск по cosine.
    op.execute(
        'CREATE INDEX IF NOT EXISTS ix_rag_document_embedding_hnsw '
        'ON rag_document USING hnsw (embedding vector_cosine_ops)'
    )
    # GIN по tsvector — вторая половина hybrid-поиска (полнотекст).
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_rag_document_chunk_text_gin "
        "ON rag_document USING gin (to_tsvector('russian', chunk_text))"
    )

    # 4) Навыки (Skills-as-Scenarios).
    op.create_table(
        'skill',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('parent_id', sa.Integer(), nullable=True),
        sa.Column('slug', sa.String(100), nullable=False),
        sa.Column('name', sa.String(200), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('input_schema', sa.JSON(), nullable=False),
        sa.Column('output_schema', sa.JSON(), nullable=False),
        sa.Column('prompt_template', sa.Text(), nullable=False),
        sa.Column('fallback_template', sa.Text(), nullable=True),
        sa.Column('rag_collections', sa.JSON(), nullable=True),
        sa.Column('rag_top_k', sa.Integer(), nullable=True, server_default='20'),
        sa.Column('is_system', sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column('is_public', sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column('approved_by_admin', sa.Boolean(), nullable=False,
                  server_default=sa.false()),
        sa.Column('author_user_id', sa.Integer(), nullable=True),
        sa.Column('run_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('avg_rating', sa.Float(), nullable=False, server_default='0'),
        sa.Column('rating_count', sa.Integer(), nullable=False,
                  server_default='0'),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    op.create_index('ix_skill_parent_id', 'skill', ['parent_id'],
                    if_not_exists=True)
    op.create_index('ix_skill_is_public', 'skill', ['is_public'],
                    if_not_exists=True)
    op.create_index('ix_skill_author_user_id', 'skill', ['author_user_id'],
                    if_not_exists=True)
    op.create_index('ix_skill_slug', 'skill', ['slug'], unique=True,
                    if_not_exists=True)

    op.create_table(
        'skill_run',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('skill_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('input_data', sa.JSON(), nullable=False),
        sa.Column('output_data', sa.JSON(), nullable=False),
        sa.Column('rag_refs', sa.JSON(), nullable=True),
        sa.Column('rag_meta', sa.JSON(), nullable=True),
        sa.Column('parser_signals', sa.JSON(), nullable=True),
        sa.Column('user_rating', sa.Integer(), nullable=True),
        sa.Column('user_feedback', sa.Text(), nullable=True),
        sa.Column('was_helpful', sa.Boolean(), nullable=True),
        sa.Column('resulted_in_track_id', sa.Integer(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    op.create_index('ix_skill_run_skill_id', 'skill_run', ['skill_id'],
                    if_not_exists=True)
    op.create_index('ix_skill_run_user_id', 'skill_run', ['user_id'],
                    if_not_exists=True)
    op.create_index('ix_skill_run_created_at', 'skill_run', ['created_at'],
                    if_not_exists=True)

    # 5) Сигналы парсера (Parser Quality Signals).
    op.create_table(
        'parser_signal',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('snapshot_id', sa.Integer(), nullable=True),
        sa.Column('equipment_item_id', sa.Integer(), nullable=True),
        sa.Column('artifact_id', sa.String(20), nullable=True),
        sa.Column('severity', sa.String(20), nullable=False),
        sa.Column('category', sa.String(50), nullable=False),
        sa.Column('code', sa.String(100), nullable=False),
        sa.Column('message', sa.Text(), nullable=True),
        sa.Column('payload', sa.JSON(), nullable=True),
        sa.Column('source_url', sa.String(500), nullable=True),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('occurrences', sa.Integer(), nullable=False,
                  server_default='1'),
        sa.Column('last_seen_at', sa.DateTime(), nullable=True),
        sa.Column('resolved_at', sa.DateTime(), nullable=True),
        sa.Column('resolved_in_parser_version', sa.String(50), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        if_not_exists=True,
    )
    op.create_index('ix_parser_signal_snapshot_id', 'parser_signal',
                    ['snapshot_id'], if_not_exists=True)
    op.create_index('ix_parser_signal_code', 'parser_signal', ['code'],
                    if_not_exists=True)
    op.create_index('ix_parser_signal_severity', 'parser_signal', ['severity'],
                    if_not_exists=True)
    op.create_index('ix_parser_signal_fingerprint', 'parser_signal',
                    ['fingerprint'], if_not_exists=True)
    op.execute(
        'CREATE INDEX IF NOT EXISTS ix_parser_signal_code_unresolved '
        'ON parser_signal (code, resolved_at)'
    )

    # 6) FK создаётся последним: таблица skill должна существовать.
    with op.batch_alter_table('improvement_track') as batch_op:
        batch_op.create_foreign_key(
            'fk_improvement_track_source_skill_id',
            'skill',
            ['source_skill_id'],
            ['id'],
        )


def downgrade():
    with op.batch_alter_table('improvement_track') as batch_op:
        batch_op.drop_constraint('fk_improvement_track_source_skill_id',
                                 type_='foreignkey')
    op.drop_index('ix_improvement_track_source_skill_id',
                  table_name='improvement_track', if_exists=True)
    op.drop_column('improvement_track', 'source_skill_id')

    op.execute('DROP INDEX IF EXISTS ix_parser_signal_code_unresolved')
    for idx in ('ix_parser_signal_fingerprint', 'ix_parser_signal_severity',
                'ix_parser_signal_code', 'ix_parser_signal_snapshot_id'):
        op.drop_index(idx, table_name='parser_signal', if_exists=True)
    op.drop_table('parser_signal', if_exists=True)

    for idx in ('ix_skill_run_created_at', 'ix_skill_run_user_id',
                'ix_skill_run_skill_id'):
        op.drop_index(idx, table_name='skill_run', if_exists=True)
    op.drop_table('skill_run', if_exists=True)

    for idx in ('ix_skill_slug', 'ix_skill_author_user_id',
                'ix_skill_is_public', 'ix_skill_parent_id'):
        op.drop_index(idx, table_name='skill', if_exists=True)
    op.drop_table('skill', if_exists=True)

    op.execute('DROP INDEX IF EXISTS ix_rag_document_chunk_text_gin')
    op.execute('DROP INDEX IF EXISTS ix_rag_document_embedding_hnsw')
    for idx in ('ix_rag_document_is_public', 'ix_rag_document_user_id',
                'ix_rag_document_source_id', 'ix_rag_document_collection'):
        op.drop_index(idx, table_name='rag_document', if_exists=True)
    op.drop_table('rag_document', if_exists=True)

    # Расширение оставляем: его могут использовать другие миграции/объекты.
    # Удалять расширение в downgrade рискованно — это глобальный объект БД.
