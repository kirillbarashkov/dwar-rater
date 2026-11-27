"""Тесты краулера каталога dwar.ru.

Сеть в тестах не используется: HTTP-слой подменяется фейковой сессией,
отдающей заранее заданные ответы. Так тест меряет ЛОГИКУ краулера
(стоп-сигналы, rate limit, идемпотентность, фильтр слота), а не
доступность сайта.

Живое поведение dwar.ru проверяется отдельно скриптами:
  * scripts/spike_dwar_catalog.py — формат страницы и идентификаторы;
  * scripts/spike_dwar_parser.py — парсер на живых ответах;
  * scripts/spike_dwar_gaps.py — плотность каталога и длина пробелов.
"""

import pytest

from shared.services.dwar_crawler import DwarCrawlerService
from shared.services.dwar_item_parser import parse_artifact_page


ARTIFACT_HTML = '''
<html><body>
<h1 class="ext-logo"><a href="/"></a></h1>
<h1><b style="color:#016e71">Нагрудник «Зимний гром»</b></h1>
<table><tbody>
<tr><td class="tbl-ati_regular" title="Тип предмета">Кираса</td>
    <td class="tbl-ati_regular" title="Требуемый уровень" nowrap>Уровень <b class="red">0</b></td></tr>
</tbody></table>
<script type="text/javascript">art_alt["AA_100"] = {"id":"100",
"title":"Нагрудник «Зимний гром»","kind":"Кираса","kind_id":"20",
"quality":"5","trend":"Универсал","type_id":"111",
"set":{"title":"Комплект","value":"<b style=\\"color:#016e71\\">Зимний гром</b>"},
"skills":[{"title":"Сила","value":"<b>+4</b>"},
{"title":"Живучесть","value":"<b>+6</b>"}]};</script>
</body></html>
'''

NOT_FOUND_HTML = '<html><body>Артефакт не найден!</body></html>'


def artifact_html(external_id=100, kind='Кираса', quality='5'):
    """HTML страницы предмета с id, совпадающим с artikul_id.

    id в JSON-блоке (`AA_<id>`) обязан совпадать с запрошенным id: по нему
    парсер узнаёт, какой блок — сам предмет, а какой вложенный (лак, руна).
    """
    return ARTIFACT_HTML.replace('AA_100', f'AA_{external_id}') \
        .replace('"id":"100"', f'"id":"{external_id}"') \
        .replace('"kind":"Кираса"', f'"kind":"{kind}"') \
        .replace('"quality":"5"', f'"quality":"{quality}"') \
        .replace('title="Тип предмета">Кираса',
                 f'title="Тип предмета">{kind}')


class FakeResponse:
    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text
        self.encoding = 'utf-8'


class FakeSession:
    """Подмена requests.Session: отдаёт заранее заданные ответы.

    pages: dict {artikul_id: (status_code, text)}
    requests_log: список запрошенных id — по нему проверяется,
    что краулер реально ходил и с какой паузой.
    """

    def __init__(self, pages, default=None):
        self.pages = pages
        self.default = default or (200, NOT_FOUND_HTML)
        self.requests_log = []
        self.headers = {}

    def get(self, url, timeout=None):
        artikul_id = None
        if 'artikul_id=' in url:
            artikul_id = int(url.split('artikul_id=')[1].split('&')[0])
        self.requests_log.append(artikul_id)
        status, text = self.pages.get(artikul_id, self.default)
        return FakeResponse(status, text)


