"""LLM-сервис: заголовки, повторы, фолбэк, разбор JSON.

Сеть не используется: HTTP-слой подменяется fake-сессией. Проверяем
то, что реально ломает запрос на живом API:
  * `x-opencode-session` присутствует (без него 400 MissingSessionID);
  * свой User-Agent (со штатным Cloudflare отдаёт 403);
  * `reasoning_effort` по умолчанию 'low' (без него модель «думает»
    в 20 раз дольше, чем отвечает);
  * повтор при 5xx, но НЕ при 4xx;
  * фолбэк-модель при недоступности основной.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.services.llm_service import (
    LLMError, LLMResult, LLMService, get_llm_service,
)


class FakeResponse:
    """Ответ как его отдаёт requests."""

    def __init__(self, status_code=200, payload=None, text=''):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError('no json')
        return self._payload


class FakeSession:
    """Подмена requests.Session: отдаёт заранее заданные ответы."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({'url': url, 'headers': headers or {},
                            'json': json or {}, 'timeout': timeout})
        if self.responses:
            response = self.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        return FakeResponse(200, {'choices': [{'message': {'content': '{}'}}],
                                     'usage': {}})


def _ok_response(content='{"scenarios": []}', model='deepseek-v4.1-flash',
                 finish_reason='stop'):
    return FakeResponse(200, {
        'model': model,
        'choices': [{'message': {'content': content},
                     'finish_reason': finish_reason}],
        'usage': {
            'prompt_tokens': 120,
            'completion_tokens': 340,
            'completion_tokens_details': {'reasoning_tokens': 200},
        },
    })


def _service(responses, **kwargs):
    session = FakeSession(responses)
    return LLMService(api_key='test-key', session=session, **kwargs), session


# ── Заголовки ──────────────────────────────────────────────────────────

def test_session_header_is_present():
    """Без x-opencode-session API отвечает 400 MissingSessionID."""
    service, session = _service([_ok_response()])
    service.call('тест')

    headers = session.calls[0]['headers']
    assert 'x-opencode-session' in headers
    assert headers['x-opencode-session'], 'идентификатор сессии не должен быть пустым'


def test_each_call_gets_a_unique_session_id():
    """Каждый запрос — свой session id: общий id смешивал бы запросы
    разных пользователей в одну сессию маршрутизации."""
    service, session = _service([_ok_response(), _ok_response()])
    service.call('первый')
    service.call('второй')

    ids = [call['headers']['x-opencode-session'] for call in session.calls]
    assert ids[0] != ids[1]


def test_custom_user_agent_is_sent():
    """Свой User-Agent обязателен: со штатным Cloudflare отдаёт 403."""
    service, session = _service([_ok_response()])
    service.call('тест')

    user_agent = session.calls[0]['headers']['User-Agent']
    assert user_agent
    assert 'python-requests' not in user_agent.lower()


def test_authorization_header_carries_the_key():
    service, session = _service([_ok_response()])
    service.call('тест')
    assert session.calls[0]['headers']['Authorization'] == 'Bearer test-key'


# ── Тело запроса ───────────────────────────────────────────────────────

def test_reasoning_effort_defaults_to_low():
    """Главный рычаг расхода: без него модель тратит в 20 раз больше."""
    service, session = _service([_ok_response()])
    service.call('тест')
    assert session.calls[0]['json']['reasoning_effort'] == 'low'


def test_reasoning_effort_can_be_overridden():
    service, session = _service([_ok_response()])
    service.call('тест', reasoning_effort='high')
    assert session.calls[0]['json']['reasoning_effort'] == 'high'


def test_json_mode_sets_response_format():
    service, session = _service([_ok_response()])
    service.call('тест', json_mode=True)
    assert session.calls[0]['json']['response_format'] == {'type': 'json_object'}


def test_system_prompt_is_sent_as_system_message():
    service, session = _service([_ok_response()])
    service.call('вопрос', system_prompt='правила')
    messages = session.calls[0]['json']['messages']
    assert messages[0]['role'] == 'system'
    assert messages[0]['content'] == 'правила'
    assert messages[1]['role'] == 'user'


# ── Разбор ответа ──────────────────────────────────────────────────────

def test_successful_call_extracts_content_and_tokens():
    service, _ = _service([_ok_response('{"a": 1}')])
    result = service.call('тест')

    assert result.ok
    assert result.content == '{"a": 1}'
    assert result.prompt_tokens == 120
    assert result.completion_tokens == 340
    assert result.reasoning_tokens == 200
    assert result.total_tokens == 460


# ── Ошибки и повторы ───────────────────────────────────────────────────

def test_missing_key_fails_without_retry():
    """Без ключа повтор бессмысленен."""
    service = LLMService(api_key='', session=FakeSession([]))
    result = service.call('тест')

    assert not result.ok
    assert result.error.status_code == 401
    assert not result.error.retryable


def test_server_error_is_retried():
    """5xx — временная беда, повтор может помочь."""
    service, session = _service([
        FakeResponse(500, {'error': {'type': 'server_error',
                                     'message': 'overloaded'}}),
        _ok_response(),
    ])
    result = service.call('тест')

    assert result.ok
    assert len(session.calls) == 2


def test_client_error_is_not_retried():
    """4xx повтором не лечится — только зря жжём квоту и время."""
    service, session = _service([
        FakeResponse(400, {'error': {'type': 'invalid_request_error',
                                     'message': 'bad request'}}),
    ])
    result = service.call('тест')

    assert not result.ok
    assert len(session.calls) == 1, '4xx не должен повторяться'
    assert result.error.status_code == 400


