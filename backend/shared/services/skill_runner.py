"""Исполнение навыка-сценария: вход → RAG → промт → LLM → проверка → ответ.

Зачем сервис. До него советник был набором разрозненных частей: `PromptBuilder`
умел собрать промт, `RagRetriever` — найти контекст, `LLMService` — вызвать
модель, `track_engine` — посчитать разрыв. Не было места, где это склеено в один
проход и где отказ любого звена не превращается в 500. `SkillRunner` — это место.

Порядок прохода:

1. проверка входа по `Skill.input_schema`;
2. поиск в RAG (если у навыка заданы коллекции) — спад без RAG, а не падение;
3. сборка промта (навык + персонажи + найденные документы);
4. вызов LLM и разбор JSON;
5. проверка ответа по `Skill.output_schema`;
6. при любом сбое шагов 2–5 — детерминированный ответ из `track_engine`;
7. запись запуска в `skill_run` и инкремент `skill.run_count`.

Почему fallback идёт в `track_engine`, а не в «вторую модель»: gap-анализ уже
написан и покрыт тестами, он не галлюцинирует. Ответ без модели хуже по
формулировкам, но верный по существу — и в нём стоит `fallback: true`, чтобы
интерфейс показал баннер, а не выдал детерминированный расчёт за совет ИИ.
"""
import json
import logging
import time

from shared.models import db
from shared.models.skill import Skill, SkillRun
from shared.services import track_engine

logger = logging.getLogger(__name__)

#: Сколько символов документа отдаём в ссылках «на основе чего».
SNIPPET_LIMIT = 200

#: Ключи, которые попадают в промт, но не в журнал запуска.
INTERNAL_PREFIX = '__'


class SkillInputError(ValueError):
    """Вход навыка не соответствует его схеме."""


def validate_json(data, schema, path='$'):
    """Проверка значения по подмножеству JSON Schema.

    Полноценный `jsonschema` в проект не тянем: схемы навыков простые, а лишняя
    зависимость в проде стоит памяти. Поддерживаются `type`, `required`,
    `properties`, `items`, `enum`. Неизвестные ключи схемы игнорируются — лучше
    пропустить проверку, чем упасть на расширении схемы.

    Returns:
        Список строк с ошибками; пустой список — данные валидны.
    """
    if not isinstance(schema, dict) or not schema:
        return []

    errors = []
    expected = schema.get('type')
    if expected:
        types = expected if isinstance(expected, list) else [expected]
        if not any(_is_type(data, t) for t in types):
            errors.append(f'{path}: ожидался тип {expected}, получено {type(data).__name__}')
            return errors

    if 'enum' in schema and data not in schema['enum']:
        errors.append(f'{path}: значение {data!r} вне допустимых {schema["enum"]}')

    if isinstance(data, dict):
        for key in schema.get('required') or []:
            if key not in data:
                errors.append(f'{path}: отсутствует обязательное поле «{key}»')
        props = schema.get('properties') or {}
        for key, sub in props.items():
            if key in data:
                errors.extend(validate_json(data[key], sub, f'{path}.{key}'))

    if isinstance(data, list) and schema.get('items'):
        for i, item in enumerate(data):
            errors.extend(validate_json(item, schema['items'], f'{path}[{i}]'))

    return errors


def _is_type(value, name):
    if name == 'object':
        return isinstance(value, dict)
    if name == 'array':
        return isinstance(value, list)
    if name == 'string':
        return isinstance(value, str)
    if name == 'integer':
        return isinstance(value, int) and not isinstance(value, bool)
    if name == 'number':
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if name == 'boolean':
        return isinstance(value, bool)
    if name == 'null':
        return value is None
    return True


def _public_params(params):
    return {k: v for k, v in (params or {}).items() if not k.startswith(INTERNAL_PREFIX)}


