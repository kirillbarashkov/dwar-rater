"""Парсер страницы предмета dwar.ru.

## Формат страницы

dwar.ru отдаёт две разные вёрстки для одной и той же сущности:

* **классическая** (`tbl-ati_brd-all`, `tbl-usi_*`) — для обычных предметов;
  в HTML есть JSON-блок `art_alt["AA_<id>"] = {...}` с полными данными;
* **современная** (`common-block`) — для подарков, эффектов, акций;
  JSON-блока нет, всё видно только в разметке.

Поэтому парсер двухпроходный: сначала пробует JSON, при его отсутствии
падает в HTML-разбор. Селекторы для HTML взяты из обеих вёрсток и
проверены на живых страницах (см. `scripts/spike_dwar_catalog.py`).

## Идентификаторы

* `artikul_id` — **шаблон** предмета в каталоге; его обходит краулер;
* `artifact_id` — **экземпляр** (конкретная вещь игрока).

Путать их нельзя: `artifact_info.php?id=<template>` отдаёт
«Артефакт не найден!», а `?artikul_id=<template>` — страницу предмета.

## Отсутствие предмета

Страница без предмета отдаёт HTTP 200 и текст «Артефакт не найден!»
(а не 404) — на это и опирается стоп-сигнал краулера.

В проекте парсинг везде сделан регулярками, без BeautifulSoup: лишняя
зависимость ради одной страницы не нужна, а `lxml`/`bs4` в requirements
нет.
"""

import json
import logging
import re

logger = logging.getLogger(__name__)

# --- маркеры страницы ---

NOT_FOUND_MARKER = 'Артефакт не найден'
# Единственный селектор, работающий в обеих вёрстках.
SLOT_TYPE_RE = re.compile(r'title="Тип предмета"\s*>(.*?)</td>', re.DOTALL)
# Требуемый уровень персонажа. Между атрибутом title и словом «Уровень»
# лежит картинка-иконка (`<img src="...level-icon.gif">`), поэтому между
# ними допускается любой текст тегов.
REQUIRED_LEVEL_RE = re.compile(
    r'title="Требуемый уровень"[^>]*>(.*?)</td>', re.DOTALL)
LEVEL_NUMBER_RE = re.compile(r'(\d+)')

# Заголовок предмета: в классической вёрстке — <b style="color:..."> внутри
# <h1>, в современной — <h1 class="ext-logo">...«Название»</h1>.
#
# ВАЖНО: на странице заголовок НЕ единственный <h1>: первым идёт пустой
# логотип (`<h1 class="ext-logo"><a href="/"></a></h1>`), название — вторым.
# Поэтому берём ПОСЛЕДНИЙ непустой h1, а не первый: первый всегда пуст
# и дал бы ложное «предмета нет».
TITLE_FROM_H1_RE = re.compile(r'(?is)<h1[^>]*>(.*?)</h1>')
TITLE_FROM_BOLD_RE = re.compile(
    r'(?is)<h1[^>]*>\s*<b[^>]*style="color:(#[0-9a-f]+)"[^>]*>(.*?)</b>')
# <title> страницы: «Амулет гномов Езав - информация о предмете из …».
# На странице ЭКЗЕМПЛЯРА заголовка в <h1> нет вовсе — он только тут.
TITLE_TAG_RE = re.compile(r'(?is)<title>(.*?)</title>')
TITLE_TAG_SUFFIX_RE = re.compile(r'\s*-\s*информация о предмете.*$', re.IGNORECASE)

# JSON-блок с данными предмета: art_alt["AA_37577"] = {...};
ART_ALT_ASSIGN_RE = re.compile(r'art_alt\["(AA_\d+)"\]\s*=\s*')

# Характеристики в HTML-таблице: <b>Сила</b> ... <b class="tbl_red">+4</b>
STAT_ROW_RE = re.compile(
    r'(?is)<td[^>]*>\s*<b>([^<]{1,40})</b>\s*</td>\s*'
    r'<td[^>]*>\s*<b[^>]*class="tbl_red"[^>]*>\s*([+-]?\d+)')

# Комплект: «Комплект "Зимний гром"» либо JSON-поле set.
SET_FROM_TEXT_RE = re.compile(r'Комплект\s*"?([^"<]{1,60})"?')

