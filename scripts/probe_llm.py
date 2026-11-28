"""Живая проверка LLM-сервиса: один настоящий вызов OpenCode Go.

Проверяет то, что не проверяется юнит-тестами: заголовки
(`x-opencode-session`, свой User-Agent), живой ответ модели и разбор
JSON. Ключ берётся из окружения — в репозитории его нет и быть не
должно.

Запуск (ключ в переменной окружения):
    OPENCODE_GO_API_KEY=... python scripts/probe_llm.py

Либо ключ подхватится из $LOCALAPPDATA/hermes/.env — переменная
OPENCODE_GO_API_KEY оттуда. Значение ключа НЕ печатается.
"""

import os
import sys

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'backend'))

from shared.services.llm_service import LLMService
from shared.services.prompt_builder import PromptBuilder


def _load_key():
    key = os.environ.get('OPENCODE_GO_API_KEY')
    if key:
        return key, 'окружение'

    hermes_env = os.path.join(
        os.environ.get('LOCALAPPDATA', ''), 'hermes', '.env')
    if os.path.exists(hermes_env):
        with open(hermes_env, encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if line.startswith('OPENCODE_GO_API_KEY='):
                    return line.partition('=')[2].strip().strip('"'), hermes_env
    return None, None


def main():
    key, source = _load_key()
    if not key:
        print('OPENCODE_GO_API_KEY не найден (окружение или hermes/.env)')
        return 2
    print(f'Ключ взят из: {source} (значение не выводится)')

    service = LLMService(api_key=key)
    print(f'Модель: {service.model}, фолбэк: {service.fallback_model}')

    # Промт собирается настоящим PromptBuilder — так проверяется, что
    # его вывод принимается моделью, а не только что LLM отвечает.
    builder = PromptBuilder()
    prompt = builder.build(
        user_snapshot={
            'level': 42,
            'main_stats': {'Живучесть': '1200', 'Сила': '310'},
            'equipment': [{'slot_type': 'Кираса',
                           'title': 'Нагрудник «Зимний гром»',
                           'quality': 'Фиолетовый'}],
        },
        task_prompt='Назови главный слот для улучшения и объясни почему.',
    )
    print(f'Промт: {len(prompt)} символов')

    result, parsed = service.call_json(prompt)

    if not result.ok:
        print(f'LLM недоступен: {result.error.message} '
              f'(status={result.error.status_code}, '
              f'type={result.error.error_type})')
        # Модель могла ответить, но вернуть не-JSON: показываем ответ —
        # по нему видно, что именно не так (обёртка, Markdown, текст).
        if result.content:
            print('--- ответ модели (первые 900 символов) ---')
            print(result.content[:900])
        return 1

    print(f'OK: модель {result.model}, {result.latency_ms} мс, '
          f'токенов {result.prompt_tokens}+{result.completion_tokens} '
          f'(reasoning {result.reasoning_tokens})')

    if parsed is None:
        print('Ответ не разобран как JSON:')
        print(result.content[:500])
        return 1

    scenarios = parsed.get('scenarios') or []
    print(f'JSON разобран, сценариев: {len(scenarios)}')
    for item in scenarios[:3]:
        print(f'  - {item.get("title", "?")} '
              f'(шагов: {len(item.get("steps") or [])})')

    if not scenarios:
        print('Модель вернула пустой список сценариев — формат соблюдён, '
              'но содержания нет')
    return 0


if __name__ == '__main__':
    sys.exit(main())
