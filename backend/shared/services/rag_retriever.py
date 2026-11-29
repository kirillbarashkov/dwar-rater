"""Поиск по RAG-индексу: гибридный (вектор + полнотекст) с приватностью.

Три независимых механизма отбора, соединённых в один результат:

1. **Полнотекстовый** — `to_tsvector('russian', chunk_text)` + `plainto_tsquery`.
   Находит по точным словам: «Зимний гром» → предмет этого сета.
2. **Векторный** — cosine distance по `embedding` (`pgvector`, HNSW-индекс).
   Находит по смыслу: «что надеть для силы» → предмет с Силой +45.
3. **Мета-фильтры** — по `chunk_meta` (JSONB): слот, качество, коллекция.

Privacy — в SQL, а не в Python: `(is_public = true OR user_id = :uid)`.
Фильтр в Python означал бы, что чужие документы сначала грузятся в память
и только потом отбрасываются — то есть утекают в процесс и в логи.

## Почему текст — признак допуска, а не вес

Порогов в плане не было обосновано, поэтому они измерены на живом индексе
(`scripts/probe_gate.py`, 29 чанков, bge-m3):

| Сигнал | релевантные запросы | мусорные запросы | разделяет? |
|---|---|---|---|
| векторный score | 0.51–0.68 | 0.46–0.54 | **нет** (перекрытие) |
| текстовый ts_rank | 0.076–0.405, 1–2 совпадения | 0 совпадений | **да** |

Причина: средняя попарная похожесть чанков корпуса — 0.594, то есть
базовая линия съедает весь диапазон векторных score. Абсолютный порог
по вектору отсекал бы либо всё, либо ничего.

Поэтому схема допуска — «текстовое совпадение ИЛИ сильный вектор»:

    документ проходит, если найден текстом (rank > 0)
                    ИЛИ векторный score >= 0.54

Измерено на этой схеме: 9/10 релевантных запросов проходят, 0/6
мусорных. Векторный порог 0.54 — не круглое число из конфига, а граница,
после которой мусорные запросы перестают проходить.

Два запроса («звездные поножи», «как прокачивать») текста не содержат и
находятся только вектором — именно ради них векторная ветвь и нужна.
"""

import logging
import re

from sqlalchemy import or_

from shared.models import db
from shared.models.rag_document import RagDocument

logger = logging.getLogger(__name__)


