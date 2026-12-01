"""Тесты Фазы 1: RAG-чанкеры, upsert-идемпотентность, LocalEmbedder.

Реальная модель bge-m3 (2.3 ГБ) в тестах не используется — подменяется
фейковым эмбеддером. Проверка качества самой модели вынесена в отдельный
spike (scripts/spike_embedder.py), а в CI она не запускается.
"""
import json

import pytest

from shared.models import db
from shared.models.rag_document import RagDocument, EMBEDDING_DIM
from shared.models.character_snapshot import CharacterSnapshot
from shared.models.improvement_track import ImprovementTrack
from shared.models.game_rule import GameRule, ReferenceBuild
from shared.services.rag_ingestion import RagIngestionService


class FakeEmbedder:
    """Детерминированный эмбеддер: вектор зависит только от текста."""

    def __init__(self, dim=EMBEDDING_DIM, model_name='fake-embedder'):
        self.dim = dim
        self.model_name = model_name
        self.calls = []

    def encode_passages(self, passages):
        self.calls.append(list(passages))
        out = []
        for p in passages:
            # Простой детерминированный хэш-вектор — длина фиксированная.
            vec = [0.0] * self.dim
            h = hash(p) if False else sum(ord(c) * (i + 1) for i, c in enumerate(p))
            for i in range(self.dim):
                vec[i] = ((h + i * 7919) % 1000) / 1000.0
            out.append(vec)
        return out

    def encode_query(self, query):
        return self.encode_passages([query])[0]


@pytest.fixture
def ingestion(app):
    return RagIngestionService(embedder=FakeEmbedder())


@pytest.fixture(autouse=True)
def _cleanup(app):
    """Чистит за собой данные тестов.

    Общая тестовая БД, а `_truncate_all()` в conftest падает целиком
    (в списке таблиц есть отсутствующая equipment_item → TRUNCATE откатывается,
    очистка не происходит). Поэтому тест, оставляющий снапшоты, ломает
    чужие тесты вроде `test_snapshots_empty_list`.

    Дефект TRUNCATE — pre-existing (с коммита 6e25d90), его чинят отдельно;
    здесь новые тесты просто не должны зависеть от его работы.
    """
    with app.app_context():
        yield
        db.session.rollback()
        for model in (RagDocument, CharacterSnapshot, ImprovementTrack,
                      GameRule, ReferenceBuild):
            model.query.delete(synchronize_session=False)
        db.session.commit()


SNAPSHOT_DATA = {
    'level': '45',
    'main_stats': {'Сила': '120', 'Ловкость': '60', 'Живучесть': '200'},
    'combat_stats': {'Инициатива': '20', 'Стойкость': '15'},
    'equipment_by_kind': {
        'Кираса': [{
            'title': 'Нагрудник «Зимний гром»',
            'quality': {'name': 'Отличное'},
            'level': '45',
            'set': 'Зимний гром',
            'star_level': 2,
            'rune': 'Ледяной облик',
            'skills': [{'title': 'Сила', 'value': '+2'},
                       {'title': 'Живучесть', 'value': '+3'}],
        }],
        'Вещи стиля': {
            'Крылья': [{
                'title': 'Крылья феникса',
                'quality': {'name': 'Редкое'},
                'level': '30',
                'skills': [],
            }],
        },
    },
    'sets': {'Зимний гром': {'parts': 2}},
}


def _make_snapshot(user_id=None):
    snap = CharacterSnapshot(
        user_id=user_id,
        nick='ГномВоин',
        name='Воин',
        race='Дварф',
        rank='Капитан',
        snapshot_data=json.dumps(SNAPSHOT_DATA, ensure_ascii=False),
    )
    db.session.add(snap)
    db.session.commit()
    return snap


