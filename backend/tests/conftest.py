"""Keep developer environment overrides out of configuration tests, and provide
disposable PostgreSQL schemas for integration tests."""

import os
from collections.abc import Iterator
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.pool import NullPool

from app.core.config import BACKEND_DIR, Settings, get_settings
from app.db.database import Database


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def isolate_settings_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in list(os.environ):
        if name.lower() in Settings.model_fields:
            monkeypatch.delenv(name)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def empty_engine() -> Iterator[Engine]:
    settings = Settings(_env_file=None, database_url=os.environ["TEST_DATABASE_URL"])
    database = Database(settings.database_url)
    assert database.engine is not None
    schema = "gitfox_test_" + uuid4().hex
    engine = None
    created = False
    try:
        with database.engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        created = True
        url = make_url(str(settings.database_url)).set(drivername="postgresql+psycopg")
        engine = create_engine(
            url,
            poolclass=NullPool,
            connect_args={
                "connect_timeout": 3,
                "options": f"-c search_path={schema} -c statement_timeout=5000",
            },
            hide_parameters=True,
        )
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if created:
            # Drop only this test's generated schema; application tables stay untouched.
            with database.engine.begin() as connection:
                connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        database.close()


@pytest.fixture
def migrated_engine(empty_engine: Engine) -> Engine:
    with empty_engine.begin() as connection:
        config = Config(str(BACKEND_DIR / "alembic.ini"))
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
    return empty_engine
