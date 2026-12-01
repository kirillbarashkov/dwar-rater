"""Dwar Rater CLI — management commands for the backend.

Usage:
    python -m cli users list --format json
    python -m cli users create --username test --role user --password secret
    python -m cli cache clear [--nick Nickname]
    python -m cli db status
    python -m cli db backup --output ./dump.json
    python -m cli health
    python -m cli analyze --url "https://w1.dwar.ru/user_info.php?nick=Test" --dry-run
"""

import json
import os
import sys
import argparse
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('AUTH_ENABLED', 'false')
os.environ.setdefault('ADMIN_USER', 'admin')
os.environ.setdefault('ADMIN_PASS', 'admin')
os.environ.setdefault('SECRET_KEY', 'cli-key')
os.environ.setdefault('CORS_ORIGINS', '*')
os.environ['CLI_MODE'] = 'true'

from app import create_app
# Раньше здесь был `from models import db`, но модуль `backend/models.py`
# удалён коммитом 75a1fe3 («Cleanup: remove legacy files and directories»).
# С тех пор CLI не запускался вообще: ModuleNotFoundError на любой команде.
# Реальный `db` объявлен в shared.models.
from shared.models import db
from shared.models.user import User
from shared.models.character_cache import CharacterCache
from shared.models.clan_info import ClanInfo, ClanMemberInfo
from shared.models.character_snapshot import CharacterSnapshot
from sqlalchemy import text


def _get_app():
    from config import Config
    db_url = os.environ.get('DATABASE_URL')
    if db_url and db_url.startswith('sqlite:///:memory'):
        Config.DATABASE_URL = 'sqlite:///instance/dwar_rater.db'
        os.environ['DATABASE_URL'] = Config.DATABASE_URL
    app = create_app()
    app.config['TESTING'] = True
    return app


def _output(data, fmt='table'):
    if fmt == 'json':
        print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    else:
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    for k, v in item.items():
                        print(f"  {k}: {v}")
                    print()
                else:
                    print(f"  {item}")
        elif isinstance(data, dict):
            for k, v in data.items():
                print(f"  {k}: {v}")
        else:
            print(data)


# ── users ──────────────────────────────────────────────────────────

def cmd_users_list(args):
    app = _get_app()
    with app.app_context():
        users = User.query.all()
        data = [
            {
                'id': u.id,
                'username': u.username,
                'role': u.role,
                'created_at': u.created_at.isoformat() if u.created_at else None,
            }
            for u in users
        ]
    _output(data, args.format)


def cmd_users_create(args):
    import bcrypt
    app = _get_app()
    with app.app_context():
        existing = User.query.filter_by(username=args.username).first()
        if existing:
            print(f"Error: user '{args.username}' already exists", file=sys.stderr)
            sys.exit(1)
        user = User(
            username=args.username,
            password_hash=bcrypt.hashpw(args.password.encode(), bcrypt.gensalt()).decode('utf-8'),
            role=args.role,
        )
        db.session.add(user)
        db.session.commit()
        _output({'status': 'created', 'id': user.id, 'username': user.username, 'role': user.role}, args.format)


def cmd_users_delete(args):
    app = _get_app()
    with app.app_context():
        user = User.query.filter_by(username=args.username).first()
        if not user:
            print(f"Error: user '{args.username}' not found", file=sys.stderr)
            sys.exit(1)
        db.session.delete(user)
        db.session.commit()
        _output({'status': 'deleted', 'username': args.username}, args.format)


# ── cache ──────────────────────────────────────────────────────────

def cmd_cache_clear(args):
    app = _get_app()
    with app.app_context():
        if args.nick:
            cache = CharacterCache.query.filter_by(nick=args.nick).first()
            if cache:
                db.session.delete(cache)
                db.session.commit()
                _output({'status': 'cleared', 'nick': args.nick}, args.format)
            else:
                print(f"Cache for '{args.nick}' not found", file=sys.stderr)
                sys.exit(1)
        else:
            count = CharacterCache.query.count()
            CharacterCache.query.delete()
            db.session.commit()
            _output({'status': 'cleared', 'entries_deleted': count}, args.format)


def cmd_cache_list(args):
    app = _get_app()
    with app.app_context():
        caches = CharacterCache.query.order_by(CharacterCache.updated_at.desc()).all()
        data = [
            {
                'nick': c.nick,
                'updated_at': c.updated_at.isoformat() if c.updated_at else None,
                'data_size': len(c.raw_data),
            }
            for c in caches
        ]
    _output(data, args.format)


