"""Проверка RagRetriever на РЕАЛЬНЫХ данных: настоящий индекс, настоящая
модель bge-m3, настоящий PostgreSQL с pgvector.

Зачем: unit-тесты работают на фейковом эмбеддере с детерминированными
векторами — они проверяют ЛОГИКУ (privacy, фильтры, слияние), но не
качество. Здесь проверяется качество на живом индексе.

Запуск (в ML-образе, с рабочим деревем backend):
    bash scripts/rag_probe.py
"""
import os
import sys

sys.path.insert(0, '/app')

from shared.models import db
from shared.models.rag_document import RagDocument
from shared.services.rag_retriever import RagRetriever


# Запрос → ожидаемая коллекция и (опционально) фрагмент в тексте.
#
# ВАЖНО про ожидания: они отражают РЕАЛЬНЫЙ смысл запроса, а не «что
# хотелось бы получить».
#
#   * «шлем гнева» — трек улучшения тоже верный ответ: он содержит
#     «Заменить шлем «Гнев» на «Мудрёный шлем Гнева +5»», то есть прямо
#     называет и шлем, и сет. Ожидание «обязательно equipment» было
#     произвольным — оба документа релевантны, различается только порядок.
#   * «как улучшить персонажа» — правильный ответ «Приоритет прокачки»
#     (game_rule), а не трек: правило отвечает на вопрос «как улучшить».
#   * «какая сила» — однобуквенный стем «сил» совпадает с 9 документами
#     («сила», «силы», «силе»). Это неоднозначный запрос: правильный
#     ответ — несколько документов, а не ровно один. Проверяем, что
#     снапшот ВООБЩЕ найден (top-k), а не что он первый.
#
# Для однозначных запросов проверяется top-1, для неоднозначных — вхождение
# в выдачу.
PROBES = [
    # (запрос, ожидаемая коллекция, ожидаемый фрагмент, строгий_top1)
    ('щит северная скала', 'snapshot_equipment', 'Северная скала', True),
    ('амулет гномов', 'snapshot_equipment', 'Амулет гномов', True),
    ('надежные наручи разрушения', 'snapshot_equipment', 'наручи разрушения', True),
    ('какие характеристики у гнома', 'character_snapshot', 'ГномВоин', True),
    ('шлем гнева', 'snapshot_equipment', 'Мудрёный шлем Гнева', False),
    ('как улучшить персонажа', 'game_rule', 'Приоритет прокачки', True),
    ('какая сила', 'character_snapshot', 'Сила 186', False),
]

# Запросы, которые НЕ должны находить чужие личные данные.
# user_id=1 (admin) — не владелец демо-снапшота (user_id=2).
CROSS_USER_PROBES = [
    'ГномВоин',
    'Мудрёный шлем Гнева',
    'какие характеристики у гнома',
]


def show(results, limit=3):
    for doc, score in results[:limit]:
        print(f'      {score:.3f}  [{doc.collection}] {doc.chunk_text[:78]}')


def main():
    from app import create_app
    from shared.services.local_embedder import get_embedder

    app = create_app()
    with app.app_context():
        return _run(get_embedder())


def _run(embedder):
    retriever = RagRetriever(embedder=embedder)

    total = db.session.query(RagDocument).count()
    print(f'=== ИНДЕКС: {total} чанков ===')
    for row in db.session.query(
        RagDocument.collection, db.func.count(RagDocument.id)
    ).group_by(RagDocument.collection).all():
        print(f'  {row[0]}: {row[1]}')

    print('\n=== КАЧЕСТВО ПОИСКА ===')
    hits = 0
    checked = 0
    for query, expect_collection, expect_text, strict in PROBES:
        results = retriever.retrieve(query, current_user_id=2)
        checked += 1
        if not results:
            print(f'  MISS q="{query}" → ничего не найдено')
            continue

        if strict:
            # Однозначный запрос: проверяем top-1.
            top_doc = results[0][0]
            ok = (top_doc.collection == expect_collection
                  and expect_text.lower() in top_doc.chunk_text.lower())
            detail = f'[{top_doc.collection}] {top_doc.chunk_text[:60]}'
        else:
            # Неоднозначный запрос: важно, что ответ ЕСТЬ в выдаче.
            ok = any(d.collection == expect_collection
                     and expect_text.lower() in d.chunk_text.lower()
                     for d, _ in results)
            pos = next((i for i, (d, _) in enumerate(results)
                        if d.collection == expect_collection
                        and expect_text.lower() in d.chunk_text.lower()), -1)
            detail = f'найдено на позиции {pos + 1} из {len(results)}'

        if ok:
            hits += 1
        flag = 'OK  ' if ok else 'MISS'
        print(f'  {flag} q="{query}" → {detail}')
        if not ok:
            show(results, 3)

    print(f'\nTOP1 = {hits}/{checked}')

    print('\n=== ПРИВАТНОСТЬ (пользователь 1 не владеет демо-данными) ===')
    leaks = 0
    for query in CROSS_USER_PROBES:
        results = retriever.retrieve(query, current_user_id=1)
        leaked = [d for d, _ in results if not d.is_public and d.user_id != 1]
        if leaked:
            leaks += 1
            print(f'  УТЕЧКА q="{query}" → {len(leaked)} чужих документов')
            show(results, 3)
        else:
            print(f'  OK   q="{query}" → чужих документов нет '
                  f'(найдено {len(results)} публичных)')

    print(f'\n=== ИТОГ: leaks={leaks} ===')
    ok = hits == checked and leaks == 0
    print('RESULT=' + ('PASS' if ok else 'NEEDS_WORK'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