# Закалка: «Мудрёная броня разрушения +11» → уровень 11.
ENCHANTMENT_RE = re.compile(r'\s\+\s*(\d{1,2})\s*$')

# Коды качества → названия. Совпадают с processor.QUALITY_MAP:
QUALITY_MAP = {
    '0': 'Серый', '1': 'Зелёный', '2': 'Синий', '3': 'Фиолетовый',
    '4': 'Красный', '5': 'Оранжевый', '6': 'Легендарный',
    '7': 'Экзотический',
}


def _strip_tags(html_fragment):
    """Текст без тегов. Используется shared.utils.formatters.clean_html
    только для сложных случаев; здесь достаточно точечной чистки."""
    if not html_fragment:
        return ''
    text = re.sub(r'(?is)<img[^>]*>', '', html_fragment)
    text = re.sub(r'(?is)<br\s*/?>', ' ', text)
    text = re.sub(r'(?s)<[^>]+>', '', text)
    text = text.replace('&nbsp;', ' ').replace('&amp;', '&')
    text = text.replace('&laquo;', '«').replace('&raquo;', '»')
    text = text.replace('&quot;', '"').replace('&#39;', "'")
    return re.sub(r'\s+', ' ', text).strip()


def _extract_art_alt(html, external_id):
    """Достаёт JSON-блок предмета из HTML.

    Возвращает dict предмета или None, если блока нет (современная
    вёрстка, подарки, эффекты).

    Логика выбора:

    1. Блок с ключом `AA_{external_id}` — это сам предмет. Точное совпадение.
    2. Если такого нет, берём блок, ТОЛЬКО если он единственный на
       странице.

    Пункт 2 — с оговоркой, и она важна: на странице экземпляра («Мудрёная
    броня разрушения +11») нет блока `AA_<artifact_id>`, зато есть МНОГО
    вложенных блоков — лак, руны, предметы комплекта. Первый из них имеет
    `kind` и `title`, но это НЕ сам предмет: безусловный fallback отдавал
    руну вместо брони. Поэтому fallback допустим лишь когда блок один.
    """
    key = f'AA_{external_id}'
    blocks = []

    for match in ART_ALT_ASSIGN_RE.finditer(html):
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
            data = json.loads(rest[:end])
        except json.JSONDecodeError:
            logger.warning('Не удалось разобрать JSON предмета %s', external_id)
            continue
        if not isinstance(data, dict):
            continue
        if match.group(1) == key:
            return data
        blocks.append(data)

    if len(blocks) == 1:
        return blocks[0]
    return None


def _split_enchantment(title):
    """Отделяет уровень закалки от названия.

    «Мудрёная броня разрушения +11» → ('Мудрёная броня разрушения', 11).
    «Нагрудник «Зимний гром»» → (название, None).

    ВАЖНО: «+N» в конце названия — это закалка (+1…+15), а НЕ «требуемый
    уровень»: уровень персонажа лежит в отдельном поле `lev`.
    """
    if not title:
        return title, None
    match = ENCHANTMENT_RE.search(title)
    if not match:
        return title.strip(), None
    level = int(match.group(1))
    base = title[:match.start()].strip()
    # Закалка в игре — 1..15. Число вне диапазона — это не закалка
    # (например, «+20» в названии сета), оставляем как есть.
    if not 1 <= level <= 15:
        return title.strip(), None
    return base, level


def extract_title(html):
    """Достаёт название предмета из HTML.

    Возвращает (title, color) либо (None, None).

    Порядок источников:

    1. **последний непустой `<h1>`** — на странице заголовка НЕ единственный
       h1: первым идёт пустой логотип сайта
       (`<h1 class="ext-logo"><a href="/"></a></h1>`), название — вторым.
       Берём последний непустой: первый всегда пуст и дал бы ложное
       «предмета нет»;
    2. **`<title>` страницы** — на странице ЭКЗЕМПЛЯРА заголовка в h1 нет
       вовсе, он остаётся только тут: «Амулет гномов Езав - информация о
       предмете из …».
    """
    candidates = []
    for match in TITLE_FROM_H1_RE.finditer(html):
        text = _strip_tags(match.group(1))
        if text:
            candidates.append(text)

    color = None
    bold = TITLE_FROM_BOLD_RE.search(html)
    if bold:
        color = bold.group(1)

    if candidates:
        return (candidates[-1], color)

    # Fallback: <title> страницы.
    tag = TITLE_TAG_RE.search(html)
    if tag:
        text = _strip_tags(tag.group(1))
        text = TITLE_TAG_SUFFIX_RE.sub('', text).strip()
        if text:
            return (text, color)

    return (None, None)


