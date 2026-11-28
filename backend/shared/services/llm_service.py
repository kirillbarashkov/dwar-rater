"""Клиент LLM (OpenCode Go) для AI-советника.

## Провайдер

OpenCode Go — OpenAI-совместимый API, действующая подписка. SDK не
нужен: обычный `requests`. Подробный разбор с живыми замерами —
`backend/docs/LLM_PROVIDER_ANALYSIS.md`.

```
POST https://opencode.ai/inference/go/openai/v1/chat/completions
Authorization: Bearer $OPENCODE_GO_API_KEY
x-opencode-session: <уникальное на запрос>
```

## Два неочевидных требования

**`x-opencode-session` обязателен.** Без него API отвечает
`400 MissingSessionID` — «Request is missing x-opencode-session and
cannot be routed efficiently». Не документировано в списке моделей,
но без него запрос не маршрутизируется.

**Свой User-Agent обязателен.** Со штатным UA Cloudflare отдаёт
`403` с `error code: 1010` — отбраковка по отпечатку клиента. Любой
собственный UA проходит.

## reasoning_effort — главный рычаг расхода

Без него модель «думает» в 20 раз дольше, чем отвечает: замер дал
278 промпт-токенов → 5 699 выходных, из которых 5 595 — reasoning.
`low` даёт 1 216 выходных токенов вместо 5 896 при `max` — при том же
качестве ответа. Поэтому по умолчанию `low`, и он НЕ выставляется, если
вызывающий не попросил иначе.

## Ошибки

Коды нестандартные, различать надо по `error.type`, а не по коду:

| Ситуация | HTTP | error.type |
|---|---|---|
| нет/неверный ключ | 401 | `authentication_error` |
| неизвестная модель | **400** (не 404) | `server_error` |
| пустой messages | 400 | `invalid_request_error` |
| модель недоступна в регионе | **403** (не 401) | `RegionError` |
| нет `x-opencode-session` | 400 | `MissingSessionID` |

## Повторы

Повторяемся при 5xx, таймауте и сетевых сбоях. НЕ повторяемся при 4xx:
`401` (нет ключа), `400` (неверный запрос), `403` (регион) — повтор
не поможет, только зря сожжёт квоту и время.

## Отказоустойчивость

При недоступности провайдера сервис НЕ бросает исключение наружу, а
возвращает объект с `ok=False` и причиной: вызывающий отдаёт
пользователю RAG-контекст без LLM (план §8, fallback-стратегия).
"""

import json
import logging
import os
import time
import uuid

import requests

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = 'https://opencode.ai/inference/go/openai/v1'
DEFAULT_MODEL = 'deepseek-v4.1-flash'
# Фолбэк на случай недоступности основной модели. Бесплатная, но
# квотуrolling-окна тратит так же — экономии тут нет, а вот отказ
# основной модели не должен означать отказ фичи.
FALLBACK_MODEL = 'hy4-flash-free'

# Таймаут на запрос. 60 с — с запасом на «модель думает», но не
# настолько долго, чтобы пользователь видел вечное «загрузка».
REQUEST_TIMEOUT = 60
# Число попыток: первая + два повтора.
MAX_ATTEMPTS = 3
# Пауза между попытками растёт (1 с, 2 с) — при 5xx провайдер может
# быть временно перегружен.
RETRY_BACKOFF_SEC = 1.0


class LLMError(Exception):
    """Ошибка LLM. `retryable` различает «повтор поможет» и нет."""

    def __init__(self, message, status_code=None, error_type=None,
                 retryable=False):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        self.retryable = retryable


