from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url

from growthos.accounting import reserve_job
from growthos.config import Settings
from growthos.db import Base, aware, utcnow
from growthos.errors import DomainError
from growthos.models import Asset, Job, ProviderProfile, Publication, SocialAccount, Tenant, UsageEntry
from growthos.providers import ProviderError, PublishResult, Receipt
from growthos.runtime import Runtime
from growthos.util import digest, post_digest
from growthos.worker import (
    reconcile,
    release_publication_quota,
    reserve_publication_quota,
    run_once,
    save_outcome,
)


class FakePublisher:
    def __init__(self):
        self.publish_calls = 0
        self.reconcile_calls = 0
        self.status_calls = 0
        self.publish_error = None
        self.read_error = None
        self.outcome = PublishResult(
            "remote_one", "published", (Receipt("x", "published", url="https://x.com/test/status/1"),)
        )

    async def publish(self, request):
        self.publish_calls += 1
        if self.publish_error:
            error, self.publish_error = self.publish_error, None
            raise error
        return self.outcome

    async def reconcile(self, request_id):
        self.reconcile_calls += 1
        if self.read_error:
            raise self.read_error
        return self.outcome

    async def status(self, remote_id):
        self.status_calls += 1
        if self.read_error:
            raise self.read_error
        return self.outcome

    async def cancel(self, remote_id):
        return PublishResult(remote_id, "cancelled")


@pytest.fixture
def reliable_runtime(tmp_path):
    pg_url = os.environ.get("GROWTHOS_TEST_DATABASE_URL")
    admin, schema = None, "worker_test_" + uuid4().hex
    if pg_url:
        admin = create_engine(pg_url)
        with admin.begin() as db:
            db.execute(text(f'CREATE SCHEMA "{schema}"'))
        url = (
            make_url(pg_url)
            .update_query_dict({"options": f"-csearch_path={schema}"})
            .render_as_string(hide_password=False)
        )
    else:
        url = f"sqlite:///{tmp_path / 'worker.db'}"
    runtime = Runtime(
        Settings(
            _env_file=None,
            database_url=url,
            asset_dir=tmp_path / "assets",
            external_actions_enabled=True,
            public_base_url="https://growth.example",
        )
    )
    Base.metadata.create_all(runtime.engine)
    provider = FakePublisher()
    runtime.providers["post-upload"] = provider
    with runtime.session_factory() as db, db.begin():
        tenant = Tenant(
            name="Publisher",
            credits=1000,
            plan="business",
            period_start=utcnow() - timedelta(days=1),
            period_end=utcnow() + timedelta(days=29),
        )
        db.add(tenant)
        db.flush()
        profile = ProviderProfile(tenant_id=tenant.id, provider="post-upload", remote_id="test_profile")
        db.add(profile)
        db.flush()
        account = SocialAccount(
            tenant_id=tenant.id,
            profile_id=profile.id,
            provider="post-upload",
            platform="x",
            remote_id="test_profile:x",
            status="connected",
        )
        asset = Asset(
            tenant_id=tenant.id,
            kind="social",
            content={"text": "Approved fixture"},
            digest=digest({"text": "Approved fixture"}),
        )
        db.add_all([account, asset])
        db.flush()
        post = Publication(
            tenant_id=tenant.id,
            asset_id=asset.id,
            account_id=account.id,
            status="scheduled",
            scheduled_at=utcnow() - timedelta(seconds=1),
        )
        db.add(post)
        db.flush()
        post.approved_by, post.approved_digest = "owner", post_digest(post, asset)
        job = reserve_job(
            db, tenant.id, "publish", {"id": post.id}, digest({"id": post.id}), "publish:" + post.id, 1
        )
    yield runtime, provider, tenant.id, post.id, job.id
    runtime.engine.dispose()
    if admin is not None:
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def rows(runtime, tenant_id, post_id, job_id=None):
    with runtime.session_factory() as db:
        return (
            db.get(Tenant, tenant_id),
            db.get(Publication, post_id),
            db.get(Job, job_id) if job_id else None,
        )


def reserve(runtime, tenant_id, post_id):
    with runtime.session_factory() as db, db.begin():
        tenant, post = db.get(Tenant, tenant_id), db.get(Publication, post_id)
        reserve_publication_quota(db, runtime, tenant, post, db.get(SocialAccount, post.account_id))


