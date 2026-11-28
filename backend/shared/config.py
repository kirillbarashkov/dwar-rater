import os

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-secret-key-change-me')
    
    _default_db_path = os.path.join(BASE_DIR, 'backend', 'instance', 'dwar_rater.db')
    _db_url = _default_db_path.replace('\\', '/')
    DATABASE_URL = os.environ.get('DATABASE_URL', f'sqlite:///{_db_url}')
    SQLALCHEMY_DATABASE_URI = DATABASE_URL
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    RATE_LIMIT_MAX = int(os.environ.get('RATE_LIMIT_MAX', '30'))
    RATE_LIMIT_WINDOW = int(os.environ.get('RATE_LIMIT_WINDOW', '60'))

    APP_HTTP_PORT = int(os.environ.get('APP_HTTP_PORT', '5000'))

    AUTH_ENABLED = os.environ.get('AUTH_ENABLED', 'true').lower() == 'true'
    ADMIN_USER = os.environ.get('ADMIN_USER', 'admin')
    # A22: дефолт 'admin' оставлен только для локальной разработки. Любое
    # дефолтное значение ловится enforce_secrets() при старте, а в проде
    # (STRICT_SECRETS=true) делает старт фатальным.
    ADMIN_PASS = os.environ.get('ADMIN_PASS', 'admin')

    # A22: включается в проде. Отдельный флаг, а не «определить прод по
    # признакам», — чтобы поведение менялось настройкой, а не эвристикой.
    STRICT_SECRETS = os.environ.get('STRICT_SECRETS', 'false').lower() == 'true'

    # A6: в проде падение миграции обязано быть фатальным. Иначе схема
    # создаётся через create_all() по моделям — без данных, без истории
    # миграций и без добавления столбцов в существующие таблицы, что даёт
    # UndefinedColumn уже во время работы. По умолчанию выключено, чтобы
    # локальная разработка на SQLite не падала на первом же расхождении.
    STRICT_MIGRATIONS = os.environ.get('STRICT_MIGRATIONS', 'false').lower() == 'true'

    _cors_origins = os.environ.get('CORS_ORIGINS', 'http://localhost:5173,http://127.0.0.1:5173')
    CORS_ORIGINS = [origin.strip() for origin in _cors_origins.split(',') if origin.strip()]

    # === Improvement Track v2 (gap-close) ===
    # Weighted power model: impact = Σ(Δ · weight). Tuning is deferred (see
    # development-roadmap/improvement-track-v2-plan.md §11 — admin UI later).
    POWER_WEIGHTS = {
        'main_stats': {'Живучесть': 1.0, 'Сила': 2.0, 'Ловкость': 1.5,
                       'Интуиция': 1.5, 'Защита': 1.2},
        'combat_stats': {'Инициатива': 1.8, 'Стойкость': 1.3},
        'magic_stats': {'Воля': 1.0, 'Интеллект': 1.2, 'Концентрация': 1.1,
                        'Мудрость': 1.0, 'Подавление': 1.0},
        'hp': 1.5,
    }
    EFFORT_RANK = {'low': 1, 'medium': 2, 'high': 3}

    # === RAG (AI Advisor) ===
    EMBEDDING_MODEL = os.environ.get('EMBEDDING_MODEL', 'BAAI/bge-m3')
    # bge-m3 → 1024 измерения. Менять при смене модели эмбеддингов;
    # значение зашито в миграции 019 (vector(1024)) и в rag_document.EMBEDDING_DIM.
    EMBEDDING_DIM = 1024
    RAG_ENABLED = os.environ.get('RAG_ENABLED', 'true').lower() == 'true'
    # Фоновая авто-ингестия при сохранении снапшота/трека/навыка.
    # Отдельный флаг от RAG_ENABLED: хук поднимает фоновый поток, который
    # грузит bge-m3 (2.3 ГБ на диске, ~1.9 ГБ RAM). На проде с 2.7 ГБ
    # свободной памяти это не должно включаться неявно — индексация идёт
    # явно через `python -m cli rag backfill`.
    RAG_INGESTION_ENABLED = os.environ.get('RAG_INGESTION_ENABLED', 'false').lower() == 'true'
    # Advisory-lock на коллекцию: gunicorn работает с `--workers 2`, без лока
    # оба воркера эмбеддят один и тот же снапшот (дублей не будет — upsert
    # идемпотентен, — но CPU сгорит вдвое впустую).
    RAG_INGESTION_LOCK = os.environ.get('RAG_INGESTION_LOCK', 'true').lower() == 'true'
    RAG_TOP_K = int(os.environ.get('RAG_TOP_K', '20'))
    RAG_TOP_N = int(os.environ.get('RAG_TOP_N', '5'))
    # Порог допуска по векторному score — ИЗМЕРЕН на живом индексе
    # (scripts/probe_gate.py): ниже 0.54 мусорные запросы («космический
    # корабль», «рецепт торта») проходят наравне с релевантными, выше —
    # отсекаются. Значение 0.3 из плана v1.3 не разделяло ничего:
    # векторные score лежат в диапазоне 0.45–0.68 (средняя попарная
    # похожесть чанков корпуса — 0.594).
    #
    # Работает в паре с текстовым поиском: документ проходит, если найден
    # текстом (любой ts_rank > 0) ИЛИ вектор >= этого порога.
    RAG_MIN_SCORE = float(os.environ.get('RAG_MIN_SCORE', '0.54'))

    # Reranker вынесен в Фазу 9 и по умолчанию выключен: прод — 4 ГБ RAM,
    # а bge-reranker-v2-m3 добавляет ~500 МБ постоянного residency.
    RERANKER_ENABLED = os.environ.get('RERANKER_ENABLED', 'false').lower() == 'true'
    RERANKER_MODEL = os.environ.get('RERANKER_MODEL', 'BAAI/bge-reranker-v2-m3')

    # On-demand загрузка модели: на проде постоянный bge-m3 (~1.9 ГБ RAM)
    # не помещается в бюджет вместе с остальным стендом.
    #   'ondemand' — грузим при первом запросе, выгружаем по таймауту
    #   'eager'    — держим в RAM постоянно (удобно для dev)
    EMBEDDING_LOAD_MODE = os.environ.get('EMBEDDING_LOAD_MODE', 'ondemand')
    EMBEDDING_UNLOAD_AFTER_SEC = int(os.environ.get('EMBEDDING_UNLOAD_AFTER_SEC', '600'))
    EMBEDDING_MODEL_CACHE_DIR = os.environ.get('EMBEDDING_MODEL_CACHE_DIR', '/app/.models')

    # === DwarCrawler (Фаза 3) ===
    # Выключен по умолчанию: crawler ходит на dwar.ru.
    DWAR_CRAWLER_ENABLED = os.environ.get('DWAR_CRAWLER_ENABLED', 'false').lower() == 'true'
    DWAR_CRAWLER_RATE_LIMIT_SEC = float(os.environ.get('DWAR_CRAWLER_RATE_LIMIT_SEC', '1.0'))
    DWAR_CRAWLER_MAX_DEPTH = int(os.environ.get('DWAR_CRAWLER_MAX_DEPTH', '50'))
    # Стоп по длинному пробелу пустых id.
    #
    # ИЗМЕРЕНО на живом каталоге (scripts/spike_dwar_gaps.py): в окне
    # 49000–49500 встретился пробел 303 id подряд, причём предметы были
    # и до, и после него. Порог меньше 303 обрывал бы обход внутри
    # живых данных, поэтому 400.
    #
    # Имя `..._404_STOP` — историческое: dwar.ru НИКОГДА не отдаёт 404 на
    # несуществующий предмет, вместо этого приходит HTTP 200 с текстом
    # «Артефакт не найден!». Реальный стоп-сигнал — длина пробела.
    DWAR_CRAWLER_CONSECUTIVE_404_TO_STOP = int(os.environ.get('DWAR_CRAWLER_404_STOP', '400'))
    DWAR_CRAWLER_BASE_URL = os.environ.get('DWAR_CRAWLER_BASE_URL', 'https://w1.dwar.ru')

    # === Skills (Фаза 7) ===
    SKILLS_ENABLED = os.environ.get('SKILLS_ENABLED', 'true').lower() == 'true'
    SKILL_PUBLIC_REQUIRES_APPROVAL = os.environ.get('SKILL_PUBLIC_APPROVAL', 'true').lower() == 'true'

    # === LLM (Фаза 4) ===
    # Провайдер — OpenCode Go (действующая подписка), OpenAI-совместимый
    # API. Разбор с живыми замерами: backend/docs/LLM_PROVIDER_ANALYSIS.md.
    #
    # ВАЖНО: два требования неочевидны и ломают запрос без ошибки в коде:
    #   * заголовок `x-opencode-session` — без него 400 MissingSessionID;
    #   * свой User-Agent — со штатным Cloudflare отдаёт 403 (1010).
    # Оба обеспечиваются внутри LLMService, здесь — только адрес и ключ.
    LLM_BASE_URL = os.environ.get(
        'LLM_BASE_URL', 'https://opencode.ai/inference/go/openai/v1')
    LLM_MODEL = os.environ.get('LLM_MODEL', 'deepseek-v4.1-flash')
    # Фолбэк на случай недоступности основной модели. Бесплатная, но
    # rolling-окно квоты тратит так же — экономии тут нет, зато отказ
    # основной модели не означает отказ фичи.
    LLM_FALLBACK_MODEL = os.environ.get('LLM_FALLBACK_MODEL', 'hy4-flash-free')
    LLM_TIMEOUT = int(os.environ.get('LLM_TIMEOUT', '60'))
    LLM_MAX_TOKENS = int(os.environ.get('LLM_MAX_TOKENS', '4000'))
    LLM_TEMPERATURE = float(os.environ.get('LLM_TEMPERATURE', '0.3'))
    # reasoning_effort — главный рычаг расхода токенов. Без него модель
    # «думает» в 20 раз дольше, чем отвечает (замер: 5 595 reasoning
    # токенов на 104 полезных). 'low' → 1 216 выходных токенов вместо
    # 5 896 при 'max' при том же качестве.
    LLM_REASONING_EFFORT = os.environ.get('LLM_REASONING_EFFORT', 'low')
    # Ключ в переменной окружения, не в коде. Пусто → фича деградирует
    # до RAG-контекста без LLM (план §8).
    LLM_API_KEY = os.environ.get('OPENCODE_GO_API_KEY', '')

    # === Квоты фич (Фаза 4) ===
    # Лимит по умолчанию для фичи советника: 2 попытки за сутки на
    # пользователя. Ноль или отсутствие строки в feature_quota означает
    # «без ограничений» — поэтому дефолт задан здесь, а не «в коде
    # проверки лимита».
    #
    # Админ может переопределить дефолт для конкретного пользователя
    # (строка с user_id) или для всей фичи (строка с user_id = NULL).
    AI_ADVISOR_QUOTA_LIMIT = int(os.environ.get('AI_ADVISOR_QUOTA_LIMIT', '2'))
    AI_ADVISOR_QUOTA_WINDOW = int(os.environ.get('AI_ADVISOR_QUOTA_WINDOW', '86400'))
    # Фича выключается одним флагом — на случай инцидента с провайдером
    # или разгрузки прод-стела.
    AI_ADVISOR_ENABLED = os.environ.get('AI_ADVISOR_ENABLED', 'true').lower() == 'true'

    # === Сессии (Фаза 4) ===
    # Сколько одновременных сессий может держать пользователь.
    #
    # ИСТОРИЯ: раньше логин удалял ВСЕ сессии пользователя, то есть
    # одновременная сессия могла быть только одна — вход с другого
    # устройства выбивал первый. Теперь поведение настраивается:
    # 1 — как было, N — несколько устройств одновременно.
    #
    # Старые (просроченные) сессии в счёт не идут: иначе «лимит» завис
    # бы от количества historical записей.
    MAX_SESSIONS_PER_USER = int(os.environ.get('MAX_SESSIONS_PER_USER', '1'))
    # TTL сессии по ролям (часы) — см. SESSION_TTL в features/auth.
    SESSION_TTL_HOURS = int(os.environ.get('SESSION_TTL_HOURS', '24'))


