import logging
import os
import threading
import time

logger = logging.getLogger(__name__)


class LocalEmbedder:
    """Обёртка над sentence-transformers: ленивая загрузка + on-demand выгрузка.

    bge-m3 требует разных префиксов для документов и запросов
    ("passage: " / "query: ") — без них качество поиска заметно падает
    (https://huggingface.co/BAAI/bge-m3).

    Модель — тяжёлый объект (~1.9 ГБ RAM на CPU), поэтому на проде она
    грузится по требованию и выгружается через EMBEDDING_UNLOAD_AFTER_SEC
    секунд простоя. В режиме 'eager' модель живёт постоянно (удобно для dev
    и для батчей индексации).
    """

    DEFAULT_MODEL = 'BAAI/bge-m3'
    QUERY_PREFIX = 'query: '
    PASSAGE_PREFIX = 'passage: '

    def __init__(self, model_name=None, load_mode=None, unload_after_sec=None):
        self.model_name = model_name or os.getenv('EMBEDDING_MODEL', self.DEFAULT_MODEL)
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
                from sentence_transformers import SentenceTransformer
                cache_dir = os.getenv('EMBEDDING_MODEL_CACHE_DIR')
                kwargs = {'device': 'cpu'}
                if cache_dir:
                    kwargs['cache_folder'] = cache_dir
                logger.info('Загрузка модели эмбеддингов: %s', self.model_name)
                self._model = SentenceTransformer(self.model_name, **kwargs)
                self._last_used_at = time.time()
                logger.info('Модель эмбеддингов загружена: %s', self.model_name)
        return self._model

    def _maybe_unload(self):
        """Выгружает модель, если она простаивает дольше таймаута (ondemand)."""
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
        logger.info('Модель эмбеддингов выгружена (простой %.0f с)', idle)
        return True

    def unload(self):
        """Принудительная выгрузка — вызывается при shutdown процесса."""
        with self._lock:
            self._model = None
            self._last_used_at = None

    @property
    def is_loaded(self):
        return self._model is not None

    # --- эмбеддинги ---

    def encode(self, texts):
        """Эмбеддит список текстов. Возвращает список векторов (float)."""
        if not texts:
            return []
        # Перед загрузкой — проверка простоя: в режиме 'ondemand' модель должна
        # была быть выгружена после паузы. Раньше _maybe_unload() был написан,
        # но не вызывался нигде — 'ondemand' на проде не выгружал модель вовсе.
        self._maybe_unload()
        model = self._ensure_loaded()
        vectors = model.encode(list(texts), normalize_embeddings=True)
        return [list(map(float, v)) for v in vectors]

    def encode_query(self, query):
        """Эмбеддит запрос (префикс 'query: ')."""
        return self.encode([self.QUERY_PREFIX + query])[0]

    def encode_passages(self, passages):
        """Эмбеддит документы (префикс 'passage: ')."""
        if not passages:
            return []
        return self.encode([self.PASSAGE_PREFIX + p for p in passages])

    def dimension(self):
        """Размерность вектора для текущей модели."""
        model = self._ensure_loaded()
        dim = model.get_sentence_embedding_dimension()
        return int(dim) if dim else None


_embedder = None
_embedder_lock = threading.Lock()


def get_embedder():
    """Синглтон-эмбеддер — модель тяжёлая, держать её в каждом экземпляре
    сервиса нельзя (это ×N к RAM)."""
    global _embedder
    if _embedder is None:
        with _embedder_lock:
            if _embedder is None:
                _embedder = LocalEmbedder()
    return _embedder