def test_previous_period_failure_never_debits_new_period_allowance(reliable_runtime):
    runtime, _, tenant_id, post_id, _ = reliable_runtime
    reserve(runtime, tenant_id, post_id)
    with runtime.session_factory() as db, db.begin():
        tenant = db.get(Tenant, tenant_id)
        tenant.period_start = utcnow()
        tenant.publication_count, tenant.x_count = 3, 2
    save_outcome(runtime, tenant_id, post_id, PublishResult("remote_one", "failed"), reconciled=True)
    tenant, post, _ = rows(runtime, tenant_id, post_id)
    assert tenant.publication_count == 3 and tenant.x_count == 2 and not post.quota_reserved


def test_same_period_release_is_idempotent_and_never_negative(reliable_runtime):
    runtime, _, tenant_id, post_id, _ = reliable_runtime
    reserve(runtime, tenant_id, post_id)
    for _ in range(2):
        with runtime.session_factory() as db, db.begin():
            release_publication_quota(db, db.get(Publication, post_id))
    tenant, post, _ = rows(runtime, tenant_id, post_id)
    assert tenant.publication_count == tenant.x_count == 0 and not post.quota_reserved


def test_quota_reservation_rechecks_current_subscription_atomically(reliable_runtime):
    runtime, _, tenant_id, post_id, _ = reliable_runtime
    with runtime.session_factory() as stale:
        tenant, post = stale.get(Tenant, tenant_id), stale.get(Publication, post_id)
        account = stale.get(SocialAccount, post.account_id)
        with runtime.session_factory() as other, other.begin():
            other.get(Tenant, tenant_id).plan = "trial"
        with pytest.raises(DomainError):
            reserve_publication_quota(stale, runtime, tenant, post, account)
        stale.rollback()
    assert rows(runtime, tenant_id, post_id)[0].publication_count == 0


@pytest.mark.asyncio
async def test_definite_rate_limit_rejection_retries_once_without_quota_leak(reliable_runtime):
    runtime, provider, tenant_id, post_id, job_id = reliable_runtime
    provider.publish_error = ProviderError("RATE_LIMITED", status_code=429, retryable=True, retry_after=1)
    assert await run_once(runtime)
    tenant, post, job = rows(runtime, tenant_id, post_id, job_id)
    assert job.status == "queued" and post.status == "scheduled" and not post.quota_reserved
    assert tenant.publication_count == tenant.x_count == 0 and tenant.credits == 999
    with runtime.session_factory() as db, db.begin():
        db.get(Job, job_id).run_at = utcnow() - timedelta(seconds=1)
    assert await run_once(runtime)
    tenant, post, job = rows(runtime, tenant_id, post_id, job_id)
    assert provider.publish_calls == 2 and provider.reconcile_calls == 0
    assert post.status == "published" and job.status == "succeeded"
    assert tenant.publication_count == tenant.x_count == 1 and tenant.credits == 999


@pytest.mark.asyncio
async def test_ambiguous_submission_is_reconciled_without_second_post(reliable_runtime):
    runtime, provider, tenant_id, post_id, job_id = reliable_runtime
    provider.publish_error = ProviderError("TIMEOUT_AFTER_SUBMISSION", ambiguous=True)
    assert await run_once(runtime)
    tenant, post, job = rows(runtime, tenant_id, post_id, job_id)
    assert post.status == "unknown" and job.status == "needs_input"
    assert tenant.publication_count == 1 and post.quota_reserved
    result = await reconcile(runtime, tenant_id, post_id)
    assert result["status"] == "published"
    assert provider.publish_calls == 1 and provider.reconcile_calls == 1


