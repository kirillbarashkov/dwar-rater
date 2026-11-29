"""Тесты SkillRunner: проход, отказы и fallback.

Проверяем не «счастливый путь» ради галочки, а три вещи, на которых советник
ломается тихо: модель ответила не по схеме, RAG недоступен, вход не соответствует
схеме навыка. В каждом случае ответ должен быть либо честным fallback'ом с
пометкой, либо отказом до вызова модели — но не 500 и не правдоподобной выдумкой.
"""
import pytest

from shared.models import db
from shared.models.skill import Skill, SkillRun
from shared.services.skill_runner import (SkillRunner, SkillInputError,
                                         validate_json)


# --- подделки зависимостей ---------------------------------------------------

class FakeLLM:
    """Модель-заглушка: возвращает заранее заданный результат."""

    class _Result:
        def __init__(self, ok=True, error=None):
            self.ok = ok
            self.error = error

    def __init__(self, payload=None, ok=True, raises=None):
        self.payload = payload
        self.ok = ok
        self.raises = raises
        self.prompts = []

    def call_json(self, prompt, **kwargs):
        # Реальный клиент принимает max_tokens и прочие настройки вызова —
        # заглушка обязана их глотать, иначе тест проверяет не то поведение.
        self.prompts.append(prompt)
        if self.raises:
            raise self.raises
        return self._Result(ok=self.ok), self.payload


class FakeDoc:
    def __init__(self, id=1, collection='game_rule',
                 text='Сеты дают бонус ступенями', meta=None):
        self.id = id
        self.collection = collection
        self.chunk_text = text
        self.chunk_meta = meta or {'source_url': 'https://w1.dwar.ru/x'}


class FakeRetriever:
    def __init__(self, pairs=None, raises=None):
        self.pairs = pairs or []
        self.raises = raises
        self.calls = []

    def retrieve_reranked(self, query, current_user_id=None, collections=None,
                          top_n=None):
        self.calls.append({'query': query, 'collections': collections,
                           'top_n': top_n, 'user': current_user_id})
        if self.raises:
            raise self.raises
        return self.pairs


def make_skill(**kwargs):
    skill = Skill(
        slug=kwargs.pop('slug', 'compare-to-target'),
        name=kwargs.pop('name', 'Сравнение с целью'),
        description='',
        input_schema=kwargs.pop('input_schema', {
            'type': 'object',
            'required': ['target_nick'],
            'properties': {'target_nick': {'type': 'string'}},
        }),
        output_schema=kwargs.pop('output_schema', {
            'type': 'object',
            'required': ['summary', 'steps'],
            'properties': {'summary': {'type': 'string'},
                           'steps': {'type': 'array'}},
        }),
        prompt_template=kwargs.pop('prompt_template', 'Сравни персонажа с целью'),
        rag_collections=kwargs.pop('rag_collections', ['game_rule', 'reference_build']),
        rag_top_k=kwargs.pop('rag_top_k', 5),
        is_system=True,
        is_public=True,
        approved_by_admin=True,
        **kwargs,
    )
    db.session.add(skill)
    db.session.commit()
    return skill


SOURCE = {
    'nick': 'Игрок', 'level': 8, 'trend': 'Костолом',
    'main_stats': {'Живучесть': 100, 'Сила': 50},
    'equipment_by_kind': {},
    'medals': [],
}
TARGET = {
    'nick': 'Эталон', 'level': 10, 'trend': 'Костолом',
    'main_stats': {'Живучесть': 150, 'Сила': 70},
    'equipment_by_kind': {},
    'medals': [],
}


class TestValidateJson:
    def test_passes_on_matching_object(self):
        schema = {'type': 'object', 'required': ['a'],
                  'properties': {'a': {'type': 'string'}}}
        assert validate_json({'a': 'x'}, schema) == []

    def test_reports_missing_required(self):
        schema = {'type': 'object', 'required': ['a', 'b']}
        errors = validate_json({'a': 1}, schema)
        assert any('«b»' in e for e in errors)

    def test_reports_wrong_type_nested(self):
        schema = {'type': 'object', 'properties': {
            'steps': {'type': 'array', 'items': {'type': 'object'}}}}
        errors = validate_json({'steps': [1]}, schema)
        assert errors and 'steps[0]' in errors[0]

    def test_empty_schema_accepts_anything(self):
        assert validate_json({'any': 'thing'}, {}) == []

    def test_enum_is_enforced(self):
        schema = {'type': 'string', 'enum': ['a', 'b']}
        assert validate_json('c', schema)


class TestSkillRunnerHappyPath:
    def test_returns_model_answer_and_writes_run(self, ctx):
        skill = make_skill(slug='ok-path')
        payload = {'summary': 'Нужно добрать живучесть', 'steps': []}
        runner = SkillRunner(llm_client=FakeLLM(payload=payload),
                             retriever=FakeRetriever([(FakeDoc(), 0.9)]))
        before = skill.run_count

        run = runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                         source_character=SOURCE, target_character=TARGET)

        assert run.output_data == payload
        assert run.rag_meta['retrieved_count'] == 1
        assert run.rag_meta['collections'] == ['game_rule']
        assert run.rag_refs[0]['source_url'] == 'https://w1.dwar.ru/x'
        assert run.rag_refs[0]['score'] == 0.9
        assert SkillRun.query.filter_by(id=run.id).first() is not None
        assert Skill.query.get(skill.id).run_count == before + 1

    def test_prompt_contains_rag_and_character_names(self, ctx):
        skill = make_skill(slug='prompt-path')
        llm = FakeLLM(payload={'summary': 'ok', 'steps': []})
        runner = SkillRunner(llm_client=llm, retriever=FakeRetriever([(FakeDoc(), 0.5)]))
        runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                   source_character=SOURCE, target_character=TARGET)
        prompt = llm.prompts[0]
        assert 'Сеты дают бонус ступенями' in prompt
        # Промт несёт данные обоих персонажей: ников в нём нет по устройству
        # PromptBuilder'а, сверяем по характеристикам.
        assert 'Живучесть 100' in prompt, 'блок пользователя потерялся'
        assert 'Живучесть 150' in prompt, 'блок цели потерялся'


