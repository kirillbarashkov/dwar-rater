"""Тесты Фазы 2: RagRetriever (hybrid search + privacy) и RerankerService.

Реальная модель bge-m3 не используется — подменяется фейковым эмбеддером
с детерминированными векторами. Качество самой модели проверяется
spike'ом, а в CI она недоступна.

Одна проверка — с настоящей моделью — живёт в
`tests/test_rag_autoinjest_e2e.py`.
"""
import pytest

from shared.models import db
from shared.models.rag_document import RagDocument, EMBEDDING_DIM
from shared.services.rag_retriever import RagRetriever


class FakeEmbedder:
    """Детерминированный эмбеддер: вектор зависит только от текста.

    Важно: разные тексты дают РАЗНЫЕ векторы, а одинаковые — одинаковые.
    Иначе тест на hybrid-поиск ничего не проверял бы.
    """

    def __init__(self, dim=EMBEDDING_DIM, model_name='fake-embedder'):
        self.dim = dim
        self.model_name = model_name
        self.queries = []

    def _vector(self, text):
        vec = [0.0] * self.dim
        h = sum(ord(c) * (i + 1) for i, c in enumerate(text))
        for i in range(self.dim):
            vec[i] = ((h + i * 7919) % 1000) / 1000.0
        return vec

    def encode_passages(self, passages):
        return [self._vector(p) for p in passages]

    def encode_query(self, query):
        self.queries.append(query)
        return self._vector(query)


@pytest.fixture
def embedder():
    return FakeEmbedder()


@pytest.fixture
def retriever(embedder):
    return RagRetriever(embedder=embedder)


def _add_doc(collection, text, user_id=None, is_public=True, meta=None,
             source_id=1, embedding=None):
    emb = embedding or [0.1] * EMBEDDING_DIM
    doc = RagDocument(
        collection=collection,
        source_id=source_id,
        user_id=user_id,
        is_public=is_public,
        chunk_text=text,
        chunk_meta=meta or {},
        embedding=emb,
        embedding_model='fake-embedder',
    )
    db.session.add(doc)
    db.session.flush()
    return doc


@pytest.fixture(autouse=True)
def _cleanup(app):
    with app.app_context():
        yield
        db.session.rollback()
        RagDocument.query.delete(synchronize_session=False)
        db.session.commit()


class TestPrivacy:
    """Privacy-фильтр — ядро сервиса. Проверяется первым и жёстче всего."""

    def test_private_doc_of_other_user_is_hidden(self, app, ctx, retriever):
        _add_doc('game_rule', 'Секретное правило', user_id=999,
                 is_public=False)

        results = retriever.retrieve('Секретное правило', current_user_id=1)

        assert results == [], 'чужой приватный документ попал в выдачу'

    def test_private_doc_of_current_user_is_visible(self, app, ctx, retriever):
        _add_doc('game_rule', 'Моё правило', user_id=1, is_public=False)

        results = retriever.retrieve('Моё правило', current_user_id=1)

        assert len(results) == 1
        assert results[0][0].chunk_text == 'Моё правило'

    def test_public_doc_visible_to_anyone(self, app, ctx, retriever):
        _add_doc('game_rule', 'Публичное правило', is_public=True)

        results = retriever.retrieve('Публичное правило', current_user_id=777)

        assert len(results) == 1

    def test_anonymous_user_sees_only_public(self, app, ctx, retriever):
        """Без current_user_id видны только публичные документы."""
        _add_doc('game_rule', 'Публичное правило', is_public=True)
        _add_doc('game_rule', 'Чужое правило', user_id=5, is_public=False,
                 source_id=2)

        results = retriever.retrieve('правило', current_user_id=None)

        assert len(results) == 1
        assert results[0][0].is_public is True

    def test_privacy_holds_for_text_search(self, app, ctx, retriever):
        """Privacy держится и для полнотекстовой ветки, и для векторной."""
        _add_doc('game_rule', 'Секретный запрет', user_id=999,
                 is_public=False)

        results = retriever.retrieve('Секретный запрет', current_user_id=1)

        assert results == []


