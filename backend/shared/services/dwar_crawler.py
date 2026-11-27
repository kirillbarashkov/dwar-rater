"""Краулер каталога предметов dwar.ru.

## Что краулер делает

Обходит пространство id шаблонов предметов (`artikul_id`) и складывает
разобранные предметы в таблицу `dwar_cache` → коллекция `dwar_catalog`
RAG-индекса.

## Стратегия обхода (пересмотрена по фактам, а не по плану)

План v1.3 предлагал обходить **один слот** id'ами ±N и останавливаться
при смене типа слота. Живые страницы это опровергли:

* id'ы шаблонов идут подряд, но **слоты чередуются** — в окне
  37570–37600 только 3 из 20 соседних пар имеют одинаковый слот
  (Поножи, Обувь, Шлем, Наручи, Наплечники, Кираса, Левая рука, …);
* то есть стоп-сигнал «смена слота» остановил бы обход на первом же
  шаге, а «обход одного слота» не дал бы ничего.

Стоп-сигнал «3 подряд 404» тоже не работает: сайт **никогда** не
отдаёт 404 на несуществующий предмет — только HTTP 200 с текстом
«Артефакт не найден!».

Поэтому обход другой:

1. идём по всему пространству id, а не по одному слоту;
2. предмет фильтруется по `slot_type` — если нужен конкретный слот,
   остальные отбрасываются **после** разбора, но id всё равно
   последовательно осматриваются;
3. останавливаемся по **длине непрерывного пробела**: подряд идущие
   id без предмета (по умолчанию 30). Каталог плотный, длинный пробел
   означает конец диапазона;
4. верхняя граница id известна (см. `scripts/spike_dwar_bounds.py`) и
   служит жёстким стопом.

## Уважение к сайту

* `robots.txt` dwar.ru разрешает всё, кроме `/?1&site_id=` — краулер туда
  не ходит;
* пауза между запросами — `DWAR_CRAWLER_RATE_LIMIT_SEC` (по умолчанию
  1.0 с);
* `DWAR_CRAWLER_ENABLED` по умолчанию `false` — ходит на сайт только
  явная команда CLI;
* User-Agent идентифицирует бота и содержит ссылку на проект.

## Что НЕ хранится

Краулер не сохраняет `user_id`, ники и прочие персональные данные:
таблица `dwar_cache` содержит только справочные данные предметов, и
все её записи публичны (`is_public=True`).
"""

import logging
import time

import requests

from shared.services.dwar_item_parser import (
    NOT_FOUND_MARKER,
    parse_artifact_page,
)

logger = logging.getLogger(__name__)


