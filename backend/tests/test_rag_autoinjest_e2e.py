"""Сквозная проверка авто-ингестии: коммит снапшота → чанки в индексе.

Запускается в образе с реальной моделью (backend + requirements-ml.txt):
```
docker run --rm -v ml_models:/models -e HF_HOME=/models \
  -e TEST_DATABASE_URL=postgresql://...@postgres:5432/dwar_rater_e2e \
  -e RAG_INGESTION_ENABLED=true \
  -v "$(pwd)/backend:/app:rw" --network dwar-rater_default \
  --entrypoint sh dwar-rater-backend-ml:latest \
  -c "cd /app && python -m pytest tests/test_rag_autoinjest_e2e.py -v -s"
```
Без модели тест пропускается (нет sentence_transformers) — в CI он не мешает.

БД должна быть ОТДЕЛЬНОЙ от рабочей: тест создаёт и удаляет таблицы
через conftest (`_recreate_test_db`), поэтому на основной базе он упал бы
с DuplicateTable.
"""
import json
import os
import time

import pytest

from shared.models import db
from shared.models.rag_document import RagDocument
from shared.models.character_snapshot import CharacterSnapshot


def _has_real_model():
    try:
        import sentence_transformers  # noqa: F401
        return True
    except ImportError:
        return False


requires_model = pytest.mark.skipif(
    not _has_real_model(),
    reason='нужен образ с реальной моделью (requirements-ml.txt)',
)

SNAPSHOT_DATA = {
    'level': '45',
    'main_stats': {'Сила': '120', 'Ловкость': '60', 'Живучесть': '200'},
    'equipment_by_kind': {
        'Кираса': [{
            'title': 'Нагрудник «Зимний гром»',
            'quality': {'name': 'Отличное'},
            'level': '45',
            'set': 'Зимний гром',
            'star_level': 2,
            'skills': [{'title': 'Сила', 'value': '+2'}],
        }],
    },
    'sets': {'Зимний гром': {'parts': 2}},
}


@requires_model
def test_snapshot_commit_creates_chunks(app):
    """Коммит снапшота → фоновый поток индексирует → чанки в БД.

    Хук регистрируется сам в create_app (при RAG_INGESTION_ENABLED=true),
    поэтому в тесте достаточно сохранить снапшот.
    """

    with app.app_context():
        # Чистка перед стартом
        RagDocument.query.delete(synchronize_session=False)
        CharacterSnapshot.query.delete(synchronize_session=False)
        db.session.commit()

        assert getattr(app, '_rag_ingestion_hook_registered', False) is True, \
            'хук авто-ингестии не зарегистрирован — проверь RAG_INGESTION_ENABLED'

        snap = CharacterSnapshot(
            nick='ГномВоин',
            name='Воин',
            race='Дварф',
            rank='Капитан',
            snapshot_data=json.dumps(SNAPSHOT_DATA, ensure_ascii=False),
        )
        db.session.add(snap)
        db.session.commit()

        # Фоновый поток: ждём появления чанков (модель грузится ~30-60 с)
        deadline = time.time() + 240
        chunks = []
        while time.time() < deadline:
            chunks = RagDocument.query.filter_by(
                collection='snapshot_equipment', source_id=snap.id
            ).all()
            if chunks:
                break
            time.sleep(2)

        assert chunks, 'Фоновая ингестия не создала ни одного чанка за 240 с'

        doc = chunks[0]
        assert len(doc.embedding) == 1024
        assert doc.embedding_model == 'BAAI/bge-m3'
        # Персональный чанк: экипировка снапшота никогда не публична
        assert doc.is_public is False
        assert 'Зимний гром' in doc.chunk_text
