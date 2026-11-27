import pytest
import sys
import os
import json
import bcrypt
import psycopg2

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_app import create_test_app
from shared.models import db
from shared.models.user import User
from shared.rbac.models import SessionToken
from shared.config import Config
from datetime import datetime, timezone, timedelta
import secrets


FIXTURES_DIR = os.path.join(os.path.dirname(__file__), 'fixtures')


def _recreate_test_db():
    """Drop and recreate the test database to ensure clean state."""
    test_db_url = os.environ.get(
        'TEST_DATABASE_URL',
        'postgresql://dwar:change-me-in-production@postgres:5432/dwar_rater_test'
    )
    parts = test_db_url.replace('postgresql://', '').split('@')
    user_pass = parts[0].split(':')
    host_db = parts[1].split('/')
    host_port = host_db[0].split(':')

    # Connect to postgres database to drop/create test db
    conn = psycopg2.connect(
        host=host_port[0],
        port=int(host_port[1]) if len(host_port) > 1 else 5432,
        dbname='postgres',
        user=user_pass[0],
        password=user_pass[1]
    )
    conn.autocommit = True
    test_db_name = host_db[1]

    with conn.cursor() as cur:
        # Terminate all connections to test db
        cur.execute(f"""
            SELECT pg_terminate_backend(pg_stat_activity.pid)
            FROM pg_stat_activity
            WHERE pg_stat_activity.datname = '{test_db_name}'
            AND pid <> pg_backend_pid()
        """)
        cur.execute(f"DROP DATABASE IF EXISTS {test_db_name}")
        cur.execute(f"CREATE DATABASE {test_db_name}")

    conn.close()

    # Расширение pgvector живёт в конкретной БД, а не в кластере:
    # CREATE DATABASE берёт шаблон template1, где vector нет. Без этого
    # db.create_all() падает на колонке vector(1024) с UndefinedObject:
    # type "vector" does not exist, и транзакция остаётся aborted —
    # падает весь setup фикстуры.
    # Подключаться нужно именно к новой БД: на соединении к 'postgres'
    # расширение создалось бы в ней, а не в тестовой.
    test_conn = psycopg2.connect(
        host=host_port[0],
        port=int(host_port[1]) if len(host_port) > 1 else 5432,
        dbname=test_db_name,
        user=user_pass[0],
        password=user_pass[1]
    )
    test_conn.autocommit = True
    with test_conn.cursor() as cur:
        cur.execute('CREATE EXTENSION IF NOT EXISTS vector')
    test_conn.close()


@pytest.fixture(scope='session', autouse=True)
def session_setup():
    """Recreate test database once per test session."""
    _recreate_test_db()
    yield


def _create_token(user_id, hours=24):
    """Create a session token for a user and return the token string."""
    token = secrets.token_hex(32)
    session = SessionToken(
        user_id=user_id,
        token_hash=SessionToken.hash_token(token),
        expires_at=datetime.now(timezone.utc) + timedelta(hours=hours),
    )
    db.session.add(session)
    db.session.commit()
    return token


def _truncate_all():
    """Truncate all tables between tests.

    Uses CASCADE to handle FK dependencies.
    """
    try:
        db.session.execute(db.text('TRUNCATE TABLE audit_log, user_permission, role_permission, session_token, equipment_item, compare_character, improvement_track, analysis_log, treasury_operations, tax_carryover, treasury_month_close, treasury_anomaly_mute, clan_member_info, clan_chat_message, clan_chat_room, clan_member, character_snapshot, character_cache, closed_profiles, clan_info, clan, permission, app_user, role, leveling_scenario, rate_limit RESTART IDENTITY CASCADE'))
        db.session.commit()
    except Exception:
        db.session.rollback()


@pytest.fixture(autouse=True)
def reset_config():
    Config.ADMIN_USER = 'admin'
    Config.ADMIN_PASS = 'testpass'
    Config.AUTH_ENABLED = True
    # Disable rate limiting for tests (Config is already imported with
    # default RATE_LIMIT_MAX=30 at module load time; setting os.environ
    # here has no effect. Direct attribute override is required.)
    Config.RATE_LIMIT_MAX = 999999
    Config.RATE_LIMIT_WINDOW = 60
    yield


@pytest.fixture
def ctx(app):
    """App context для работы с ORM вне запроса.

    Общая фикстура: используется тестами RAG, которым нужен живой
    app context (db.session не работает без него). Раньше она была
    продублирована в трёх файлах — расхождение копий однажды дало бы
    разное поведение в разных тестах.
    """
    with app.app_context():
        yield app


