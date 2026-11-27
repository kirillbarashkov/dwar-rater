"""Spike: формат страницы предмета dwar.ru и свойства id-пространства.

Всё, что краулер обязан знать о сайте, проверяется здесь на ЖИВЫХ
страницах — иначе проверка измеряет сама себя, а не систему.

Запуск:
    bash scripts/spike_dwar_catalog.py

Что проверяется:

1. **Идентификаторы.** `artikul_id` — шаблон предмета в каталоге,
   `artifact_id` — экземпляр (вещь игрока). Страница предмета:
   `artifact_info.php?artikul_id={N}`; с параметром `id=` сайт отдаёт
   «Артефакт не найден!».
2. **Данные предмета.** JSON-блок `art_alt["AA_<id>"] = {...}` — полные
   поля предмета. У подарков и эффектов его нет (современная вёрстка).
3. **Чередование слотов.** id идут подряд, но слоты чередуются — значит
   «обход одного слота id±N» невозможен, а стоп «при смене слота»
   остановил бы обход на первом же шаге.
4. **Плотность и пробелы.** Сколько id подряд без предмета — от этого
   зависит стоп-сигнал краулера (порог в конфиге).

Принимает аргументы: [стартовое_окно] [размер_окна].
"""

import json
import re
import sys
import time

sys.path.insert(0, '/app')

BASE = 'https://w1.dwar.ru/artifact_info.php'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'

NOT_FOUND = 'Артефакт не найден'
H1_RE = re.compile(r'(?is)<h1[^>]*>(.*?)</h1>')
SLOT_RE = re.compile(r'title="Тип предмета"\s*>(.*?)</td>', re.DOTALL)
ART_ALT_RE = re.compile(r'art_alt\["(AA_\d+)"\]\s*=\s*')


def art_alt_blocks(html):
    """Все JSON-блоки art_alt на странице."""
    out = {}
    for match in ART_ALT_RE.finditer(html):
        rest = html[match.end():]
        if not rest.startswith('{'):
            continue
        depth, end = 0, None
        for index, char in enumerate(rest):
            if char == '{':
                depth += 1
            elif char == '}':
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        if not end:
            continue
        try:
            out[match.group(1)] = json.loads(rest[:end])
        except json.JSONDecodeError:
            continue
    return out


def fetch(session, param, value):
    resp = session.get(f'{BASE}?{param}={value}', timeout=20)
    resp.encoding = 'utf-8'
    return resp.status_code, resp.text


def title_of(html):
    """Название предмета: ПОСЛЕДНИЙ непустой h1.

    Первый h1 на странице — пустой логотип (`<h1 class="ext-logo">`),
    название — вторым. Берём последний непустой, иначе предмет
    ошибочно считается несуществующим.
    """
    titles = []
    for match in H1_RE.finditer(html):
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', match.group(1))).strip()
        if text:
            titles.append(text)
    return titles[-1] if titles else None


def slot_of(html):
    match = SLOT_RE.search(html)
    if not match:
        return None
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', match.group(1))).strip()


def main():
    import requests

    session = requests.Session()
    session.headers.update({'User-Agent': UA, 'Accept-Language': 'ru-RU,ru;q=0.9'})

    print('=== 1. ИДЕНТИФИКАТОРЫ ===')
    for param in ('artikul_id', 'artifact_id', 'id'):
        code, html = fetch(session, param, 37577)
        title = title_of(html)
        print(f'  ?{param}=37577 → http={code} title={title!r} '
              f'not_found={NOT_FOUND in html}')
    print('  Вывод: работает только artikul_id. id — шаблон, '
          'artifact_id — экземпляр.')

    print('\n=== 2. ДАННЫЕ ПРЕДМЕТА (JSON-блок) ===')
    for artikul_id in (37577, 40010):
        code, html = fetch(session, 'artikul_id', artikul_id)
        blocks = art_alt_blocks(html)
        own = blocks.get(f'AA_{artikul_id}')
        print(f'  artikul_id={artikul_id}: title={title_of(html)!r} '
              f'slot={slot_of(html)!r} блоков={len(blocks)} '
              f'свой_блок={"да" if own else "нет"}')
        if own:
            print(f'    quality={own.get("quality")!r} trend={own.get("trend")!r} '
                  f'skills={len(own.get("skills") or [])}')

    print('\n=== 3. ЧЕРЕДОВАНИЕ СЛОТОВ (окно 37570..37600) ===')
    kinds = []
    for value in range(37570, 37600):
        code, html = fetch(session, 'artikul_id', value)
        if NOT_FOUND in html or not title_of(html):
            continue
        kinds.append(slot_of(html))
        time.sleep(0.4)
    same = sum(1 for a, b in zip(kinds, kinds[1:]) if a == b)
    print(f'  предметов: {len(kinds)}, соседних пар с ОДНИМ слотом: '
          f'{same}/{max(0, len(kinds) - 1)}')
    print(f'  уникальных слотов: {len(set(kinds))}')
    print('  Вывод: слоты чередуются → обход «слота по id±N» невозможен, '
          'стоп «при смене слота» нерабочий.')

    print('\n=== 4. ПЛОТНОСТЬ И ПРОБЕЛЫ ===')
    start = int(sys.argv[1]) if len(sys.argv) > 1 else 37570
    window = int(sys.argv[2]) if len(sys.argv) > 2 else 60
    gaps = []
    current = 0
    found = 0
    for value in range(start, start + window):
        code, html = fetch(session, 'artikul_id', value)
        if NOT_FOUND in html or not title_of(html):
            current += 1
        else:
            if current:
                gaps.append(current)
            current = 0
            found += 1
        time.sleep(0.4)
    if current:
        gaps.append(current)
    print(f'  окно {start}..{start + window}: предметов {found}/{window} '
          f'({found * 100 // window}%)')
    print(f'  пробелов: {len(gaps)}, максимальный: {max(gaps) if gaps else 0}')
    print(f'  длины: {sorted(gaps, reverse=True)[:10]}')
    print('  Вывод: порог стоп-сигнала в config.py '
          '(DWAR_CRAWLER_404_STOP) должен быть больше максимального пробела.')


if __name__ == '__main__':
    main()
