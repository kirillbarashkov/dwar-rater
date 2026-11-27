# LLM для AI-советника: разбор по OpenCode Go

Документ отвечает на вопрос, заложенный в Фазы 4–5 плана
`ai-advisor-improvement-track-v1.3.md`: **какая LLM и как подключать**.

Все данные ниже измерены **живыми запросами** к действующей подписке
OpenCode Go (2026-11-27), а не взяты из документации.

## Итог одной строкой

Подписка OpenCode Go даёт OpenAI-совместимый endpoint и достаточный набор
моделей для советника. **Провайдер выбран — OpenCode Go; SDK не нужен**
(обычный `requests` поверх OpenAI-совместимого API).

## Как подключаться

```
base_url : https://opencode.ai/inference/go/openai/v1
endpoint : POST {base_url}/chat/completions
auth     : Authorization: Bearer $OPENCODE_GO_API_KEY
обязат.  : x-opencode-session: <любое уникальное значение на запрос>
```

**`x-opencode-session` обязателен.** Без него API отвечает
`400 MissingSessionID`: «Request is missing x-opencode-session and cannot
be routed efficiently». Это не документировано в списке моделей, но
обязательно для маршрутизации запроса.

**User-Agent нужен свой.** Со штатным UA Cloudflare отдаёт 403
(`error code: 1010`) — отбраковка по отпечатку клиента. С любым
собственным UA — 200.

Ключ лежит в `~/.local/share/opencode/auth.json` (профиль Hermes) либо в
`$LOCALAPPDATA/hermes/.env` как `OPENCODE_GO_API_KEY`. В код ключ не
вписывается — только через переменную окружения.

### Минимальный вызов

```python
import os, requests

resp = requests.post(
    'https://opencode.ai/inference/go/openai/v1/chat/completions',
    headers={
        'Authorization': f"Bearer {os.environ['OPENCODE_GO_API_KEY']}",
        'x-opencode-session': str(uuid.uuid4()),
        'Content-Type': 'application/json',
    },
    json={
        'model': 'deepseek-v4.1-flash',
        'messages': [{'role': 'user', 'content': '...'}],
    },
    timeout=60,
)
resp.raise_for_status()
text = resp.json()['choices'][0]['message']['content']
```

## Квота

`GET https://opencode.ai/zen/go/v1/usage` — читается без CLI:

```json
{"usage":{"rolling":{"status":"ok","percent":31,"resetsAt":"2026-11-27T15:43:50Z"},
          "weekly":{"status":"ok","percent":42,"resetsAt":"2026-11-30T00:00:00Z"},
          "monthly":{"status":"ok","percent":63,"resetsAt":"2026-12-02T10:14:25Z"}}}
```

Три окна: rolling (5 ч), weekly, monthly. Ответ — **проценты, не деньги**.
На момент замера: rolling 31 %, weekly 42 %, monthly 63 %.

У бесплатных моделей `cost` в `usage.opencode` = **0** — квота не тратится.
У платных `cost` считается в деньгах, но списывается с той же подписки
(квота и деньги — разные счётчики).

## Что доступно

37 моделей. Проверены живьём (не все — список из `/v1/models`):

| Модель | Цена in/out ($/Mtok) | Контекст | Reasoning | Structured | Итог |
|---|---|---|---|---|---|
| `hy4-flash-free` | **0 / 0** | 1 048 576 | да | да | ✅ рабочая, бесплатная |
| `hungerg-free` | **0 / 0** | 1 000 000 | да | нет | ✅ рабочая, но нестабильна |
| `beam-free` | 0 / 0 | 1 048 576 | да | да | ❌ `RegionError` |
| `iceman-contributor-free` | 0 / 0 | 262 144 | да | нет | ❌ opt-in на обучение |
| `deepseek-v4.1-flash` | 0.15 / 0.6 | 1 000 000 | да | да | ✅ рабочая |
| `claude-haiku-5-5` | 0.1 / 0.5 | 1 000 000 | да | да | ✅ рабочая |
| `glm-5.3-flash` | 0.15 / 0.5 | 1 000 000 | да | да | ✅ рабочая |
| `qwen3.8-flash` | 0.15 / 0.47 | 1 000 000 | да | да | ✅ рабочая |
| `minimax-m3.1-flash` | 0.15 / 0.6 | 1 000 000 | да | нет | ⚠️ нестабильна (2 из 3) |

### Что недоступно и почему

- **`beam-free` — `RegionError`**: «This model is not available in your
  country». Региональное ограничение, не проблема ключа.
- **`iceman-contributor-free`** — HTTP 400: «This OpenCode Go model trains
  on request data. Turn on "Allow paid endpoints that train on request
  data"». Требует явного согласия пользователя на обучение на запросах.
  **Для проекта это отговорка: пользовательские данные персонажей не
  должны уходить на обучение.**

