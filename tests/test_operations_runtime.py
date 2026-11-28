import asyncio
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from growthos.config import Settings
from growthos.db import Base, aware, utcnow
from growthos.models import (
    Asset,
    Brand,
    Campaign,
    Job,
    ProviderProfile,
    Publication,
    SocialAccount,
    Tenant,
    WebhookReceipt,
)
from growthos.runtime import Runtime
from growthos.worker import tick


@pytest.fixture
def runtime(tmp_path):
    runtime = Runtime(
        Settings(
            _env_file=None,
            database_url=f"sqlite:///{tmp_path / 'operations.db'}",
            asset_dir=tmp_path / "assets",
            post_upload_api_key="fixture-key",
            provider_read_timeout_seconds=0.02,
            worker_maintenance_seconds=1,
        )
    )
    Base.metadata.create_all(runtime.engine)
    yield runtime
    runtime.engine.dispose()


@pytest.mark.asyncio
async def test_cached_provider_clients_are_closed_and_can_be_recreated(runtime):
    client = runtime.provider()
    assert runtime.provider() is client
    await runtime.aclose()
    assert client._client.is_closed
    assert runtime.providers == {}
    replacement = runtime.provider()
    assert replacement is not client
    await runtime.aclose()
    assert replacement._client.is_closed


@pytest.mark.asyncio
async def test_all_clients_close_even_when_one_cleanup_fails(runtime):
    closed = []

    class Client:
        def __init__(self, name, fails=False):
            self.name, self.fails = name, fails

        async def aclose(self):
            closed.append(self.name)
            if self.fails:
                raise RuntimeError("fixture close failure")

    runtime.providers = {"one": Client("one"), "two": Client("two", True), "three": Client("three")}
    with pytest.raises(RuntimeError, match="fixture close failure"):
        await runtime.aclose()
    assert set(closed) == {"one", "two", "three"}
    assert runtime.providers == {}


@pytest.mark.parametrize("proxies", [["*"], ["0.0.0.0/0"], ["::/0"], ["untrusted.example"]])
def test_proxy_trust_requires_specific_networks(proxies):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, trusted_proxy_ips=proxies)


def test_lease_outlasts_task_kill_and_proxy_ranges_are_explicit():
    with pytest.raises(ValidationError, match="Worker lease"):
        Settings(_env_file=None, worker_lease_seconds=250, job_timeout_seconds=240)
    settings = Settings(_env_file=None, trusted_proxy_ips=["127.0.0.1", "172.20.0.0/24"])
    assert settings.worker_lease_seconds > settings.job_timeout_seconds + 20


def test_celery_invocations_close_clients_in_their_own_loop(monkeypatch):
    import growthos.tasks as tasks

    loops, closed = [], []

    class TaskRuntime:
        def __init__(self, settings):
            self.loop = asyncio.get_running_loop()
            loops.append(self.loop)

        async def aclose(self):
            assert self.loop is asyncio.get_running_loop()
            closed.append(self.loop)

    async def operation(runtime):
        return True

    monkeypatch.setattr(tasks, "Runtime", TaskRuntime)
    monkeypatch.setattr(tasks, "run_once", operation)
    assert tasks.run_job.run() is True
    assert tasks.run_job.run() is True
    assert len(closed) == 2 and loops[0] is not loops[1]
    assert all(loop.is_closed() for loop in loops)


@pytest.mark.asyncio
async def test_slow_receipt_and_post_reads_back_off_without_starvation(runtime, monkeypatch):
    from growthos import worker

    with runtime.session_factory() as db, db.begin():
        tenant = Tenant(name="Fixture")
        db.add(tenant)
        db.flush()
        profile = ProviderProfile(tenant_id=tenant.id, provider="post-upload", remote_id="profile")
        asset = Asset(tenant_id=tenant.id, kind="social", content={"text": "fixture"}, digest="digest")
        db.add_all([profile, asset])
        db.flush()
        account = SocialAccount(
            tenant_id=tenant.id,
            profile_id=profile.id,
            provider="post-upload",
            platform="linkedin",
            remote_id="account",
            status="connected",
        )
        db.add(account)
        db.flush()
        post = Publication(
            tenant_id=tenant.id,
            account_id=account.id,
            asset_id=asset.id,
            status="accepted",
            remote_id="remote",
            scheduled_at=utcnow(),
            next_reconcile_at=utcnow(),
        )
        receipt = WebhookReceipt(id="slow-receipt", provider="post-upload", payload={})
        db.add_all([post, receipt])
        db.flush()
        post_id = post.id
    calls = []

    async def slow_receipt(runtime, receipt_id):
        calls.append("receipt")
        await asyncio.sleep(10)

    class SlowProvider:
        async def status(self, remote_id):
            calls.append("post")
            await asyncio.sleep(10)

    runtime.providers["post-upload"] = SlowProvider()
    monkeypatch.setattr(worker, "process_social_receipt", slow_receipt)
    await asyncio.wait_for(tick(runtime), timeout=2)
    assert calls == ["receipt", "post"]
    with runtime.session_factory() as db:
        receipt, post = db.get(WebhookReceipt, "slow-receipt"), db.get(Publication, post_id)
        assert receipt.attempts == post.reconciliation_attempts == 1
        assert aware(receipt.next_attempt_at) > utcnow()
        assert aware(post.next_reconcile_at) > utcnow()
        assert post.status == "accepted"
        assert post.receipt["reconciliation_error"] == "RECONCILIATION_TIMEOUT"


@pytest.mark.asyncio
async def test_one_exhausted_campaign_cannot_rollback_another_workspace(runtime):
    campaign_ids = []
    with runtime.session_factory() as db, db.begin():
        for exhausted in (True, False):
            tenant = Tenant(
                name=str(exhausted),
                credits=100,
                ai_cost_micros=runtime.settings.ai_monthly_cost_ceiling_cents * 10000 if exhausted else 0,
            )
            db.add(tenant)
            db.flush()
            brand = Brand(tenant_id=tenant.id, name="Fixture")
            db.add(brand)
            db.flush()
            campaign = Campaign(
                tenant_id=tenant.id,
                brand_id=brand.id,
                objective="Useful content",
                status="active",
                ends_at=utcnow() + timedelta(days=1),
                next_run_at=utcnow(),
                budget_credits=100,
            )
            db.add(campaign)
            db.flush()
            campaign_ids.append(campaign.id)
    await tick(runtime)
    with runtime.session_factory() as db:
        exhausted, active = [db.get(Campaign, campaign_id) for campaign_id in campaign_ids]
        assert exhausted.status == "paused" and exhausted.spent_credits == 0
        assert active.status == "active" and active.spent_credits == 10
        jobs = db.scalars(select(Job)).all()
        assert len(jobs) == 1 and jobs[0].campaign_id == active.id