# ── db ─────────────────────────────────────────────────────────────

def cmd_db_status(args):
    app = _get_app()
    with app.app_context():
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        tables = inspector.get_table_names()
        stats = {}
        for table in sorted(tables):
            if table == 'alembic_version':
                continue
            count = db.session.execute(text(f'SELECT COUNT(*) FROM {table}')).scalar()
            stats[table] = count

        data = {
            'tables': len(tables),
            'table_counts': stats,
            'database_url': os.environ.get('DATABASE_URL', 'unknown'),
        }
    _output(data, args.format)


def cmd_db_backup(args):
    app = _get_app()
    with app.app_context():
        from sqlalchemy import inspect, text
        inspector = inspect(db.engine)
        tables = [t for t in inspector.get_table_names() if t != 'alembic_version']
        backup = {
            'version': 1,
            'backup_at': datetime.now(timezone.utc).isoformat(),
            'tables': {},
        }
        for table in tables:
            rows = db.session.execute(text(f'SELECT * FROM {table}')).mappings().all()
            backup['tables'][table] = [dict(r) for r in rows]

        output_path = args.output or f'backup_{datetime.now().strftime("%Y%m%d_%H%M%S")}.json'
        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(backup, f, indent=2, ensure_ascii=False, default=str)

        _output({'status': 'backed_up', 'file': output_path, 'tables': len(tables)}, args.format)


# ── health ─────────────────────────────────────────────────────────

def cmd_health(args):
    app = _get_app()
    with app.app_context():
        try:
            db.session.execute(text('SELECT 1'))
            db_ok = True
        except Exception:
            db_ok = False

        data = {
            'status': 'ok' if db_ok else 'degraded',
            'database': 'connected' if db_ok else 'disconnected',
            'timestamp': datetime.now(timezone.utc).isoformat(),
        }
    _output(data, args.format)


# ── analyze (dry-run) ──────────────────────────────────────────────

def cmd_analyze(args):
    from shared.utils.validators import validate_dwar_url
    url = args.url
    valid, error = validate_dwar_url(url)
    if not valid:
        _output({'status': 'error', 'error': error}, args.format)
        sys.exit(1)

    if args.dry_run:
        _output({
            'status': 'dry_run',
            'url': url,
            'validated': True,
            'message': 'URL is valid. In production, this would fetch and parse the character page.',
        }, args.format)
        return

    _output({'status': 'ok', 'url': url}, args.format)


# ── rag ────────────────────────────────────────────────────────────

def cmd_rag_stats(args):
    from shared.models.rag_document import RagDocument
    from sqlalchemy import func

    app = _get_app()
    with app.app_context():
        rows = (
            db.session.query(
                RagDocument.collection,
                func.count(RagDocument.id),
                func.count(func.distinct(RagDocument.source_id)),
                func.count(func.distinct(RagDocument.embedding_model)),
            )
            .group_by(RagDocument.collection)
            .order_by(RagDocument.collection)
            .all()
        )
        data = [
            {
                'collection': r[0],
                'chunks': r[1],
                'sources': r[2],
                'models': r[3],
            }
            for r in rows
        ]
        total = sum(d['chunks'] for d in data)
    if args.format == 'json':
        print(json.dumps({'total': total, 'collections': data}, indent=2,
                         ensure_ascii=False))
    else:
        if not data:
            print('RAG-индекс пуст. Запустите: python -m cli rag backfill')
            return
        print(f'Всего чанков: {total}\n')
        for d in data:
            print(f"  {d['collection']}: {d['chunks']} чанков "
                  f"из {d['sources']} источников")


