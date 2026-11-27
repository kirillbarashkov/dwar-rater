"""Проверка парсера на ЖИВЫХ страницах dwar.ru.

Парсер проверяется не на рукописных HTML, а на реальных ответах сайта:
иначе проверка измеряет сама себя.

Запуск:
    bash scripts/spike_dwar_parser.py
"""
import json
import sys

sys.path.insert(0, '/app')

BASE = 'https://w1.dwar.ru/artifact_info.php'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'

# Ожидания сверены с живыми страницами (см. лог сессии).
# (artikul_id, ожидаемый слот, ожидаемое качество, ожидаемая закалка)
CASES = [
    (37577, 'Кираса', '5', None),        # нагрудник «Зимний гром», JSON-блок
    (37572, 'Поножи', '5', None),         # другой слот в том же сете
    (37582, 'Легкий щит', '5', None),
    (37580, 'Основное', '5', None),
    (40010, 'Подарки', None, None),       # современная вёрстка, без JSON
]

# Несуществующий id: страница отдаёт 200 с «Артефакт не найден!».
MISSING_ID = 999999999

# Страница ЭКЗЕМПЛЯРА (artifact_id, а не artikul_id): заголовка в <h1> нет,
# название лежит только в <title>. Закалка видна в названии.
INSTANCE_CASE = (7553743681, 'Кираса', 11, 'Мудрёная броня разрушения')


def main():
    import requests

    from shared.services.dwar_item_parser import (
        NOT_FOUND_MARKER,
        parse_artifact_page,
    )

    session = requests.Session()
    session.headers.update({'User-Agent': UA, 'Accept-Language': 'ru-RU,ru;q=0.9'})

    print('=== 1. СУЩЕСТВУЮЩИЕ ПРЕДМЕТЫ ===')
    failures = 0
    for artikul_id, exp_slot, exp_quality, exp_ench in CASES:
        resp = session.get(f'{BASE}?artikul_id={artikul_id}', timeout=20)
        resp.encoding = 'utf-8'
        parsed = parse_artifact_page(resp.text, artikul_id,
                                     url=f'{BASE}?artikul_id={artikul_id}')
        if not parsed:
            print(f'  FAIL {artikul_id}: ничего не распарсено')
            failures += 1
            continue

        problems = []
        if exp_slot and parsed['slot_type'] != exp_slot:
            problems.append(f"слот {parsed['slot_type']!r} != {exp_slot!r}")
        if exp_quality and parsed['quality'] != exp_quality:
            problems.append(f"качество {parsed['quality']!r} != {exp_quality!r}")
        if exp_ench is not None and parsed['enchantment_level'] != exp_ench:
            problems.append(
                f"закалка {parsed['enchantment_level']!r} != {exp_ench!r}")

        status = 'OK  ' if not problems else 'FAIL'
        if problems:
            failures += 1
        print(f'  {status} {artikul_id}: slot={parsed["slot_type"]!r} '
              f'q={parsed["quality"]!r} ench={parsed["enchantment_level"]!r} '
              f'title={parsed["title"]!r}')
        if problems:
            print(f'        → {"; ".join(problems)}')
        if parsed['skills']:
            print(f'        skills={json.dumps(parsed["skills"], ensure_ascii=False)[:110]}')
        if parsed['set_name']:
            print(f'        set={parsed["set_name"]!r}')

    print('\n=== 2. НЕСУЩЕСТВУЮЩИЙ ID ===')
    resp = session.get(f'{BASE}?artikul_id={MISSING_ID}', timeout=20)
    resp.encoding = 'utf-8'
    marker_present = NOT_FOUND_MARKER in resp.text
    parsed = parse_artifact_page(resp.text, MISSING_ID)
    empty = not parsed
    status = 'OK  ' if (marker_present and empty) else 'FAIL'
    if not (marker_present and empty):
        failures += 1
    print(f'  {status} http={resp.status_code} маркер={marker_present} '
          f'пустой_разбор={empty} size={len(resp.text)}')

    print('\n=== 3. СТРАНИЦА ЭКЗЕМПЛЯРА (artifact_id) ===')
    artifact_id, exp_slot, exp_ench, exp_title = INSTANCE_CASE
    resp = session.get(f'{BASE}?artifact_id={artifact_id}', timeout=20)
    resp.encoding = 'utf-8'
    parsed = parse_artifact_page(resp.text, artifact_id,
                                 url=f'{BASE}?artifact_id={artifact_id}')
    print(f'  title={parsed.get("title")!r} slot={parsed.get("slot_type")!r} '
          f'quality={parsed.get("quality")!r} '
          f'ench={parsed.get("enchantment_level")!r}')
    problems = []
    if parsed.get('slot_type') != exp_slot:
        problems.append(f'слот {parsed.get("slot_type")!r} != {exp_slot!r}')
    if parsed.get('enchantment_level') != exp_ench:
        problems.append(f'закалка {parsed.get("enchantment_level")!r} != {exp_ench!r}')
    if parsed.get('title') != exp_title:
        problems.append(f'название {parsed.get("title")!r} != {exp_title!r}')
    if problems:
        print('  FAIL: ' + '; '.join(problems))
        failures += 1
    else:
        print('  OK  закалка и название выделены корректно')

    print(f'\n=== ИТОГ: failures={failures} ===')
    print('RESULT=' + ('PASS' if failures == 0 else 'NEEDS_WORK'))
    return 0 if failures == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
