import os
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(BASE_DIR, '.env'))

import bcrypt
from flask import Flask, request, jsonify, abort, g
from flask import render_template
from flask_cors import CORS

from shared.config import Config
from shared.models import db
from shared.models.user import User
from shared.models.compare_character import CompareCharacter
# Импорт моделей обязателен: db.create_all() создаёт только то, что импортировано.
# Модель, не импортированная здесь, не появляется в схеме (такой была ловушка
# с equipment_item: миграция создавала таблицу, create_all() — нет).
from shared.models.rag_document import RagDocument
from shared.models.skill import Skill, SkillRun
from shared.models.parser_signal import ParserSignal
from shared.models.game_rule import GameRule, ReferenceBuild
from shared.models.dwar_cache import DwarCache
from shared.models.feature_quota import FeatureQuota, UsageEvent
from shared.rbac.models import Permission, Role, RolePermission, UserPermission, SessionToken, AuditLog
from shared.middleware.rate_limiter import check_rate_limit
from shared.middleware.security import add_security_headers


def _handle_migration_failure(err):
    """A6: в проде провал миграции фатален — см. shared/services/migration_guard.py."""
    from shared.services.data_logger import data_logger
    from shared.services.migration_guard import handle_migration_failure

    handle_migration_failure(
        err,
        strict=Config.STRICT_MIGRATIONS,
        logger=data_logger,
        create_all=db.create_all,
    )


def _enforce_secrets():
    """A22: дефолтные секреты не должны проходить молча."""
    from shared.services.data_logger import data_logger
    from shared.config import enforce_secrets

    return enforce_secrets(Config.STRICT_SECRETS, logger=data_logger)


def _register_rag_hook(app):
    """RAG: авто-ингестия (снапшот/трек/навык → индекс).

    Выключена по умолчанию: хук поднимает поток, который грузит bge-m3
    (~1.9 ГБ RAM). На проде с 2.7 ГБ свободными это включается явно, через env.
    """
    if not Config.RAG_INGESTION_ENABLED:
        return False
    try:
        from shared.services.rag_hooks import register_rag_ingestion_hook
        return register_rag_ingestion_hook(app)
    except Exception:
        import logging as _logging
        _logging.getLogger(__name__).exception(
            'RAG: не удалось зарегистрировать хук авто-ингестии')
        return False


