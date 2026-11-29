"""Тесты сида правил игры: `python -m cli rag seed`.

Зачем отдельный файл. Сид — это данные, которые советник цитирует игроку,
и ошибиться в них тихо очень легко: правило остаётся в таблице, выглядит
правдоподобно и уводит ответ в сторону. Ровно это и случилось с первой
редакцией: «четыре слота рун», слот «Орден», медали с бонусами, «банши».

Здесь проверяется три вещи:
  1. сами данные (состав, запрещённые формулировки, отсутствие дублей);
  2. идемпотентность записи и гашение правил, которых больше нет в сиде;
  3. что погашенное правило не попадает в чанки RAG.
"""
import pytest

from shared.models import db
from shared.models.game_rule import GameRule
from shared.services.rag_ingestion import RagIngestionService


@pytest.fixture(autouse=True)
def _cleanup(app):
    """Правила живут в общей тестовой БД — чистим только за собой."""
    with app.app_context():
        yield
        db.session.rollback()
        GameRule.query.filter(GameRule.title.like('%__probe__%')).delete(
            synchronize_session=False)
        db.session.commit()


def _seed(app, dry_run=False, fmt='json'):
    """Запускает `rag seed` в контексте приложения."""
    from cli.__main__ import cmd_rag_seed

    class Args:
        pass

    args = Args()
    args.dry_run = dry_run
    args.format = fmt
    cmd_rag_seed(args)


class TestSeedData:
    def test_categories_and_titles_are_unique(self):
        from cli.rag_seed_data import GAME_RULES

        allowed = {'quality', 'slot', 'rune', 'set', 'medal', 'general', 'star_level'}
        keys = set()
        for rule in GAME_RULES:
            assert rule['category'] in allowed, rule['title']
            assert rule['title'].strip(), 'пустой заголовок'
            assert 80 <= len(rule['content']) <= 2000, rule['title']
            key = (rule['category'], rule['title'])
            assert key not in keys, f'дубль правила: {key}'
            keys.add(key)

    def test_no_rules_that_were_disproved(self):
        """Формулировки, которые владелец опроверг или которые не про эту игру."""
        from cli.rag_seed_data import GAME_RULES

        text = ' '.join(r['title'] + ' ' + r['content'] for r in GAME_RULES).lower()
        for banned in ('банши', 'карас', 'паритет источников',
                       'переносимый вес', 'четыре слота'):
            assert banned not in text, f'в сиде осталось: {banned}'
        # «Орден» допустим только как фракция («Орден Триады»), но не как слот.
        assert 'кольца, орден' not in text
        assert 'кольца (2 шт), орден' not in text

    def test_rules_about_medals_say_access_not_stats(self):
        from cli.rag_seed_data import GAME_RULES

        medals = [r for r in GAME_RULES if r['category'] == 'medal']
        assert medals, 'правила о медалях отсутствуют'
        for rule in medals:
            low = rule['content'].lower()
            assert 'не прибавляет характеристики' in low, rule['title']

    def test_every_verified_rule_has_source_or_is_owner_word(self):
        """Правило либо ссылается на страницу-источник, либо это слово владельца.

        Слово владельца тоже допустимо, но тогда правило не должно выглядеть
        как проверенный факт: проверяем, что правил без источника меньше
        половины, иначе сид снова превращается в пересказ.
        """
        from cli.rag_seed_data import GAME_RULES

        with_source = [r for r in GAME_RULES if r.get('source_url')]
        assert len(with_source) >= len(GAME_RULES) / 2

    def test_reference_builds_are_empty_until_measured(self):
        from cli.rag_seed_data import REFERENCE_BUILDS

        assert REFERENCE_BUILDS == []


class TestSeedCommand:
    def test_seed_is_idempotent_and_writes_source_url(self, app):
        from cli.rag_seed_data import GAME_RULES

        _seed(app)
        first = GameRule.query.count()
        _seed(app)
        second = GameRule.query.count()
        assert first == second, 'повторный сид плодит дубли'

        with_source = [r for r in GAME_RULES if r.get('source_url')]
        assert with_source, 'в сиде нет ни одной ссылки на источник'
        rule = GameRule.query.filter_by(title=with_source[0]['title']).first()
        assert rule.source_url == with_source[0]['source_url']

    def test_stale_rule_is_deactivated_not_deleted(self, app):
        stale = GameRule(category='general', title='Устаревшее правило __probe__',
                         content='x' * 100)
        db.session.add(stale)
        db.session.commit()
        stale_id = stale.id

        _seed(app)

        # CLI пишет через свой сеанс: без expire тест увидит своё закешированное
        # значение и решит, что правило не погасили.
        db.session.expire_all()
        again = GameRule.query.get(stale_id)
        assert again is not None, 'погашенное правило удалили — история потеряна'
        assert again.is_active is False

    def test_inactive_rule_does_not_become_a_chunk(self, app):
        rule = GameRule(category='general', title='Погашенное правило __probe__',
                        content='y' * 100, is_active=False)
        db.session.add(rule)
        db.session.commit()

        assert RagIngestionService(embedder=None)._chunk_game_rule(rule.id) == []

    def test_chunk_contains_source_url(self, app):
        rule = GameRule(category='rune', title='Правило с источником __probe__',
                        content='z' * 100,
                        source_url='https://w1.dwar.ru/artifact_info.php?artikul_id=1')
        db.session.add(rule)
        db.session.commit()

        chunks = RagIngestionService(embedder=None)._chunk_game_rule(rule.id)
        assert len(chunks) == 1
        assert 'https://w1.dwar.ru' in chunks[0]['chunk_text']
        assert chunks[0]['chunk_meta']['source_url'].startswith('https://w1.dwar.ru')