class TestSkillRunnerFailures:
    def test_invalid_input_stops_before_model(self, ctx):
        skill = make_skill(slug='bad-input')
        llm = FakeLLM(payload={'summary': 'x', 'steps': []})
        runner = SkillRunner(llm_client=llm, retriever=FakeRetriever())
        with pytest.raises(SkillInputError):
            runner.run(skill, {}, current_user_id=7, source_character=SOURCE)
        assert llm.prompts == [], 'модель не должна вызываться при плохом входе'

    def test_llm_error_falls_back_to_track_engine(self, ctx):
        skill = make_skill(slug='llm-down')
        runner = SkillRunner(llm_client=FakeLLM(raises=RuntimeError('нет связи')),
                             retriever=FakeRetriever())
        run = runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                         source_character=SOURCE, target_character=TARGET)
        out = run.output_data
        assert out['fallback'] is True
        assert out['steps'], 'fallback обязан дать детерминированные шаги'
        assert 'нет связи' in out['fallback_reason']

    def test_answer_off_schema_falls_back(self, ctx):
        skill = make_skill(slug='bad-schema')
        runner = SkillRunner(llm_client=FakeLLM(payload={'summary': 'без шагов'}),
                             retriever=FakeRetriever())
        run = runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                         source_character=SOURCE, target_character=TARGET)
        assert run.output_data['fallback'] is True
        assert 'схема' in run.output_data['fallback_reason']

    def test_rag_failure_does_not_break_answer(self, ctx):
        skill = make_skill(slug='rag-down')
        payload = {'summary': 'Ответ без контекста', 'steps': []}
        runner = SkillRunner(llm_client=FakeLLM(payload=payload),
                             retriever=FakeRetriever(raises=RuntimeError('нет модели')))
        run = runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                         source_character=SOURCE, target_character=TARGET)
        assert run.output_data == payload
        assert run.rag_meta.get('error') == 'rag_unavailable'
        assert run.rag_refs == []

    def test_no_rag_skill_does_not_touch_retriever(self, ctx):
        skill = make_skill(slug='no-rag', rag_collections=[])
        retriever = FakeRetriever([(FakeDoc(), 1.0)])
        runner = SkillRunner(llm_client=FakeLLM(payload={'summary': 'ok', 'steps': []}),
                             retriever=retriever)
        run = runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                         source_character=SOURCE)
        assert retriever.calls == []
        assert run.rag_meta['retrieved_count'] == 0

    def test_without_target_and_scenario_returns_empty_fallback(self, ctx):
        skill = make_skill(slug='no-target')
        runner = SkillRunner(llm_client=FakeLLM(raises=RuntimeError('нет связи')),
                             retriever=FakeRetriever())
        run = runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                         source_character=None)
        assert run.output_data['fallback'] is True
        assert run.output_data['steps'] == []


class TestBuildQuery:
    def test_query_is_short_and_keeps_task_and_trend(self, ctx):
        runner = SkillRunner(llm_client=FakeLLM(), retriever=FakeRetriever())
        query = runner._build_query({'task': 'что закачать'}, SOURCE, TARGET)
        assert 'что закачать' in query
        assert 'Костолом' in query
        # Дамп характеристик в запрос не попадает: полнотекстовый поиск
        # склеивает слова через AND и с ним не находит ничего.
        assert 'Живучесть' not in query
        assert len(query) < 120


class TestStepsFromEngine:
    """Модель объясняет, шаги считает движок.

    На живом прогоне модель вернула summary без steps, ответ признали
    невалидным и выбросили — вместе с объяснением, которое было верным.
    """

    def test_missing_steps_are_filled_from_track_engine(self, ctx):
        skill = make_skill(slug='steps-fill',
                           output_schema={'type': 'object', 'required': ['summary'],
                                          'properties': {'summary': {'type': 'string'}}})
        runner = SkillRunner(
            llm_client=FakeLLM(payload={'summary': 'Начни с живучести'}),
            retriever=FakeRetriever())
        run = runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                         source_character=SOURCE, target_character=TARGET)
        out = run.output_data
        assert out['fallback'] is False
        assert out['summary'] == 'Начни с живучести'
        assert out['steps'], 'шаги обязаны появиться из track_engine'
        assert out['steps_source'] == 'track_engine'
        assert out['power_gap'] > 0

    def test_engine_steps_are_not_overwritten(self, ctx):
        skill = make_skill(slug='steps-model',
                           output_schema={'type': 'object', 'required': ['summary'],
                                          'properties': {'summary': {'type': 'string'},
                                                         'steps': {'type': 'array'}}})
        model_steps = [{'id': 'x', 'title': 'Свои шаги модели'}]
        runner = SkillRunner(llm_client=FakeLLM(payload={'summary': 'ok',
                                                        'steps': model_steps}),
                             retriever=FakeRetriever())
        run = runner.run(skill, {'target_nick': 'Эталон'}, current_user_id=7,
                         source_character=SOURCE, target_character=TARGET)
        assert run.output_data['steps'] == model_steps
        assert 'steps_source' not in run.output_data
