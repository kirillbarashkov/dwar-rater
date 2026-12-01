"""Smoke-проверка админ-эндпоинтов квот на ЖИВОМ стенде.

Проверяет реальный путь по HTTP: логин → чтение лимитов → установка →
сводка расхода → журнал → лимит сессий → RBAC → уборка.

Юнит-тесты доказывают форму ответа; этот скрипт доказывает, что эндпоинты
живут в приложении и права работают.

Запуск (из корня репозитория dwar-rater):

    # без интерактива: токен создаётся в БД и передаётся аргументом
    TOKEN=$(scripts/dev-smoke-token.sh create smoke-quota 1 | sed -n 's/.*Bearer //p' | cut -d' ' -f1)
    python scripts/smoke_quota.py --token "$TOKEN"

    # с проверкой самого логина: пароль спрашивается с терминала
    python scripts/smoke_quota.py --user admin

    # адрес по умолчанию — локальный dev-стенд
    python scripts/smoke_quota.py --url http://127.0.0.1:5000 --user admin

## Про учётные данные

Скрипт намеренно не читает переменные окружения и не разбирает `.env`:
пароль либо спрашивается через `getpass` (в argv и в истории команд его нет),
либо не нужен вовсе — приходит готовый токен.

http-схема принимается только для локального стенда (127.0.0.1, localhost,
::1); для любого другого адреса нужна https. Раньше проверки не было, и
`--url` с чужим адресом отправил бы пароль открытым текстом.
"""

import argparse
import getpass
import json
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse

DEFAULT_URL = 'http://127.0.0.1:5000'
FEATURE = 'ai_advisor'

#: Хосты, для которых открытый http допустим: учётные данные не покидают машину.
LOCAL_HOSTS = {'127.0.0.1', 'localhost', '::1'}

_failures = []


def _check(name, condition, detail=''):
    status = 'OK  ' if condition else 'FAIL'
    print(f'[{status}] {name}' + (f' — {detail}' if detail else ''))
    if not condition:
        _failures.append(name)
    return condition


def _require_safe_transport(base):
    """Пароль админа не должен уйти открытым текстом на чужой хост."""
    parsed = urlparse(base)
    if parsed.scheme == 'https':
        return
    if parsed.scheme == 'http' and parsed.hostname in LOCAL_HOSTS:
        return
    raise SystemExit(
        f'Отказ: {base} — пароль админа пошёл бы открытым текстом. '
        'Укажите https:// или локальный стенд (127.0.0.1, localhost).')


def _request(method, url, token=None, body=None):
    data = None
    headers = {'Content-Type': 'application/json'}
    if body is not None:
        data = json.dumps(body).encode('utf-8')
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode('utf-8')
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as err:
        raw = err.read().decode('utf-8')
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, raw


def _login(base, user):
    """Логин админом: пароль спрашивается с терминала и в argv не попадает."""
    password = getpass.getpass(f'Пароль {user}: ')
    status, data = _request('POST', f'{base}/api/auth/login',
                            body={'username': user, 'password': password})
    if not _check('логин админа', status == 200 and isinstance(data, dict)
                  and 'token' in data, f'HTTP {status}'):
        return None
    return data['token']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', default=DEFAULT_URL)
    parser.add_argument('--token', help='готовый Bearer-токен (без логина)')
    parser.add_argument('--user', help='логин админа; пароль спросит с терминала')
    args = parser.parse_args()
    base = args.url.rstrip('/')

    _require_safe_transport(base)

    if args.token:
        token = args.token
    elif args.user:
        token = _login(base, args.user)
        if token is None:
            return 1
    else:
        print('Нужен --token (готовый токен) или --user (логин админа).\n'
              'Токен для dev-стенда: scripts/dev-smoke-token.sh create')
        return 2

    # 2. Список лимитов
    status, data = _request('GET', f'{base}/api/admin/quotas', token=token)
    _check('GET /api/admin/quotas', status == 200, f'HTTP {status}')
    if status == 200:
        features = [f['name'] for f in data.get('features', [])]
        _check('фича ai_advisor доступна для настройки',
               FEATURE in features, str(features))
        _check('ответ содержит effective (действующий лимит)',
               'effective' in data)

    # 3. Установка лимита
    status, data = _request('PUT', f'{base}/api/admin/quotas', token=token,
                             body={
                                 'feature': FEATURE,
                                 'limit_value': 3,
                                 'window_seconds': 3600,
                                 'description': 'смоук: 3 запроса в час',
                             })
    _check('PUT /api/admin/quotas', status == 200, f'HTTP {status}')
    quota_id = data.get('quota', {}).get('id') if status == 200 else None

    # 4. Проверка, что лимит виден в списке
    status, data = _request('GET', f'{base}/api/admin/quotas', token=token)
    if status == 200:
        found = [q for q in data.get('quotas', [])
                 if q['feature'] == FEATURE and q['limit_value'] == 3]
        _check('лимит сохранён и виден', bool(found))

    # 5. Сводка расхода
    status, data = _request('GET', f'{base}/api/admin/usage', token=token)
    _check('GET /api/admin/usage', status == 200, f'HTTP {status}')
    if status == 200:
        _check('сводка содержит totals', 'totals' in data)

    # 6. Журнал событий
    status, data = _request('GET', f'{base}/api/admin/usage/events',
                             token=token)
    _check('GET /api/admin/usage/events', status == 200, f'HTTP {status}')

    # 7. Лимит сессий
    status, data = _request('GET', f'{base}/api/admin/sessions/quota',
                             token=token)
    _check('GET /api/admin/sessions/quota', status == 200, f'HTTP {status}')

    # 8. RBAC: без токена — 401
    status, _ = _request('GET', f'{base}/api/admin/quotas')
    _check('без токена — 401', status == 401, f'HTTP {status}')

    # 9. Уборка: снять лимит
    if quota_id:
        status, _ = _request('DELETE', f'{base}/api/admin/quotas/{quota_id}',
                             token=token)
        _check('DELETE /api/admin/quotas/{id}', status == 200,
               f'HTTP {status}')

    print()
    if _failures:
        print(f'ПРОВАЛЕНО: {len(_failures)} — {", ".join(_failures)}')
        return 1
    print('Все проверки пройдены')
    return 0


if __name__ == '__main__':
    sys.exit(main())
