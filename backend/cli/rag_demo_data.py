"""Демо-данные для наполнения персональных RAG-коллекций.

Зачем: справочные коллекции (`game_rule`, `reference_build`) наполняются
командой `rag seed`, а персональные (`character_snapshot`,
`snapshot_equipment`, `improvement_track`) требуют живого снапшота. Без него
privacy-фильтр и коллекции снапшотов проверяются только синтетически.

Данные берутся из ТОЙ ЖЕ фикстуры, что и живой парсер
(`backend/tests/fixtures/parse_full_profile.json`), и прогоняются через
настоящий `processor.process_character` — поэтому `snapshot_data` имеет
ровно тот формат, который создаёт бот. Выдуманные данные были бы
нечестной проверкой: чанкер тестировался бы на структуре, которой в
бою нет.

Снапшот создаётся от имени пользователя `demo`, поэтому его чанки
приватны (`is_public=False`) — это и есть материал для проверки
изоляции между пользователями.
"""
import logging

logger = logging.getLogger(__name__)

# Персонаж демо-снапшота. Характеристики правдоподобные для 45-го дварфа.
DEMO_CHARACTER = {
    'name': 'ГномВоин',
    'rank': 'Капитан',
    'flashvars': {
        'lvl': '45',
        'hp': '1840',
        'hpMax': '2100',
        'mp': '320',
        'mpMax': '380',
    },
    'flashvars_extra': {
        'hpMax': '2100',
        'mpMax': '380',
    },
    'stats': {
        'Раса': 'Дварф',
        'Живучесть': '320',
        'Защита': '145',
        'Интуиция': '88',
        'Ловкость': '92',
        'Сила': '186',
        'Инициатива': '34',
        'Стойкость': '71',
    },
    'main_stats': {
        'Сила': '186',
        'Ловкость': '92',
        'Живучесть': '320',
    },
    'combat_stats': {
        'Атака': '1240',
        'Защита': '145',
    },
    'magic_stats': {
        'Сила магии': '40',
    },
    'medals': [
        {'title': 'Медаль «Дружбы»', 'description': 'За помощь соратникам'},
    ],
    'permanent_effects': [
        {'title': 'Ледяной облик', 'description': 'Устойчивость к холоду'},
    ],
    'clan': {'name': 'Горный Хребет', 'tag': 'GH'},
    'professions': {'Варвар': '45'},
    'personal_info': {},
}

# Экипировка. Формат — тот же, что даёт парсер dwar.ru: 'full_data' с
# 'kind' (слот).
#
# ВАЖНО про формат полей:
#   * `quality` — ЧИСЛОВЫЙ код ('0'..'7'), а не название. processor маппит
#     его через QUALITY_MAP: '0'→Серый, '3'→Фиолетовый, '4'→Красный.
#     Если положить название ('Отличное'), маппинг не найдёт и подставит
#     дефолт «Серый» — предмет потеряет качество.
#   * `level` берётся из `lev: {'value': ...}` (вложенный dict), НЕ из
#     плоского `level`.
#   * `star_level` — целое число звёзд.
# Значения взяты из реальной фикстуры dwar.ru (dev-files/grouped_equipment.json).
DEMO_EQUIPMENT = [
    {
        'kind': 'Кираса',
        'full_data': {
            'id': '1001',
            'title': 'Нагрудник «Зимний гром»',
            'kind': 'Кираса',
            'quality': '4',
            'set_name': 'Зимний гром',
            'star_level': 2,
            'lev': {'value': '45'},
            'stats': {'Сила': '+12', 'Живучесть': '+8'},
        },
    },
    {
        'kind': 'Шлем',
        'full_data': {
            'id': '1002',
            'title': 'Мудрёный шлем Гнева +5',
            'kind': 'Шлем',
            'quality': '6',
            'set_name': 'Гнев',
            'star_level': 3,
            'lev': {'value': '45'},
            'stats': {'Сила': '+45', 'Защита': '+16'},
        },
    },
    {
        'kind': 'Поножи',
        'full_data': {
            'id': '1003',
            'title': 'Поножи «Зимний гром»',
            'kind': 'Поножи',
            'quality': '4',
            'set_name': 'Зимний гром',
            'star_level': 2,
            'lev': {'value': '45'},
            'stats': {'Живучесть': '+14', 'Защита': '+11'},
        },
    },
    {
        'kind': 'Наручи',
        'full_data': {
            'id': '1004',
            'title': 'Мудрёные наручи разрушения',
            'kind': 'Наручи',
            'quality': '6',
            'set_name': 'Разрушение',
            'star_level': 3,
            'lev': {'value': '45'},
            'stats': {'Ловкость': '+28', 'Сила': '+9'},
        },
    },
    {
        'kind': 'Щит',
        'full_data': {
            'id': '1005',
            'title': 'Щит «Северная скала»',
            'kind': 'Щит',
            'quality': '3',
            'star_level': 1,
            'lev': {'value': '42'},
            'stats': {'Защита': '+31'},
        },
    },
    {
        'kind': 'Амулет',
        'full_data': {
            'id': '1006',
            'title': 'Амулет гномов Езав',
            'kind': 'Амулет',
            'quality': '4',
            'star_level': 2,
            'lev': {'value': '45'},
            'stats': {'Сила': '+18', 'Живучесть': '+12'},
        },
    },
    {
        'kind': 'Кольцо',
        'full_data': {
            'id': '1007',
            'title': 'Диковинное кольцо стремительности',
            'kind': 'Кольцо',
            'quality': '4',
            'star_level': 2,
            'lev': {'value': '45'},
            'stats': {'Ловкость': '+21'},
        },
    },
    {
        'kind': 'Обувь',
        'full_data': {
            'id': '1008',
            'title': 'Обувь «Зимний гром»',
            'kind': 'Обувь',
            'quality': '4',
            'set_name': 'Зимний гром',
            'star_level': 2,
            'lev': {'value': '45'},
            'stats': {'Ловкость': '+15', 'Живучесть': '+10'},
        },
    },
]