def cmd_rag_backfill(args):
    """Индексация существующих данных проекта в rag_document."""
    from shared.services.rag_ingestion import get_rag_ingestion
    from shared.models.character_snapshot import CharacterSnapshot
    from shared.models.improvement_track import ImprovementTrack
    from shared.models.skill import Skill
    from shared.models.game_rule import GameRule, ReferenceBuild
    from shared.models.dwar_cache import DwarCache

    app = _get_app()
    with app.app_context():
        ingestion = get_rag_ingestion()

        sources = {}
        if args.collection in ('all', 'character_snapshot'):
            sources['character_snapshot'] = [s.id for s in CharacterSnapshot.query.all()]
        if args.collection in ('all', 'snapshot_equipment'):
            sources['snapshot_equipment'] = [s.id for s in CharacterSnapshot.query.all()]
        if args.collection in ('all', 'improvement_track'):
            sources['improvement_track'] = [t.id for t in ImprovementTrack.query.all()]
        if args.collection in ('all', 'skill'):
            sources['skill'] = [s.id for s in Skill.query.all()]
        if args.collection in ('all', 'game_rule'):
            sources['game_rule'] = [r.id for r in GameRule.query.all()]
        if args.collection in ('all', 'reference_build'):
            sources['reference_build'] = [b.id for b in ReferenceBuild.query.all()]
        # Каталог dwar.ru (Фаза 3). Без этой строки коллекция оставалась
        # мёртвой: `rag backfill` её не знал, и `dwar_catalog` никогда бы
        # не наполнился, хотя модель и чанкер уже были.
        if args.collection in ('all', 'dwar_catalog'):
            sources['dwar_catalog'] = [c.id for c in DwarCache.query.all()]

        if args.collection != 'all' and args.collection not in sources:
            print(f"Error: неизвестная коллекция '{args.collection}'. "
                  f"Доступные: all, {', '.join(sorted(sources))}", file=sys.stderr)
            sys.exit(1)

        total_chunks = 0
        per_collection = []
        for collection, ids in sources.items():
            chunker = getattr(ingestion, ingestion.COLLECTIONS[collection])
            chunks = 0
            for source_id in ids:
                docs = chunker(source_id)
                if not docs:
                    continue
                chunks += len(docs)
                if not args.dry_run:
                    ingestion.upsert(collection, source_id, docs)
            # Источники, которые чанкер пропустил (погашенное правило,
            # удалённый снапшот), в индекс не попадут — но их старые чанки
            # остались бы и находились поиском. Чистим по факту обхода.
            stale = 0
            if not args.dry_run:
                stale = ingestion.prune_collection(collection, set(ids))
            total_chunks += chunks
            per_collection.append({
                'collection': collection,
                'sources': len(ids),
                'chunks': chunks,
                'stale_removed': stale,
            })

        result = {
            'dry_run': args.dry_run,
            'total_chunks': total_chunks,
            'collections': per_collection,
        }
        if args.format == 'json':
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            mode = 'DRY-RUN: посчитано, не записано' if args.dry_run else 'Записано'
            print(f'{mode}. Всего чанков: {total_chunks}\n')
            for c in per_collection:
                tail = (f", осиротевших снято: {c['stale_removed']}"
                        if c.get('stale_removed') else '')
                print(f"  {c['collection']}: {c['chunks']} чанков "
                      f"из {c['sources']} источников{tail}")


def cmd_rag_crawl(args):
    """Обход каталога предметов dwar.ru → dwar_cache.

    Ходит на сайт — поэтому требует явного разрешения: флаг
    DWAR_CRAWLER_ENABLED по умолчанию выключен, а команда ниже требует
    --yes (без него только dry-run).
    """
    from shared.config import Config
    from shared.services.dwar_crawler import DwarCrawlerService

    if not args.yes and not args.dry_run:
        print('Команда ходит на dwar.ru и складывает предметы в БД.\n'
              'Повторить с --yes, чтобы выполнить (--dry-run — без записи).',
              file=sys.stderr)
        sys.exit(1)

    if not Config.DWAR_CRAWLER_ENABLED:
        print('Внимание: DWAR_CRAWLER_ENABLED=false — это только предупреждение '
              'для фоновых задач, CLI-команда работает явно.',
              file=sys.stderr)

    app = _get_app()
    with app.app_context():
        crawler = DwarCrawlerService()
        stats = crawler.crawl(
            start_id=args.start_id,
            slot_type=args.slot,
            max_ids=args.max_ids,
            dry_run=args.dry_run,
        )

    if args.format == 'json':
        print(json.dumps(stats, indent=2, ensure_ascii=False))
    else:
        mode = 'DRY-RUN: разобрано, не записано' if args.dry_run else 'Записано'
        print(f'{mode}. Статистика обхода:')
        print(f"  запрошено страниц: {stats['fetched']}")
        print(f"  распознано предметов: {stats['parsed']}")
        print(f"  пустых id (предмета нет): {stats['missing']}")
        print(f"  ошибок запроса: {stats['errors']}")
        if stats['filtered_by_slot']:
            print(f"  отброшено по фильтру слота: {stats['filtered_by_slot']}")
        print(f"  сохранено в dwar_cache: {stats['saved']}")