class TestSearch:
    def test_finds_document_by_text(self, app, ctx, retriever):
        _add_doc('game_rule', 'Правило о закалке оружия +15')

        results = retriever.retrieve('закалке оружия', current_user_id=1)

        assert len(results) >= 1
        assert 'закалке' in results[0][0].chunk_text

    def test_returns_score_ordered_desc(self, app, ctx, retriever):
        _add_doc('game_rule', 'Правило А', source_id=1)
        _add_doc('game_rule', 'Правило Б', source_id=2)

        results = retriever.retrieve('Правило', current_user_id=1)

        scores = [s for _, s in results]
        assert scores == sorted(scores, reverse=True)

    def test_collection_filter(self, app, ctx, retriever):
        _add_doc('game_rule', 'Правило игры', source_id=1)
        _add_doc('snapshot_equipment', 'Предмет: Кираса', source_id=2)

        results = retriever.retrieve('Правило', current_user_id=1,
                                     collections=['game_rule'])

        assert all(d.collection == 'game_rule' for d, _ in results)

    def test_empty_query_returns_nothing(self, app, ctx, retriever):
        _add_doc('game_rule', 'Правило')

        assert retriever.retrieve('', current_user_id=1) == []
        assert retriever.retrieve('   ', current_user_id=1) == []

    def test_gate_admits_text_match_even_with_weak_vector(self, app, ctx,
                                                           retriever):
        """Текстовое совпадение — достаточное основание для допуска.

        Схема откалибрована на живом индексе: текстовый сигнал разделяет
        релевантное и мусор, векторный — нет. Поэтому текст работает как
        «разрешение», даже если векторный score слабый.
        """
        # Векторно максимально далёкий: embedding противоположен запросу.
        _add_doc('game_rule', 'Правило о закалке',
                 embedding=[-0.9] * EMBEDDING_DIM)

        results = retriever.retrieve('закалке', current_user_id=1)

        assert len(results) == 1

    def test_gate_rejects_weak_vector_without_text(self, app, ctx, retriever,
                                                    monkeypatch):
        """Без текстового совпадения слабый вектор не проходит."""
        from shared.config import Config

        monkeypatch.setattr(Config, 'RAG_MIN_SCORE', 0.54)
        # Вектор далёкий, текстового совпадения нет.
        _add_doc('game_rule', 'Абсолютно не связанная тема',
                 embedding=[-0.9] * EMBEDDING_DIM)

        results = retriever.retrieve('Правило', current_user_id=1)

        assert results == []

    def test_gate_admits_strong_vector_without_text(self, app, ctx, retriever,
                                                    monkeypatch):
        """Сильный вектор проходит и без текста — это запросы по смыслу."""
        from shared.config import Config

        monkeypatch.setattr(Config, 'RAG_MIN_SCORE', 0.54)
        # Вектор точно совпадает с вектором запроса → distance 0 → score 1.
        embedder = FakeEmbedder()
        query_vec = embedder._vector('Правило')
        _add_doc('game_rule', 'Совсем другой текст без пересечения',
                 embedding=query_vec)

        results = retriever.retrieve('Правило', current_user_id=1)

        assert len(results) == 1

    def test_min_score_flag_is_actually_used(self, app, ctx, retriever,
                                             monkeypatch):
        """RAG_MIN_SCORE из конфига влияет на выдачу — иначе флаг декоративен."""
        from shared.config import Config

        # Вектор далёкий от запроса, текстового совпадения нет — значит
        # единственный путь допуска — порог по вектору.
        _add_doc('game_rule', 'Совсем другой текст',
                 embedding=[-0.9] * EMBEDDING_DIM)

        monkeypatch.setattr(Config, 'RAG_MIN_SCORE', 0.99)
        assert retriever.retrieve('Правило', current_user_id=1) == []

        monkeypatch.setattr(Config, 'RAG_MIN_SCORE', 0.0)
        assert len(retriever.retrieve('Правило', current_user_id=1)) == 1

    def test_rag_disabled_returns_empty(self, app, ctx, retriever, monkeypatch):
        from shared.config import Config

        monkeypatch.setattr(Config, 'RAG_ENABLED', False)
        _add_doc('game_rule', 'Правило')

        assert retriever.retrieve('Правило', current_user_id=1) == []


