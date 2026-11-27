"""Фаза 1: FK для skill.parent_id (иерархия навыков).

Revision ID: 021_add_skill_parent_fk
Revises: 020_add_rag_reference_tables

**Зачем.** Миграция 019 создала `skill.parent_id` как обычный Integer — без
внешнего ключа. ORM-модель объявляет relationship('Skill', remote_side=[id])
для иерархии навыков, и SQLAlchemy при маппинге падает:

    NoForeignKeysError: Could not determine join condition between parent/child
    tables on relationship Skill.parent - there are no foreign keys linking
    these tables.

Падение происходит на этапе `db.create_all()` в фикстуре тестов, и транзакция
остаётся в состоянии aborted — из-за чего падает весь setup, а не только
один тест.

**Идемпотентность обязательна** (см. комментарий в 019): миграции запускают
несколько воркеров, CREATE CONSTRAINT без IF NOT EXISTS упал бы на «already
exists». Поэтому FK создаётся через DO-блок с проверкой pg_constraint.
"""

from alembic import op

revision = '021_add_skill_parent_fk'
down_revision = '020_add_rag_reference_tables'
branch_labels = None
depends_on = None

FK_NAME = 'fk_skill_parent_id'
FK_RUN_NAME = 'fk_skill_run_skill_id'


def upgrade():
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{FK_NAME}'
                  AND conrelid = 'skill'::regclass
            ) THEN
                ALTER TABLE skill
                    ADD CONSTRAINT {FK_NAME}
                    FOREIGN KEY (parent_id) REFERENCES skill (id)
                    ON DELETE SET NULL;
            END IF;
        END $$;
    """)
    # skill_run.skill_id — тоже обычный Integer в миграции 019, а ORM
    # объявляет relationship('Skill') на SkillRun. Без FK та же ошибка
    # маппинга, только на другой паре таблиц.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{FK_RUN_NAME}'
                  AND conrelid = 'skill_run'::regclass
            ) THEN
                ALTER TABLE skill_run
                    ADD CONSTRAINT {FK_RUN_NAME}
                    FOREIGN KEY (skill_id) REFERENCES skill (id)
                    ON DELETE CASCADE;
            END IF;
        END $$;
    """)


def downgrade():
    op.execute(f"""
        ALTER TABLE skill_run DROP CONSTRAINT IF EXISTS {FK_RUN_NAME};
    """)
    op.execute(f"""
        ALTER TABLE skill DROP CONSTRAINT IF EXISTS {FK_NAME};
    """)