def cmd_rag_seed(args):
    """Заполняет справочные таблицы game_rule и reference_build.

    Идемпотентно: правило опознаётся по (category, title), билд — по имени.
    Повторный запуск обновляет содержимое, а не плодит дубли.
    """
    from cli.rag_seed_data import GAME_RULES, REFERENCE_BUILDS
    from shared.models.game_rule import GameRule, ReferenceBuild

    app = _get_app()
    with app.app_context():
        rules_created = rules_updated = 0
        seeded_keys = set()
        for rule_data in GAME_RULES:
            seeded_keys.add((rule_data['category'], rule_data['title']))
            existing = GameRule.query.filter_by(
                category=rule_data['category'], title=rule_data['title']).first()
            if existing:
                existing.content = rule_data['content']
                existing.extra = rule_data.get('extra')
                existing.source_url = rule_data.get('source_url')
                existing.is_active = True
                rules_updated += 1
            else:
                db.session.add(GameRule(
                    category=rule_data['category'],
                    title=rule_data['title'],
                    content=rule_data['content'],
                    extra=rule_data.get('extra'),
                    source_url=rule_data.get('source_url'),
                ))
                rules_created += 1

        # Правила, которых больше нет в сиде, гасим, а не удаляем: старая
        # формулировка может быть уже процитирована в истории треков, но в
        # поиск RAG она попадать не должна (см. _chunk_game_rule).
        rules_deactivated = 0
        for rule in GameRule.query.all():
            if (rule.category, rule.title) not in seeded_keys and rule.is_active:
                rule.is_active = False
                rules_deactivated += 1

        builds_created = builds_updated = 0
        for build_data in REFERENCE_BUILDS:
            existing = ReferenceBuild.query.filter_by(name=build_data['name']).first()
            if existing:
                existing.description = build_data.get('description')
                existing.category = build_data.get('category')
                existing.stats = build_data.get('stats')
                existing.equipment = build_data.get('equipment')
                existing.progression = build_data.get('progression')
                builds_updated += 1
            else:
                db.session.add(ReferenceBuild(
                    name=build_data['name'],
                    description=build_data.get('description'),
                    category=build_data.get('category'),
                    stats=build_data.get('stats'),
                    equipment=build_data.get('equipment'),
                    progression=build_data.get('progression'),
                ))
                builds_created += 1

        if not args.dry_run:
            db.session.commit()

        result = {
            'dry_run': args.dry_run,
            'game_rules': {'created': rules_created, 'updated': rules_updated,
                           'deactivated': rules_deactivated, 'total': len(GAME_RULES)},
            'reference_builds': {'created': builds_created, 'updated': builds_updated,
                                 'total': len(REFERENCE_BUILDS)},
        }
        if args.format == 'json':
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            mode = 'DRY-RUN: посчитано, не записано' if args.dry_run else 'Записано'
            print(f'{mode}:')
            print(f"  game_rule: +{rules_created} создано, {rules_updated} обновлено, "
                  f"{rules_deactivated} погашено (всего в сиде {len(GAME_RULES)})")
            print(f"  reference_build: +{builds_created} создано, {builds_updated} "
                  f"обновлено (всего {len(REFERENCE_BUILDS)})")