class TestMetaFilters:
    def test_filter_by_slot(self, app, ctx, retriever):
        _add_doc('snapshot_equipment', 'Предмет: Кираса',
                 meta={'slot': 'Кираса'}, source_id=1)
        _add_doc('snapshot_equipment', 'Предмет: Шлем',
                 meta={'slot': 'Шлем'}, source_id=2)

        results = retriever.retrieve('Предмет', current_user_id=1,
                                     collections=['snapshot_equipment'],
                                     meta_filters={'slot': 'Шлем'})

        assert len(results) == 1
        assert results[0][0].chunk_meta['slot'] == 'Шлем'

    def test_filter_by_multiple_values(self, app, ctx, retriever):
        _add_doc('snapshot_equipment', 'Предмет: Кираса',
                 meta={'slot': 'Кираса'}, source_id=1)
        _add_doc('snapshot_equipment', 'Предмет: Шлем',
                 meta={'slot': 'Шлем'}, source_id=2)
        _add_doc('snapshot_equipment', 'Предмет: Поножи',
                 meta={'slot': 'Поножи'}, source_id=3)

        results = retriever.retrieve('Предмет', current_user_id=1,
                                     collections=['snapshot_equipment'],
                                     meta_filters={'slot': ['Шлем', 'Поножи']})

        assert len(results) == 2
        slots = {d.chunk_meta['slot'] for d, _ in results}
        assert slots == {'Шлем', 'Поножи'}

    def test_filter_by_numeric_meta(self, app, ctx, retriever):
        """Числа в JSONB сравниваются как числа, а не как строки."""
        _add_doc('snapshot_equipment', 'Предмет: Кираса',
                 meta={'star_level': 3}, source_id=1)
        _add_doc('snapshot_equipment', 'Предмет: Шлем',
                 meta={'star_level': 1}, source_id=2)

        results = retriever.retrieve('Предмет', current_user_id=1,
                                     collections=['snapshot_equipment'],
                                     meta_filters={'star_level': 3})

        assert len(results) == 1
        assert results[0][0].chunk_meta['star_level'] == 3


class TestHybridSearch:
    def test_document_found_by_both_modes_is_merged(self, app, ctx, retriever):
        """Документ, найденный и векторно, и текстово, — один результат."""
        _add_doc('game_rule', 'Зимний гром — набор брони',
                 embedding=[0.5] * EMBEDDING_DIM)

        results = retriever.retrieve('Зимний гром', current_user_id=1)

        assert len(results) == 1
        assert results[0][0].chunk_text.startswith('Зимний гром')

    def test_text_search_finds_exact_term(self, app, ctx, retriever):
        """Точное слово находится текстовой веткой, даже при слабом векторе."""
        _add_doc('snapshot_equipment', 'Нагрудник «Зимний гром»',
                 embedding=[0.01] * EMBEDDING_DIM)

        results = retriever.retrieve('Зимний гром', current_user_id=1,
                                     collections=['snapshot_equipment'])

        assert any('Зимний гром' in d.chunk_text for d, _ in results)