@pytest.mark.asyncio
async def test_reclaimed_submission_read_failure_preserves_unknown_and_reserved_quota(reliable_runtime):
    runtime, provider, tenant_id, post_id, job_id = reliable_runtime
    reserve(runtime, tenant_id, post_id)
    with runtime.session_factory() as db, db.begin():
        post = db.get(Publication, post_id)
        post.status = "submitting"
        job = db.get(Job, job_id)
        job.status, job.worker_id = "running", "dead-worker"
        job.lease_until = utcnow() - timedelta(seconds=1)
    provider.read_error = ProviderError("PROVIDER_NOT_FOUND", status_code=404)
    assert await run_once(runtime)
    tenant, post, job = rows(runtime, tenant_id, post_id, job_id)
    assert provider.publish_calls == 0 and provider.reconcile_calls == 1
    assert post.status == "unknown" and job.status == "needs_input" and post.quota_reserved
    assert tenant.publication_count == 1 and tenant.credits == 999
    assert post.reconciliation_attempts == 1 and aware(post.next_reconcile_at) > utcnow()
    with runtime.session_factory() as db:
        assert not db.scalar(
            select(UsageEntry).where(UsageEntry.reference == job_id, UsageEntry.kind == "release")
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("read_fails", [False, True])
async def test_reconciliation_uses_bounded_backoff_and_stops_for_operator(read_fails, reliable_runtime):
    runtime, provider, tenant_id, post_id, _ = reliable_runtime
    reserve(runtime, tenant_id, post_id)
    provider.outcome = PublishResult("remote_one", "accepted")
    save_outcome(runtime, tenant_id, post_id, provider.outcome)
    assert aware(rows(runtime, tenant_id, post_id)[1].next_reconcile_at) <= utcnow()
    if read_fails:
        provider.read_error = ProviderError("PROVIDER_UNAVAILABLE", retryable=True)
    for attempt in range(1, 21):
        if read_fails:
            with pytest.raises(ProviderError) as exc:
                await reconcile(runtime, tenant_id, post_id)
            assert exc.value.ambiguous
        else:
            await reconcile(runtime, tenant_id, post_id)
        post = rows(runtime, tenant_id, post_id)[1]
        assert post.reconciliation_attempts == attempt
        if attempt < 20:
            remaining = (aware(post.next_reconcile_at) - utcnow()).total_seconds()
            assert 0 < remaining <= 1800
        else:
            assert post.next_reconcile_at is None and post.status == "accepted"
    assert provider.publish_calls == 0
    # Manual reconciliation still works after automatic polling stops.
    provider.read_error, provider.outcome = None, PublishResult("remote_one", "published")
    assert (await reconcile(runtime, tenant_id, post_id))["status"] == "published"


def test_stale_receipts_cannot_regress_terminal_publication(reliable_runtime):
    runtime, _, tenant_id, post_id, _ = reliable_runtime
    reserve(runtime, tenant_id, post_id)
    save_outcome(runtime, tenant_id, post_id, PublishResult("remote_one", "published"))
    for state in ("accepted", "unknown", "failed", "cancelled"):
        result = save_outcome(
            runtime, tenant_id, post_id, PublishResult("remote_one", state), reconciled=True
        )
        assert result["status"] == "published"
    assert rows(runtime, tenant_id, post_id)[0].publication_count == 1


def test_real_publication_after_cancel_restores_consumed_allowance(reliable_runtime):
    runtime, _, tenant_id, post_id, _ = reliable_runtime
    reserve(runtime, tenant_id, post_id)
    save_outcome(runtime, tenant_id, post_id, PublishResult("remote_one", "cancelled"))
    assert rows(runtime, tenant_id, post_id)[0].publication_count == 0
    stale = save_outcome(runtime, tenant_id, post_id, PublishResult("remote_one", "accepted"))
    assert stale["status"] == "cancelled" and rows(runtime, tenant_id, post_id)[0].publication_count == 0
    save_outcome(runtime, tenant_id, post_id, PublishResult("remote_one", "published"))
    save_outcome(runtime, tenant_id, post_id, PublishResult("remote_one", "published"))
    tenant, post, _ = rows(runtime, tenant_id, post_id)
    assert post.status == "published" and tenant.publication_count == tenant.x_count == 1


@pytest.mark.parametrize("scenario", ["cancel_releases_once", "published_wins"])
def test_postgres_concurrent_status_receipts_are_serialized(reliable_runtime, scenario):
    runtime, _, tenant_id, post_id, _ = reliable_runtime
    if runtime.engine.dialect.name != "postgresql":
        pytest.skip("Row-lock concurrency is verified by the PostgreSQL integration run")
    reserve(runtime, tenant_id, post_id)
    save_outcome(runtime, tenant_id, post_id, PublishResult("remote_one", "accepted"))
    barrier = Barrier(8)

    def complete(index):
        state = (
            "cancelled" if scenario == "cancel_releases_once" else "published" if index == 0 else "accepted"
        )
        barrier.wait(timeout=10)
        return save_outcome(runtime, tenant_id, post_id, PublishResult("remote_one", state), reconciled=True)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(complete, range(8)))
    tenant, post, _ = rows(runtime, tenant_id, post_id)
    assert post.status == ("cancelled" if scenario == "cancel_releases_once" else "published")
    assert tenant.publication_count == tenant.x_count == (0 if scenario == "cancel_releases_once" else 1)