class TestDwarItemParser:
    """Парсер страницы предмета."""

    def test_parses_json_block(self):
        parsed = parse_artifact_page(ARTIFACT_HTML, 100)

        assert parsed['title'] == 'Нагрудник «Зимний гром»'
        assert parsed['slot_type'] == 'Кираса'
        assert parsed['quality'] == '5'
        assert parsed['set_name'] == 'Зимний гром'
        assert parsed['trend'] == 'Универсал'
        assert len(parsed['skills']) == 2

    def test_title_is_last_nonempty_h1(self):
        """Первый h1 на странице — пустой логотип, название — второе.

        Регрессия: брали первый h1 и получали пустое название, а предмет
        считался несуществующим.
        """
        parsed = parse_artifact_page(ARTIFACT_HTML, 100)

        assert parsed['title'] == 'Нагрудник «Зимний гром»'

    def test_not_found_page_yields_empty(self):
        assert parse_artifact_page(NOT_FOUND_HTML, 999) == {}

    def test_required_level_from_html(self):
        """Уровень читается из HTML, когда в JSON нет поля lev.

        Между `title="Требуемый уровень"` и словом «Уровень» лежит
        картинка-иконка — из-за неё уровень не парсился.
        """
        parsed = parse_artifact_page(ARTIFACT_HTML, 100)

        assert parsed['required_level'] == 0

    def test_required_level_from_json(self):
        """Если в JSON есть lev — уровень берётся оттуда."""
        html = ARTIFACT_HTML.replace('"kind_id":"20"', '"kind_id":"20","lev":{"value":"45"}')

        parsed = parse_artifact_page(html, 100)

        assert parsed['required_level'] == 45

    def test_enchantment_split_from_title(self):
        html = ARTIFACT_HTML.replace(
            'Нагрудник «Зимний гром»</b>', 'Броня разрушения +11</b>')
        html = html.replace('"title":"Нагрудник «Зимний гром»"',
                            '"title":"Броня разрушения +11"')

        parsed = parse_artifact_page(html, 100)

        assert parsed['title'] == 'Броня разрушения'
        assert parsed['enchantment_level'] == 11

    def test_enchantment_out_of_range_kept_in_title(self):
        """«+20» — не закалка (в игре максимум 15), остаётся в названии."""
        html = ARTIFACT_HTML.replace(
            'Нагрудник «Зимний гром»</b>', 'Кольцо +20</b>')
        html = html.replace('"title":"Нагрудник «Зимний гром»"',
                            '"title":"Кольцо +20"')

        parsed = parse_artifact_page(html, 100)

        assert parsed['title'] == 'Кольцо +20'
        assert parsed['enchantment_level'] is None


class TestDwarCrawlerStops:
    """Стоп-сигналы краулера."""

    def test_stops_after_long_miss_run(self, ctx, monkeypatch):
        """Длинный пробел пустых id останавливает обход."""
        monkeypatch.setattr(DwarCrawlerService, 'CONSECUTIVE_MISSES_TO_STOP', 3)
        session = FakeSession({1: (200, artifact_html(1))})

        crawler = DwarCrawlerService(session=session, rate_limit=0)
        crawler.max_misses = 3
        stats = crawler.crawl(start_id=1, dry_run=True)

        # 1 предмет + 3 пустых → стоп
        assert session.requests_log == [1, 2, 3, 4]
        assert stats['parsed'] == 1
        assert stats['missing'] == 3

    def test_does_not_stop_on_short_miss_run(self, ctx, monkeypatch):
        """Короткий пробел (2 id) обход НЕ прерывает."""
        session = FakeSession({
            1: (200, artifact_html(1)),
            2: (200, NOT_FOUND_HTML),
            3: (200, NOT_FOUND_HTML),
            4: (200, artifact_html(4)),
        })

        crawler = DwarCrawlerService(session=session, rate_limit=0)
        crawler.max_misses = 3
        stats = crawler.crawl(start_id=1, max_ids=4, dry_run=True)

        assert stats['parsed'] == 2
        assert session.requests_log == [1, 2, 3, 4]

    def test_slot_filter_drops_other_slots(self, ctx):
        """Фильтр по слоту оставляет только нужные предметы."""
        session = FakeSession({
            1: (200, artifact_html(1, kind='Кираса')),
            2: (200, artifact_html(2, kind='Шлем')),
        })

        crawler = DwarCrawlerService(session=session, rate_limit=0)
        stats = crawler.crawl(start_id=1, slot_type='Кираса', max_ids=2,
                              dry_run=True)

        assert stats['parsed'] == 2
        assert stats['filtered_by_slot'] == 1

    def test_http_error_counted_and_continues(self, ctx):
        """5xx считается ошибкой, обход продолжается."""
        session = FakeSession({
            1: (500, 'oops'),
            2: (200, artifact_html(2)),
        })

        crawler = DwarCrawlerService(session=session, rate_limit=0)
        stats = crawler.crawl(start_id=1, max_ids=2, dry_run=True)

        assert stats['errors'] == 1
        assert stats['parsed'] == 1