def test_region_error_is_403_not_401():
    """Недоступность модели по региону — 403. Различать по коду нельзя:
    401 означал бы «нет ключа» и увёл бы в неверную диагностику."""
    service, _ = _service([
        FakeResponse(403, {'error': {'type': 'RegionError',
                                     'message': 'not available in your country'}}),
    ])
    result = service.call('тест')

    assert not result.ok
    assert result.error.status_code == 403
    assert result.error.error_type == 'RegionError'


def test_timeout_is_retried_and_then_reported():
    service, session = _service([
        __import__('requests').Timeout('timeout'),
        __import__('requests').Timeout('timeout'),
        __import__('requests').Timeout('timeout'),
        __import__('requests').Timeout('timeout'),
        __import__('requests').Timeout('timeout'),
        __import__('requests').Timeout('timeout'),
    ], fallback_model='')
    result = service.call('тест')

    assert not result.ok
    assert result.error.retryable
    # 3 попытки основной модели. Фолбэк отключён — иначе он забрал бы
    # оставшиеся ответы из списка.
    assert len(session.calls) == 3


# ── Фолбэк-модель ──────────────────────────────────────────────────────

def test_fallback_model_used_when_primary_unavailable():
    """Недоступность основной модели не должна означать отказ фичи.

    Фолбэк срабатывает ПОСЛЕ исчерпания попыток основной модели (3
    раза): если провайдер временно перегружен, повтор той же модели
    дешевле, чем переключение. Поэтому в списке ответов — три ошибки
    основной, затем успешный ответ фолбэка.
    """
    service, session = _service([
        FakeResponse(503, {'error': {'type': 'server_error',
                                     'message': 'down'}}),
        FakeResponse(503, {'error': {'type': 'server_error',
                                     'message': 'down'}}),
        FakeResponse(503, {'error': {'type': 'server_error',
                                     'message': 'down'}}),
        _ok_response(content='{"from": "fallback"}'),
    ], model='deepseek-v4.1-flash', fallback_model='hy4-flash-free')

    result = service.call('тест')

    assert result.ok
    assert result.content == '{"from": "fallback"}'
    assert session.calls[0]['json']['model'] == 'deepseek-v4.1-flash'
    assert session.calls[3]['json']['model'] == 'hy4-flash-free'


def test_fallback_not_used_on_client_error():
    """400 фолбэком не лечится — только тратим квоту впустую."""
    service, session = _service([
        FakeResponse(400, {'error': {'type': 'invalid_request_error',
                                     'message': 'bad'}}),
    ], model='deepseek-v4.1-flash', fallback_model='hy4-flash-free')

    result = service.call('тест')

    assert not result.ok
    assert len(session.calls) == 1


def test_failure_never_raises():
    """Провайдер недоступен — это не исключение: вызывающий должен
    суметь отдать fallback (план §8).

    Фолбэк отключён: он тоже исчерпал бы попытки и вернул ok=True.
    """
    service, _ = _service([
        FakeResponse(500, {'error': {'message': 'x'}}),
        FakeResponse(500, {'error': {'message': 'x'}}),
        FakeResponse(500, {'error': {'message': 'x'}}),
    ], fallback_model='')
    result = service.call('тест')
    assert isinstance(result, LLMResult)
    assert not result.ok


# ── Разбор JSON ────────────────────────────────────────────────────────

@pytest.mark.parametrize('raw,expected', [
    ('{"a": 1}', {'a': 1}),
    ('```json\n{"a": 2}\n```', {'a': 2}),
    ('Вот ответ: {"a": 3} — готово', {'a': 3}),
    ('  \n {"a": 4} \n ', {'a': 4}),
])
def test_parse_json_handles_common_shapes(raw, expected):
    assert LLMService.parse_json(raw) == expected


def test_parse_json_returns_none_on_garbage():
    assert LLMService.parse_json('не json вовсе') is None
    assert LLMService.parse_json('') is None


def test_call_json_returns_parsed_object():
    service, _ = _service([_ok_response('{"scenarios": [{"title": "x"}]}')])
    result, parsed = service.call_json('тест')

    assert result.ok
    assert parsed == {'scenarios': [{'title': 'x'}]}


def test_call_json_marks_invalid_json_as_failure():
    """Невалидный JSON — ошибка, но НЕ исключение."""
    service, _ = _service([_ok_response('вот и не json')])
    result, parsed = service.call_json('тест')

    assert not result.ok
    assert parsed is None
    assert result.error.error_type == 'invalid_json'


def test_truncated_answer_is_distinguished_from_invalid_json():
    """Оборванный по длине ответ — не то же самое, что невалидный JSON.

    При finish_reason='length' лечится увеличением max_tokens, а
    повтор того же запроса не поможет — диагностика обязана это
    различать, иначе сбой выглядит как «модель капризничает».
    """
    payload = {
        'choices': [{'message': {'content': '{"scenarios": [{"title": "обр'},
                     'finish_reason': 'length'}],
        'usage': {'completion_tokens': 4000},
    }
    service, _ = _service([FakeResponse(200, payload)])
    result, parsed = service.call_json('тест')

    assert not result.ok
    assert parsed is None
    assert result.finish_reason == 'length'
    assert result.error.error_type == 'truncated'
    assert not result.error.retryable


def test_finish_reason_is_captured_on_success():
    service, _ = _service([_ok_response('{"a": 1}')])
    result = service.call('тест')
    assert result.finish_reason == 'stop'


# ── Синглтон ───────────────────────────────────────────────────────────

def test_get_llm_service_returns_singleton():
    assert get_llm_service() is get_llm_service()