class DwarCrawlerService:
    """Фоновый краулер dwar.ru по id-пространству шаблонов предметов.

    Запуск — CLI-команда `python -m cli rag crawl`.
    """

    # Пауза между запросами, секунды.
    RATE_LIMIT_SEC = 1.0
    # Максимум id подряд за один проход.
    MAX_DEPTH = 50
    # Стоп, если подряд столько id без предмета.
    #
    # ИЗМЕРЕНО на живом каталоге (scripts/spike_dwar_gaps.py): в окне
    # 49000–49500 встретился пробел в 303 id подряд (49050…49352), причём
    # предметы были и до, и после него. Порог меньше 303 обрывал бы
    # обход ВНУТРИ живых данных. 400 — с запасом, но всё же позволяет
    # обход дойти до настоящего конца каталога.
    CONSECUTIVE_MISSES_TO_STOP = 400
    # Жёсткая верхняя граница id-пространства.
    #
    # ВНИМАНИЕ: бинарный поиск дал ~50227, но это оценка, а не граница:
    # каталог разреженный, и в хвосте 50200–50300 нашлось 62 предмета из
    # 100. Реальная граница выше — замер продолжается. Значение заведомо
    # заведомо выше наблюдаемой границы: обход всё равно останавливается
    # по длинному пробелу, а этот потолок — страховка от бесконечного
    # прохода.
    MAX_EXTERNAL_ID = 200_000
    # Таймаут HTTP-запроса.
    HTTP_TIMEOUT = 20

    def __init__(self, session=None, base_url=None, rate_limit=None):
        from shared.config import Config

        self.base_url = (base_url or Config.DWAR_CRAWLER_BASE_URL).rstrip('/')
        self.rate_limit = (rate_limit if rate_limit is not None
                           else Config.DWAR_CRAWLER_RATE_LIMIT_SEC)
        self.max_misses = Config.DWAR_CRAWLER_CONSECUTIVE_404_TO_STOP
        # Плана «стоп по 3 подряд 404» на сайте не работает (404 не бывает),
        # поэтому порог задаётся отдельно и по умолчанию заметно больше.
        self.max_misses = max(self.max_misses,
                              self.CONSECUTIVE_MISSES_TO_STOP)
        self.session = session or self._build_session()
        self.stats = {
            'fetched': 0,
            'parsed': 0,
            'missing': 0,
            'errors': 0,
            'saved': 0,
            'filtered_by_slot': 0,
        }

    def _build_session(self):
        session = requests.Session()
        session.headers.update({
            'User-Agent': (
                'Mozilla/5.0 (compatible; dwar-rater-bot/1.0; '
                '+https://github.com/kirillbarashkov/dwar-rater)'
            ),
            'Accept': 'text/html,application/xhtml+xml',
            'Accept-Language': 'ru-RU,ru;q=0.9',
        })
        return session

    # --- публичный API ---

    def crawl(self, start_id=1, slot_type=None, max_ids=None, app=None,
              dry_run=False, commit_every=25):
        """Обходит пространство id начиная с `start_id`.

        Args:
            start_id: id, с которого начинаем.
            slot_type: если задано — в кэш попадают только предметы
                этого слота ('Кираса', 'Шлем', …). None — все слоты.
            max_ids: сколько id подряд осмотреть (None — без ограничения,
                до стоп-сигнала).
            app: Flask app — нужен для контекста БД в потоке.
            dry_run: не писать в БД (только разбор).
            commit_every: как часто коммитить пачку записей.

        Returns:
            dict со статистикой прохода.
        """
        logger.info('crawl: старт с id=%s, слот=%s, dry_run=%s',
                    start_id, slot_type, dry_run)

        external_id = start_id
        consecutive_misses = 0
        processed = 0

        while True:
            if max_ids is not None and processed >= max_ids:
                logger.info('crawl: достигнут лимит max_ids=%s', max_ids)
                break
            if external_id > self.MAX_EXTERNAL_ID:
                logger.info('crawl: достигнута верхняя граница id=%s',
                            self.MAX_EXTERNAL_ID)
                break

            outcome = self._process_id(external_id, slot_type, dry_run,
                                       commit_every)
            processed += 1

            if outcome == 'missing':
                consecutive_misses += 1
                if consecutive_misses >= self.max_misses:
                    logger.info(
                        'crawl: %s подряд id без предмета (с id=%s) → стоп',
                        consecutive_misses, external_id)
                    break
            else:
                consecutive_misses = 0

            external_id += 1

            # Пауза между запросами — уважение к сайту.
            if self.rate_limit:
                time.sleep(self.rate_limit)

        logger.info('crawl: итог %s', self.stats)
        return dict(self.stats)

    def crawl_slot(self, slot_type, seed_id, max_depth=None, app=None,
                   dry_run=False):
        """Совместимость с планом v1.3: обход «слота от seed-id».

        Из-за чередования слотов в id-пространстве сплошной обход
        от seed-id даёт предметы ВСЕХ слотов, а нужный слот выбирается
        фильтром. Поэтому метод просто зовёт `crawl` с фильтром слота.
        """
        depth = max_depth or self.MAX_DEPTH
        return self.crawl(start_id=seed_id, slot_type=slot_type,
                          max_ids=depth * 2, app=app, dry_run=dry_run)

    # --- внутреннее ---

    def _process_id(self, external_id, slot_type, dry_run, commit_every):
        """Обходит один id. Возвращает 'parsed' | 'missing' | 'error'."""
        url = f'{self.base_url}/artifact_info.php?artikul_id={external_id}'

        try:
            resp = self.session.get(url, timeout=self.HTTP_TIMEOUT)
        except requests.RequestException as exc:
            self.stats['errors'] += 1
            logger.warning('crawl: id=%s ошибка запроса: %s', external_id, exc)
            return 'error'

        self.stats['fetched'] += 1
        resp.encoding = 'utf-8'
        html = resp.text

        # Серверная ошибка — это ошибка, а не «предмета нет». Различать
        # обязательно: иначе 5xx молча превращался бы в «пустой id» и
        # обход продолжался бы, считая битые страницы нормальными
        # пробелами.
        if resp.status_code >= 500:
            self.stats['errors'] += 1
            logger.warning('crawl: id=%s ответ сервера %s', external_id,
                           resp.status_code)
            return 'error'

        if resp.status_code == 404:
            self.stats['missing'] += 1
            return 'missing'

        if NOT_FOUND_MARKER in html:
            self.stats['missing'] += 1
            return 'missing'

        parsed = parse_artifact_page(html, external_id, url=url)
        if not parsed:
            self.stats['missing'] += 1
            return 'missing'

        self.stats['parsed'] += 1

        if slot_type and parsed.get('slot_type') != slot_type:
            self.stats['filtered_by_slot'] += 1
            return 'parsed'

        if not dry_run:
            self._persist(parsed)
            self.stats['saved'] += 1

        return 'parsed'

    def _persist(self, parsed):
        """Сохраняет предмет в dwar_cache (идемпотентно)."""
        from shared.models import db
        from shared.models.dwar_cache import DwarCache

        external_id = parsed['external_id']
        cache = DwarCache.query.filter_by(external_id=external_id).first()

        fields = {
            'url': parsed.get('url', ''),
            'slot_type': parsed.get('slot_type', ''),
            'slot_kind_id': parsed.get('slot_kind_id'),
            'http_code': 200,
            'title': (parsed.get('title') or '')[:255],
            'quality': (parsed.get('quality') or '')[:10],
            'trend': (parsed.get('trend') or '')[:50],
            'set_name': (parsed.get('set_name') or '')[:100],
            'enchantment_level': parsed.get('enchantment_level'),
            'required_level': parsed.get('required_level'),
            'parsed_data': parsed.get('parsed_data') or {},
        }

        if cache is None:
            cache = DwarCache(external_id=external_id, **fields)
            db.session.add(cache)
        else:
            for key, value in fields.items():
                setattr(cache, key, value)

        try:
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