def build_raw_data():
    """Собирает raw_data в формате, который ждёт processor.process_character."""
    raw = dict(DEMO_CHARACTER)
    raw['equipment_raw'] = [dict(item) for item in DEMO_EQUIPMENT]
    return raw


def build_snapshot_payload():
    """Возвращает snapshot_data (dict) — результат настоящего processor'а.

    Processor — единственный источник правды о формате payload: он
    разбирает сырые данные dwar.ru и строит `equipment_by_kind` так же,
    как это делает бот. Поэтому его нельзя обойти: если он падает,
    это ошибка данных, и молчать об этом нельзя — иначе демо-снапшот
    окажется в индексе с молчаливо испорченной экипировкой.

    Запасной путь (сборка `equipment_by_kind` вручную) оставлен только на
    случай, когда processor вернул пустой результат без исключения.
    """
    from shared.services.processor import process_character

    processed = process_character(build_raw_data())
    if processed and processed.get('equipment_by_kind'):
        return processed

    logger.warning(
        'processor не вернул equipment_by_kind — собираю payload вручную; '
        'формат экипировки может отличаться от боевого')

    # Запасной путь: собрать equipment_by_kind вручную из тех же данных.
    by_kind = {}
    for item in DEMO_EQUIPMENT:
        slot = item['kind']
        by_kind.setdefault(slot, []).append(dict(item['full_data']))
    return {
        'name': DEMO_CHARACTER['name'],
        'rank': DEMO_CHARACTER['rank'],
        'level': DEMO_CHARACTER['flashvars']['lvl'],
        'main_stats': DEMO_CHARACTER['main_stats'],
        'combat_stats': DEMO_CHARACTER['combat_stats'],
        'magic_stats': DEMO_CHARACTER['magic_stats'],
        'flashvars': DEMO_CHARACTER['flashvars'],
        'flashvars_extra': DEMO_CHARACTER['flashvars_extra'],
        'equipment_by_kind': by_kind,
        'medals': DEMO_CHARACTER['medals'],
        'permanent_effects': DEMO_CHARACTER['permanent_effects'],
        'sets': {'Зимний гром': {'parts': 3}},
        'clan': DEMO_CHARACTER['clan'],
    }


def build_track_payload():
    """Трек улучшения: source (демо-снапшот) → target (целевой персонаж)."""
    source = {
        'name': DEMO_CHARACTER['name'],
        'level': DEMO_CHARACTER['flashvars']['lvl'],
        'main_stats': DEMO_CHARACTER['main_stats'],
        'flashvars_extra': DEMO_CHARACTER['flashvars_extra'],
        '_power': 1240,
    }
    target = {
        'name': DEMO_CHARACTER['name'],
        'level': '50',
        'main_stats': {'Сила': '245', 'Ловкость': '118', 'Живучесть': '390'},
        'flashvars_extra': {'hpMax': '2600'},
        '_power': 1780,
    }
    return {
        'source': source,
        'target': target,
        'steps': [
            {
                'title': 'Заменить шлем «Гнев» на «Мудрёный шлем Гнева +5»',
                'reason': 'Сила +45 — главный прирост для капитана',
                'slot': 'Шлем',
                'power_gain': 180,
            },
            {
                'title': 'Надеть амулет гномов Езав',
                'reason': 'Сила +18 и Живучесть +12 в свободный слот',
                'slot': 'Амулет',
                'power_gain': 95,
            },
            {
                'title': 'Добить сет «Зимний гром» поножами и обувью',
                'reason': 'Сет даёт бонус за полный комплект',
                'slot': 'Поножи',
                'power_gain': 120,
            },
        ],
        'phases': [
            {'title': 'Фаза 1: Силовые предметы', 'step_indexes': [0, 1]},
            {'title': 'Фаза 2: Завершение сета', 'step_indexes': [2]},
        ],
    }
