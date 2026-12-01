import json
import logging
import threading

from shared.models import db
from shared.models.rag_document import RagDocument
from shared.utils.formatters import clean_html

logger = logging.getLogger(__name__)


class RagIngestionService:
    """Инкрементальный индексатор: превращает данные проекта в RAG-чанки.

    Чанкеры rule-based: текст собирается из уже обработанного персонажа
    (snapshot_data / source_snapshot), а не из сырого HTML. Поэтому экипировка
    индексируется из equipment_by_kind — таблица equipment_item мертва
    (0 записей) и служить источником не может.
    """

    COLLECTIONS = {
        'character_snapshot': '_chunk_snapshot',
        'improvement_track': '_chunk_track',
        'snapshot_equipment': '_chunk_snapshot_equipment',
        'game_rule': '_chunk_game_rule',
        'reference_build': '_chunk_reference_build',
        'dwar_catalog': '_chunk_dwar_catalog',
        'skill': '_chunk_skill',
    }

    # Поля, где в обработанном персонаже лежит экипировка по слотам.
    EQUIPMENT_FIELDS = ('rune', 'rune2', 'runicSetting', 'plate', 'stone',
                        'lacquer', 'enhancement')

    def __init__(self, embedder=None):
        from shared.services.local_embedder import get_embedder
        self.embedder = embedder or get_embedder()

    # --- публичные хуки ---

    def on_snapshot_saved(self, snapshot_id, app=None):
        self.schedule('character_snapshot', snapshot_id, app=app)
        self.schedule('snapshot_equipment', snapshot_id, app=app)

    def on_track_saved(self, track_id, app=None):
        self.schedule('improvement_track', track_id, app=app)

    def on_skill_saved(self, skill_id, app=None):
        self.schedule('skill', skill_id, app=app)

    def schedule(self, collection, source_id, app=None):
        """Кладёт задачу в фоновый поток — не блокирует HTTP-запрос.

        Выключено по умолчанию (RAG_INGESTION_ENABLED): хук поднимает поток,
        который грузит bge-m3 — на проде с 2.7 ГБ свободной памяти это
        не должно происходить неявно. Индексация запускается явно через
        `python -m cli rag backfill`.
        """
        from shared.config import Config

        if not Config.RAG_INGESTION_ENABLED:
            return
        if collection not in self.COLLECTIONS:
            logger.warning('Неизвестная RAG-коллекция: %s', collection)
            return
        thread = threading.Thread(
            target=self._run_ingestion,
            args=(collection, source_id, app),
            daemon=True,
            name=f'rag-ingest-{collection}',
        )
        thread.start()

    def _run_ingestion(self, collection, source_id, app=None):
        """Работает в отдельном потоке → нужна своя сессия БД.

        SQLAlchemy Session не thread-safe: общая сессия из request-потока
        в фоновом потоке даёт «lost connection» и смешанные транзакции.

        Advisory-lock берётся на коллекцию: при `gunicorn --workers 2`
        второй воркер задачу пропустит, вместо того чтобы эмбеддить
        тот же снапшот впустую.
        """
        if app is None:
            from flask import current_app
            try:
                app = current_app._get_current_object()
            except RuntimeError:
                logger.warning('Нет app context для RAG-ингестии %s#%s',
                               collection, source_id)
                return
        try:
            with app.app_context():
                if not self._try_advisory_lock(collection):
                    logger.info('RAG-ингестия %s#%s пропущена: лок занят другой сессией',
                                collection, source_id)
                    return
                chunker = getattr(self, self.COLLECTIONS[collection])
                docs = chunker(source_id)
                if not docs:
                    self.delete_by_source(collection, source_id)
                    return
                self.upsert(collection, source_id, docs)
        except Exception:
            logger.exception('RAG-ингестия провалилась: %s#%s', collection, source_id)

    # --- advisory lock ---

    # Postgres advisory-lock — сессионный: держится до конца транзакции или
    # явного unlock. Ключ выводится из коллекции, чтобы разные коллекции
    # не блокировали друг друга.
    LOCK_NAMESPACE = 0x52414700  # 'RAG\0'

    def _lock_key(self, collection):
        digest = 0
        for ch in collection:
            digest = (digest * 31 + ord(ch)) & 0xFFFFFFFF
        return self.LOCK_NAMESPACE + digest

    def _try_advisory_lock(self, collection):
        """Пытается взять advisory-lock на коллекцию.

        gunicorn работает с `--workers 2`: без лока оба воркера эмбеддят один
        и тот же снапшот — CPU сгорает вдвое впустую (идемпотентный upsert
        дубли не создаст). Воркер, не взявший лок, задачу пропускает.

        Используется `pg_try_advisory_xact_lock`, а не `pg_try_advisory_lock`:
        session-level лок держится до закрытия СОЕДИНЕНИЯ, а соединение
        возвращается в пул с локом — блокировка утекает навсегда и блокирует
        все последующие индексации этой коллекции. xact-lock освобождается
        на commit/rollback — ровно там, где нужно.

        Возвращает True, если лок взят (или отключён), False — если занят.
        """
        from shared.config import Config

        if not getattr(Config, 'RAG_INGESTION_LOCK', True):
            return True
        try:
            acquired = db.session.execute(
                db.text('SELECT pg_try_advisory_xact_lock(:key)'),
                {'key': self._lock_key(collection)},
            ).scalar()
            return bool(acquired)
        except Exception:
            # Нет advisory-lock (например, другая БД) — не блокируем индексацию,
            # но и не молчим: двойная работа возможна.
            logger.warning('Не удалось взять advisory-lock для %s, '
                           'индексация продолжится без защиты', collection)
            return True

    # --- запись ---

    def upsert(self, collection, source_id, docs):
        """Идемпотентная замена: старые чанки этой пары (коллекция, source_id)
        удаляются, новые вставляются. Повторный прогон не плодит дубли."""
        texts = [d['chunk_text'] for d in docs]
        embeddings = self.embedder.encode_passages(texts)

        RagDocument.query.filter_by(
            collection=collection, source_id=source_id
        ).delete(synchronize_session=False)
        db.session.flush()

        for doc, emb in zip(docs, embeddings):
            db.session.add(RagDocument(
                collection=collection,
                source_id=source_id,
                user_id=doc.get('user_id'),
                is_public=doc.get('is_public', True),
                chunk_text=doc['chunk_text'],
                chunk_meta=doc.get('chunk_meta', {}),
                embedding=emb,
                embedding_model=self.embedder.model_name,
            ))
        db.session.commit()
        logger.info('RAG: %s#%s → %d чанков', collection, source_id, len(docs))

    def delete_by_source(self, collection, source_id):
        RagDocument.query.filter_by(
            collection=collection, source_id=source_id
        ).delete(synchronize_session=False)
        db.session.commit()

    def prune_collection(self, collection, keep_ids):
        """Удалить чанки источников, которых больше нет в наборе.

        `upsert` перезаписывает только те источники, которые пришли в прогоне.
        Если источник исчез из данных (удалённый снапшот, погашенное правило),
        его старые чанки остаются в индексе и продолжают находиться поиском —
        советник цитирует то, чего в базе уже нет. Поэтому после обхода
        коллекции всё, чего в наборе не было, вычищается.

        `keep_ids` — идентификаторы, которые в этом прогоне обработаны. Пустой
        набор означает «источников не осталось вовсе», и коллекция чистится
        целиком.
        """
        query = RagDocument.query.filter(RagDocument.collection == collection)
        keep = [int(i) for i in keep_ids]
        if keep:
            query = query.filter(~RagDocument.source_id.in_(keep))
        deleted = query.delete(synchronize_session=False)
        db.session.commit()
        if deleted:
            logger.info('RAG: %s — удалено %d осиротевших чанков', collection,
                        deleted)
        return deleted

    # --- загрузка исходных данных ---

    def _load_processed_json(self, snapshot_id):
        """Достаёт обработанный JSON персонажа из снапшота или трека."""
        from shared.models.character_snapshot import CharacterSnapshot
        from shared.models.improvement_track import ImprovementTrack

        snap = CharacterSnapshot.query.get(snapshot_id)
        if snap and snap.snapshot_data:
            data = self._parse(snap.snapshot_data)
            if data is not None:
                data['__user_id'] = snap.user_id
                return data

        track = ImprovementTrack.query.get(snapshot_id)
        if track and track.source_snapshot:
            data = self._parse(track.source_snapshot)
            if data is not None:
                data['__user_id'] = track.user_id
                return data
        return None

    @staticmethod
    def _parse(raw):
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return data if isinstance(data, dict) else None

    # --- чанкеры ---

    def _chunk_snapshot(self, snapshot_id):
        """Общий образ персонажа: раса, ранг, класс, ключевые статы."""
        from shared.models.character_snapshot import CharacterSnapshot

        snap = CharacterSnapshot.query.get(snapshot_id)
        if not snap:
            return []
        data = self._load_processed_json(snapshot_id) or {}

        parts = []
        if snap.nick:
            parts.append(f'Персонаж: {snap.nick}.')
        if snap.name:
            parts.append(f'Имя: {snap.name}.')
        if snap.race:
            parts.append(f'Раса: {snap.race}.')
        if snap.rank:
            parts.append(f'Ранг: {snap.rank}.')
        if snap.clan:
            parts.append(f'Клан: {snap.clan}.')

        level = data.get('level') or (data.get('flashvars_extra') or {}).get('level')
        if level:
            parts.append(f'Уровень: {level}.')

        main_stats = data.get('main_stats') or {}
        if isinstance(main_stats, dict) and main_stats:
            top = sorted(main_stats.items(), key=lambda kv: _num(kv[1]), reverse=True)[:6]
            parts.append('Основные характеристики: ' + '; '.join(
                f'{k} {_num(v)}' for k, v in top) + '.')

        combat = data.get('combat_stats') or {}
        if isinstance(combat, dict) and combat:
            parts.append('Боевые характеристики: ' + '; '.join(
                f'{k} {_num(v)}' for k, v in combat.items()) + '.')

        sets = data.get('sets') or {}
        if isinstance(sets, dict) and sets:
            parts.append('Сеты: ' + '; '.join(str(k) for k in sets) + '.')

        if not parts:
            return []

        return [{
            'chunk_text': ' '.join(parts)[:2000],
            'chunk_meta': {
                'nick': snap.nick,
                'race': snap.race,
                'rank': snap.rank,
                'level_bucket': _level_bucket(level),
                'main_stat_profile': list(main_stats.keys())[:8] if isinstance(main_stats, dict) else [],
            },
            'user_id': snap.user_id,
            'is_public': False,
        }]

    def _chunk_snapshot_equipment(self, snapshot_id):
        """Экипировка из snapshot_data.equipment_by_kind (НЕ equipment_item).

        Структура equipment_by_kind:
          {'Кираса': [ {title, quality, level, set, rune, skills, ...} ],
           'Вещи стиля': { 'Подвид': [items] }}   ← вложенная ветка
        """
        data = self._load_processed_json(snapshot_id)
        if not data:
            return []

        equipment = data.get('equipment_by_kind') or {}
        if not isinstance(equipment, dict):
            return []

        chunks = []
        for slot, node in equipment.items():
            if isinstance(node, dict):
                # Вложенная структура: 'Вещи стиля' → {подвид: [items]}
                for sub_kind, items in node.items():
                    chunks.extend(self._chunk_items(slot, sub_kind, items, data))
            else:
                chunks.extend(self._chunk_items(slot, slot, node or [], data))
        return chunks

    def _chunk_items(self, slot, sub_kind, items, data):
        chunks = []
        for idx, item in enumerate(items or []):
            if not isinstance(item, dict):
                continue
            quality = item.get('quality', {})
            quality_name = quality.get('name', '') if isinstance(quality, dict) else str(quality or '')

            parts = [
                f'Предмет: {item.get("title", "")}.',
                f'Слот: {slot}' + (f' ({sub_kind})' if sub_kind != slot else '') + '.',
            ]
            if quality_name:
                parts.append(f'Качество: {quality_name}.')
            if item.get('level'):
                parts.append(f'Уровень: {item["level"]}.')
            if item.get('star_level'):
                parts.append(f'Звёзды: {item["star_level"]}.')
            if item.get('set'):
                parts.append(f'Сет: {item["set"]}.')
            if item.get('trend'):
                parts.append(f'Стиль: {item["trend"]}.')
            for field, label in (('rune', 'Руна'), ('rune2', 'Руна 2'),
                                 ('runicSetting', 'Рунная связка'),
                                 ('plate', 'Пластина'), ('stone', 'Камень'),
                                 ('lacquer', 'Лак'), ('enhancement', 'Усиление')):
                if item.get(field):
                    parts.append(f'{label}: {item[field]}.')
            skills = item.get('skills') or []
            if isinstance(skills, list) and skills:
                rendered = '; '.join(
                    f'{s.get("title", "")} {s.get("value", "")}'
                    for s in skills[:12] if isinstance(s, dict)
                )
                if rendered:
                    parts.append(f'Характеристики: {rendered}.')

            chunks.append({
                'chunk_text': ' '.join(parts)[:2000],
                'chunk_meta': {
                    'slot': slot,
                    'sub_kind': sub_kind,
                    'title': item.get('title', ''),
                    'quality': quality_name,
                    'set_name': item.get('set', ''),
                    'star_level': item.get('star_level', 0),
                    'level': item.get('level', ''),
                    'item_index': idx,
                    'has_runes': bool(item.get('rune') or item.get('rune2')),
                },
                'user_id': data.get('__user_id'),
                'is_public': False,
            })
        return chunks

    def _chunk_track(self, track_id):
        """Трек улучшения: персонаж, цель, прогресс, фазы."""
        from shared.models.improvement_track import ImprovementTrack

        track = ImprovementTrack.query.get(track_id)
        if not track:
            return []

        parts = [f'Трек улучшения персонажа {track.character_nick}.']
        if track.target_type:
            parts.append(f'Тип цели: {track.target_type}.')
        if track.target_ref:
            parts.append(f'Цель: {track.target_ref}.')
        if track.total_progress:
            parts.append(f'Прогресс: {round(track.total_progress, 1)}%.')
        if track.power_gap:
            parts.append(f'Разрыв силы: {round(track.power_gap, 1)}.')

        steps = []
        try:
            steps = json.loads(track.track_data) if track.track_data else []
        except (ValueError, TypeError):
            steps = []
        if isinstance(steps, list) and steps:
            titles = []
            for step in steps[:10]:
                if isinstance(step, dict):
                    titles.append(str(step.get('title') or step.get('name') or ''))
                elif isinstance(step, str):
                    titles.append(step)
            titles = [t for t in titles if t]
            if titles:
                parts.append('Шаги: ' + '; '.join(titles) + '.')

        phases = []
        try:
            phases = json.loads(track.phases_data) if track.phases_data else []
        except (ValueError, TypeError):
            phases = []
        if isinstance(phases, list) and phases:
            names = [str(p.get('title') or p.get('name') or '') for p in phases[:10]
                     if isinstance(p, dict)]
            names = [n for n in names if n]
            if names:
                parts.append('Фазы: ' + '; '.join(names) + '.')

        return [{
            'chunk_text': ' '.join(parts)[:2000],
            'chunk_meta': {
                'character_nick': track.character_nick,
                'target_type': track.target_type,
                'total_progress': track.total_progress,
                'power_gap': track.power_gap,
                'step_count': len(steps) if isinstance(steps, list) else 0,
                'phase_count': len(phases) if isinstance(phases, list) else 0,
            },
            'user_id': track.user_id,
            'is_public': False,
        }]

    def _chunk_game_rule(self, rule_id):
        """Правила игры. Источник — таблица game_rule (заполняется вручную)."""
        from shared.models.game_rule import GameRule

        rule = GameRule.query.get(rule_id)
        if not rule or not rule.is_active:
            return []
        parts = [f'Правило: {rule.title}.']
        if rule.category:
            parts.append(f'Категория: {rule.category}.')
        if rule.content:
            parts.append(str(rule.content))
        if rule.source_url:
            # Источник попадает в чанк: советник может сослаться на страницу,
            # на которой правило проверено, а не только на формулировку.
            parts.append(f'Источник: {rule.source_url}')
        return [{
            'chunk_text': ' '.join(parts)[:2000],
            'chunk_meta': {'category': rule.category, 'title': rule.title,
                           'source_url': rule.source_url},
            'user_id': None,
            'is_public': True,
        }]

    def _chunk_reference_build(self, build_id):
        """Эталонные билды. Источник — таблица reference_build."""
        from shared.models.game_rule import ReferenceBuild

        build = ReferenceBuild.query.get(build_id)
        if not build:
            return []
        parts = [f'Эталонный билд: {build.name}.']
        if build.description:
            parts.append(str(build.description))
        if build.stats:
            parts.append('Характеристики: ' + str(build.stats) + '.')
        return [{
            'chunk_text': ' '.join(parts)[:2000],
            'chunk_meta': {'name': build.name, 'category': getattr(build, 'category', '')},
            'user_id': None,
            'is_public': True,
        }]

    def _chunk_dwar_catalog(self, cache_id):
        """Каталог предметов dwar.ru. Источник — таблица dwar_cache (Фаза 3).

        Коллекция публичная (`is_public=True`, `user_id=None`): это
        справочные данные игры, а не данные игроков. В самой таблице
        `dwar_cache` персональных полей нет вовсе.
        """
        try:
            from shared.models.dwar_cache import DwarCache
        except ImportError:
            logger.info('Каталог dwar недоступен: модель DwarCache появится в Фазе 3')
            return []

        item = DwarCache.query.get(cache_id)
        if not item:
            return []

        parts = [f'Предмет dwar.ru: {item.title}.']
        if item.slot_type:
            parts.append(f'Слот: {item.slot_type}.')
        if item.quality:
            parts.append(f'Качество: {item.quality}.')
        if item.trend:
            parts.append(f'Стиль боя: {item.trend}.')
        if item.set_name:
            parts.append(f'Сет: {item.set_name}.')
        if item.enchantment_level:
            parts.append(f'Закалка: +{item.enchantment_level}.')
        if item.required_level is not None:
            parts.append(f'Требуемый уровень: {item.required_level}.')

        # Характеристики — из parsed_data. У ШАБЛОНА (artikul_id) их нет
        # вовсе (skills=null): характеристики есть только у экземпляра.
        # Поэтому блок может оказаться пустым — это нормально.
        skills = (item.parsed_data or {}).get('skills') or []
        skill_parts = []
        for skill in skills:
            if not isinstance(skill, dict):
                continue
            name = skill.get('title', '').strip()
            value = skill.get('value', '').strip()
            if name and value:
                skill_parts.append(f'{name} {value}')
        if skill_parts:
            parts.append('Характеристики: ' + ', '.join(skill_parts) + '.')

        # Описание предмета — есть у шаблона и отвечает на вопрос
        # «что это за вещь», который по одному названию не решается.
        description = (item.parsed_data or {}).get('desc') or ''
        description = clean_html(description)
        if description:
            parts.append(f'Описание: {description}')

        return [{
            'chunk_text': ' '.join(parts)[:2000],
            'chunk_meta': {
                'slot': item.slot_type,
                'quality': item.quality,
                'set_name': item.set_name,
                'external_id': item.external_id,
                'enchantment_level': item.enchantment_level,
                'trend': item.trend,
                'required_level': item.required_level,
            },
            'user_id': None,
            'is_public': True,
        }]

    def _chunk_skill(self, skill_id):
        """Навык: имя, описание, назначение. Используется как контекст
        «какие сценарии вообще бывают»."""
        from shared.models.skill import Skill

        skill = Skill.query.get(skill_id)
        if not skill:
            return []
        parts = [f'Навык: {skill.name}.']
        if skill.slug:
            parts.append(f'Идентификатор: {skill.slug}.')
        if skill.description:
            parts.append(str(skill.description))
        # Приватность по правилам проекта: навык публикуется только после
        # одобрения админом. Неодобренный (или приватный) навык НЕ должен
        # попадать в общую выдачу — иначе его содержимое утечёт.
        is_public = bool(skill.is_public and skill.approved_by_admin)
        return [{
            'chunk_text': ' '.join(parts)[:2000],
            'chunk_meta': {
                'slug': skill.slug,
                'name': skill.name,
                'is_system': skill.is_system,
                'rag_collections': skill.rag_collections or [],
            },
            'user_id': None if is_public else skill.author_user_id,
            'is_public': is_public,
        }]


def _num(value):
    try:
        return int(str(value).replace(' ', '').replace(',', ''))
    except (ValueError, TypeError):
        return 0


def _level_bucket(level):
    if not level:
        return ''
    try:
        n = int(str(level).replace(' ', '').replace(',', ''))
    except (ValueError, TypeError):
        return ''
    bucket = (n // 10) * 10
    return f'{bucket}-{bucket + 9}'


_ingestion = None
_ingestion_lock = threading.Lock()


def get_rag_ingestion():
    global _ingestion
    if _ingestion is None:
        with _ingestion_lock:
            if _ingestion is None:
                _ingestion = RagIngestionService()
    return _ingestion
