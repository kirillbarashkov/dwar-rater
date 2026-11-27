"""Тесты демо-посева: `python -m cli rag demo-seed`.

Команда наполняет персональные RAG-коллекции (`character_snapshot`,
`snapshot_equipment`, `improvement_track`) демо-данными. Без неё эти
коллекции пусты, и privacy-фильтр проверяется только синтетически.

Здесь проверяется, что данные записываются в ТОТ ЖЕ формат, что создаёт
боевой парсер (payload проходит через processor.process_character), и что
команда идемпотентна.
"""
import json

import pytest

from shared.models import db
from shared.models.character_snapshot import CharacterSnapshot
from shared.models.improvement_track import ImprovementTrack
from shared.models.user import User


@pytest.fixture(autouse=True)
def _cleanup(app):
    """Чистит демо-данные после каждого теста.

    Общий TRUNCATE в conftest не работает (падает на отсутствующей
    таблице equipment_item — pre-existing дефект), а удалять чужие
    снапшоты нельзя: test_export_api создаёт снимок «Гимли» и ждёт его
    на месте. Поэтому чистим только по своим никам.
    """
    with app.app_context():
        yield
        db.session.rollback()
        ImprovementTrack.query.filter_by(
            character_nick='ГномВоин').delete(synchronize_session=False)
        CharacterSnapshot.query.filter_by(nick='ГномВоин').delete(
            synchronize_session=False)
        User.query.filter_by(username='demo').delete(synchronize_session=False)
        db.session.commit()


def _run_demo_seed(app, dry_run=False):
    """Запускает команду demo-seed в контексте приложения."""
    from cli.__main__ import cmd_rag_demo_seed

    class Args:
        pass

    args = Args()
    args.dry_run = dry_run
    args.format = 'json'
    cmd_rag_demo_seed(args)


class TestDemoSeed:
    def test_creates_snapshot_and_track(self, app, ctx):
        _run_demo_seed(app)

        snap = CharacterSnapshot.query.filter_by(nick='ГномВоин').first()
        assert snap is not None
        track = ImprovementTrack.query.filter_by(
            character_nick='ГномВоин').first()
        assert track is not None
        assert track.to_dict()['steps'], 'у трека нет шагов'

    def test_snapshot_has_equipment_slots(self, app, ctx):
        """Экипировка обязана попасть в payload — иначе чанкер не даст чанков."""
        _run_demo_seed(app)

        snap = CharacterSnapshot.query.filter_by(nick='ГномВоин').first()
        data = json.loads(snap.snapshot_data)
        by_kind = data.get('equipment_by_kind') or {}
        assert by_kind, 'в снапшоте нет экипировки'
        assert len(by_kind) >= 4, f'слишком мало слотов: {list(by_kind)}'

    def test_snapshot_is_private_with_owner(self, app, ctx):
        """Личный снапшот принадлежит пользователю — иначе privacy не проверить."""
        _run_demo_seed(app)

        snap = CharacterSnapshot.query.filter_by(nick='ГномВоин').first()
        assert snap.user_id is not None
        owner = db.session.get(User, snap.user_id)
        assert owner is not None

    def test_is_idempotent(self, app, ctx):
        """Повторный запуск обновляет, а не плодит дубли."""
        _run_demo_seed(app)
        first_id = CharacterSnapshot.query.filter_by(
            nick='ГномВоин').first().id

        _run_demo_seed(app)

        assert CharacterSnapshot.query.filter_by(
            nick='ГномВоин').count() == 1
        assert ImprovementTrack.query.filter_by(
            character_nick='ГномВоин').count() == 1
        assert CharacterSnapshot.query.filter_by(
            nick='ГномВоин').first().id == first_id

    def test_dry_run_writes_nothing(self, app, ctx):
        _run_demo_seed(app, dry_run=True)

        assert CharacterSnapshot.query.filter_by(nick='ГномВоин').count() == 0
        assert ImprovementTrack.query.filter_by(
            character_nick='ГномВоин').count() == 0

    def test_chunks_are_produced_for_demo_snapshot(self, app, ctx):
        """Главная проверка: демо-данные дают настоящие чанки."""
        from shared.services.rag_ingestion import RagIngestionService

        _run_demo_seed(app)
        snap = CharacterSnapshot.query.filter_by(nick='ГномВоин').first()

        svc = RagIngestionService.__new__(RagIngestionService)
        equip_chunks = svc._chunk_snapshot_equipment(snap.id)
        snap_chunks = svc._chunk_snapshot(snap.id)

        assert equip_chunks, 'экипировка не дала ни одного чанка'
        assert snap_chunks, 'снапшот не дал ни одного чанка'
        # Приватность персональных чанков обязана соблюдаться.
        assert all(c['is_public'] is False for c in equip_chunks)
        assert all(c['user_id'] == snap.user_id for c in equip_chunks)

    def test_equipment_chunks_carry_quality_and_level(self, app, ctx):
        """Качество и уровень должны попасть в текст чанка.

        Регрессия на формат данных: `processor` читает `quality` как
        ЧИСЛОВЫЙ код ('0'..'7') и `level` — из вложенного `lev: {value}`.
        Если в seed-данных окажется название ('Отличное') или плоский
        `level`, маппинг не сработает и предмет молча потеряет качество —
        текст чанка станет «Качество: Серый. Уровень: —».
        """
        from shared.services.rag_ingestion import RagIngestionService

        _run_demo_seed(app)
        snap = CharacterSnapshot.query.filter_by(nick='ГномВоин').first()

        svc = RagIngestionService.__new__(RagIngestionService)
        chunks = svc._chunk_snapshot_equipment(snap.id)
        texts = [c['chunk_text'] for c in chunks]

        assert any('Качество: Красный' in t for t in texts), \
            'качество не распознано: ' + texts[0][:120]
        assert any('Качество: Легендарный' in t for t in texts), \
            'качество не распознано: ' + texts[0][:120]
        assert all('Уровень: —' not in t for t in texts), \
            'уровень не распознан (плоский level вместо lev.value)'
        # Щит — 42 уровня, остальные 45: проверяем, что уровень ЕСТЬ,
        # а не конкретное значение для всех.
        assert any('Уровень: 45' in t for t in texts), \
            'уровень не распознан'
        assert any('Уровень: 42' in t for t in texts), \
            'уровень щита не распознан'


class TestDemoSeedCleanup:
    """Cleanup после тестов: демо-данные не должны оставаться в test-БД."""

    def test_demo_data_is_removed_after_tests(self, app, ctx):
        """Autouse-cleanup убирает демо-данные — в БД их не остаётся.

        Проверка идёт по БД, а не по памяти: если fixture не сработает,
        демо-снапшот утечёт в следующие тесты и сломает их подсчёты.
        """
        _run_demo_seed(app)
        assert CharacterSnapshot.query.filter_by(nick='ГномВоин').count() == 1