class TestChunkSnapshotEquipment:
    def test_chunks_from_equipment_by_kind(self, ctx, ingestion):
        snap = _make_snapshot()
        chunks = ingestion._chunk_snapshot_equipment(snap.id)

        # 1 предмет Кираса + 1 предмет в ветке 'Вещи стиля'
        assert len(chunks) == 2

        by_slot = {c['chunk_meta']['slot']: c for c in chunks}
        assert 'Кираса' in by_slot
        assert 'Вещи стиля' in by_slot

    def test_chunk_text_contains_game_terms(self, ctx, ingestion):
        snap = _make_snapshot()
        chunks = ingestion._chunk_snapshot_equipment(snap.id)
        kirasa = next(c for c in chunks if c['chunk_meta']['slot'] == 'Кираса')

        text = kirasa['chunk_text']
        assert 'Нагрудник «Зимний гром»' in text
        assert 'Кираса' in text
        assert 'Отличное' in text
        assert 'Зимний гром' in text
        assert 'Ледяной облик' in text
        assert 'Сила' in text and 'Живучесть' in text

    def test_nested_style_branch_keeps_sub_kind(self, ctx, ingestion):
        snap = _make_snapshot()
        chunks = ingestion._chunk_snapshot_equipment(snap.id)
        style = next(c for c in chunks if c['chunk_meta']['slot'] == 'Вещи стиля')

        assert style['chunk_meta']['sub_kind'] == 'Крылья'
        assert 'Крылья феникса' in style['chunk_text']

    def test_equipment_is_private(self, ctx, ingestion):
        snap = _make_snapshot()
        chunks = ingestion._chunk_snapshot_equipment(snap.id)
        # Персональная экипировка не публична
        assert all(c['is_public'] is False for c in chunks)

    def test_missing_snapshot_returns_empty(self, ctx, ingestion):
        assert ingestion._chunk_snapshot_equipment(999999) == []


class TestChunkSnapshot:
    def test_snapshot_chunk_has_stats(self, ctx, ingestion):
        snap = _make_snapshot()
        chunks = ingestion._chunk_snapshot(snap.id)
        assert len(chunks) == 1

        chunk = chunks[0]
        assert 'ГномВоин' in chunk['chunk_text']
        assert 'Сила' in chunk['chunk_text']
        assert chunk['chunk_meta']['race'] == 'Дварф'
        assert chunk['is_public'] is False

    def test_level_bucket(self):
        from shared.services.rag_ingestion import _level_bucket
        assert _level_bucket('45') == '40-49'
        assert _level_bucket(7) == '0-9'
        assert _level_bucket('') == ''


class TestChunkTrack:
    def test_track_chunk(self, ctx, ingestion):
        from shared.models.user import User
        user = User.query.filter_by(username='testuser').first()
        assert user is not None, 'фикстура app должна создать testuser'
        track = ImprovementTrack(
            user_id=user.id,
            character_nick='ГномВоин',
            target_type='scenario',
            target_ref='scenario:warrior',
            track_data=json.dumps([{'title': 'Набить Силу'}, {'title': 'Собрать сет'}]),
            total_progress=42.0,
            power_gap=15.5,
            phases_data=json.dumps([{'title': 'Фаза 1'}]),
        )
        db.session.add(track)
        db.session.commit()

        chunks = ingestion._chunk_track(track.id)
        assert len(chunks) == 1
        text = chunks[0]['chunk_text']
        assert 'ГномВоин' in text
        assert 'Набить Силу' in text
        assert 'Фаза 1' in text
        assert chunks[0]['chunk_meta']['step_count'] == 2


class TestChunkGameRule:
    def test_game_rule_chunk_is_public(self, ctx, ingestion):
        rule = GameRule(
            category='set',
            title='Сет «Зимний гром»',
            content='Сет состоит из 2 предметов: кираса и наплечники.',
        )
        db.session.add(rule)
        db.session.commit()

        chunks = ingestion._chunk_game_rule(rule.id)
        assert len(chunks) == 1
        assert chunks[0]['is_public'] is True
        assert chunks[0]['user_id'] is None
        assert 'Зимний гром' in chunks[0]['chunk_text']

    def test_reference_build_chunk_is_public(self, ctx, ingestion):
        build = ReferenceBuild(
            name='Воин 45+',
            description='Эталонная сборка воина',
            category='warrior',
            stats={'Сила': 120},
        )
        db.session.add(build)
        db.session.commit()

        chunks = ingestion._chunk_reference_build(build.id)
        assert len(chunks) == 1
        assert chunks[0]['is_public'] is True