class TestDwarCrawlerRateLimit:
    """Пауза между запросами."""

    def test_sleeps_between_requests(self, ctx, monkeypatch):
        """Краулер ждёт между запросами — уважение к сайту."""
        sleeps = []
        monkeypatch.setattr('shared.services.dwar_crawler.time.sleep',
                            lambda seconds: sleeps.append(seconds))
        session = FakeSession({
            1: (200, artifact_html(1)),
            2: (200, artifact_html(2)),
            3: (200, artifact_html(3)),
        })

        crawler = DwarCrawlerService(session=session, rate_limit=1.5)
        crawler.crawl(start_id=1, max_ids=3, dry_run=True)

        assert sleeps == [1.5, 1.5, 1.5]

    def test_zero_rate_limit_disables_sleep(self, ctx, monkeypatch):
        sleeps = []
        monkeypatch.setattr('shared.services.dwar_crawler.time.sleep',
                            lambda seconds: sleeps.append(seconds))
        session = FakeSession({1: (200, artifact_html(1))})

        crawler = DwarCrawlerService(session=session, rate_limit=0)
        crawler.crawl(start_id=1, max_ids=1, dry_run=True)

        assert sleeps == []


class TestDwarCrawlerPersistence:
    """Запись в dwar_cache."""

    def test_saves_item(self, ctx):
        from shared.models.dwar_cache import DwarCache

        session = FakeSession({1: (200, artifact_html(1))})
        crawler = DwarCrawlerService(session=session, rate_limit=0)

        stats = crawler.crawl(start_id=1, max_ids=1, dry_run=False)

        assert stats['saved'] == 1
        item = DwarCache.query.filter_by(external_id=1).first()
        assert item is not None
        assert item.title == 'Нагрудник «Зимний гром»'
        assert item.slot_type == 'Кираса'
        assert item.quality == '5'
        assert item.set_name == 'Зимний гром'
        DwarCache.query.delete()
        db_commit()

    def test_dry_run_writes_nothing(self, ctx):
        from shared.models.dwar_cache import DwarCache

        session = FakeSession({1: (200, artifact_html(1))})
        crawler = DwarCrawlerService(session=session, rate_limit=0)

        stats = crawler.crawl(start_id=1, max_ids=1, dry_run=True)

        assert stats['saved'] == 0
        assert DwarCache.query.filter_by(external_id=1).first() is None

    def test_repeated_crawl_is_idempotent(self, ctx):
        """Повторный обход не плодит дубли — обновляет существующую запись."""
        from shared.models.dwar_cache import DwarCache

        session = FakeSession({1: (200, artifact_html(1))})
        crawler = DwarCrawlerService(session=session, rate_limit=0)

        crawler.crawl(start_id=1, max_ids=1, dry_run=False)
        crawler.crawl(start_id=1, max_ids=1, dry_run=False)

        count = DwarCache.query.filter_by(external_id=1).count()
        assert count == 1
        DwarCache.query.delete()
        db_commit()

    def test_no_personal_data_stored(self, ctx):
        """В dwar_cache нет ни user_id, ни ника — только справочные данные."""
        from shared.models.dwar_cache import DwarCache

        session = FakeSession({1: (200, artifact_html(1))})
        crawler = DwarCrawlerService(session=session, rate_limit=0)
        crawler.crawl(start_id=1, max_ids=1, dry_run=False)

        columns = {c.name for c in DwarCache.__table__.columns}
        assert 'user_id' not in columns
        assert 'nick' not in columns
        DwarCache.query.delete()
        db_commit()


def db_commit():
    from shared.models import db

    db.session.commit()


@pytest.fixture(autouse=True)
def _cleanup_dwar_cache(app):
    """Чистит ТОЛЬКО таблицу dwar_cache — общий TRUNCATE в conftest
    не работает (см. references/backend-test-fixtures.md), а затирать
    чужие таблицы нельзя: это ломает тесты других файлов в полном прогоне.

    Фикстура берёт app-контекст САМА: часть тестов (парсер) контекст не
    просит, и уборка без контекста падала бы с «Working outside of
    application context» — 15 ошибок teardown'а из-за одной причины.
    """
    from shared.models import db
    from shared.models.dwar_cache import DwarCache

    with app.app_context():
        yield
        db.session.rollback()
        DwarCache.query.delete(synchronize_session=False)
        db.session.commit()
