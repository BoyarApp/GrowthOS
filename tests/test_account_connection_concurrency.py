"""Connection authorization must not hold a write lock across provider HTTP."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import event, func, select

from growthos.auth import Principal
from growthos.config import Settings
from growthos.db import Base, uid, utcnow
from growthos.errors import DomainError
from growthos.models import CommandReceipt, ProviderProfile, Tenant
from growthos.providers import ConnectionLink, Profile, ProviderError
from growthos.runtime import Runtime
from growthos.service import Service


class ConnectionFixture:
    def __init__(self, *, required_links=2, fail_first_link=False):
        self.required_links = required_links
        self.fail_first_link = fail_first_link
        self.created_names = []
        self.link_profiles = []
        self.links_ready = asyncio.Event()

    async def create_profile(self, name):
        self.created_names.append(name)
        await asyncio.sleep(0)
        # The real adapter reconciles an existing deterministic name on 409.
        return Profile(id=name, name=name)

    async def connection_link(self, profile_id, platforms, redirect_url):
        self.link_profiles.append(profile_id)
        request_number = len(self.link_profiles)
        assert platforms == ["linkedin"]
        assert redirect_url == "https://growth.example/connect/complete"
        if request_number >= self.required_links:
            self.links_ready.set()
        # Both HTTP requests must arrive before either is allowed to finish.
        # Persisting a profile before this await makes the old code deadlock.
        await self.links_ready.wait()
        if self.fail_first_link and request_number == 1:
            raise ProviderError("CONNECTION_LINK_UNAVAILABLE", ambiguous=True)
        return ConnectionLink(
            url=f"https://provider.example/authorize/{profile_id}?request={request_number}",
            platforms=("linkedin",),
        )


@pytest.fixture
def connection_system(tmp_path):
    runtime = Runtime(
        Settings(
            _env_file=None,
            database_url=f"sqlite:///{tmp_path / 'connections.db'}",
            asset_dir=tmp_path / "assets",
            public_base_url="https://growth.example",
        )
    )
    Base.metadata.create_all(runtime.engine)
    actors = []
    with runtime.session_factory() as db, db.begin():
        for name in ("First business", "Second business"):
            tenant = Tenant(id=uid(), name=name, plan="business", period_end=utcnow() + timedelta(days=30))
            db.add(tenant)
            actors.append(Principal(tenant.id, "test-owner", frozenset({"*"})))

    # A synchronous DB lock also blocks the asyncio timeout callback. Bound the
    # database wait itself so a regression fails instead of hanging the suite.
    @event.listens_for(runtime.engine, "connect")
    def bounded_lock(connection, _):
        cursor = connection.cursor()
        try:
            if runtime.engine.dialect.name == "postgresql":
                cursor.execute("SET statement_timeout = 1500")
                connection.commit()
            else:
                cursor.execute("PRAGMA busy_timeout=1500")
        finally:
            cursor.close()

    runtime.engine.dispose()
    try:
        yield runtime, actors
    finally:
        runtime.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_tenant", [True, False])
@pytest.mark.parametrize("existing_profile", [False, True])
async def test_parallel_connect_requests_finish_without_locks_during_http(
    connection_system, same_tenant, existing_profile
):
    runtime, actors = connection_system
    callers = [actors[0], actors[0] if same_tenant else actors[1]]
    tenant_ids = {actor.tenant_id for actor in callers}
    opaque_names = {"t-" + tenant_id.replace("-", "") for tenant_id in tenant_ids}
    if existing_profile:
        with runtime.session_factory() as db, db.begin():
            for tenant_id in tenant_ids:
                db.add(
                    ProviderProfile(
                        tenant_id=tenant_id,
                        provider="post-upload",
                        remote_id="t-" + tenant_id.replace("-", ""),
                    )
                )
    provider = ConnectionFixture()
    runtime.providers["post-upload"] = provider
    args = {"platforms": ["linkedin"], "idempotency_key": "parallel-connect"}
    results = await asyncio.wait_for(
        asyncio.gather(
            *(Service(runtime).execute(actor, "connect_account", args) for actor in callers),
            return_exceptions=True,
        ),
        timeout=5,
    )
    successes = [result for result in results if isinstance(result, dict)]
    assert successes
    for actor, result in zip(callers, results):
        if isinstance(result, Exception):
            assert same_tenant and isinstance(result, DomainError)
            assert result.code == "conflict" and result.status == 409
            # The failed duplicate rolls back and the documented same-key retry
            # recovers the successful response without another provider request.
            assert await Service(runtime).execute(actor, "connect_account", args) == successes[0]
        else:
            assert result["provider"] == "post-upload"
            assert result["url"].startswith("https://provider.example/authorize/t-")
            assert await Service(runtime).execute(actor, "connect_account", args) == result
    assert len(provider.link_profiles) == 2
    assert set(provider.link_profiles) == opaque_names
    if existing_profile:
        assert provider.created_names == []
    else:
        assert set(provider.created_names) == opaque_names
    if not same_tenant:
        assert len(successes) == 2
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(ProviderProfile)) == len(tenant_ids)
        assert db.scalar(select(func.count()).select_from(CommandReceipt)) == len(tenant_ids)


@pytest.mark.asyncio
async def test_failed_link_retries_the_same_opaque_profile_without_partial_local_state(connection_system):
    runtime, actors = connection_system
    actor = actors[0]
    provider = ConnectionFixture(required_links=1, fail_first_link=True)
    runtime.providers["post-upload"] = provider
    args = {"platforms": ["linkedin"], "idempotency_key": "retry-connect"}
    with pytest.raises(ProviderError):
        await Service(runtime).execute(actor, "connect_account", args)
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(ProviderProfile)) == 0
        assert db.scalar(select(func.count()).select_from(CommandReceipt)) == 0
    result = await asyncio.wait_for(Service(runtime).execute(actor, "connect_account", args), timeout=5)
    opaque = "t-" + actor.tenant_id.replace("-", "")
    assert provider.created_names == [opaque, opaque]
    assert provider.link_profiles == [opaque, opaque]
    assert await Service(runtime).execute(actor, "connect_account", args) == result
    assert len(provider.link_profiles) == 2
    with runtime.session_factory() as db:
        profile = db.scalar(select(ProviderProfile))
        assert profile.tenant_id == actor.tenant_id and profile.remote_id == opaque