class TestPruneStaleChunks:
    """Погашенное правило не должно оставаться в индексе и находиться поиском."""

    def test_prune_removes_chunks_of_deactivated_rule(self, ctx, ingestion):
        active = GameRule(category='rune', title='Закалка', content='Шаг даёт прирост')
        gone = GameRule(category='rune', title='Устаревшее', content='Старый текст')
        db.session.add_all([active, gone])
        db.session.commit()

        ingestion.upsert('game_rule', active.id,
                         ingestion._chunk_game_rule(active.id))
        ingestion.upsert('game_rule', gone.id,
                         ingestion._chunk_game_rule(gone.id))
        assert RagDocument.query.filter_by(collection='game_rule').count() == 2

        # Правило погасили: чанкер его больше не отдаёт, и в наборе его нет.
        gone.is_active = False
        db.session.commit()
        assert ingestion._chunk_game_rule(gone.id) == []

        removed = ingestion.prune_collection('game_rule', {active.id})

        assert removed == 1
        left = RagDocument.query.filter_by(collection='game_rule').all()
        assert [d.source_id for d in left] == [active.id]

    def test_prune_keeps_other_collections(self, ctx, ingestion):
        snap = _make_snapshot()
        docs = ingestion._chunk_snapshot_equipment(snap.id)
        ingestion.upsert('snapshot_equipment', snap.id, docs)

        rule = GameRule(category='rune', title='Закалка', content='Шаг даёт прирост')
        db.session.add(rule)
        db.session.commit()
        ingestion.upsert('game_rule', rule.id,
                         ingestion._chunk_game_rule(rule.id))

        ingestion.prune_collection('game_rule', set())

        assert RagDocument.query.filter_by(collection='game_rule').count() == 0
        assert RagDocument.query.filter_by(
            collection='snapshot_equipment').count() == len(docs)


class TestUpsert:
    def test_upsert_is_idempotent(self, ctx, ingestion):
        snap = _make_snapshot()
        docs = ingestion._chunk_snapshot_equipment(snap.id)

        ingestion.upsert('snapshot_equipment', snap.id, docs)
        first = RagDocument.query.filter_by(
            collection='snapshot_equipment', source_id=snap.id).count()
        assert first == len(docs)

        # Повторный upsert не должен плодить дубли
        ingestion.upsert('snapshot_equipment', snap.id, docs)
        second = RagDocument.query.filter_by(
            collection='snapshot_equipment', source_id=snap.id).count()
        assert second == first

    def test_upsert_replaces_old_chunks(self, ctx, ingestion):
        snap = _make_snapshot()
        docs = ingestion._chunk_snapshot_equipment(snap.id)
        ingestion.upsert('snapshot_equipment', snap.id, docs)

        # Новый набор — один чанк вместо двух
        ingestion.upsert('snapshot_equipment', snap.id, [docs[0]])
        assert RagDocument.query.filter_by(
            collection='snapshot_equipment', source_id=snap.id).count() == 1

    def test_embedding_has_model_dimension(self, ctx, ingestion):
        snap = _make_snapshot()
        docs = ingestion._chunk_snapshot_equipment(snap.id)
        ingestion.upsert('snapshot_equipment', snap.id, docs)

        doc = RagDocument.query.filter_by(
            collection='snapshot_equipment', source_id=snap.id).first()
        assert len(doc.embedding) == EMBEDDING_DIM
        assert doc.embedding_model == 'fake-embedder'

    def test_delete_by_source(self, ctx, ingestion):
        snap = _make_snapshot()
        docs = ingestion._chunk_snapshot_equipment(snap.id)
        ingestion.upsert('snapshot_equipment', snap.id, docs)
        assert RagDocument.query.count() > 0

        ingestion.delete_by_source('snapshot_equipment', snap.id)
        assert RagDocument.query.filter_by(
            collection='snapshot_equipment', source_id=snap.id).count() == 0


