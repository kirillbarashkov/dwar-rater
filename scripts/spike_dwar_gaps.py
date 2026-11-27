"""Spike 4: распределение пробелов и реальная верхняя граница.

Уже измерено (spike_dwar_bounds):
  * плотность каталога ≈ 70% (70 предметов из 100 id);
  * максимальный пробел в окне 37500..37600 — 6 id;
  * верхняя граница, по бинарному поиску, ≈ 50227 (но бинарный поиск
    по «есть предмет» в разреженном пространстве даёт лишь оценку).

Вопрос: какой порог «N подряд пустых id → стоп» безопасен? Если максимальный
пробел в каталоге 6–20, то порог 30 никогда не сработает, и обход будет
бесконечным; если пробелы бывают по 100+, порог 30 обрывает обход
после настоящего конца данных.

Замер на окне 3000 id (с паузой 0.25 с — около 12 минут).

Запуск:
    bash scripts/spike_dwar_gaps.py
"""
import re
import sys
import time

sys.path.insert(0, '/app')

BASE = 'https://w1.dwar.ru/artifact_info.php'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
NOT_FOUND = 'Артефакт не найден'
H1_RE = re.compile(r'(?is)<h1[^>]*>(.*?)</h1>')


def exists(session, artikul_id):
    try:
        resp = session.get(f'{BASE}?artikul_id={artikul_id}', timeout=20)
    except Exception:
        return None
    resp.encoding = 'utf-8'
    html = resp.text
    if NOT_FOUND in html:
        return False
    for m in H1_RE.finditer(html):
        text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', '', m.group(1))).strip()
        if text:
            return True
    return False


def main():
    import requests

    session = requests.Session()
    session.headers.update({'User-Agent': UA, 'Accept-Language': 'ru-RU,ru;q=0.9'})

    start = int(sys.argv[1]) if len(sys.argv) > 1 else 49000
    window = int(sys.argv[2]) if len(sys.argv) > 2 else 500

    print(f'=== ПРОБЕЛЫ: окно {start}..{start + window} ===')
    gaps = []
    current = 0
    found = 0
    errors = 0
    first_empty_run = None

    for value in range(start, start + window):
        result = exists(session, value)
        if result is None:
            errors += 1
            continue
        if result:
            found += 1
            if current:
                gaps.append((current, value - current))
                current = 0
        else:
            current += 1
        time.sleep(0.25)

    if current:
        gaps.append((current, start + window))

    lengths = sorted((g[0] for g in gaps), reverse=True)
    print(f'  предметов: {found}/{window} ({found * 100 // window}%), ошибок: {errors}')
    print(f'  пробелов: {len(gaps)}')
    print(f'  длины (топ-15): {lengths[:15]}')
    print(f'  максимальный пробел: {lengths[0] if lengths else 0}')
    print('  где начинаются длинные пробелы (>10):')
    for length, at in gaps:
        if length > 10:
            print(f'    id={at}…{at + length - 1} (длина {length})')

    print('\n=== ХВОСТ ПРОСТРАНСТВА: 50200..50300 ===')
    tail_found = 0
    for value in range(50200, 50300):
        if exists(session, value):
            tail_found += 1
        time.sleep(0.25)
    print(f'  предметов в хвосте: {tail_found}/100')

    print('\n=== РЕКОМЕНДАЦИЯ ПО ПОРОГУ ===')
    if lengths:
        print(f'  максимальный наблюдаемый пробел: {lengths[0]}')
        print(f'  безопасный порог: {max(20, lengths[0] * 3)}')
        print('  (в 3 раза больше максимума: и окно данных переживёт, '
              'и настоящий конец каталога обрывает обход)')


if __name__ == '__main__':
    main()
