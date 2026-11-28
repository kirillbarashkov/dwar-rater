"""Сборка промта для AI-советника (Фаза 4, §5 и §6.8 плана v1.3).

## Структура промта

```
<системный промт>          фиксированные правила поведения
<блок RAG-контекста>       документы из базы знаний, пронумерованы [1]..[N]
<пользовательский промт>   данные персонажей и задача
```

Порядок именно такой: модель читает системный промт первым и держит
правила в «голове» (attention к началу контекста сильнее), а данные
пользователя — в конце, ближе к вопросу.

## Ссылки на источники

RAG-документы нумеруются `[1]`, `[2]`, … и модель должна ссылаться на
них в `reasoning`. Это не декоративно: по ссылкам видно, на чём
основан совет, и пользователь может открыть источник. Нумерация
сбрасывается на каждый вызов — иначе номера из прошлого промта
попали бы в ответ и стали бы бессмысленными.

## Компактизация контекста

План (§5.3) задаёт бюджет: система 400, RAG 1500, снапшоты 2×800,
пользовательский промт 300 — итого ~3800 токенов на вход. Чтобы
этот бюджет не разъезжался, каждый блок обрезается по своей границе.
`_clip` режет по СИМВОЛАМ (1 символ ≈ 0.4 токена для русского текста),
поэтому лимиты символов вдвое меньше токенных — с запасом.

## Приватность

RAG-документы уже отфильтрованы по владельцу на уровне SQL (см.
`RagRetriever._privacy_filter`). Здесь повторная фильтрация не
делается — но текст документа НЕ должен содержать чужих данных,
поэтому блок собирается только из того, что вернул ретривер.
"""

import logging

from shared.utils.formatters import clean_html

logger = logging.getLogger(__name__)

# Бюджеты в СИМВОЛАХ (≈ токены × 2.4 для русского текста).
MAX_RAG_CHARS = 9000
MAX_SNAPSHOT_CHARS = 4000
MAX_SYSTEM_CHARS = 2400
MAX_TASK_CHARS = 1600

# Сколько символов одного RAG-документа попадает в промт. Документы
# длиннее обрезаются — иначе пять длинных чанков съедят весь бюджет.
MAX_DOC_CHARS = 1800

SYSTEM_PROMPT = """Ты — AI-советник по прокачке персонажей в браузерной MMORPG \
"Легенда: Наследие Драконов" (dwar.ru).

ТВОЯ ЗАДАЧА:
Проанализировать персонажа пользователя и (если дан) персонажа-референс, \
выявить gaps и предложить структурированные сценарии улучшений.

ПРАВИЛА:
1. Ты СОВЕТНИК — ты рекомендуешь, игрок решает. Не давай категоричных указаний.
2. Каждая рекомендация должна содержать ОБЪЯСНЕНИЕ (reasoning) — почему именно это.
3. Предложи НЕСКОЛЬКО сценариев (минимум 2, максимум 4).
4. Учитывай реалии игры: качества, руны/пластины/лаки, сетовые бонусы, медали.
5. Будь конкретен: указывай слоты, статы, целевые значения.
6. Если референс значительно сильнее — поэтапный план.
7. Если референс слабее — укажи это как преимущество пользователя.
8. Если данных недостаточно — скажи прямо, чего не хватает, и не выдумывай.
9. Отвечай на русском языке."""

RAG_HEADER = """КОНТЕКСТ ИЗ БАЗЫ ЗНАНИЙ ПРОЕКТА (RAG):
Ниже — {count} релевантных документов из локальной базы знаний проекта \
(похожие треки, предметы экипировки, правила игры, эталонные билды, \
элементы каталога dwar.ru).
Используй их как ФАКТЫ при обосновании рекомендаций. В поле "reasoning" \
ссылайся на конкретный документ по его номеру в квадратных скобках — \
например, на документ под номером 2: "Рекомендую сет X, так как документ 2 \
показывает, что в похожем треке это дало +18% эффективности".
"""


def _clip(text, limit):
    """Обрезает текст до limit символов, не разрывая слова посередине."""
    if not text:
        return ''
    text = str(text)
    if len(text) <= limit:
        return text
    cut = text[:limit]
    # Отрезаем по последнему пробелу, чтобы не оставить обрывок слова.
    space = cut.rfind(' ')
    if space > limit * 0.6:
        cut = cut[:space]
    return cut.rstrip() + '…'