def cmd_rag_demo_seed(args):
    """Создаёт демо-снапшот и трек для наполнения персональных коллекций.

    Нужен, чтобы `character_snapshot`, `snapshot_equipment` и
    `improvement_track` не были пустыми: без них privacy-фильтр и коллекции
    снапшотов проверяются только синтетически.

    Идемпотентно: снапшот опознаётся по нику, трек — по (ник, цель).
    Повторный запуск обновляет содержимое, а не плодит дубли.
    """
    import json

    from cli.rag_demo_data import build_snapshot_payload, build_track_payload
    from shared.models.character_snapshot import CharacterSnapshot
    from shared.models.improvement_track import ImprovementTrack
    from shared.models.user import User

    app = _get_app()
    with app.app_context():
        # Владелец: снапшот приватный, поэтому нужен реальный user_id.
        owner = User.query.filter_by(username='demo').first()
        if not owner:
            if args.dry_run:
                print('DRY-RUN: пользователь demo будет создан')
                return
            import bcrypt
            owner = User(
                username='demo',
                password_hash=bcrypt.hashpw(
                    b'demo-not-for-login', bcrypt.gensalt()).decode(),
                role='user',
            )
            db.session.add(owner)
            db.session.flush()

        payload = build_snapshot_payload()
        payload_json = json.dumps(payload, ensure_ascii=False)

        snap = CharacterSnapshot.query.filter_by(nick='ГномВоин').first()
        if snap:
            snap.snapshot_data = payload_json
            snap.user_id = owner.id
            snap.race = 'Дварф'
            snap.rank = 'Капитан'
            snap.name = 'ГномВоин'
            snap_created = False
        else:
            snap = CharacterSnapshot(
                user_id=owner.id,
                nick='ГномВоин',
                name='ГномВоин',
                race='Дварф',
                rank='Капитан',
                snapshot_data=payload_json,
            )
            db.session.add(snap)
            db.session.flush()
            snap_created = True

        track_payload = build_track_payload()
        track = ImprovementTrack.query.filter_by(
            character_nick='ГномВоин', target_type='scenario',
            target_ref='Демо-цель 50 уровня',
        ).first()
        if track:
            track.track_data = json.dumps(track_payload['steps'], ensure_ascii=False)
            track.phases_data = json.dumps(track_payload['phases'], ensure_ascii=False)
            track.source_snapshot = json.dumps(track_payload['source'], ensure_ascii=False)
            track.target_snapshot = json.dumps(track_payload['target'], ensure_ascii=False)
            track.user_id = owner.id
            track.total_progress = 35.0
            track.power_gap = 540.0
            track_created = False
        else:
            track = ImprovementTrack(
                user_id=owner.id,
                character_nick='ГномВоин',
                target_type='scenario',
                target_ref='Демо-цель 50 уровня',
                track_data=json.dumps(track_payload['steps'], ensure_ascii=False),
                phases_data=json.dumps(track_payload['phases'], ensure_ascii=False),
                source_snapshot=json.dumps(track_payload['source'], ensure_ascii=False),
                target_snapshot=json.dumps(track_payload['target'], ensure_ascii=False),
                total_progress=35.0,
                power_gap=540.0,
            )
            db.session.add(track)
            track_created = True

        if not args.dry_run:
            db.session.commit()

        equip_slots = len(payload.get('equipment_by_kind') or {})
        result = {
            'dry_run': args.dry_run,
            'snapshot': {'id': snap.id, 'created': snap_created,
                         'equipment_slots': equip_slots},
            'track': {'id': track.id, 'created': track_created,
                      'steps': len(track_payload['steps'])},
        }
        if args.format == 'json':
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            mode = 'DRY-RUN: посчитано, не записано' if args.dry_run else 'Записано'
            print(f'{mode}:')
            print(f"  character_snapshot: {'создан' if snap_created else 'обновлён'} "
                  f"(id={snap.id}, слотов экипировки: {equip_slots})")
            print(f"  improvement_track: {'создан' if track_created else 'обновлён'} "
                  f"(id={track.id}, шагов: {len(track_payload['steps'])})")
            print('  Теперь проиндексируй: python -m cli rag backfill')


