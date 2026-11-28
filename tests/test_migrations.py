"""Replay the frozen Alembic history against disposable databases, never create_all.

SQLite cases always run. PostgreSQL cases create and destroy a unique schema only
when GROWTHOS_TEST_DATABASE_URL explicitly identifies a PostgreSQL test server.
"""

import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateSchema, DropSchema

from growthos.auth_models import Membership, User
from growthos.consent_models import ConsentChallenge
from growthos.db import Base, make_database, uid
from growthos.models import Asset, Brand, Campaign, Job, Lead, Tenant, UsageEntry


REPO_ROOT = Path(__file__).resolve().parents[1]


def _alembic_config(connection=None):
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


@pytest.fixture(params=["sqlite", "postgresql"])
def migration_db(request, tmp_path, monkeypatch):
    # Even a broken env.py must fail before falling back to a developer's or
    # production database. Every migration command must honor our connection.
    def forbid_implicit_settings():
        pytest.fail("Migration verification must use its explicit disposable connection")

    monkeypatch.setattr("growthos.config.Settings", forbid_implicit_settings)
    if request.param == "sqlite":
        engine, _ = make_database(f"sqlite:///{tmp_path / 'migration-test.db'}")
        try:
            yield engine
        finally:
            engine.dispose()
        return

    dsn = os.getenv("GROWTHOS_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Set GROWTHOS_TEST_DATABASE_URL to verify PostgreSQL migrations")
    url = make_url(dsn)
    if url.get_backend_name() != "postgresql":
        pytest.fail("GROWTHOS_TEST_DATABASE_URL must identify PostgreSQL")
    schema = "migration_test_" + uuid4().hex
    admin = create_engine(url)
    engine = None
    created = False
    try:
        with admin.begin() as connection:
            connection.execute(CreateSchema(schema))
        created = True
        scoped_url = url.update_query_dict({"options": f"-csearch_path={schema}"})
        engine = create_engine(scoped_url)
        with engine.connect() as connection:
            assert connection.scalar(text("SELECT current_schema()")) == schema
            assert inspect(connection).get_table_names() == []
        yield engine
    finally:
        if engine is not None:
            engine.dispose()
        if created:
            with admin.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))
        admin.dispose()


def _upgrade(engine):
    with engine.begin() as connection:
        command.upgrade(_alembic_config(connection), "head")


def _assert_current_schema(engine):
    expected_heads = tuple(ScriptDirectory.from_config(_alembic_config()).get_heads())
    assert len(expected_heads) == 1, "The production migration history must have a single head"
    with engine.connect() as connection:
        context = MigrationContext.configure(
            connection, opts={"compare_type": True, "compare_server_default": True}
        )
        assert context.get_current_heads() == expected_heads
        assert set(inspect(connection).get_table_names()) == set(Base.metadata.tables) | {"alembic_version"}
        differences = compare_metadata(context, Base.metadata)
        assert differences == [], f"Frozen migration differs from application metadata: {differences!r}"


def _seed_representative_data(engine):
    """Cover linked tenant/auth/business/consent/job records with nondefault values."""
    tenant_id, user_id, brand_id, lead_id, campaign_id, job_id = [uid() for _ in range(6)]
    with Session(engine) as db, db.begin():
        db.add_all(
            [
                Tenant(
                    id=tenant_id,
                    name="Migration verification",
                    credits=73,
                    ai_cost_micros=12345,
                    ai_reserved_micros=20000,
                    attribution={"cohort": "independent", "unicode": "தமிழ்"},
                ),
                User(id=user_id, email="migration@example.test", password_hash="test-hash-no-credential"),
            ]
        )
        db.flush()
        db.add_all(
            [
                Membership(tenant_id=tenant_id, user_id=user_id, scopes=["brands:read", "jobs:read"]),
                Brand(
                    id=brand_id,
                    tenant_id=tenant_id,
                    name="Preserved brand",
                    data={"voice": "clear"},
                    version=3,
                ),
                Lead(id=lead_id, tenant_id=tenant_id, email="lead@example.test", consent="none"),
            ]
        )
        db.flush()
        db.add_all(
            [
                Campaign(
                    id=campaign_id,
                    tenant_id=tenant_id,
                    brand_id=brand_id,
                    objective="Verify durable migration",
                    strategy={"assumptions": ["Unproven conversion"]},
                    policy={"require_review": True, "account_ids": []},
                ),
                ConsentChallenge(
                    tenant_id=tenant_id,
                    lead_id=lead_id,
                    token_hash="a" * 64,
                    expires_at=2_000_000_000,
                    delivery_state="sent",
                    sent_at=1_900_000_000,
                ),
            ]
        )
        db.flush()
        db.add_all(
            [
                Job(
                    id=job_id,
                    tenant_id=tenant_id,
                    campaign_id=campaign_id,
                    operation="generate_content",
                    payload={"brand_id": brand_id, "platforms": ["linkedin"]},
                    payload_digest="b" * 64,
                    idempotency_key="migration-preservation",
                    credits=7,
                    cost_reservation_micros=20000,
                ),
                Asset(
                    tenant_id=tenant_id,
                    brand_id=brand_id,
                    campaign_id=campaign_id,
                    kind="social",
                    content={"text": "A preserved draft", "evidence_urls": []},
                    digest="c" * 64,
                ),
                UsageEntry(
                    tenant_id=tenant_id,
                    reference=job_id,
                    kind="reserve",
                    credits=-7,
                    cost_micros=12345,
                    details={"basis": "test-only configured estimate"},
                ),
            ]
        )
    return tenant_id


def _snapshot_rows(engine):
    with engine.connect() as connection:
        return {
            table.name: [
                dict(row)
                for row in connection.execute(select(table).order_by(*table.primary_key.columns)).mappings()
            ]
            for table in Base.metadata.sorted_tables
        }


def test_upgrade_head_matches_application_metadata(migration_db):
    _upgrade(migration_db)
    _assert_current_schema(migration_db)


def test_repeated_upgrade_preserves_existing_data(migration_db):
    _upgrade(migration_db)
    tenant_id = _seed_representative_data(migration_db)
    before = _snapshot_rows(migration_db)
    assert before["tenants"][0]["id"] == tenant_id
    assert before["jobs"][0]["cost_reservation_micros"] == 20000
    _upgrade(migration_db)
    _upgrade(migration_db)
    assert _snapshot_rows(migration_db) == before
    _assert_current_schema(migration_db)


def test_disposable_downgrade_then_reupgrade(migration_db):
    _upgrade(migration_db)
    _seed_representative_data(migration_db)
    with migration_db.begin() as connection:
        command.downgrade(_alembic_config(connection), "base")
    with migration_db.connect() as connection:
        assert MigrationContext.configure(connection).get_current_heads() == ()
        assert set(inspect(connection).get_table_names()) <= {"alembic_version"}
    _upgrade(migration_db)
    _assert_current_schema(migration_db)
    assert all(not rows for rows in _snapshot_rows(migration_db).values())
    tenant_id = _seed_representative_data(migration_db)
    with Session(migration_db) as db:
        assert db.get(Tenant, tenant_id).credits == 73