def _clean(value):
    """Приводит значение к тексту: убирает HTML, схлопывает пробелы."""
    if value is None:
        return ''
    if not isinstance(value, str):
        value = str(value)
    if '<' in value and '>' in value:
        value = clean_html(value)
    return ' '.join(value.split())


class PromptBuilder:
    """Собирает промт для советника.

    Работает с:
      * `RagDocument` (или любыми объектами с `collection`, `chunk_text`,
        `chunk_meta`) — для блока RAG;
      * словарём обработанного персонажа (формат `processor.process_character`)
        — для данных пользователя;
      * `Skill` — для варианта «выполнить навык» (Фаза 7).
    """

    def build(self, user_snapshot=None, ref_snapshot=None,
              equipment_catalog=None, task_prompt='',
              rag_docs=None, parser_signals=None, skill=None,
              params=None):
        """Собирает полный промт.

        Args:
            user_snapshot: обработанный персонаж пользователя (dict).
            ref_snapshot: референсный персонаж (dict) — может быть None.
            equipment_catalog: каталог доступных предметов (list/dict).
            task_prompt: конкретный вопрос/задача пользователя.
            rag_docs: документы из ретривера.
            parser_signals: сигналы о качестве разбора (список dict).
            skill: навык (ORM-модель Skill) — если выполняется сценарий.
            params: параметры навыка.

        Returns:
            str — готовый промт.
        """
        system = self._system_prompt()
        rag_block = self._format_rag_context(rag_docs)
        user = self._user_prompt(
            user_snapshot, ref_snapshot, equipment_catalog, task_prompt,
            parser_signals, skill, params)

        parts = [system]
        if rag_block:
            parts.append(rag_block)
        parts.append(user)
        return '\n\n'.join(parts)

    def _system_prompt(self):
        """Системный промт + указание на формат ответа."""
        format_block = """ФОРМАТ ОТВЕТА:
Верни ТОЛЬКО валидный JSON без пояснений вокруг, такой структуры:
{
  "scenarios": [
    {
      "title": "Краткое название сценария",
      "priority": "high|medium|low",
      "summary": "Одно предложение о сути",
      "steps": [
        {
          "slot": "Слот (например: Кираса, Оружие, Кольцо)",
          "action": "Что сделать",
          "target_value": "Целевое значение (необязательно)",
          "reasoning": "Почему это улучшит персонажа. Ссылайся на [N]."
        }
      ]
    }
  ],
  "summary": "Общий вывод по персонажу"
}"""
        return _clip(f'{SYSTEM_PROMPT}\n\n{format_block}', MAX_SYSTEM_CHARS)

    def _format_rag_context(self, docs):
        """Формирует блок RAG-контекста с нумерацией [1]..[N].

        Документы без текста пропускаются: пустой чанк в промте — это
        шум, который модель всё равно «прочитает» и может на него
        сослаться.
        """
        if not docs:
            return ''

        lines = []
        number = 0
        for doc in docs:
            text = _clean(getattr(doc, 'chunk_text', '') or '')
            if not text:
                continue
            number += 1
            label = self.label_for(doc)
            lines.append(f'[{number}] {_clip(text, MAX_DOC_CHARS)}')
            lines.append(f'    (источник: {label})')
            lines.append('')

        if not lines:
            return ''

        header = RAG_HEADER.format(count=number)
        return _clip(f'{header}\n' + '\n'.join(lines), MAX_RAG_CHARS)

    def label_for(self, doc):
        """Человекочитаемое название источника — по коллекции.

        Публичный метод: используется из SkillRunner и при формировании
        `references_used` для UI.
        """
        collection = getattr(doc, 'collection', '') or ''
        meta = getattr(doc, 'chunk_meta', None) or {}
        if not isinstance(meta, dict):
            meta = {}

        if collection == 'improvement_track':
            return (f"Трек '{meta.get('character_nick', '?')}' "
                    f"(прогресс {meta.get('total_progress', '?')}%)")
        if collection == 'snapshot_equipment':
            return (f"Предмет '{meta.get('title', '?')}' "
                    f"(слот {meta.get('slot', '?')}, "
                    f"кач. {meta.get('quality', '?')})")
        if collection == 'character_snapshot':
            return f"Персонаж '{meta.get('nick', '?')}' (билд)"
        if collection == 'game_rule':
            return f"Правило: {meta.get('category', '?')}"
        if collection == 'reference_build':
            return f"Эталонный билд '{meta.get('name', '?')}'"
        if collection == 'dwar_catalog':
            return f"Каталог dwar.ru id={meta.get('external_id', '?')}"
        if collection == 'skill':
            return f"Навык '{meta.get('slug', '?')}'"
        return collection or 'неизвестный источник'

    def _user_prompt(self, user_snapshot, ref_snapshot, equipment_catalog,
                     task_prompt, parser_signals=None, skill=None,
                     params=None):
        """Собирает пользовательскую часть промта."""
        blocks = []

        if skill is not None:
            blocks.append(self._skill_block(skill, params))

        user_block = self._snapshot_block(
            'ПЕРСОНАЖ ПОЛЬЗОВАТЕЛЯ', user_snapshot)
        if user_block:
            blocks.append(user_block)

        ref_block = self._snapshot_block(
            'РЕФЕРЕНСНЫЙ ПЕРСОНАЖ', ref_snapshot)
        if ref_block:
            blocks.append(ref_block)

        catalog_block = self._catalog_block(equipment_catalog)
        if catalog_block:
            blocks.append(catalog_block)

        quality_block = self._quality_block(parser_signals)
        if quality_block:
            blocks.append(quality_block)

        if task_prompt:
            blocks.append(f'ЗАДАЧА:\n{_clip(_clean(task_prompt), MAX_TASK_CHARS)}')

        if not blocks:
            return ('ЗАДАЧА:\nПроанализируй персонажа и предложи сценарии '
                    'улучшений.')

        return '\n\n'.join(blocks)

    def _snapshot_block(self, title, snapshot):
        """Блок с данными персонажа.

        Берём ключевые поля, а не весь словарь: полный снапшот содержит
        десятки слотов и эффектов, которые съели бы бюджет промта
        бесполезно.
        """
        if not snapshot:
            return ''

        lines = [title + ':']

        stats = self._extract_stats(snapshot)
        if stats:
            lines.append('  Характеристики: ' + stats)

        for key, label in (('level', 'Уровень'),
                           ('health', 'Здоровье'),
                           ('mana', 'Мана'),
                           ('strength', 'Сила'),
                           ('agility', 'Ловкость'),
                           ('intuition', 'Интуиция'),
                           ('willpower', 'Воля'),
                           ('intellect', 'Интеллект')):
            value = snapshot.get(key)
            if value not in (None, '', 0):
                lines.append(f'  {label}: {value}')

        equipment = self._extract_equipment(snapshot)
        if equipment:
            lines.append('  Экипировка: ' + equipment)

        effects = self._extract_effects(snapshot)
        if effects:
            lines.append('  Эффекты: ' + effects)

        medals = snapshot.get('medals')
        if medals:
            medals_text = self._extract_medals(medals)
            if medals_text:
                lines.append('  Медали: ' + medals_text)

        if len(lines) == 1:
            return ''
        return _clip('\n'.join(lines), MAX_SNAPSHOT_CHARS)

    @staticmethod
    def _extract_stats(snapshot):
        """Основные характеристики — из разных возможных ключей."""
        for key in ('main_stats', 'stats', 'characteristics'):
            value = snapshot.get(key)
            if isinstance(value, dict) and value:
                parts = []
                for name, val in list(value.items())[:12]:
                    text = _clean(val)
                    if text:
                        parts.append(f'{name} {text}')
                if parts:
                    return ', '.join(parts)
            if isinstance(value, list) and value:
                parts = []
                for item in value[:12]:
                    if isinstance(item, dict):
                        name = _clean(item.get('name') or item.get('title') or '')
                        val = _clean(item.get('value') or item.get('amount') or '')
                        if name:
                            parts.append(f'{name} {val}'.strip())
                if parts:
                    return ', '.join(parts)
        return ''

    @staticmethod
    def _extract_equipment(snapshot):
        """Экипировка: слот + название + качество."""
        equipment = snapshot.get('equipment')
        if isinstance(equipment, dict):
            items = list(equipment.values())
        elif isinstance(equipment, list):
            items = equipment
        else:
            return ''

        parts = []
        for item in items:
            if not isinstance(item, dict):
                continue
            slot = _clean(item.get('slot_type') or item.get('slot') or '')
            title = _clean(item.get('title') or item.get('name') or '')
            quality = _clean(item.get('quality') or item.get('quality_name') or '')
            enchant = item.get('enchantment_level') or item.get('enchant')
            if not title:
                continue
            text = title
            if quality:
                text += f' ({quality})'
            if enchant:
                text += f' +{enchant}'
            if slot:
                text = f'{slot}: {text}'
            parts.append(text)
            if len(parts) >= 12:
                break
        return '; '.join(parts)

    @staticmethod
    def _extract_effects(snapshot):
        """Эффекты — кратким списком."""
        effects = snapshot.get('effects')
        if isinstance(effects, dict):
            items = list(effects.values())
        elif isinstance(effects, list):
            items = effects
        else:
            return ''

        parts = []
        for item in items:
            if isinstance(item, dict):
                title = _clean(item.get('title') or item.get('name') or '')
                count = item.get('count') or item.get('quantity')
                if title:
                    parts.append(f'{title} x{count}' if count else title)
            else:
                text = _clean(item)
                if text:
                    parts.append(text)
            if len(parts) >= 8:
                break
        return '; '.join(parts)

    @staticmethod
    def _extract_medals(medals):
        """Медали — кратким списком."""
        if isinstance(medals, dict):
            items = list(medals.values())
        elif isinstance(medals, list):
            items = medals
        else:
            return ''

        parts = []
        for item in items:
            if isinstance(item, dict):
                title = _clean(item.get('title') or item.get('name') or '')
                if title:
                    parts.append(title)
            else:
                text = _clean(item)
                if text:
                    parts.append(text)
            if len(parts) >= 8:
                break
        return ', '.join(parts)

    @staticmethod
    def _catalog_block(equipment_catalog):
        """Каталог доступных предметов (если передан)."""
        if not equipment_catalog:
            return ''
        if isinstance(equipment_catalog, dict):
            items = list(equipment_catalog.values())
        elif isinstance(equipment_catalog, list):
            items = equipment_catalog
        else:
            return ''

        parts = []
        for item in items:
            if not isinstance(item, dict):
                continue
            title = _clean(item.get('title') or item.get('name') or '')
            if not title:
                continue
            slot = _clean(item.get('slot_type') or item.get('slot') or '')
            quality = _clean(item.get('quality') or '')
            text = f'{slot}: {title}' if slot else title
            if quality:
                text += f' ({quality})'
            parts.append(text)
            if len(parts) >= 15:
                break

        if not parts:
            return ''
        return 'ДОСТУПНЫЕ ПРЕДМЕТЫ:\n  ' + '; '.join(parts)

    @staticmethod
    def _quality_block(parser_signals):
        """Блок «качество входных данных».

        Модель должна знать, что разбор персонажа был неполным, иначе
        она построит рекомендации на недостающих данных и выдаст их за
        уверенные. Это прямая реализация §16.7 плана.
        """
        if not parser_signals:
            return ''

        entries = []
        for signal in parser_signals:
            if isinstance(signal, dict):
                code = signal.get('code') or 'UNKNOWN'
                severity = signal.get('severity') or 'info'
                message = _clean(signal.get('message') or '')
            else:
                code = getattr(signal, 'code', 'UNKNOWN')
                severity = getattr(signal, 'severity', 'info')
                message = _clean(getattr(signal, 'message', '') or '')
            entries.append(f'- [{severity}] {code}: {message}' if message
                           else f'- [{severity}] {code}')

        if not entries:
            return ''

        return ('КАЧЕСТВО ВХОДНЫХ ДАННЫХ:\n'
                'Обнаружены проблемы при разборе персонажа. Учитывай это: '
                'не утверждай то, чего в данных нет, и упомяни пробелы там, '
                'где они влияют на рекомендацию.\n'
                + '\n'.join(entries[:15]))

    @staticmethod
    def _skill_block(skill, params):
        """Блок навыка: имя, описание, параметры."""
        name = getattr(skill, 'name', '') or ''
        description = getattr(skill, 'description', '') or ''
        lines = [f'НАВЫК: {name}']
        if description:
            lines.append(f'  {description}')
        if params:
            lines.append('  Параметры: ' + ', '.join(
                f'{k}={v}' for k, v in params.items() if not k.startswith('__')))
        return '\n'.join(lines)


_builder = None


def get_prompt_builder():
    """Общий экземпляр PromptBuilder."""
    global _builder
    if _builder is None:
        _builder = PromptBuilder()
    return _builder
