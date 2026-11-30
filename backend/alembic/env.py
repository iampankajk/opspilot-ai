import os

from alembic import context
from sqlalchemy import create_engine

from app.config import Settings
from app.models import Base

target_metadata = Base.metadata


def migration_timeouts() -> tuple[int, int]:
    try:
        lock_ms = int(os.environ.get("MIGRATION_LOCK_TIMEOUT_MS", "5000"))
        statement_ms = int(os.environ.get("MIGRATION_STATEMENT_TIMEOUT_MS", "120000"))
        if 0 < lock_ms < statement_ms <= 600_000:
            return lock_ms, statement_ms
    except ValueError:
        pass
    raise ValueError(
        "Migration timeouts must satisfy 0 < MIGRATION_LOCK_TIMEOUT_MS "
        "< MIGRATION_STATEMENT_TIMEOUT_MS <= 600000"
    )


def run_migrations() -> None:
    lock_ms, statement_ms = migration_timeouts()
    with context.begin_transaction():
        context.execute(f"SET LOCAL lock_timeout = {lock_ms}")
        context.execute(f"SET LOCAL statement_timeout = {statement_ms}")
        context.run_migrations()


def run_migrations_offline() -> None:
    # No real credential is needed to generate reviewable PostgreSQL SQL.
    context.configure(
        url="postgresql+psycopg://",
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    run_migrations()


def run_migrations_online() -> None:
    settings = Settings.from_env()
    engine = create_engine(
        settings.database_url.get_secret_value(),
        hide_parameters=True,
        pool_timeout=3,
        connect_args={"connect_timeout": 3},
    )
    try:
        with engine.connect() as connection:
            context.configure(
                connection=connection, target_metadata=target_metadata, compare_type=True
            )
            run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