## Расход reasoning-токенов — главный рычаг

Ответ модели на вопрос про прокачку занял **278 промпт-токенов → 5 699
выходных, из них 5 595 — reasoning**. То есть модель «думала» в 20 раз
дольше, чем отвечала. Для AI-советника, который вызывается по кнопке,
это недопустимо.

`reasoning_effort` прямо управляет этим:

| effort | out-токенов | reasoning | текст |
|---|---|---|---|
| `low` | 1 216 | 1 155 | 160 симв. |
| `high` | 1 287 | 1 211 | 220 симв. |
| `max` | 5 896 | 5 821 | 212 симв. |

**`reasoning_effort: low` даёт в 4–5 раз меньше расхода при том же
качестве ответа** — для короткого совета разница несущественна.

## Сравнение моделей при effort=low

| Модель | out-токенов | Качество ответа (на тесте про прокачку) |
|---|---|---|
| `glm-5.3-flash` | **125** | по делу, конкретно |
| `deepseek-v4.1-flash` | 556 | по делу, рекомендует Силу |
| `claude-haiku-5-5` | 608 | осторожный: «без формул и механики класса» |
| `hy4-flash-free` | 1 227 | по делу, **бесплатно** |

`claude-haiku-5-5` отвечает аккуратнее (прямо говорит, что не знает
механики), но `deepseek-v4.1-flash` и `glm-5.3-flash` дешевле и по делу.

## Structured output

`response_format: {"type": "json_object"}` работает на всех проверенных
моделях (`hy4-flash-free`, `hungerg-free`, `claude-haiku-5-5`). JSON
приходит валидным — можно строить типизированный ответ советника без
парсинга свободного текста.

## Streaming

Поддерживается: `stream: true` → SSE с чанками
`chat.completion.chunk`. В `delta` идёт `reasoning_content` (рассуждение)
и `content` (ответ). Для UI это позволяет показывать текст по мере
появления.

## Ошибки API (проверены)

| Ситуация | HTTP | Тело |
|---|---|---|
| нет/неверный ключ | 401 | `{"error":{"type":"authentication_error","message":"Invalid credential"}}` |
| неизвестная модель | 400 | `Model ... isn't included in OpenCode Go` |
| пустой `messages` | 400 | `invalid_request_error: The request parameter messages is invalid or missing` |
| модель недоступна в регионе | 403 | `RegionError` |
| нет `x-opencode-session` | 400 | `MissingSessionID` |

**Коды нестандартные в двух случаях**: неизвестная модель — это **400**, а
не 404; недоступность по региону — **403**, а не 401. Различать надо по
`error.type`, а не по коду.

## Что НЕ измерено

- Реальный ответ на доменные вопросы dwar.ru по данным RAG-индекса —
  измеряется в Фазе 4 (нужен работающий `PromptBuilder`).
- Стоимость при реальном потоке пользователей: квоты хватает, но
  неизвестно, сколько запросов в месяц ожидать.
- Стабильность `hungerg-free` и `minimax-m3.1-flash` на длинной серии —
  измерено 2–3 попытки каждая, этого мало для вывода.

## Рекомендация

**Модель по умолчанию:** `deepseek-v4.1-flash` с `reasoning_effort: low`.

Почему не бесплатная: `hy4-flash-free` отвечает нормально, но тратит
1 227 токенов против 556 у deepseek — а квота rolling (5 часов) общая
на все модели и на делегации OpenCode. Экономить на бесплатной модели
невыгодно: она всё равно жжёт то же окно квоты.

**Модель для фолбэка:** `hy4-flash-free` (бесплатная, работает) —
если основная недоступна или квота исчерпана.

**Модель для сложных объяснений:** `claude-haiku-5-5` или
`deepseek-v4.1-flash` с `reasoning_effort: high` — когда нужен развёрнутый
разбор, а не короткий совет.

**Обязательные настройки сервиса:**

- `reasoning_effort: low` по умолчанию;
- `temperature: 0.3`;
- `response_format: json_object` для типизированных ответов;
- таймаут 60 с и **повтор при 5xx/таймауте** (не при 4xx);
- при недоступности — отдавать пользователю RAG-контекст без LLM
  («вот правила игры по этому предмету»), а не ошибку.

## Оговорка про локальные замеры

Замеры выполнялись **через локальный прокси Hermes** (`127.0.0.1:8881`).
Прямое соединение работает (HTTP 200 за 0.28 с), через прокси часть
запросов падает с `curl: (28) Failed to connect ... after 4 retries` —
это ограничение прокси, **не** API. На проде (Cloud.ru) прокси нет.

Поэтому параллельные запросы в этом документе не измерялись: на этой
машине они упираются в прокси. На проде параллельность проверять
отдельно.
