from alembic import context
from sqlalchemy import create_engine, pool

from growthos.config import Settings
from growthos.db import Base
import growthos.models  # noqa: F401
import growthos.auth_models  # noqa: F401
import growthos.consent_models  # noqa: F401

target_metadata = Base.metadata


def run_migrations(connection):
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(
        url=Settings().database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    connection = context.config.attributes.get("connection")
    if connection is not None:
        # Programmatic callers own this connection and its isolated transaction.
        run_migrations(connection)
    else:
        connectable = create_engine(Settings().database_url, poolclass=pool.NullPool)
        try:
            with connectable.connect() as connection:
                run_migrations(connection)
        finally:
            connectable.dispose()