# ── main ───────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        prog='dwar-rater-cli',
        description='Dwar Rater management CLI',
    )
    sub = parser.add_subparsers(dest='command', required=True)

    # users
    users_p = sub.add_parser('users', help='Manage users')
    users_sub = users_p.add_subparsers(dest='action', required=True)

    users_list_p = users_sub.add_parser('list', help='List users')
    users_list_p.add_argument('--format', choices=['table', 'json'], default='table')
    users_list_p.set_defaults(func=cmd_users_list)

    users_create_p = users_sub.add_parser('create', help='Create user')
    users_create_p.add_argument('--username', required=True)
    users_create_p.add_argument('--password', required=True)
    users_create_p.add_argument('--role', default='user', choices=['user', 'admin'])
    users_create_p.add_argument('--format', choices=['table', 'json'], default='table')
    users_create_p.set_defaults(func=cmd_users_create)

    users_delete_p = users_sub.add_parser('delete', help='Delete user')
    users_delete_p.add_argument('--username', required=True)
    users_delete_p.add_argument('--format', choices=['table', 'json'], default='table')
    users_delete_p.set_defaults(func=cmd_users_delete)

    # cache
    cache_p = sub.add_parser('cache', help='Manage cache')
    cache_sub = cache_p.add_subparsers(dest='action', required=True)

    cache_clear_p = cache_sub.add_parser('clear', help='Clear cache')
    cache_clear_p.add_argument('--nick', help='Clear cache for specific nick')
    cache_clear_p.add_argument('--format', choices=['table', 'json'], default='table')
    cache_clear_p.set_defaults(func=cmd_cache_clear)

    cache_list_p = cache_sub.add_parser('list', help='List cached entries')
    cache_list_p.add_argument('--format', choices=['table', 'json'], default='table')
    cache_list_p.set_defaults(func=cmd_cache_list)

    # db
    db_p = sub.add_parser('db', help='Database operations')
    db_sub = db_p.add_subparsers(dest='action', required=True)

    db_status_p = db_sub.add_parser('status', help='Show database status')
    db_status_p.add_argument('--format', choices=['table', 'json'], default='table')
    db_status_p.set_defaults(func=cmd_db_status)

    db_backup_p = db_sub.add_parser('backup', help='Backup database to JSON')
    db_backup_p.add_argument('--output', '-o', help='Output file path')
    db_backup_p.add_argument('--format', choices=['table', 'json'], default='table')
    db_backup_p.set_defaults(func=cmd_db_backup)

    # health
    health_p = sub.add_parser('health', help='Health check')
    health_p.add_argument('--format', choices=['table', 'json'], default='table')
    health_p.set_defaults(func=cmd_health)

    # rag
    rag_p = sub.add_parser('rag', help='RAG index management')
    rag_sub = rag_p.add_subparsers(dest='action', required=True)

    rag_stats_p = rag_sub.add_parser('stats', help='Show chunk counts by collection')
    rag_stats_p.add_argument('--format', choices=['table', 'json'], default='table')
    rag_stats_p.set_defaults(func=cmd_rag_stats)

    rag_backfill_p = rag_sub.add_parser('backfill', help='Index existing data into rag_document')
    rag_backfill_p.add_argument('--collection', default='all',
                                help='Collection name, or "all" for every source collection')
    rag_backfill_p.add_argument('--dry-run', action='store_true',
                                help='Count what would be indexed without embedding')
    rag_backfill_p.add_argument('--format', choices=['table', 'json'], default='table')
    rag_backfill_p.set_defaults(func=cmd_rag_backfill)

    rag_seed_p = rag_sub.add_parser('seed', help='Seed game_rule and reference_build')
    rag_seed_p.add_argument('--dry-run', action='store_true',
                            help='Show what would be seeded without writing')
    rag_seed_p.add_argument('--format', choices=['table', 'json'], default='table')
    rag_seed_p.set_defaults(func=cmd_rag_seed)

    rag_demo_p = rag_sub.add_parser(
        'demo-seed',
        help='Seed a demo snapshot and track (fills personal RAG collections)')
    rag_demo_p.add_argument('--dry-run', action='store_true',
                            help='Show what would be seeded without writing')
    rag_demo_p.add_argument('--format', choices=['table', 'json'], default='table')
    rag_demo_p.set_defaults(func=cmd_rag_demo_seed)

    rag_crawl_p = rag_sub.add_parser(
        'crawl',
        help='Обход каталога предметов dwar.ru → dwar_cache (ходит на сайт)')
    rag_crawl_p.add_argument('--start-id', type=int, default=1,
                             help='С какого artikul_id начинать обход')
    rag_crawl_p.add_argument('--slot', default=None,
                             help='Оставить только предметы этого слота '
                                  '(например "Кираса"); без флага — все слоты')
    rag_crawl_p.add_argument('--max-ids', type=int, default=None,
                             help='Сколько id подряд осмотреть (по умолчанию — '
                                  'до стоп-сигнала по длинному пробелу)')
    rag_crawl_p.add_argument('--dry-run', action='store_true',
                             help='Только разобрать, не записывая в БД')
    rag_crawl_p.add_argument('--yes', action='store_true',
                             help='Подтверждение: команда ходит на dwar.ru '
                                  'и пишет в БД')
    rag_crawl_p.add_argument('--format', choices=['table', 'json'], default='table')
    rag_crawl_p.set_defaults(func=cmd_rag_crawl)

    # analyze
    analyze_p = sub.add_parser('analyze', help='Validate/analyze URL')
    analyze_p.add_argument('--url', required=True)
    analyze_p.add_argument('--dry-run', action='store_true')
    analyze_p.add_argument('--format', choices=['table', 'json'], default='table')
    analyze_p.set_defaults(func=cmd_analyze)

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