class LLMResult:
    """Результат вызова LLM.

    `ok=False` — провайдер недоступен, но это НЕ исключение: вызывающий
    должен иметь возможность отдать fallback, а не упасть.
    """

    def __init__(self, ok, content='', model=None, prompt_tokens=0,
                 completion_tokens=0, reasoning_tokens=0, latency_ms=0,
                 error=None, raw=None, finish_reason=''):
        self.ok = ok
        self.content = content
        self.model = model
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens
        self.reasoning_tokens = reasoning_tokens
        self.latency_ms = latency_ms
        self.error = error
        self.raw = raw
        # 'stop' — ответ получен полностью; 'length' — оборвался по
        # лимиту токенов. Различие важно: при 'length' лечится
        # увеличением max_tokens, а не повтором.
        self.finish_reason = finish_reason

    @property
    def total_tokens(self):
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self):
        return {
            'ok': self.ok,
            'model': self.model,
            'prompt_tokens': self.prompt_tokens,
            'completion_tokens': self.completion_tokens,
            'reasoning_tokens': self.reasoning_tokens,
            'total_tokens': self.total_tokens,
            'latency_ms': self.latency_ms,
            'finish_reason': self.finish_reason,
            'error': self.error.to_dict() if self.error else None,
        }


class LLMService:
    """Обёртка над OpenCode Go."""

    def __init__(self, api_key=None, base_url=None, model=None,
                 fallback_model=None, session=None, timeout=REQUEST_TIMEOUT,
                 user_agent=None):
        self.api_key = api_key or os.environ.get('OPENCODE_GO_API_KEY', '')
        self.base_url = (base_url
                         or os.environ.get('OPENCODE_GO_API_KEY_BASE_URL')
                         or DEFAULT_BASE_URL).rstrip('/')
        self.model = model or os.environ.get('LLM_MODEL', DEFAULT_MODEL)
        # ВАЖНО: None и '' — РАЗНЫЕ значения. None = «не передан, берём
        # из окружения»; '' = «фолбэк явно отключён». Если бы тут стояло
        # `fallback_model or os.environ.get(...)`, то пустая строка
        # (falsy) подставляла бы значение из окружения, и фолбэк
        # включался бы там, где его отключили.
        if fallback_model is None:
            fallback_model = os.environ.get('LLM_FALLBACK_MODEL', FALLBACK_MODEL)
        self.fallback_model = fallback_model
        self.timeout = timeout
        self.session = session or requests.Session()
        # Свой User-Agent: со штатным Cloudflare отдаёт 403 (1010).
        self.user_agent = user_agent or 'dwar-rater/ai-advisor'

    @property
    def is_configured(self):
        """Есть ли ключ. Без ключа вызов падает как «провайдер недоступен»."""
        return bool(self.api_key)

    def _headers(self):
        return {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json',
            # Обязателен: без него 400 MissingSessionID.
            'x-opencode-session': str(uuid.uuid4()),
            'User-Agent': self.user_agent,
            'Accept': 'application/json',
        }

    def _payload(self, prompt, model, system_prompt=None, temperature=0.3,
                 max_tokens=4000, reasoning_effort='low', json_mode=False,
                 messages=None):
        """Собирает тело запроса.

        `reasoning_effort` по умолчанию 'low' — см. разбор в шапке модуля.
        """
        if messages is not None:
            msgs = messages
        else:
            msgs = []
            if system_prompt:
                msgs.append({'role': 'system', 'content': system_prompt})
            msgs.append({'role': 'user', 'content': prompt})

        payload = {
            'model': model,
            'messages': msgs,
            'temperature': temperature,
            'max_tokens': max_tokens,
        }
        if reasoning_effort:
            payload['reasoning_effort'] = reasoning_effort
        if json_mode:
            # Проверено живыми вызовами: JSON приходит валидным на всех
            # рабочих моделях.
            payload['response_format'] = {'type': 'json_object'}
        return payload

    def _parse_response(self, data):
        """Достаёт текст и счётчики токенов из ответа.

        Возвращает (content, prompt_tokens, completion_tokens, reasoning,
        finish_reason). `finish_reason` нужен для различения двух разных
        сбоев: 'length' — ответ ОБОРВАЛСЯ по лимиту токенов (увеличить
        max_tokens), иначе — модель вернула не-JSON.
        """
        try:
            choice = data['choices'][0]
            message = choice.get('message') or {}
            content = message.get('content') or ''
            finish_reason = choice.get('finish_reason') or ''
        except (KeyError, IndexError, TypeError):
            raise LLMError('Неожиданный формат ответа LLM',
                           retryable=False)

        usage = data.get('usage') or {}
        # reasoning_tokens лежит в completion_tokens_details, но в разных
        # ответах приходит по-разному — берём отовсюду, где есть.
        details = usage.get('completion_tokens_details') or {}
        reasoning = (details.get('reasoning_tokens')
                     or usage.get('reasoning_tokens')
                     or 0)

        return (content,
                int(usage.get('prompt_tokens') or 0),
                int(usage.get('completion_tokens') or 0),
                int(reasoning or 0),
                finish_reason)

    def _error_from_response(self, status_code, body):
        """Разбирает тело ошибки в LLMError с корректным `retryable`."""
        error_type = None
        message = ''
        try:
            payload = body.json() if hasattr(body, 'json') else {}
            err = payload.get('error') or {}
            error_type = err.get('type')
            message = err.get('message') or payload.get('message') or ''
        except Exception:
            message = (body.text or '')[:300] if hasattr(body, 'text') else ''

        # 5xx и 429 — временная беда, повтор может помочь. Остальное — нет.
        retryable = status_code >= 500 or status_code == 429
        return LLMError(
            message or f'HTTP {status_code}',
            status_code=status_code,
            error_type=error_type,
            retryable=retryable,
        )

    def call(self, prompt, system_prompt=None, model=None, temperature=0.3,
             max_tokens=4000, reasoning_effort='low', json_mode=False,
             messages=None):
        """Вызывает LLM. Возвращает LLMResult (никогда не бросает).

        При недоступности основной модели — одна попытка фолбэк-модели.
        Если и она недоступна — `ok=False`, вызывающий решает, что делать
        (план §8: отдать RAG-контекст без LLM).
        """
        target_model = model or self.model
        result = self._call_with_retries(
            target_model, prompt, system_prompt, temperature, max_tokens,
            reasoning_effort, json_mode, messages)

        # Фолбэк — только на недоступность основной модели (5xx/таймаут),
        # но НЕ на 4xx: неизвестная модель или отказ по региону фолбэком
        # не лечатся, а квоту сожжём впустую.
        if not result.ok and result.error and result.error.retryable:
            if self.fallback_model and self.fallback_model != target_model:
                logger.warning(
                    'LLM: основная модель %s недоступна (%s) — пробуем фолбэк %s',
                    target_model, result.error.message, self.fallback_model)
                fallback = self._call_with_retries(
                    self.fallback_model, prompt, system_prompt, temperature,
                    max_tokens, reasoning_effort, json_mode, messages)
                if fallback.ok:
                    fallback.error = result.error  # не теряем причину основной
                    return fallback
                return fallback

        return result

    def _call_with_retries(self, model, prompt, system_prompt, temperature,
                            max_tokens, reasoning_effort, json_mode, messages):
        """Один вызов с повторами по retryable-ошибкам."""
        if not self.api_key:
            # Без ключа повтор бессмысленен — это не временная ошибка.
            return LLMResult(
                ok=False,
                error=LLMError(
                    'OPENCODE_GO_API_KEY не задан',
                    status_code=401,
                    error_type='authentication_error',
                    retryable=False,
                ),
            )

        payload = self._payload(
            prompt, model, system_prompt, temperature, max_tokens,
            reasoning_effort, json_mode, messages)

        last_error = None
        started = time.time()
        for attempt in range(1, MAX_ATTEMPTS + 1):
            started = time.time()
            try:
                response = self.session.post(
                    f'{self.base_url}/chat/completions',
                    headers=self._headers(),
                    json=payload,
                    timeout=self.timeout,
                )
            except requests.Timeout:
                last_error = LLMError(
                    f'Таймаут {self.timeout} с',
                    error_type='timeout', retryable=True)
                logger.warning('LLM: таймаут (попытка %d/%d)',
                               attempt, MAX_ATTEMPTS)
            except requests.RequestException as exc:
                last_error = LLMError(
                    f'Сетевая ошибка: {exc}',
                    error_type='network_error', retryable=True)
                logger.warning('LLM: сетевая ошибка (попытка %d/%d): %s',
                               attempt, MAX_ATTEMPTS, exc)
            else:
                if response.status_code == 200:
                    try:
                        data = response.json()
                    except ValueError as exc:
                        last_error = LLMError(
                            f'Ответ не разобран как JSON: {exc}',
                            error_type='invalid_response', retryable=True)
                    else:
                        (content, prompt_tokens, completion_tokens,
                         reasoning, finish_reason) = self._parse_response(data)
                        return LLMResult(
                            ok=True,
                            content=content,
                            model=model,
                            prompt_tokens=prompt_tokens,
                            completion_tokens=completion_tokens,
                            reasoning_tokens=reasoning,
                            latency_ms=int((time.time() - started) * 1000),
                            raw=data,
                            finish_reason=finish_reason,
                        )
                else:
                    last_error = self._error_from_response(
                        response.status_code, response)
                    logger.warning(
                        'LLM: HTTP %d (%s) — попытка %d/%d',
                        response.status_code, last_error.error_type,
                        attempt, MAX_ATTEMPTS)
                    if not last_error.retryable:
                        break

            if attempt < MAX_ATTEMPTS:
                time.sleep(RETRY_BACKOFF_SEC * attempt)

        return LLMResult(
            ok=False,
            error=last_error or LLMError('Неизвестная ошибка LLM'),
            latency_ms=int((time.time() - started) * 1000),
        )

    def call_json(self, prompt, system_prompt=None, model=None,
                  temperature=0.3, max_tokens=4000, reasoning_effort='low'):
        """Вызов с ожиданием JSON-объекта.

        Возвращает (LLMResult, parsed_dict_or_None). Разбор невалидного
        JSON НЕ является ошибкой LLM: модель могла вернуть текст с
        обёрткой — тогда parsed=None, а вызывающий решит, что делать.
        """
        result = self.call(
            prompt, system_prompt=system_prompt, model=model,
            temperature=temperature, max_tokens=max_tokens,
            reasoning_effort=reasoning_effort, json_mode=True)

        if not result.ok:
            return result, None

        parsed = self.parse_json(result.content)
        if parsed is None:
            result.ok = False
            if result.finish_reason == 'length':
                # Ответ оборвался по лимиту токенов — лечится увеличением
                # max_tokens, повтор не поможет.
                result.error = LLMError(
                    'Ответ модели оборвался по лимиту токенов '
                    f'(finish_reason=length, completion_tokens='
                    f'{result.completion_tokens})',
                    error_type='truncated', retryable=False)
            else:
                result.error = LLMError(
                    'Модель вернула невалидный JSON',
                    error_type='invalid_json', retryable=False)
        return result, parsed

    @staticmethod
    def parse_json(text):
        """Достаёт JSON-объект из ответа модели.

        Модель может обернуть JSON в ```json ... ``` — это нормальная
        практика, хотя при `response_format: json_object` обычно не
        происходит. Поэтому сначала пробуем чистый разбор, потом — с
        обёрткой.
        """
        if not text:
            return None
        candidate = text.strip()
        try:
            return json.loads(candidate)
        except (ValueError, TypeError):
            pass

        # Обёртка ```json ... ```
        if '```' in candidate:
            start = candidate.find('```')
            rest = candidate[start + 3:]
            if rest.lower().startswith('json'):
                rest = rest[4:]
            end = rest.find('```')
            if end != -1:
                rest = rest[:end]
            try:
                return json.loads(rest.strip())
            except (ValueError, TypeError):
                pass

        # Объект, вписанный в текст: первый { ... последний }
        first = candidate.find('{')
        last = candidate.rfind('}')
        if first != -1 and last > first:
            try:
                return json.loads(candidate[first:last + 1])
            except (ValueError, TypeError):
                pass
        return None


_service = None


def get_llm_service():
    """Возвращает общий экземпляр LLMService (ленивая инициализация)."""
    global _service
    if _service is None:
        _service = LLMService()
    return _service