class TestLocalEmbedder:
    """Проверки логики без загрузки реальной модели."""

    def test_prefixes_applied(self):
        from shared.services.local_embedder import LocalEmbedder

        embedder = LocalEmbedder(load_mode='eager', unload_after_sec=0)
        captured = {}

        class FakeModel:
            def encode(self, texts, normalize_embeddings=False):
                captured['texts'] = list(texts)
                return [[0.0] * 4 for _ in texts]

            def get_sentence_embedding_dimension(self):
                return 4

        embedder._model = FakeModel()

        embedder.encode_query('куда копать')
        assert captured['texts'] == ['query: куда копать']

        embedder.encode_passages(['текст документа'])
        assert captured['texts'] == ['passage: текст документа']

    def test_encode_empty_returns_empty(self):
        from shared.services.local_embedder import LocalEmbedder

        embedder = LocalEmbedder()
        assert embedder.encode([]) == []
        assert embedder.encode_passages([]) == []

    def test_unload_resets_model(self):
        from shared.services.local_embedder import LocalEmbedder

        embedder = LocalEmbedder(load_mode='ondemand', unload_after_sec=0)
        embedder._model = object()
        assert embedder.is_loaded is True

        embedder.unload()
        assert embedder.is_loaded is False

    def test_maybe_unload_respects_timeout(self):
        from shared.services.local_embedder import LocalEmbedder
        import time

        embedder = LocalEmbedder(load_mode='ondemand', unload_after_sec=3600)
        embedder._model = object()
        embedder._last_used_at = time.time()
        # модель только что использована — выгружать рано
        assert embedder._maybe_unload() is False
        assert embedder.is_loaded is True

    def test_eager_mode_never_unloads(self):
        from shared.services.local_embedder import LocalEmbedder
        import time

        embedder = LocalEmbedder(load_mode='eager', unload_after_sec=1)
        embedder._model = object()
        embedder._last_used_at = time.time() - 9999
        assert embedder._maybe_unload() is False
        assert embedder.is_loaded is True


class TestPrivacy:
    def test_private_chunks_carry_owner(self, ctx, ingestion):
        from shared.models.user import User
        import bcrypt

        user = User(username='raguser', password_hash=bcrypt.hashpw(b'x', bcrypt.gensalt()).decode())
        db.session.add(user)
        db.session.commit()

        snap = _make_snapshot(user_id=user.id)
        chunks = ingestion._chunk_snapshot_equipment(snap.id)
        assert all(c['user_id'] == user.id for c in chunks)
        assert all(c['is_public'] is False for c in chunks)


class TestDwarCatalogChunker:
    """Каталог dwar.ru (Фаза 3): модель DwarCache теперь есть."""

    def test_returns_empty_for_unknown_id(self, ctx, ingestion):
        """Несуществующий cache_id — пустой результат, не исключение."""
        assert ingestion._chunk_dwar_catalog(999999) == []

    def test_chunks_item_fields(self, ctx, ingestion):
        """Чанк содержит название, слот, качество, комплект.

        Раньше тест проверял, что чанкер НЕ падает без модели — модель
        появилась в Фазе 3, и проверять стало нечего. Взамен проверяем
        то, что чанкер действительно делает.
        """
        from shared.models import db
        from shared.models.dwar_cache import DwarCache

        item = DwarCache(
            external_id=99001,
            url='https://w1.dwar.ru/artifact_info.php?artikul_id=99001',
            slot_type='Кираса',
            quality='5',
            set_name='Зимний гром',
            trend='Универсал',
            title='Нагрудник «Зимний гром»',
            parsed_data={
                'skills': [{'title': 'Сила', 'value': '+4'}],
                'desc': 'Доспехи из <b>северных</b> краев Фэо.',
            },
        )
        db.session.add(item)
        db.session.commit()

        try:
            docs = ingestion._chunk_dwar_catalog(item.id)

            assert len(docs) == 1
            doc = docs[0]
            assert 'Нагрудник «Зимний гром»' in doc['chunk_text']
            assert 'Кираса' in doc['chunk_text']
            assert 'Зимний гром' in doc['chunk_text']
            assert 'Сила +4' in doc['chunk_text']
            # Описание попадает в чанк, HTML-теги вычищены.
            assert 'Доспехи из северных краев Фэо.' in doc['chunk_text']
            assert '<b>' not in doc['chunk_text']
            assert doc['is_public'] is True
            assert doc['user_id'] is None
            assert doc['chunk_meta']['slot'] == 'Кираса'
            assert doc['chunk_meta']['external_id'] == 99001
        finally:
            DwarCache.query.filter_by(external_id=99001).delete(
                synchronize_session=False)
            db.session.commit()
