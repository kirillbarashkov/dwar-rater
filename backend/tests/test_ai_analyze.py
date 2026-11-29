"""Тесты эндпоинта советника POST /api/tracks/<id>/ai-analyze.

Проверяем контракт снаружи: права, квота, состояние трека и форма ответа.
Сама цепочка (RAG → модель → fallback) покрыта `test_skill_runner.py`, здесь
она подменена — иначе тест ходил бы в сеть и зависел от доступности модели.
"""
import types

import pytest

from shared.models import db


SOURCE_CHAR = {
    'name': 'Игрок', 'nick': 'Игрок', 'level': 8, 'trend': 'Костолом',
    'main_stats': {'Живучесть': 100, 'Сила': 50},
    'combat_stats': {'Инициатива': 5},
    'magic_stats': {},
    'equipment_by_kind': {},
    'medals': [],
    'flashvars_extra': {},
}
TARGET_CHAR = {
    'name': 'Эталон', 'nick': 'Эталон', 'level': 12, 'trend': 'Костолом',
    'main_stats': {'Живучесть': 180, 'Сила': 90},
    'combat_stats': {'Инициатива': 9},
    'magic_stats': {},
    'equipment_by_kind': {},
    'medals': [],
    'flashvars_extra': {},
}


def _auth(token):
    return {'Authorization': f'Bearer {token}'}


def _make_track(client, app, admin_token, source=None):
    """Трек с замороженной целью — прямо в БД.

    Через API здесь нельзя: создание трека требует сценария, а публичный
    сценарий остаётся в базе и ломает соседний набор, который ждёт пустой
    список. Для проверки эндпоинта советника достаточно готовой строки.
    """
    import json
    from shared.models.improvement_track import ImprovementTrack
    from shared.models.user import User

    with app.app_context():
        admin = User.query.filter_by(username='admin').first()
        track = ImprovementTrack(
            user_id=admin.id,
            character_nick='Игрок',
            target_type='scenario',
            target_ref='0',
            track_data='[]',
            phases_data='[]',
            source_snapshot=json.dumps(source or SOURCE_CHAR, ensure_ascii=False),
            target_snapshot=json.dumps(TARGET_CHAR, ensure_ascii=False),
            total_progress=0.0,
            power_gap=12.5,
        )
        db.session.add(track)
        db.session.commit()
        return track.id


class FakeRunner:
    """Подмена SkillRunner: возвращает заданный ответ, ничего не считает."""

    def __init__(self, output=None, run_id=1):
        self.output = output or {'summary': 'Добери живучесть', 'steps': [{'id': 's1'}],
                                 'phases': [], 'power_gap': 12.5}
        self.run_id = run_id
        self.calls = []

    def run(self, skill, params, current_user_id, source_character=None,
            target_character=None, commit=True):
        self.calls.append({'skill': skill.slug, 'params': params,
                           'user': current_user_id,
                           'source': source_character,
                           'target': target_character})
        return types.SimpleNamespace(
            id=self.run_id, output_data=self.output,
            rag_refs=[{'id': 1, 'collection': 'game_rule',
                       'snippet': 'Сеты ступенчатые', 'score': 0.7,
                       'source_label': 'Правила игры',
                       'source_url': 'https://w1.dwar.ru/x'}],
            rag_meta={'retrieved_count': 1, 'collections': ['game_rule'],
                      'retrieval_ms': 5, 'llm_ms': 100},
        )


@pytest.fixture
def fake_runner(monkeypatch):
    def _install(runner):
        import shared.services.skill_runner as sr
        monkeypatch.setattr(sr, 'get_skill_runner', lambda: runner)
        return runner
    return _install


@pytest.fixture
def generous_quota(app):
    """Большая квота на время теста.

    Дефолт — 2 запроса в сутки на пользователя, и предыдущие тесты модуля
    уже успевают их истратить. Тест на успешный ответ не должен зависеть от
    порядка запуска.
    """
    from shared.services import quota_service
    from shared.models.user import User

    with app.app_context():
        admin = User.query.filter_by(username='admin').first()
        quota = quota_service.set_quota(quota_service.FEATURE_AI_ADVISOR, 1000,
                                        user_id=admin.id)
        quota_id = quota.id
    yield
    with app.app_context():
        quota_service.delete_quota(quota_id)


