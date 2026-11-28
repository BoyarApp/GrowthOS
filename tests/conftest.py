"""Run every database-backed test on PostgreSQL when a test DSN is supplied."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url


@pytest.fixture(autouse=True)
def isolate_postgres(monkeypatch):
    dsn = os.getenv("GROWTHOS_TEST_DATABASE_URL")
    if not dsn:
        yield
        return
    import growthos.runtime
    from growthos.db import make_database

    schemas = []
    admin = create_engine(dsn)

    def database(url):
        if not url.startswith("sqlite"):
            return make_database(url)
        schema = "test_" + uuid4().hex
        with admin.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema}"'))
        schemas.append(schema)
        target = make_url(dsn).update_query_dict({"options": f"-csearch_path={schema}"})
        return make_database(target.render_as_string(hide_password=False))

    monkeypatch.setattr(growthos.runtime, "make_database", database)
    yield
    with admin.begin() as conn:
        for schema in schemas:
            conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    admin.dispose()