class SkillRunner:
    """Склейка навыка, RAG, модели и детерминированного fallback'а."""

    def __init__(self, llm_client=None, prompt_builder=None, retriever=None):
        self._llm = llm_client
        self._prompt_builder = prompt_builder
        self._retriever = retriever

    # --- ленивые зависимости -------------------------------------------------
    # Создаются при первом обращении: ретривер тянет эмбеддер (сотни мегабайт
    # памяти), и поднимать его ради навыка без RAG незачем.

    @property
    def llm(self):
        if self._llm is None:
            from shared.services.llm_service import get_llm_service
            self._llm = get_llm_service()
        return self._llm

    @property
    def prompt_builder(self):
        if self._prompt_builder is None:
            from shared.services.prompt_builder import get_prompt_builder
            self._prompt_builder = get_prompt_builder()
        return self._prompt_builder

    @property
    def retriever(self):
        if self._retriever is None:
            from shared.services.rag_retriever import get_retriever
            self._retriever = get_retriever()
        return self._retriever

    # --- основной проход -----------------------------------------------------

    def run(self, skill, params, current_user_id, source_character=None,
            target_character=None, commit=True):
        """Выполняет навык и возвращает записанный `SkillRun`.

        Args:
            skill: ORM-модель `Skill`.
            params: параметры навыка (проверяются по `input_schema`).
            current_user_id: владелец запуска, он же граница приватности RAG.
            source_character: обработанный персонаж (формат processor).
            target_character: цель сравнения, если навык про сравнение.
            commit: False — не фиксировать транзакцию (для тестов и сухих прогонов).
        """
        params = self._validate_input(skill, params)

        rag_meta = {'retrieved_count': 0, 'collections': [], 'retrieval_ms': 0,
                    'llm_ms': 0, 'reranked': False}
        refs, docs = [], []

        if skill.rag_collections:
            docs, refs, rag_meta = self._retrieve(
                skill, params, current_user_id, source_character,
                target_character, rag_meta)

        prompt = self.prompt_builder.build(
            user_snapshot=source_character,
            ref_snapshot=target_character,
            task_prompt=str(params.get('task') or skill.prompt_template or ''),
            rag_docs=docs,
            parser_signals=params.get('__parser_signals'),
            skill=skill,
            params=params,
        )

        output, fallback_reason = self._ask_model(skill, prompt, rag_meta,
                                                  params, source_character,
                                                  target_character)

        run = SkillRun(
            skill_id=skill.id,
            user_id=current_user_id,
            input_data=_public_params(params),
            output_data=output,
            rag_refs=refs,
            rag_meta=rag_meta,
            parser_signals=params.get('__parser_signals') or [],
        )
        db.session.add(run)
        _bump_run_count(skill.id)
        if fallback_reason:
            logger.warning('Навык %s отдан через fallback: %s', skill.slug, fallback_reason)
        if commit:
            db.session.commit()
        else:
            db.session.flush()
        return run

    # --- шаги ----------------------------------------------------------------

    def _validate_input(self, skill, params):
        params = dict(params or {})
        errors = validate_json(_public_params(params), skill.input_schema or {})
        if errors:
            raise SkillInputError('; '.join(errors))
        return params

    def _build_query(self, params, source_character, target_character):
        """Поисковый запрос из параметров и персонажей.

        Раньше в плане это называлось `build_query_from_params` — метода не
        существовало, а `SkillRunner` на него ссылался. Запрос собирается здесь
        и только здесь: одно место — одна формулировка.
        """
        parts = []
        task = params.get('task')
        if task:
            parts.append(str(task))
        name = params.get('skill_name')
        if name:
            parts.append(str(name))
        # Стиль боя и уровень — единственное, что реально помогает поиску
        # правил. Дамп характеристик в запрос не идёт: полнотекстовый поиск
        # склеивает слова через AND, и «живучесть 100, сила 50» гарантированно
        # не находит ни одного правила. Характеристики и так попадают в промт.
        for snapshot in (source_character, target_character):
            if not isinstance(snapshot, dict):
                continue
            for key in ('trend', 'race', 'rank', 'level'):
                value = snapshot.get(key)
                if value:
                    parts.append(f'{key} {value}')
        return ' '.join(dict.fromkeys(str(p) for p in parts if p))

    def _retrieve(self, skill, params, current_user_id, source_character,
                  target_character, rag_meta):
        """RAG-контекст. Любая ошибка здесь — не повод падать."""
        docs, refs = [], []
        try:
            t0 = time.time()
            query = self._build_query(params, source_character, target_character)
            pairs = self.retriever.retrieve_reranked(
                query,
                current_user_id=current_user_id,
                collections=skill.rag_collections,
                top_n=skill.rag_top_k or 5,
            )
            rag_meta['retrieval_ms'] = int((time.time() - t0) * 1000)
            rag_meta['retrieved_count'] = len(pairs)
            rag_meta['collections'] = sorted({d.collection for d, _ in pairs})
            rag_meta['reranked'] = True
            refs = [self._ref_to_api(doc, score) for doc, score in pairs]
            docs = [doc for doc, _ in pairs]
        except Exception:
            # Молча терять контекст нельзя: ответ без правил выглядит так же
            # уверенно, как с правилами.
            logger.exception('RAG недоступен для навыка %s — отвечаю без контекста',
                             skill.slug)
            rag_meta['error'] = 'rag_unavailable'
        return docs, refs, rag_meta

    def _ask_model(self, skill, prompt, rag_meta, params, source_character,
                   target_character):
        """Вызов модели и проверка ответа. Возвращает (данные, причина fallback)."""
        t0 = time.time()
        try:
            # reasoning-модели тратят заметную часть бюджета на рассуждение:
            # при 4000 токенов JSON обрывался (finish_reason=length), и навык
            # всегда уходил в fallback — то есть советник молчал.
            result, data = self.llm.call_json(prompt, max_tokens=8000)
            rag_meta['llm_ms'] = int((time.time() - t0) * 1000)
            if not result.ok:
                raise ValueError(f'LLM: {getattr(result.error, "message", result.error)}')
            if data is None:
                raise ValueError('модель вернула не-объект JSON')
        except Exception as exc:
            return self._fallback(params, source_character, target_character,
                                  f'LLM: {exc}')

        errors = validate_json(data, skill.output_schema or {})
        if errors:
            return self._fallback(params, source_character, target_character,
                                  'схема ответа: ' + '; '.join(errors[:3]))

        # Модель объясняет, но не обязана считать переход: шаги берём из
        # track_engine, если она их не вернула. Иначе ответ «правильный по
        # смыслу, но без шагов» считался невалидным и вся работа модели
        # выбрасывалась — на живом прогоне так и случилось.
        if not data.get('steps'):
            filled = self._steps_from_engine(source_character, target_character)
            if filled:
                data['steps'], data['phases'], data['power_gap'] = filled
                data['steps_source'] = 'track_engine'
            else:
                data.setdefault('steps', [])
        if 'fallback' not in data:
            data['fallback'] = False
        return data, None

    @staticmethod
    def _steps_from_engine(source_character, target_character):
        """(steps, phases, power_gap) из track_engine или None."""
        if not isinstance(source_character, dict) or not isinstance(target_character, dict):
            return None
        try:
            return track_engine.generate_steps(source_character, target_character)
        except Exception:
            logger.exception('track_engine не смог посчитать шаги для ответа модели')
            return None

    def _fallback(self, params, source_character, target_character, reason):
        """Детерминированный ответ из `track_engine`."""
        if source_character is not None:
            target = target_character
            if target is None:
                target = self._scenario_target()
            if target:
                try:
                    steps, phases, power_gap = track_engine.generate_steps(
                        source_character, target)
                    return ({
                        'summary': 'ИИ недоступен — показан детерминированный анализ',
                        'steps': steps,
                        'phases': phases,
                        'power_gap': power_gap,
                        'fallback': True,
                        'fallback_reason': reason,
                    }, reason)
                except Exception:
                    logger.exception('track_engine не смог посчитать переход')

        return ({
            'summary': 'ИИ недоступен, и рассчитать переход не из чего',
            'steps': [], 'phases': [], 'power_gap': 0.0,
            'fallback': True, 'fallback_reason': reason,
        }, reason)

    @staticmethod
    def _scenario_target():
        """Цель по умолчанию: первый публичный сценарий прокачки."""
        try:
            from shared.models.leveling_scenario import LevelingScenario
            scenario = LevelingScenario.query.filter_by(is_public=True).first()
            if not scenario:
                return None
            raw = scenario.scenario_data
            data = json.loads(raw) if isinstance(raw, str) else raw
            return track_engine.normalize_scenario(data)
        except Exception:
            logger.exception('Сценарий по умолчанию не прочитан')
            return None

    def _ref_to_api(self, doc, score):
        meta = doc.chunk_meta or {}
        return {
            'id': doc.id,
            'collection': doc.collection,
            'snippet': (doc.chunk_text or '')[:SNIPPET_LIMIT],
            'score': round(float(score or 0.0), 4),
            'source_label': self.prompt_builder.label_for(doc),
            'source_url': meta.get('source_url'),
        }


def _bump_run_count(skill_id):
    """Инкремент счётчика запусков одним UPDATE — без гонок чтения-записи."""
    from sqlalchemy import text
    db.session.execute(
        text('UPDATE skill SET run_count = COALESCE(run_count, 0) + 1 WHERE id = :id'),
        {'id': skill_id},
    )


def get_skill_runner():
    """Фабрика для эндпоинтов: зависимости по умолчанию."""
    return SkillRunner()