class TestAccessAndState:
    def test_requires_auth(self, client, app):
        resp = client.post('/api/tracks/1/ai-analyze', json={})
        assert resp.status_code == 401

    def test_missing_track_returns_404(self, client, admin_token, fake_runner):
        fake_runner(FakeRunner())
        resp = client.post('/api/tracks/999999/ai-analyze', json={},
                           headers=_auth(admin_token))
        assert resp.status_code == 404

    def test_legacy_track_without_target_returns_409(self, client, app,
                                                     admin_token, fake_runner):
        from shared.models.improvement_track import ImprovementTrack
        fake_runner(FakeRunner())
        with app.app_context():
            track = ImprovementTrack(
                user_id=1, character_nick='Игрок', target_type='scenario',
                target_ref='1', track_data='[]', phases_data='[]',
                target_snapshot=None, total_progress=0.0,
            )
            db.session.add(track)
            db.session.commit()
            track_id = track.id

        resp = client.post(f'/api/tracks/{track_id}/ai-analyze', json={},
                           headers=_auth(admin_token))
        assert resp.status_code == 409
        assert 'таргет' in resp.get_json()['error'].lower()


class TestQuota:
    def test_exhausted_quota_returns_429(self, client, app, admin_token, fake_runner):
        from shared.services import quota_service
        from shared.models.user import User

        runner = fake_runner(FakeRunner())
        track_id = _make_track(client, app, admin_token)
        with app.app_context():
            admin = User.query.filter_by(username='admin').first()
            quota = quota_service.set_quota(quota_service.FEATURE_AI_ADVISOR, 0,
                                            user_id=admin.id)
            quota_id, admin_id = quota.id, admin.id
        try:
            resp = client.post(f'/api/tracks/{track_id}/ai-analyze', json={},
                               headers=_auth(admin_token))
            body = resp.get_json()
            assert resp.status_code == 429, body
            assert body['quota']['reason'] == 'quota_exceeded'
            assert runner.calls == [], 'при отказе квота не тратится и модель не зовётся'
        finally:
            with app.app_context():
                quota_service.delete_quota(quota_id)
                assert admin_id


class TestAnswer:
    def test_returns_answer_with_references(self, client, app, admin_token,
                                            fake_runner, generous_quota):
        runner = fake_runner(FakeRunner())
        track_id = _make_track(client, app, admin_token)

        resp = client.post(f'/api/tracks/{track_id}/ai-analyze',
                           json={'question': 'что качать первым'},
                           headers=_auth(admin_token))
        body = resp.get_json()
        assert resp.status_code == 200, body
        assert body['summary'] == 'Добери живучесть'
        assert body['steps']
        assert body['fallback'] is False
        assert body['references'][0]['source_url'] == 'https://w1.dwar.ru/x'
        assert body['rag_meta']['retrieved_count'] == 1
        assert body['quota']['allowed'] is True
        assert runner.calls[0]['source'], 'персонаж берётся из снапшота трека'
        assert runner.calls[0]['params']['task'] == 'что качать первым'

    def test_fallback_answer_is_marked(self, client, app, admin_token,
                                       fake_runner, generous_quota):
        output = {'summary': 'ИИ недоступен', 'steps': [{'id': 'level:lvl'}],
                  'phases': [], 'power_gap': 3.0, 'fallback': True,
                  'fallback_reason': 'LLM: нет связи'}
        fake_runner(FakeRunner(output=output))
        track_id = _make_track(client, app, admin_token)

        resp = client.post(f'/api/tracks/{track_id}/ai-analyze', json={},
                          headers=_auth(admin_token))
        body = resp.get_json()
        assert resp.status_code == 200
        assert body['fallback'] is True
        assert 'нет связи' in body['fallback_reason']


class TestSkillDefinition:
    def test_old_schema_in_db_is_updated_from_code(self, app):
        """Схема навыка живёт в коде: база с устаревшей схемой подтягивается.

        Иначе после правки required-полей на проде остался бы навык со старой
        схемой, и каждый ответ модели снова считался бы невалидным.
        """
        from features.tracks import routes as tracks_routes
        from shared.models.skill import Skill

        with app.app_context():
            skill = tracks_routes._ensure_compare_skill()
            skill.output_schema = {'type': 'object', 'required': ['summary', 'steps']}
            db.session.commit()

            fixed = tracks_routes._ensure_compare_skill()
            assert fixed.output_schema['required'] == ['summary']
            assert Skill.query.filter_by(slug='compare-to-target').count() == 1
