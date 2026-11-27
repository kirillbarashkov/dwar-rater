"""Обоснование порогов RAG-поиска на живом индексе.

Зачем в репозитории: пороги `RAG_MIN_SCORE` и схема допуска не выдуманы —
они измерены. При росте индекса (сейчас 29 чанков) базовая линия
сдвигается, и пороги надо перепроверять. Этот скрипт — тот самый замер.

Запуск (в ML-образе, с рабочим деревом backend и scripts/):
    bash scripts/rag_calibrate.py

Что измеряет:
  1. Разделение релевантных и мусорных запросов по векторному score.
  2. То же по текстовому ts_rank.
  3. Оптимальную схему допуска «текст ИЛИ сильный вектор».

Обоснование текущих значений (RAG_MIN_SCORE=0.54) — в выводе.
"""
import sys

sys.path.insert(0, '/app')

from app import create_app
from shared.models import db
from shared.models.rag_document import RagDocument


# (запрос, ожидаемый фрагмент) — релевантные запросы
RELEVANT = [
    ('щит северная скала', 'Северная скала'),
    ('амулет гномов', 'Амулет гномов'),
    ('наручи разрушения', 'наручи разрушения'),
    ('качество предметов', 'Порядок качеств'),
    ('закалка рун', 'Руны'),
    ('характеристики персонажа', 'Живучесть'),
    ('какая сила', 'Сила 186'),
    ('звездные поножи', 'Поножи'),
    ('как прокачивать', 'Приоритет прокачки'),
    ('слоты снаряжения', 'Основные слоты'),
]

# Мусорные запросы — посторонние темы
JUNK = [
    'космический корабль',
    'рецепт торта',
    'python программирование',
    'курс доллара',
    'погода в москве',
    'квартира в санкт петеребурге',
]


def measure(embedder, query):
    """Возвращает (векторный score, текстовый rank) лучшего кандидата."""
    emb = embedder.encode_query(query)

    rows = db.session.execute(db.text("""
        SELECT 1 - (embedding <=> CAST(:emb AS vector)) AS score
        FROM rag_document
        ORDER BY embedding <=> CAST(:emb AS vector) LIMIT 1"""),
                             {'emb': str(emb)}).fetchall()
    vector_score = float(rows[0][0]) if rows else 0.0

    trows = db.session.execute(db.text("""
        SELECT ts_rank(to_tsvector('russian', chunk_text),
                       plainto_tsquery('russian', :q)) AS rank
        FROM rag_document
        WHERE to_tsvector('russian', chunk_text) @@
              plainto_tsquery('russian', :q)
        ORDER BY rank DESC LIMIT 1"""),
                                    {'q': query}).fetchall()
    text_rank = float(trows[0][0]) if trows else 0.0

    return vector_score, text_rank


def baseline_similarity(embedder):
    """Средняя попарная похожесть всех чанков — базовая линия корпуса.

    Показывает, почему абсолютный порог по вектору не работает: если
    средняя похожесть съедает диапазон score'ов, разделить релевантное
    и мусор по вектору невозможно.
    """
    texts = [r[0] for r in db.session.query(RagDocument.chunk_text).all()]
    embs = embedder.encode_passages(texts)

    total, count = 0.0, 0
    for i in range(len(embs)):
        for j in range(i + 1, len(embs)):
            dot = sum(x * y for x, y in zip(embs[i], embs[j]))
            na = sum(x * x for x in embs[i]) ** 0.5
            nb = sum(x * x for x in embs[j]) ** 0.5
            if na and nb:
                total += dot / (na * nb)
                count += 1
    return total / count if count else 0.0