def create_app(run_startup: bool = True):
    """A30: единственная фабрика приложения.

    `run_startup=False` даёт то же приложение без стартовых шагов (миграции,
    сиды, создание админа) — это режим тестов. Раньше тесты шли против
    отдельной фабрики в `test_app.py`, где не выполнялась часть кода
    (`session_auth`, `security_checks`, обработчики ошибок), то есть проверяли
    не то приложение, что работает в проде.
    """
    app = Flask(
        __name__,
        static_folder=os.path.join(BASE_DIR, 'static'),
        template_folder=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates'),
    )
    app.config.from_object(Config)
    _enforce_secrets()

    cors = CORS(app, resources={r"/api/*": {"origins": Config.CORS_ORIGINS, "supports_credentials": True}})

    db.init_app(app)

    from features.auth.routes import auth_bp
    from features.analyze.routes import analyze_bp
    from features.snapshots.routes import snapshots_bp
    from features.health.routes import health_bp
    from features.scenarios.routes import scenarios_bp
    from features.tracks.routes import tracks_bp
    from features.clans.routes import clans_bp
    from features.clan_info.routes import clan_info_bp
    from features.compare.routes import compare_bp
    from features.closed_profiles.routes import closed_profiles_bp
    from features.character.routes import character_bp
    from features.admin.routes import admin_bp
    from features.quota.routes import quota_bp
    from features.export.routes import export_bp
    from features.version.routes import version_bp
    from features.about.routes import about_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(analyze_bp)
    app.register_blueprint(snapshots_bp)
    app.register_blueprint(health_bp)
    app.register_blueprint(scenarios_bp)
    app.register_blueprint(tracks_bp)
    app.register_blueprint(clans_bp)
    app.register_blueprint(clan_info_bp)
    app.register_blueprint(compare_bp)
    app.register_blueprint(closed_profiles_bp)
    app.register_blueprint(character_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(quota_bp)
    app.register_blueprint(export_bp)
    app.register_blueprint(version_bp)
    app.register_blueprint(about_bp)

    @app.route('/')
    def index():
        return render_template('index.html')

    @app.route('/apidocs')
    def apidocs():
        return render_template('apidocs.html')

    # A23: спецификация намеренно публичная — на ней держится открытый
    # /apidocs (Swagger UI грузит её из браузера без токена). Секретов в
    # файле нет, только описания маршрутов. Решение зафиксировано тестом
    # tests/test_openapi_public.py и описано в README.
    @app.route('/api/openapi.yaml')
    def openapi_spec():
        spec_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docs', 'openapi.yaml')
        if not os.path.exists(spec_path):
            spec_path = os.path.join(BASE_DIR, 'backend', 'docs', 'openapi.yaml')
        with open(spec_path, 'r', encoding='utf-8') as f:
            return f.read(), 200, {'Content-Type': 'text/yaml'}

    @app.before_request
    def session_auth():
        """Validate Bearer token and set g.current_user + g.user_perms."""
        auth_header = request.headers.get('Authorization', '')
        if auth_header.startswith('Bearer '):
            token = auth_header[7:]
            from shared.rbac.models import SessionToken
            from shared.rbac import load_user_permissions
            session = SessionToken.find_by_token(token)
            if session and not session.is_expired:
                g.current_user = session.user
                g.current_session = session
                g.user_perms = load_user_permissions(session.user)
                return
            # Token invalid or expired
            if request.path.startswith('/api/admin/') or request.path.startswith('/api/auth/'):
                return jsonify({'error': 'Сессия истекла'}), 401

    @app.before_request
    def security_checks():
        if request.path in ('/api/login', '/api/auth/login', '/api/auth/login/2fa', '/api/auth/logout', '/api/auth/change-password', '/', '/api/health', '/apidocs', '/api/openapi.yaml') or request.path.startswith('/static/'):
            return
        if request.method == 'OPTIONS':
            return
        if not check_rate_limit(Config.RATE_LIMIT_MAX, Config.RATE_LIMIT_WINDOW, user_id=(getattr(g, 'current_user', None).id if getattr(g, 'current_user', None) else None)):
            response = jsonify({'error': 'Слишком много запросов. Подождите.'})
            response.status_code = 429
            return response
        if request.method == 'POST':
            content_type = request.content_type or ''
            if 'application/json' not in content_type:
                abort(415)

    @app.after_request
    def after_request(response):
        return add_security_headers(response)

    # A30: тестовый режим — то же приложение без миграций, сидов и создания
    # администратора (этим занимается conftest). Дальше стартовые шаги не идут.
    if not run_startup:
        from shared.middleware.proxy import install_proxy_fix
        install_proxy_fix(app)
        _register_rag_hook(app)
        return app

    with app.app_context():
        from shared.services.data_logger import data_logger
        import logging

        instance_dir = os.path.join(BASE_DIR, 'backend', 'instance')
        # A62: в контейнере код лежит в /app, поэтому BASE_DIR = '/', и путь
        # превращался в /backend/instance — каталог, которого в образе нет.
        # Под root он молча создавался; под непривилегированным пользователем это
        # PermissionError на старте. Поэтому если родителя нет — берём каталог
        # самого приложения (как уже сделано для alembic.ini ниже).
        if not os.path.isdir(os.path.dirname(instance_dir)):
            instance_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance')
        os.makedirs(instance_dir, exist_ok=True)
        data_logger.info(f'Instance directory: {instance_dir}')

        db_path = db.engine.url.database
        db_exists = os.path.exists(db_path) if db_path else False
        db_size = os.path.getsize(db_path) if db_path and db_exists else 0

        data_logger.info('=== APPLICATION STARTUP ===')
        data_logger.info(f'Database path: {os.path.abspath(db_path) if db_path else "unknown"}')
        data_logger.info(f'Database exists: {db_exists}')
        data_logger.info(f'Database size: {db_size / 1024 / 1024:.2f} MB')
        data_logger.info(f'DATABASE_URL: {Config.DATABASE_URL}')

        try:
            import fcntl
            _has_fcntl = True
        except ImportError:
            _has_fcntl = False

        if _has_fcntl:
            lock_path = os.path.join(instance_dir, '.migration.lock')
            migration_lock = open(lock_path, 'w')
            try:
                fcntl.flock(migration_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                data_logger.info('Alembic: another worker is running migrations, waiting...')
                import time
                time.sleep(3)
                migration_lock.close()
                migration_lock = None

            if migration_lock:
                try:
                    from alembic.config import Config as AlembicConfig
                    from alembic import command
                    from alembic.script import ScriptDirectory
                    from alembic.runtime.migration import MigrationContext
                    alembic_ini = os.path.join(BASE_DIR, 'backend', 'alembic.ini')
                    if not os.path.exists(alembic_ini):
                        alembic_ini = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'alembic.ini')
                    alembic_cfg = AlembicConfig(alembic_ini)
                    alembic_cfg.set_main_option('sqlalchemy.url', Config.DATABASE_URL)

                    with db.engine.connect() as conn:
                        context = MigrationContext.configure(conn)
                        # Sanitize alembic_version: the legacy deploy-time
                        # INSERT could leave duplicate rows (no PK) which make
                        # alembic see "more than one head" and silently fall
                        # back to db.create_all(). Keep only the newest row.
                        try:
                            rows = conn.execute(db.text(
                                "SELECT version_num FROM alembic_version"
                            )).fetchall()
                            if len(rows) > 1:
                                revisions = {r[0] for r in rows}
                                script_pre = ScriptDirectory.from_config(alembic_cfg)
                                order = [wr.revision for wr in script_pre.walk_revisions()]
                                # keep the revision closest to head
                                best = max(revisions, key=order.index)
                                conn.execute(db.text(
                                    "DELETE FROM alembic_version WHERE version_num <> :keep"
                                ), {'keep': best})
                                conn.commit()
                                data_logger.warning(
                                    f'Alembic: sanitized {len(rows) - 1} duplicate version rows, kept {best}')
                        except Exception as sanitize_err:
                            data_logger.warning(f'Alembic: version sanitize skipped: {sanitize_err}')

                        current_rev = context.get_current_revision()
                        script = ScriptDirectory.from_config(alembic_cfg)
                        head_rev = script.get_current_head()
                        if current_rev != head_rev:
                            # Pre-migration backup
                            data_logger.info('Alembic: creating pre-migration backup...')
                            try:
                                from shared.services.pre_migration_backup import create_pre_migration_backup
                                # A14: pg_dump пишется в файл с проверкой кода возврата. Раньше
                                # вывод уходил в память и терялся, а в лог писалось «created».
                                _dump_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance', 'pre_migration')
                                create_pre_migration_backup(_dump_dir, logger=data_logger)
                            except Exception as backup_err:
                                data_logger.warning(f'Alembic: pre-migration backup failed: {backup_err}')

                            command.upgrade(alembic_cfg, 'head')
                            data_logger.info(f'Alembic: upgraded {current_rev} -> {head_rev}')

                            # Post-migration integrity check
                            try:
                                with db.engine.connect() as check_conn:
                                    result = check_conn.execute(db.text("SELECT COUNT(*) FROM app_user"))
                                    user_count = result.scalar()
                                    data_logger.info(f'Alembic: post-migration check - {user_count} users in app_user')
                            except Exception as check_err:
                                data_logger.warning(f'Alembic: post-migration integrity check failed: {check_err}')
                        else:
                            data_logger.info(f'Alembic: already at revision {head_rev}')
                except Exception as e:
                    _handle_migration_failure(e)
                finally:
                    fcntl.flock(migration_lock, fcntl.LOCK_UN)
                    migration_lock.close()
        else:
            try:
                from alembic.config import Config as AlembicConfig
                from alembic import command
                from alembic.script import ScriptDirectory
                from alembic.runtime.migration import MigrationContext
                alembic_ini = os.path.join(BASE_DIR, 'backend', 'alembic.ini')
                if not os.path.exists(alembic_ini):
                    alembic_ini = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'alembic.ini')
                alembic_cfg = AlembicConfig(alembic_ini)
                alembic_cfg.set_main_option('sqlalchemy.url', Config.DATABASE_URL)

                with db.engine.connect() as conn:
                    context = MigrationContext.configure(conn)
                    # Sanitize alembic_version (same as Docker branch above)
                    try:
                        rows = conn.execute(db.text(
                            "SELECT version_num FROM alembic_version"
                        )).fetchall()
                        if len(rows) > 1:
                            revisions = {r[0] for r in rows}
                            script_pre = ScriptDirectory.from_config(alembic_cfg)
                            order = [wr.revision for wr in script_pre.walk_revisions()]
                            best = max(revisions, key=order.index)
                            conn.execute(db.text(
                                "DELETE FROM alembic_version WHERE version_num <> :keep"
                            ), {'keep': best})
                            conn.commit()
                            data_logger.warning(
                                f'Alembic: sanitized {len(rows) - 1} duplicate version rows, kept {best}')
                    except Exception as sanitize_err:
                        data_logger.warning(f'Alembic: version sanitize skipped: {sanitize_err}')

                    current_rev = context.get_current_revision()
                    script = ScriptDirectory.from_config(alembic_cfg)
                    head_rev = script.get_current_head()
                    if current_rev != head_rev:
                        data_logger.info('Alembic: creating pre-migration backup...')
                        try:
                            from shared.services.pre_migration_backup import create_pre_migration_backup
                            # A14: pg_dump пишется в файл с проверкой кода возврата. Раньше
                            # вывод уходил в память и терялся, а в лог писалось «created».
                            _dump_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance', 'pre_migration')
                            create_pre_migration_backup(_dump_dir, logger=data_logger)
                        except Exception as backup_err:
                            data_logger.warning(f'Alembic: pre-migration backup failed: {backup_err}')

                        command.upgrade(alembic_cfg, 'head')
                        data_logger.info(f'Alembic: upgraded {current_rev} -> {head_rev}')

                        try:
                            with db.engine.connect() as check_conn:
                                result = check_conn.execute(db.text("SELECT COUNT(*) FROM app_user"))
                                user_count = result.scalar()
                                data_logger.info(f'Alembic: post-migration check - {user_count} users in app_user')
                        except Exception as check_err:
                            data_logger.warning(f'Alembic: post-migration integrity check failed: {check_err}')
                    else:
                        data_logger.info(f'Alembic: already at revision {head_rev}')
            except Exception as e:
                _handle_migration_failure(e)

        from shared.models.clan_info import ClanMemberInfo, ClanInfo
        member_count = ClanMemberInfo.query.filter_by(is_deleted=False).count()
        clan_count = ClanInfo.query.count()
        data_logger.info(f'Database state: {clan_count} clans, {member_count} active members')

        # RBAC: seed roles, permissions, role_permissions
        from shared.rbac.seed import seed_all
        seed_all(db)
        db.session.commit()
        data_logger.info('RBAC: seed data loaded')

        # RBAC: sync registered permissions with DB
        from shared.rbac import sync_permissions
        sync_permissions(db)
        db.session.commit()
        data_logger.info('RBAC: permissions synced')

        data_logger.info('=== STARTUP COMPLETE ===')
        data_logger.info('')

    # A5: бэкенд в проде стоит за nginx (bridge-сеть dwar-net), поэтому
    # request.remote_addr без ProxyFix — это IP nginx, а не клиента.
    from shared.middleware.proxy import install_proxy_fix
    install_proxy_fix(app)

    _register_rag_hook(app)

    return app


if os.environ.get('CLI_MODE') != 'true':
    app = create_app()

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=app.config.get('APP_HTTP_PORT', 5000))