# A22: известные дефолтные значения — секреты, которые нельзя пускать в прод.
INSECURE_SECRETS = {
    'SECRET_KEY': {
        'dev-secret-key-change-me',
        'change-me-in-production',
        'pre-start-key',
        'secret',
    },
    'ADMIN_PASS': {
        'admin',
        'change-me-in-production',
        'pre-start-key',
        'password',
    },
}


def inspect_secrets(secret_key, admin_pass):
    """Вернуть список проблем с секретами. Пустой список — всё в порядке.

    Проверяются только «известные плохие» значения и пустота: надёжность
    произвольного пароля здесь не оценивается (это не эвристика про энтропию,
    а детектор дефолтов, которые лежат в репозитории открытым текстом).
    """
    problems = []
    for name, value in (('SECRET_KEY', secret_key), ('ADMIN_PASS', admin_pass)):
        text = '' if value is None else str(value).strip()
        if not text:
            problems.append(f'{name} не задан')
        elif text in INSECURE_SECRETS[name]:
            problems.append(f'{name} имеет дефолтное значение из репозитория')
    return problems


def enforce_secrets(strict, logger=None, secret_key=None, admin_pass=None):
    """A22: не пропускать дефолтные секреты молча.

    strict=True — старт падает (прод). strict=False — громкий CRITICAL в лог,
    чтобы проблема была видна, но локальная разработка не умирала.

    Возвращает список найденных проблем (пустой — секреты в порядке).
    """
    problems = inspect_secrets(
        Config.SECRET_KEY if secret_key is None else secret_key,
        Config.ADMIN_PASS if admin_pass is None else admin_pass,
    )
    if not problems:
        return []

    message = 'Небезопасные секреты: ' + '; '.join(problems)
    hint = ('Задайте SECRET_KEY и ADMIN_PASS в .env (см. .env.example.prod) '
            'или отключите STRICT_SECRETS для локальной разработки.')
    if strict:
        raise RuntimeError(f'{message}. {hint}')
    if logger is not None:
        logger.critical('%s. %s', message, hint)
    return problems
