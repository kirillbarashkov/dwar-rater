"""Смоук эндпоинтов квот на живом стенде.

Проверяет реальный путь: логин → установка лимита → чтение → расход.
Работает против поднятого dev-Docker (backend на 127.0.0.1:5000).

Запуск:
    python scripts/smoke_quota.py
    python scripts/smoke_quota.py --url http://127.0.0.1:5000

Нужен админ. Логин/пароль берутся из окружения (ADMIN_USER/ADMIN_PASS),
иначе из .env в корне репозитория.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_URL = 'http://127.0.0.1:5000'
FEATURE = 'ai_advisor'

_failures = []


def _check(name, condition, detail=''):
    status = 'OK  ' if condition else 'FAIL'
    print(f'[{status}] {name}' + (f' — {detail}' if detail else ''))
    if not condition:
        _failures.append(name)
    return condition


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


def _load_credentials():
    """Берёт ADMIN_USER/ADMIN_PASS из окружения, иначе из .env."""
    user = os.environ.get('ADMIN_USER')
    password = os.environ.get('ADMIN_PASS')
    if user and password:
        return user, password

    env_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env')
    if not os.path.exists(env_path):
        return None, None

    found = {}
    with open(env_path, encoding='utf-8') as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            found[key.strip()] = value.strip()
    return found.get('ADMIN_USER'), found.get('ADMIN_PASS')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--url', default=DEFAULT_URL)
    args = parser.parse_args()
    base = args.url.rstrip('/')

    admin_user, admin_pass = _load_credentials()
    if not admin_user or not admin_pass:
        print('Не найдены ADMIN_USER/ADMIN_PASS (окружение или .env)')
        return 2

    # 1. Логин
    status, data = _request('POST', f'{base}/api/auth/login',
                            body={'username': admin_user, 'password': admin_pass})
    if not _check('логин админа', status == 200 and isinstance(data, dict)
                  and 'token' in data, f'HTTP {status}'):
        return 1
    token = data['token']

    # 2. Список лимитов
    status, data = _request('GET', f'{base}/api/admin/quotas', token=token)
    _check('GET /api/admin/quotas', status == 200, f'HTTP {status}')
    if status == 200:
        features = [f['name'] for f in data.get('features', [])]
        _check('фича ai_advisor доступна для настройки',
               FEATURE in features, str(features))

    # 3. Установка лимита
    status, data = _request('PUT', f'{base}/api/admin/quotas', token=token, body={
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
    status, data = _request('GET', f'{base}/api/admin/usage/events', token=token)
    _check('GET /api/admin/usage/events', status == 200, f'HTTP {status}')

    # 7. Лимит сессий
    status, data = _request('GET', f'{base}/api/admin/sessions/quota', token=token)
    _check('GET /api/admin/sessions/quota', status == 200, f'HTTP {status}')

    # 8. RBAC: без токена — 401
    status, _ = _request('GET', f'{base}/api/admin/quotas')
    _check('без токена — 401', status == 401, f'HTTP {status}')

    # 9. Уборка: снять лимит
    if quota_id:
        status, _ = _request('DELETE', f'{base}/api/admin/quotas/{quota_id}',
                              token=token)
        _check('DELETE /api/admin/quotas/{id}', status == 200, f'HTTP {status}')

    print()
    if _failures:
        print(f'ПРОВАЛЕНО: {len(_failures)} — {", ".join(_failures)}')
        return 1
    print('Все проверки пройдены')
    return 0


if __name__ == '__main__':
    sys.exit(main())