@pytest.fixture
def app():
    test_db_url = os.environ.get(
        'TEST_DATABASE_URL',
        'postgresql://dwar:change-me-in-production@postgres:5432/dwar_rater_test'
    )
    os.environ['DATABASE_URL'] = test_db_url
    os.environ['AUTH_ENABLED'] = 'true'
    os.environ['ADMIN_USER'] = 'admin'
    os.environ['ADMIN_PASS'] = 'testpass'
    os.environ['SECRET_KEY'] = 'test-secret-key'

    Config.DATABASE_URL = test_db_url
    Config.SQLALCHEMY_DATABASE_URI = test_db_url
    Config.ADMIN_USER = 'admin'
    Config.ADMIN_PASS = 'testpass'
    Config.AUTH_ENABLED = True
    Config.RATE_LIMIT_MAX = 999999
    Config.RATE_LIMIT_WINDOW = 60

    app = create_test_app()
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()

        # Seed RBAC data (roles, permissions, role_permissions)
        from shared.rbac.seed import seed_all
        seed_all(db)
        db.session.commit()

        # Create or update test users
        admin = User.query.filter_by(username='admin').first()
        if admin:
            admin.password_hash = bcrypt.hashpw('testpass'.encode(), bcrypt.gensalt()).decode('utf-8')
            admin.role = 'admin'
            admin.is_active = True
        else:
            admin = User(
                username='admin',
                password_hash=bcrypt.hashpw('testpass'.encode(), bcrypt.gensalt()).decode('utf-8'),
                role='admin'
            )
            db.session.add(admin)

        user = User.query.filter_by(username='testuser').first()
        if user:
            user.password_hash = bcrypt.hashpw('testpass'.encode(), bcrypt.gensalt()).decode('utf-8')
            user.role = 'user'
            user.is_active = True
        else:
            user = User(
                username='testuser',
                password_hash=bcrypt.hashpw('testpass'.encode(), bcrypt.gensalt()).decode('utf-8'),
                role='user'
            )
            db.session.add(user)
        db.session.commit()

    yield app

    with app.app_context():
        _truncate_all()

    # The fixture is function-scoped, and create_test_app() calls db.init_app(),
    # which builds a NEW engine (with its own connection pool) for every app.
    # Nothing disposed the old ones, so pools piled up until the total number
    # of connections hit Postgres' max_connections=100 — after that
    # pool.connect() started failing and ~11 tests died in setup, at random
    # positions that changed from run to run.
    #
    # Disposing here closes the pool of THIS app's engine, so at most one pool
    # is alive at a time. The fixture stays function-scoped on purpose: several
    # tests deactivate or re-role the seeded users, and they rely on the
    # re-seeding that happens per test (see test_auth.py and test_user_role_fk.py).
    #
    # Both db.session and db.engine need an app context, hence the `with`.
    # The session itself is removed by flask-sqlalchemy's own teardown.
    with app.app_context():
        db.engine.dispose()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def admin_token(app):
    """Create a session token for the admin user. Returns the token string."""
    with app.app_context():
        admin = User.query.filter_by(username='admin').first()
        return _create_token(admin.id)


@pytest.fixture
def user_token(app):
    """Create a session token for the testuser. Returns the token string."""
    with app.app_context():
        user = User.query.filter_by(username='testuser').first()
        return _create_token(user.id)


@pytest.fixture
def admin_auth():
    """Legacy fixture for backward compatibility. Returns Basic Auth tuple."""
    return ('admin', 'testpass')


@pytest.fixture
def user_auth():
    """Legacy fixture for backward compatibility. Returns Basic Auth tuple."""
    return ('testuser', 'testpass')


@pytest.fixture
def admin_headers(admin_token):
    """HTTP headers with admin Bearer token."""
    return {'Authorization': f'Bearer {admin_token}'}


@pytest.fixture
def user_headers(user_token):
    """HTTP headers with user Bearer token."""
    return {'Authorization': f'Bearer {user_token}'}


@pytest.fixture
def treasurer_token(app):
    """Session token for a user holding the «Казначей» role."""
    with app.app_context():
        treasurer = User.query.filter_by(username='testtreasurer').first()
        if not treasurer:
            treasurer = User(
                username='testtreasurer',
                password_hash=bcrypt.hashpw('testpass'.encode(), bcrypt.gensalt()).decode('utf-8'),
                role='treasurer',
                is_active=True,
            )
            db.session.add(treasurer)
            db.session.commit()
        return _create_token(treasurer.id)


@pytest.fixture
def treasurer_headers(treasurer_token):
    """HTTP headers with treasurer Bearer token."""
    return {'Authorization': f'Bearer {treasurer_token}'}


@pytest.fixture
def fixture_data():
    def _load(name):
        path = os.path.join(FIXTURES_DIR, f'{name}.json')
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    return _load
