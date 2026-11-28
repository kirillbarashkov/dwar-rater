"""PromptBuilder: структура промта, нумерация источников, компактизация.

Проверяем то, что реально влияет на ответ модели:
  * блок RAG нумеруется [1]..[N] и идёт ДО пользовательских данных;
  * подпись источника зависит от коллекции;
  * бюджет символов соблюдается (план §5.3);
  * сигналы парсера попадают в промт (модель должна знать, что данных
    не хватает, и не строить уверенные выводы на дырявых данных).
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.services.prompt_builder import PromptBuilder, get_prompt_builder


class FakeDoc:
    """Документ RAG — как RagDocument, но без БД."""

    def __init__(self, collection, chunk_text, chunk_meta=None):
        self.collection = collection
        self.chunk_text = chunk_text
        self.chunk_meta = chunk_meta or {}


SNAPSHOT = {
    'level': 42,
    'main_stats': {'Живучесть': '1200', 'Сила': '310', 'Ловкость': '205'},
    'equipment': [
        {'slot_type': 'Кираса', 'title': 'Нагрудник «Зимний гром»',
         'quality': 'Фиолетовый', 'enchantment_level': 11},
        {'slot_type': 'Оружие', 'title': 'Топор ветра', 'quality': 'Красный'},
    ],
    'effects': [{'title': 'Регенерация', 'count': 3}],
    'medals': [{'title': 'За отвагу'}],
}


# ── Структура ──────────────────────────────────────────────────────────

def test_prompt_contains_system_rules():
    builder = PromptBuilder()
    prompt = builder.build(user_snapshot=SNAPSHOT)

    assert 'Ты — AI-советник' in prompt
    assert 'ФОРМАТ ОТВЕТА' in prompt
    assert 'reasoning' in prompt


def test_rag_block_precedes_user_data():
    """RAG-контекст идёт до пользовательских данных: правила и факты —
    в начале, конкретика по персонажу — в конце, ближе к вопросу."""
    builder = PromptBuilder()
    prompt = builder.build(
        user_snapshot=SNAPSHOT,
        rag_docs=[FakeDoc('game_rule', 'Правило о закалке',
                          {'category': 'enchantment'})],
    )

    assert prompt.index('КОНТЕКСТ ИЗ БАЗЫ ЗНАНИЙ') < prompt.index('ПЕРСОНАЖ ПОЛЬЗОВАТЕЛЯ')


def test_documents_are_numbered_from_one():
    """Ссылки [N] в reasoning должны соответствовать промту."""
    builder = PromptBuilder()
    prompt = builder.build(
        rag_docs=[
            FakeDoc('game_rule', 'Первое правило'),
            FakeDoc('reference_build', 'Второй документ'),
        ],
    )

    assert '[1] Первое правило' in prompt
    assert '[2] Второй документ' in prompt
    assert '[3]' not in prompt


def test_empty_documents_are_skipped():
    """Пустой чанк в промте — шум: модель всё равно его «прочитает»
    и может на него сослаться."""
    builder = PromptBuilder()
    prompt = builder.build(
        rag_docs=[FakeDoc('game_rule', ''), FakeDoc('game_rule', 'Живой текст')],
    )

    assert 'Живой текст' in prompt
    assert '[2]' not in prompt


def test_no_rag_block_without_documents():
    builder = PromptBuilder()
    prompt = builder.build(user_snapshot=SNAPSHOT)
    assert 'КОНТЕКСТ ИЗ БАЗЫ ЗНАНИЙ' not in prompt


# ── Подписи источников ─────────────────────────────────────────────────

def test_label_depends_on_collection():
    builder = PromptBuilder()
    labels = {
        'game_rule': builder.label_for(
            FakeDoc('game_rule', 'x', {'category': 'enchantment'})),
        'reference_build': builder.label_for(
            FakeDoc('reference_build', 'x', {'name': 'Стандарт'})),
        'dwar_catalog': builder.label_for(
            FakeDoc('dwar_catalog', 'x', {'external_id': 37577})),
        'character_snapshot': builder.label_for(
            FakeDoc('character_snapshot', 'x', {'nick': 'ГномВоин'})),
    }

    assert 'enchantment' in labels['game_rule']
    assert 'Стандарт' in labels['reference_build']
    assert '37577' in labels['dwar_catalog']
    assert 'ГномВоин' in labels['character_snapshot']


def test_unknown_collection_falls_back_to_name():
    builder = PromptBuilder()
    assert builder.label_for(FakeDoc('mystery', 'x')) == 'mystery'


# ── Данные персонажа ───────────────────────────────────────────────────

def test_snapshot_data_is_included():
    builder = PromptBuilder()
    prompt = builder.build(user_snapshot=SNAPSHOT)

    assert 'Зимний гром' in prompt
    assert 'Кираса' in prompt
    assert 'Фиолетовый' in prompt
    assert '42' in prompt


def test_enchantment_is_shown():
    builder = PromptBuilder()
    prompt = builder.build(user_snapshot=SNAPSHOT)
    assert '+11' in prompt


def test_missing_snapshot_produces_no_block():
    builder = PromptBuilder()
    prompt = builder.build(user_snapshot=None)
    assert 'ПЕРСОНАЖ ПОЛЬЗОВАТЕЛЯ' not in prompt


def test_task_prompt_is_included():
    builder = PromptBuilder()
    prompt = builder.build(user_snapshot=SNAPSHOT,
                            task_prompt='Стоит ли менять кирасу?')
    assert 'Стоит ли менять кирасу?' in prompt


# ── Сигналы парсера ────────────────────────────────────────────────────

def test_parser_signals_are_included():
    """Модель должна знать о проблемах разбора, иначе построит
    уверенные выводы на недостающих данных."""
    builder = PromptBuilder()
    prompt = builder.build(
        user_snapshot=SNAPSHOT,
        parser_signals=[{'code': 'EQUIPMENT_KIND_UNKNOWN',
                         'severity': 'warning',
                         'message': 'Не распознан слот предмета'}],
    )

    assert 'КАЧЕСТВО ВХОДНЫХ ДАННЫХ' in prompt
    assert 'EQUIPMENT_KIND_UNKNOWN' in prompt
    assert 'Не распознан слот предмета' in prompt


def test_no_quality_block_without_signals():
    builder = PromptBuilder()
    prompt = builder.build(user_snapshot=SNAPSHOT)
    assert 'КАЧЕСТВО ВХОДНЫХ ДАННЫХ' not in prompt


# ── Компактизация ──────────────────────────────────────────────────────

def test_prompt_respects_budget():
    """План §5.3: вход должен влезать в ~3800 токенов. Проверяем
    символьный бюджет: слишком длинные данные обрезаются."""
    builder = PromptBuilder()
    huge_equipment = [
        {'slot_type': f'Слот{i}', 'title': f'Предмет {i} ' + 'x' * 500,
         'quality': 'Синий'}
        for i in range(50)
    ]
    prompt = builder.build(
        user_snapshot={'level': 1, 'equipment': huge_equipment},
        rag_docs=[FakeDoc('game_rule', 'y' * 5000) for _ in range(20)],
    )

    # 2400 (система) + 9000 (RAG) + 4000 (снапшот) + 1600 (задача) + разделители
    assert len(prompt) < 18000, f'промт слишком длинный: {len(prompt)}'


def test_long_document_is_clipped():
    builder = PromptBuilder()
    prompt = builder.build(rag_docs=[FakeDoc('game_rule', 'z' * 10000)])

    # Один документ обрезается до MAX_DOC_CHARS, весь блок — до MAX_RAG_CHARS.
    assert len(prompt) < 12000


# ── Навык ──────────────────────────────────────────────────────────────

def test_skill_block_is_included():
    class FakeSkill:
        name = 'Сравнение с эталоном'
        description = 'Сравнивает персонажа с референсом'

    builder = PromptBuilder()
    prompt = builder.build(skill=FakeSkill(), params={'target_nick': 'Эталон'})

    assert 'Сравнение с эталоном' in prompt
    assert 'target_nick=Эталон' in prompt


def test_internal_params_are_hidden():
    """Служебные параметры (с '__') в промт не попадают."""
    class FakeSkill:
        name = 'Навык'
        description = ''

    builder = PromptBuilder()
    prompt = builder.build(skill=FakeSkill(),
                           params={'visible': 'да', '__parser_signals': 'секрет'})

    assert 'visible=да' in prompt
    assert 'секрет' not in prompt


def test_get_prompt_builder_returns_singleton():
    assert get_prompt_builder() is get_prompt_builder()