def main():
    app = create_app()
    with app.app_context():
        from shared.services.local_embedder import get_embedder

        embedder = get_embedder()
        chunks = db.session.query(RagDocument).count()

        print(f'=== ИНДЕКС: {chunks} чанков ===')

        data = []
        for query, _ in RELEVANT:
            v, t = measure(embedder, query)
            data.append(('rel', query, v, t))
        for query in JUNK:
            v, t = measure(embedder, query)
            data.append(('junk', query, v, t))

        print('\n=== ИЗМЕРЕНИЯ ===')
        print('  вид     запрос                        vector   text')
        for kind, query, v, t in data:
            print(f'  {kind:5}  {query[:28]:28}  {v:.4f}   {t:.4f}')

        rel_v = [v for k, q, v, t in data if k == 'rel']
        junk_v = [v for k, q, v, t in data if k == 'junk']
        rel_t = [t for k, q, v, t in data if k == 'rel']
        junk_t = [t for k, q, v, t in data if k == 'junk']

        base = baseline_similarity(embedder)

        print('\n=== РАЗДЕЛЕНИЕ ===')
        print(f'  базовая линия корпуса (средняя попарная): {base:.4f}')

        # Вектор: разделяет, если минимальный score релевантных выше
        # максимального score мусорных.
        vec_sep = min(rel_v) > max(junk_v)
        print(f'  вектор: rel {min(rel_v):.4f}–{max(rel_v):.4f} | '
              f'junk {min(junk_v):.4f}–{max(junk_v):.4f} → '
              f'{"РАЗДЕЛЯЕТ" if vec_sep else "НЕ РАЗДЕЛЯЕТ (диапазоны перекрываются)"}')

        # Текст: разделяет, если ВСЕ мусорные запросы дают нулевой ранг
        # (нет совпадений), а хотя бы часть релевантных — ненулевой.
        # Сравнение min(rel) > max(junk) здесь неприменимо: часть
        # релевантных запросов по смыслу («звездные поножи») текста не
        # содержит вовсе, и их ранг тоже 0.
        junk_all_zero = all(t == 0 for t in junk_t)
        rel_any_text = any(t > 0 for t in rel_t)
        text_sep = junk_all_zero and rel_any_text
        print(f'  текст:   rel ненулевой ранг у {sum(1 for t in rel_t if t > 0)}'
              f'/{len(rel_t)}, junk ненулевой у {sum(1 for t in junk_t if t > 0)}'
              f'/{len(junk_t)} → '
              f'{"РАЗДЕЛЯЕТ" if text_sep else "НЕ РАЗДЕЛЯЕТ"}')

        print('\n=== СХЕМА ДОПУСКА: text > 0  ИЛИ  vector >= V ===')
        print('  V      rel_прошло  junk_прошло')
        # Ищем порог, который отсекает ВЕСЬ мусор; среди таких —
        # с максимальным числом релевантных (то есть наименьший V).
        # Требование «все 10 релевантных» не выполнимо ни при каком V:
        # один релевантный запрос имеет слишком слабый вектор.
        candidates = []
        for v_thresh in [0.50, 0.52, 0.54, 0.56, 0.58, 0.60, 0.62]:
            rel_ok = sum(1 for k, q, v, t in data
                         if k == 'rel' and (t > 0 or v >= v_thresh))
            junk_ok = sum(1 for k, q, v, t in data
                          if k == 'junk' and (t > 0 or v >= v_thresh))
            mark = '  ← отсекает весь мусор' if junk_ok == 0 else ''
            print(f'  {v_thresh:.2f}   {rel_ok}/{len(RELEVANT)}'
                  f'         {junk_ok}/{len(JUNK)}{mark}')
            if junk_ok == 0:
                candidates.append((rel_ok, v_thresh))

        if candidates:
            # Среди порогов, отсекающих весь мусор, берём тот, что
            # пропускает больше всего релевантных; при равенстве —
            # наименьший (он мягче и оставляет больше кандидатов).
            best_rel = max(rel for rel, _ in candidates)
            best_v = min(v for rel, v in candidates if rel == best_rel)

            from shared.config import Config
            current = Config.RAG_MIN_SCORE
            match = ('совпадает' if abs(current - best_v) < 1e-9
                     else f'РАСХОДИТСЯ с config.py ({current}) — обновить')

            print(f'\n=== ПОДТВЕРЖДЁННЫЙ ПОРОГ: RAG_MIN_SCORE={best_v} ===')
            print(f'  релевантных проходит {best_rel}/{len(RELEVANT)}, '
                  f'мусор отсекается полностью')
            print(f'  текущее значение в config.py: {current} — {match}')
        else:
            print('\n=== МУСОР НЕ ОТСЕКАЕТСЯ НИ ПРИ ОДНОМ ПОРОГЕ ===')
            print('  Текст остаётся основным сигналом; порог по вектору '
                  'подбирается вручную.')


if __name__ == '__main__':
    main()