def parse_artifact_page(html, external_id, url=None):
    """Разбирает страницу предмета.

    Args:
        html: HTML страницы.
        external_id: artikul_id предмета.
        url: URL страницы (для записи в кэш).

    Returns:
        dict с полями предмета. Пустой dict — если страница не о предмете
        (маркер «Артефакт не найден»).
    """
    if not html:
        return {}

    if NOT_FOUND_MARKER in html:
        return {}

    data = _extract_art_alt(html, external_id)

    # 1. Заголовок: JSON предпочитаем, иначе HTML.
    raw_title = data.get('title') if data else None
    title_color = None
    if not raw_title:
        raw_title, title_color = extract_title(html)

    title, enchantment = _split_enchantment(raw_title)

    # 2. Слот предмета: JSON-поле kind или атрибут title="Тип предмета".
    slot_type = data.get('kind') if data else None
    slot_kind_id = data.get('kind_id') if data else None
    if not slot_type:
        slot_match = SLOT_TYPE_RE.search(html)
        if slot_match:
            slot_type = _strip_tags(slot_match.group(1))

    # 3. Качество: JSON-поле quality (код '0'..'7').
    quality = data.get('quality') if data else None
    if quality is not None:
        quality = str(quality)

    # 4. Стиль боя.
    trend = data.get('trend') if data else None

    # 5. Комплект (set). В JSON — dict {title, value} со значением в HTML.
    set_name = ''
    if data and isinstance(data.get('set'), dict):
        set_name = _strip_tags(data['set'].get('value', ''))
    if not set_name:
        set_match = SET_FROM_TEXT_RE.search(_strip_tags(html))
        if set_match:
            set_name = set_match.group(1).strip()

    # 6. Характеристики (skills). В JSON — список {title, value} со
    # значением в HTML («<b>+4</b>»).
    skills = []
    if data and isinstance(data.get('skills'), list):
        for skill in data['skills']:
            if not isinstance(skill, dict):
                continue
            name = _strip_tags(skill.get('title', ''))
            value = _strip_tags(skill.get('value', ''))
            if name:
                skills.append({'title': name, 'value': value})

    # 7. Требуемый уровень персонажа (не закалка!).
    required_level = None
    if data:
        lev = data.get('lev')
        if isinstance(lev, dict):
            lev = lev.get('value')
        if lev not in (None, ''):
            try:
                required_level = int(lev)
            except (TypeError, ValueError):
                required_level = None
    if required_level is None:
        level_match = REQUIRED_LEVEL_RE.search(html)
        if level_match:
            number = LEVEL_NUMBER_RE.search(_strip_tags(level_match.group(1)))
            if number:
                required_level = int(number.group(1))

    # 8. Описание (описание предмета) — полезно для RAG.
    description = _strip_tags(data.get('desc', '')) if data else ''

    # Без слота и без заголовка — это не страница предмета.
    if not slot_type and not title:
        return {}

    return {
        'external_id': external_id,
        'url': url or '',
        'title': title,
        'slot_type': slot_type or '',
        'slot_kind_id': int(slot_kind_id) if slot_kind_id not in (None, '') else None,
        'quality': quality or '',
        'trend': trend or '',
        'set_name': set_name,
        'enchantment_level': enchantment,
        'required_level': required_level,
        'description': description,
        'skills': skills,
        'parsed_data': data or {},
        'title_color': title_color,
    }


def quality_name(quality_code):
    """Название качества по коду. '' → ''."""
    return QUALITY_MAP.get(str(quality_code or ''), '')


def parse_stats_from_html(html):
    """Характеристики из HTML-таблицы — fallback, если JSON-блока нет.

    Классическая вёрстка: <td><b>Сила</b></td><td><b class="tbl_red">+4</b>
    """
    stats = []
    seen = set()
    for match in STAT_ROW_RE.finditer(html):
        name = match.group(1).strip()
        value = match.group(2).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        stats.append({'title': name, 'value': value})
    return stats