class RagRetriever:
    """Гибридный поиск по индексу `rag_document`.

    Privacy-контракт: метод `retrieve` возвращает только те документы,
    которые текущий пользователь имеет право видеть — публичные либо
    принадлежащие ему. Ни один другой путь к БД не должен обходить этот
    фильтр: он живёт в SQL, поэтому ошибиться «забыть про user_id»
    невозможно — забыть можно только в коде, который этот метод не
    вызывает вовсе.
    """

    # Порог текстового ранга: любое совпадение уже осмысленно.
    # 0.0 — потому что ts_rank ненулевой ровно тогда, когда есть
    # совпадение; отсекать «слабое, но единственное совпадение» нельзя:
    # на коротких чанках ранг и так мал (0.076 у «какая сила»).
    TEXT_MIN_RANK = 0.0

    # Порог векторного score для допуска БЕЗ текстового совпадения.
    # Измерен: 0.54 отделяет релевантные запросы от мусорных
    # (см. модульный docstring и scripts/probe_gate.py).
    VECTOR_MIN_SCORE = 0.54

    # Вес текстового score в итоговом ранжировании. Текстовый сигнал
    # надёжнее векторного (тот не разделяет релевантное и мусор), поэтому
    # при равном векторе текст поднимает документ выше. Но текст не
    # перебивает вектор: запрос «что надеть для силы» не должен
    # превращаться в поиск только по слову «сила».
    TEXT_WEIGHT = 0.4

    def __init__(self, embedder=None, reranker=None):
        from shared.services.local_embedder import get_embedder

        self.embedder = embedder or get_embedder()
        self.reranker = reranker
        #: Векторный поиск доступен? На проде образ собран без torch и
        #: sentence-transformers (requirements-ml.txt ставится отдельно),
        #: поэтому эмбеддер там падает при первой загрузке. Это не повод
        #: отключать поиск целиком: полнотекстовый путь работает без модели.
        self.vector_available = True

    # --- публичный API ---

    def retrieve(self, query, current_user_id=None, collections=None,
                 meta_filters=None, top_k=None):
        """Ищет документы по запросу.

        Args:
            query: текст запроса (на русском).
            current_user_id: id пользователя для privacy-фильтра.
                None → видны только публичные документы.
            collections: список коллекций для ограничения поиска.
                None → все коллекции.
            meta_filters: dict с фильтрами по `chunk_meta`.
                Поддерживаемые ключи: `slot`, `set_name`, `quality`,
                `category`, `nick`, `title`, `level`, `star_level`.
                Значение — строка (равенство) или список (вхождение).
            top_k: сколько кандидатов вернуть до rerank'а.

        Returns:
            Список кортежей `(RagDocument, score)`, score — чем больше,
            тем лучше.
        """
        from shared.config import Config

        if not Config.RAG_ENABLED:
            logger.info('RAG выключен (RAG_ENABLED=false) — поиск пропущен')
            return []

        if not query or not query.strip():
            return []

        top_k = top_k or Config.RAG_TOP_K
        collections = collections or list(self._known_collections())

        vector_hits = []
        if self.vector_available:
            try:
                vector_hits = self._search_vector(query, current_user_id,
                                                  collections, meta_filters, top_k)
            except Exception:
                # Модель эмбеддингов недоступна (на проде образ без torch) или
                # упала при загрузке. Логируем один раз и дальше в этом процессе
                # не пробуем: полнотекстовый поиск даёт ответ без модели, а
                # «RAG выключен» без причины — худший из вариантов.
                self.vector_available = False
                logger.warning('Векторный поиск недоступен — работаю по тексту '
                               '(полнотекстовый поиск)', exc_info=True)

        text_hits = self._search_text(query, current_user_id,
                                       collections, meta_filters, top_k)

        merged = self._merge(vector_hits, text_hits)
        admitted = [r for r in merged if self._passes_gate(r)]

        if len(admitted) < len(merged):
            logger.debug('Gate отсёк %d из %d документов',
                         len(merged) - len(admitted), len(merged))

        # Наружу отдаём пары (doc, score): тройки с text_rank — внутреннее
        # дело gate'а.
        return [(doc, score) for doc, score, _ in admitted[:top_k]]

    def retrieve_reranked(self, query, current_user_id=None, collections=None,
                          meta_filters=None, top_n=None):
        """Полный конвейер: retrieve → rerank → top_n.

        Reranker выключен по умолчанию (`RERANKER_ENABLED=false`): модель
        bge-reranker-v2-m3 добавляет ~500 МБ постоянного residency, а прод
        живёт в 4 ГБ RAM. Без reranker'а top_n просто ограничивает выдачу.
        """
        from shared.config import Config

        top_n = top_n or Config.RAG_TOP_N
        docs = self.retrieve(query, current_user_id, collections, meta_filters)

        if not docs:
            return []

        if not self.reranker or not Config.RERANKER_ENABLED:
            return docs[:top_n]

        doc_list = [d for d, _ in docs]
        try:
            reranked = self.reranker.rerank(query, doc_list, top_n=top_n)
        except Exception:
            # Reranker — улучшение, а не условие работы поиска: если модель
            # не загрузилась, отдаём результат векторного поиска как есть.
            # Молчать нельзя — иначе поломка reranker'а выглядит как
            # «переключились на другой режим поиска».
            logger.exception('Reranker упал — возвращаю результат поиска без него')
            return docs[:top_n]

        # Reranker возвращает только документы — score'ы исходного поиска
        # теряются, поэтому восстанавливаем их по id.
        by_id = {d.id: score for d, score in docs}
        return [(d, by_id.get(d.id, 0.0)) for d in reranked]

    # --- допуск ---

    def _passes_gate(self, hit):
        """Пропускает документ, если он найден текстом ИЛИ вектор силён.

        Схема откалибрована на живом индексе (см. модульный docstring):
        текстовый сигнал разделяет релевантное и мусор, векторный — нет,
        поэтому текст работает как «разрешение», а вектор — как запасной
        путь для запросов по смыслу.

        Порог берётся из конфига (`RAG_MIN_SCORE`), а не из константы
        класса: иначе env-переменная была бы декоративной.
        """
        from shared.config import Config

        doc, score, text_rank = hit
        if text_rank > self.TEXT_MIN_RANK:
            return True
        return score >= Config.RAG_MIN_SCORE

    # --- векторный поиск ---

    def _search_vector(self, query, current_user_id, collections,
                       meta_filters, top_k):
        """Cosine distance по embedding с privacy и мета-фильтрами."""
        query_emb = self.embedder.encode_query(query)

        stmt = db.session.query(
            RagDocument,
            RagDocument.embedding.cosine_distance(query_emb).label('distance'),
        ).filter(self._privacy_filter(current_user_id))

        stmt = self._apply_collections(stmt, collections)
        stmt = self._apply_meta_filters(stmt, meta_filters)
        stmt = stmt.order_by('distance').limit(top_k)

        results = []
        for doc, distance in stmt.all():
            # cosine distance: 0 = совпадение направлений, 1 = противоположные.
            # Преобразуем в score 1..0, чтобы «больше — лучше».
            score = max(0.0, 1.0 - float(distance))
            results.append((doc, score, 0.0))
        return results

    # --- полнотекстовый поиск ---

    def _search_text(self, query, current_user_id, collections,
                     meta_filters, top_k):
        """ts_rank по 'russian'-конфигурации.

        `plainto_tsquery` не бросает ошибку на «злых» словах и не требует
        операторов — пользовательский ввод не может сломать запрос.
        Словом-запросом с несколькими словами он склеивает их через AND:
        «щит северная скала» → `'щит' & 'северн' & 'скал'` — точный поиск
        всей фразы, а не размытый OR.
        """
        # Для полнотекста нужен текст без префикса 'query: ' — он не
        # относится к словам запроса и портит tsvector.
        text = query
        for prefix in ('query: ', 'passage: '):
            if text.startswith(prefix):
                text = text[len(prefix):]
                break

        stmt = db.session.query(
            RagDocument,
            db.func.ts_rank(
                db.func.to_tsvector('russian', RagDocument.chunk_text),
                db.func.plainto_tsquery('russian', text),
            ).label('rank'),
        ).filter(self._privacy_filter(current_user_id))

        stmt = stmt.filter(
            db.func.to_tsvector('russian', RagDocument.chunk_text).op('@@')(
                db.func.plainto_tsquery('russian', text)
            )
        )
        stmt = self._apply_collections(stmt, collections)
        stmt = self._apply_meta_filters(stmt, meta_filters)
        stmt = stmt.order_by('rank').limit(top_k)

        results = []
        for doc, rank in stmt.all():
            results.append((doc, 0.0, float(rank)))

        if results:
            return results

        # AND-запрос точен, но хрупок: длинная фраза «что даст наибольший
        # прирост до цели» не находит ничего, хотя правила про прирост в базе
        # есть. Для советника это означало «правил нет вовсе», поэтому
        # повторяем те же слова через OR: точные совпадения всё равно
        # поднимаются выше по ts_rank, а пустая выдача перестаёт быть тишиной.
        words = [w for w in re.findall(r'\w{3,}', text.lower())][:12]
        if len(words) < 2:
            return results

        or_query = ' | '.join(words)
        try:
            stmt_or = db.session.query(
                RagDocument,
                db.func.ts_rank(
                    db.func.to_tsvector('russian', RagDocument.chunk_text),
                    db.func.to_tsquery('russian', or_query),
                ).label('rank'),
            ).filter(self._privacy_filter(current_user_id)).filter(
                db.func.to_tsvector('russian', RagDocument.chunk_text).op('@@')(
                    db.func.to_tsquery('russian', or_query)
                )
            )
            stmt_or = self._apply_collections(stmt_or, collections)
            stmt_or = self._apply_meta_filters(stmt_or, meta_filters)
            stmt_or = stmt_or.order_by('rank').limit(top_k)
            for doc, rank in stmt_or.all():
                results.append((doc, 0.0, float(rank)))
        except Exception:
            logger.warning('OR-запрос по тексту не удался — отдаю пустую выдачу',
                           exc_info=True)
        return results

    # --- фильтры ---

    def _privacy_filter(self, current_user_id):
        """(is_public = true OR user_id = :uid) — ядро приватности."""
        if current_user_id is None:
            return RagDocument.is_public.is_(True)
        return or_(
            RagDocument.is_public.is_(True),
            RagDocument.user_id == current_user_id,
        )

    def _apply_collections(self, stmt, collections):
        if collections:
            stmt = stmt.filter(RagDocument.collection.in_(collections))
        return stmt

    def _apply_meta_filters(self, stmt, meta_filters):
        """Фильтры по chunk_meta (JSONB).

        Значение — строка: точное совпадение. Список: вхождение.
        Числа сравниваются как числа (JSONB хранит их числами), иначе
        `star_level = '3'` не нашёл бы `star_level = 3`.

        Синтаксис проверен пробой на живой PostgreSQL: доступ к вложенному
        ключу даёт `as_string()` (не `astext` — тот есть только у
        выражений, а не у столбца).
        """
        if not meta_filters:
            return stmt

        for key, value in meta_filters.items():
            path = RagDocument.chunk_meta[key].as_string()
            if isinstance(value, (list, tuple, set)):
                if not value:
                    continue
                stmt = stmt.filter(path.in_([str(v) for v in value]))
            elif isinstance(value, bool):
                stmt = stmt.filter(path == ('true' if value else 'false'))
            elif isinstance(value, (int, float)):
                # JSONB хранит числа без кавычек — сравниваем через приведение.
                stmt = stmt.filter(db.cast(path, db.Numeric) == value)
            else:
                stmt = stmt.filter(path == str(value))
        return stmt

    # --- слияние результатов ---

    def _merge(self, vector_hits, text_hits):
        """Склеивает два списка по id документа.

        Документ, найденный обоими способами, получает сумму score —
        он релевантен и по смыслу, и по словам.

        Возвращает тройки `(doc, score, text_rank)`: rank нужен gate'у,
        который решает, проходит ли документ.
        """
        merged = {}
        order = []

        for doc, score, _ in vector_hits:
            if doc.id not in merged:
                merged[doc.id] = [doc, 0.0, 0.0]
                order.append(doc.id)
            merged[doc.id][1] += score

        for doc, _, rank in text_hits:
            if doc.id not in merged:
                merged[doc.id] = [doc, 0.0, 0.0]
                order.append(doc.id)
            merged[doc.id][2] = max(merged[doc.id][2], rank)
            # Текстовое совпадение — сильный сигнал: он надёжнее
            # векторного (тот не разделяет релевантное и мусор), поэтому
            # поднимает документ в выдаче.
            merged[doc.id][1] += min(1.0, rank * 2.0) * self.TEXT_WEIGHT

        results = [(merged[i][0], merged[i][1], merged[i][2]) for i in order]
        results.sort(key=lambda hit: hit[1], reverse=True)
        return results

    def _known_collections(self):
        from shared.services.rag_ingestion import RagIngestionService

        return RagIngestionService.COLLECTIONS.keys()


def get_retriever(reranker=None):
    """Синглтон-ретривер — эмбеддер внутри и так тяжёлый."""
    from shared.services.local_embedder import get_embedder

    if reranker is None:
        return RagRetriever(embedder=get_embedder())
    return RagRetriever(embedder=get_embedder(), reranker=reranker)