class TestReranker:
    def test_reranker_off_returns_top_n(self, app, ctx, retriever):
        """Без reranker'а выдача просто ограничивается top_n."""
        from shared.config import Config

        for i in range(5):
            _add_doc('game_rule', f'Правило {i}', source_id=i)

        results = retriever.retrieve_reranked('Правило', current_user_id=1,
                                              top_n=2)

        assert len(results) == 2

    def test_reranker_used_when_enabled(self, app, ctx, retriever, monkeypatch):
        """С включённым reranker'ом порядок определяет он."""
        from shared.config import Config

        class StubReranker:
            def __init__(self):
                self.called = False

            def rerank(self, query, docs, top_n=5):
                self.called = True
                return list(reversed(docs))[:top_n]

        stub = StubReranker()
        retriever.reranker = stub
        monkeypatch.setattr(Config, 'RERANKER_ENABLED', True)

        for i in range(3):
            _add_doc('game_rule', f'Правило {i}', source_id=i)

        retriever.retrieve_reranked('Правило', current_user_id=1, top_n=3)

        assert stub.called is True

    def test_reranker_failure_does_not_break_search(self, app, ctx, retriever,
                                                     monkeypatch):
        """Ошибка reranker'а не должна ломать поиск."""
        from shared.config import Config

        class BrokenReranker:
            def rerank(self, query, docs, top_n=5):
                raise RuntimeError('модель не загрузилась')

        retriever.reranker = BrokenReranker()
        monkeypatch.setattr(Config, 'RERANKER_ENABLED', True)

        _add_doc('game_rule', 'Правило')

        results = retriever.retrieve_reranked('Правило', current_user_id=1)

        assert len(results) == 1


class TestRerankerService:
    def test_unload_resets_model(self):
        from shared.services.reranker import RerankerService

        reranker = RerankerService(load_mode='ondemand', unload_after_sec=0)
        reranker._model = object()
        assert reranker.is_loaded is True

        reranker.unload()

        assert reranker.is_loaded is False

    def test_rerank_without_model_returns_original_order(self):
        """Без модели (она не загружена) — порядок не меняется, но и не падает."""
        from shared.services.reranker import RerankerService

        class Doc:
            def __init__(self, text):
                self.chunk_text = text

        reranker = RerankerService(load_mode='ondemand', unload_after_sec=0)
        docs = [Doc('а'), Doc('б')]

        result = reranker.rerank('запрос', docs, top_n=2)

        assert [d.chunk_text for d in result] == ['а', 'б']

    def test_rerank_empty_docs(self):
        from shared.services.reranker import RerankerService

        assert RerankerService().rerank('запрос', [], top_n=5) == []


class BrokenEmbedder(FakeEmbedder):
    """Эмбеддер, который не может загрузиться — как на проде без torch."""

    def __init__(self):
        super().__init__()
        self.attempts = 0

    def encode_query(self, query):
        self.attempts += 1
        raise RuntimeError('sentence-transformers не установлен')


class TestTextOnlyFallback:
    """Без модели поиск обязан работать по тексту, а не падать целиком.

    Прод-образ собран без torch (он в requirements-ml.txt), поэтому
    embedding-модели там нет. Раньше `retrieve` падал на первом же вызове
    эмбеддера, и советник оставался без правил вовсе — при том что
    полнотекстовый индекс умеет искать по тем же чанкам.
    """

    def test_retrieve_falls_back_to_text_search(self, ctx):
        _add_doc('game_rule', 'Сеты дают бонус ступенями за надетые вещи',
                 source_id=901)
        broken = BrokenEmbedder()
        retriever = RagRetriever(embedder=broken)

        hits = retriever.retrieve('сеты бонус', current_user_id=None,
                                  collections=['game_rule'])

        assert hits, 'полнотекстовый поиск обязан что-то найти'
        assert retriever.vector_available is False
        assert broken.attempts == 1, 'после первого сбоя модель не дёргаем'

        # Второй вызов не должен снова пытаться загрузить модель.
        retriever.retrieve('сеты бонус', current_user_id=None,
                           collections=['game_rule'])
        assert broken.attempts == 1
