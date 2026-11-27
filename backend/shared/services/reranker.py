"""Cross-encoder reranker для RAG-поиска.

Модель `BAAI/bge-reranker-v2-m3` (~570 МБ disk, ~500 МБ RAM на CPU)
пересчитывает релевантность каждого кандидата ВМЕСТЕ с запросом —
в отличие от bi-эмбеддинга, где запрос и документ кодируются независимо.
Качество выше, цена — память.

Поэтому reranker **выключен по умолчанию** (`RERANKER_ENABLED=false`):
прод живёт в 4 ГБ RAM, где постоянное residency 500 МБ — риск. Включать
только когда индекса выросло настолько, что top-K векторного поиска
стало недостаточно.

Модель грузится лениво и выгружается по таймауту простоя — так же, как
`LocalEmbedder`: тяжёлые объекты не должны жить в памяти просто потому,
что кто-то однажды что-то спросил.
"""

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)


class RerankerService:
    """Пере-ранжирование кандидатов cross-encoder'ом."""

    DEFAULT_MODEL = 'BAAI/bge-reranker-v2-m3'

    def __init__(self, model_name=None, load_mode=None, unload_after_sec=None):
        self.model_name = model_name or os.getenv('RERANKER_MODEL', self.DEFAULT_MODEL)
        self.load_mode = (load_mode or os.getenv('EMBEDDING_LOAD_MODE', 'ondemand')).lower()
        self.unload_after_sec = int(
            unload_after_sec if unload_after_sec is not None
            else os.getenv('EMBEDDING_UNLOAD_AFTER_SEC', '600')
        )
        self._model = None
        self._lock = threading.Lock()
        self._last_used_at = None

    # --- загрузка / выгрузка ---

    def _ensure_loaded(self):
        if self._model is not None:
            self._last_used_at = time.time()
            return self._model
        with self._lock:
            if self._model is None:
                from sentence_transformers import CrossEncoder

                cache_dir = os.getenv('EMBEDDING_MODEL_CACHE_DIR')
                kwargs = {'device': 'cpu'}
                if cache_dir:
                    kwargs['cache_folder'] = cache_dir
                logger.info('Загрузка reranker-модели: %s', self.model_name)
                self._model = CrossEncoder(self.model_name, **kwargs)
                self._last_used_at = time.time()
                logger.info('Reranker-модель загружена: %s', self.model_name)
        return self._model

    def _maybe_unload(self):
        """Выгружает модель после простоя (режим 'ondemand')."""
        if self.load_mode != 'ondemand' or self._model is None:
            return False
        if self.unload_after_sec <= 0:
            return False
        if self._last_used_at is None:
            return False
        idle = time.time() - self._last_used_at
        if idle < self.unload_after_sec:
            return False
        with self._lock:
            if self._model is None:
                return False
            self._model = None
            self._last_used_at = None
        logger.info('Reranker-модель выгружена (простой %.0f с)', idle)
        return True

    def unload(self):
        with self._lock:
            self._model = None
            self._last_used_at = None

    @property
    def is_loaded(self):
        return self._model is not None

    # --- пере-ранжирование ---

    def rerank(self, query, docs, top_n=5):
        """Возвращает до top_n документов в порядке убывания релевантности.

        Docs — список RagDocument (или любых объектов с атрибутом
        chunk_text). Ошибка загрузки модели НЕ должна ломать поиск:
        reranker — улучшение, а не условие работы. При ошибке возвращаем
        исходный порядок, ограниченный top_n.
        """
        if not docs:
            return []

        self._maybe_unload()

        try:
            model = self._ensure_loaded()
            pairs = [(query, d.chunk_text) for d in docs]
            scores = model.predict(pairs)
        except Exception:
            logger.exception('Reranker недоступен — возвращаю исходный порядок')
            return list(docs)[:top_n]

        scored = sorted(zip(docs, scores), key=lambda pair: -float(pair[1]))
        self._last_used_at = time.time()
        return [d for d, _ in scored[:top_n]]


_reranker = None
_reranker_lock = threading.Lock()


def get_reranker():
    """Синглтон-reranker — модель тяжёлая, держать копию на каждый вызов
    нельзя (это ×N к RAM)."""
    global _reranker
    if _reranker is None:
        with _reranker_lock:
            if _reranker is None:
                _reranker = RerankerService()
    return _reranker
