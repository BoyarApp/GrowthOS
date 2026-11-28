from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import hmac
import json

import httpx
import pytest
from sqlalchemy import func, select

from growthos.app import create_app
from growthos.auth import authenticate_token, create_user
from growthos.config import Settings
from growthos.db import Base, uid, utcnow
from growthos.errors import DomainError
from growthos.models import (
    Job,
    ProviderProfile,
    Publication,
    SocialAccount,
    Tenant,
    WebhookReceipt,
)
from growthos.providers import PostUploadProvider, ProviderConfig, PublishResult, Receipt
from growthos.runtime import Runtime
from growthos.service import Service
from growthos.util import digest
from growthos.worker import claim, run_once, tick


class PublishingFixture:
    """Test double only: never selectable by production settings."""

    def __init__(self, unknown=False):
        self.calls = 0
        self.unknown = unknown

    async def publish(self, request):
        self.calls += 1
        return PublishResult(None if self.unknown else "remote-1", "unknown" if self.unknown else "accepted")

    async def status(self, remote_id):
        return PublishResult(
            remote_id,
            "published",
            (Receipt("linkedin", "published", "p1", "https://www.linkedin.com/posts/test"),),
        )

    async def reconcile(self, key):
        return PublishResult("remote-1", "published", (Receipt("linkedin", "published", "p1"),))


@pytest.fixture
def runtime(tmp_path):
    r = Runtime(
        Settings(
            database_url=f"sqlite:///{tmp_path}/app.db",
            asset_dir=tmp_path / "assets",
            allowed_hosts=["testserver", "localhost", "127.0.0.1"],
            public_base_url="https://growth.example",
            allowed_origins=["https://growth.example"],
            external_actions_enabled=True,
        )
    )
    Base.metadata.create_all(r.engine)
    yield r
    r.engine.dispose()


async def setup(runtime):
    user = create_user(
        runtime, email=f"{uid()}@example.com", password="correct horse battery staple", business_name="Client"
    )
    actor = await authenticate_token(runtime, user["access_token"])
    with runtime.session_factory() as db, db.begin():
        tenant = db.get(Tenant, actor.tenant_id)
        tenant.plan, tenant.period_end = "business", utcnow() + timedelta(days=30)
        tenant.credits = 200
        profile = ProviderProfile(tenant_id=tenant.id, provider="post-upload", remote_id="tenant-profile")
        db.add(profile)
        db.flush()
        account = SocialAccount(
            tenant_id=tenant.id,
            profile_id=profile.id,
            provider="post-upload",
            platform="linkedin",
            remote_id="account-1",
            status="connected",
        )
        db.add(account)
        db.flush()
        account_id = account.id
    service = Service(runtime)
    brand = await service.execute(actor, "create_brand", {"name": "Client", "website": "https://example.com"})
    asset = await service.execute(
        actor,
        "create_asset",
        {"brand_id": brand["id"], "kind": "social", "content": {"text": "A real useful update"}},
    )
    post = await service.execute(
        actor,
        "schedule_post",
        {
            "asset_id": asset["id"],
            "account_id": account_id,
            "scheduled_at": utcnow().isoformat(),
            "idempotency_key": "schedule-first",
        },
    )
    return actor, service, post


@pytest.mark.asyncio
async def test_publication_durable_approval_idempotency_and_reconciliation(runtime):
    actor, service, post = await setup(runtime)
    provider = PublishingFixture()
    runtime.providers["post-upload"] = provider
    with pytest.raises(DomainError) as exc:
        await service.execute(
            actor, "publish_post", {"id": post["id"], "idempotency_key": "publish-before-approval"}
        )
    assert exc.value.code == "approval_required"
    await service.execute(actor, "approve_post", {"id": post["id"], "digest": post["approval_digest"]})
    queued = await service.execute(
        actor, "publish_post", {"id": post["id"], "idempotency_key": "publish-first"}
    )
    duplicate = await service.execute(
        actor, "publish_post", {"id": post["id"], "idempotency_key": "publish-first"}
    )
    assert queued == duplicate
    assert await run_once(runtime)
    assert provider.calls == 1
    await tick(runtime)
    result = await service.execute(actor, "get_post", {"id": post["id"]})
    assert result["status"] == "published"
    assert (await service.execute(actor, "get_balance", {}))["publications_used"] == 1
    assert not await run_once(runtime)
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_timeout_unknown_reconciles_without_republishing(runtime):
    actor, service, post = await setup(runtime)
    provider = PublishingFixture(unknown=True)
    runtime.providers["post-upload"] = provider
    await service.execute(actor, "approve_post", {"id": post["id"], "digest": post["approval_digest"]})
    job = await service.execute(
        actor, "publish_post", {"id": post["id"], "idempotency_key": "publish-unknown"}
    )
    await run_once(runtime)
    assert (await service.execute(actor, "get_job_status", {"id": job["job_id"]}))["status"] == "needs_input"
    await tick(runtime)
    assert (await service.execute(actor, "get_post", {"id": post["id"]}))["status"] == "published"
    assert provider.calls == 1


@pytest.mark.asyncio
async def test_emergency_pause_blocks_queued_side_effect(runtime):
    actor, service, post = await setup(runtime)
    runtime.providers["post-upload"] = PublishingFixture()
    await service.execute(actor, "approve_post", {"id": post["id"], "digest": post["approval_digest"]})
    job = await service.execute(
        actor, "publish_post", {"id": post["id"], "idempotency_key": "publish-paused"}
    )
    await service.execute(actor, "pause_workspace", {"paused": True})
    await run_once(runtime)
    assert runtime.providers["post-upload"].calls == 0
    assert (await service.execute(actor, "get_job_status", {"id": job["job_id"]}))["error"][
        "code"
    ] == "workspace_paused"


@pytest.mark.asyncio
async def test_worker_crash_after_submit_reconciles_never_replays(runtime):
    actor, service, post = await setup(runtime)
    runtime.providers["post-upload"] = PublishingFixture()
    await service.execute(actor, "approve_post", {"id": post["id"], "digest": post["approval_digest"]})
    await service.execute(actor, "publish_post", {"id": post["id"], "idempotency_key": "crash-scenario"})
    claimed = claim(runtime, "dead-worker")
    with runtime.session_factory() as db, db.begin():
        row = db.get(Job, claimed.id)
        row.lease_until = utcnow() - timedelta(seconds=1)
        db.get(Publication, post["id"]).status = "submitting"
    assert await run_once(runtime, "recovered-worker")
    assert runtime.providers["post-upload"].calls == 0
    assert (await service.execute(actor, "get_post", {"id": post["id"]}))["status"] == "published"


@pytest.mark.asyncio
async def test_content_revision_revokes_pending_publication(runtime):
    actor, service, post = await setup(runtime)
    await service.execute(actor, "approve_post", {"id": post["id"], "digest": post["approval_digest"]})
    await service.execute(
        actor, "revise_asset", {"id": post["asset_id"], "content": {"text": "Different content"}}
    )
    assert (await service.execute(actor, "get_post", {"id": post["id"]}))["status"] == "cancelled"
    with pytest.raises(DomainError):
        await service.execute(
            actor, "publish_post", {"id": post["id"], "idempotency_key": "revision-attempt"}
        )


@pytest.mark.asyncio
async def test_trial_cannot_consume_paid_provider_profiles(runtime):
    user = create_user(
        runtime, email="trial@example.com", password="correct horse battery staple", business_name="Trial"
    )
    actor = await authenticate_token(runtime, user["access_token"])
    with pytest.raises(DomainError) as exc:
        await Service(runtime).execute(
            actor, "connect_account", {"platforms": ["linkedin"], "idempotency_key": "trial-connect"}
        )
    assert exc.value.code == "subscription_required"


@pytest.mark.asyncio
async def test_signed_webhook_deduplicates_but_does_not_trust_outcome(runtime):
    actor, service, post = await setup(runtime)
    runtime.providers["post-upload"] = PostUploadProvider(
        ProviderConfig(api_key="test-only", webhook_secret="test-secret")
    )
    app = create_app(runtime)
    payload = json.dumps(
        {"event": "upload.completed", "upload_id": "unmapped", "status": "published"}
    ).encode()
    signature = "sha256=" + hmac.new(b"test-secret", payload, hashlib.sha256).hexdigest()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.post("/webhooks/post-upload", content=payload)).status_code == 401
        for _ in range(2):
            response = await client.post(
                "/webhooks/post-upload", content=payload, headers={"X-Post-Upload-Signature": signature}
            )
            assert response.status_code == 200
        assert response.json()["duplicate"] is True
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WebhookReceipt)) == 1
        assert db.get(Publication, post["id"]).status == "draft"


@pytest.mark.asyncio
async def test_rest_schema_and_public_pages_have_no_secret_echo(runtime):
    app = create_app(runtime)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.get("/health/ready")).status_code == 200
        page = await client.get("/")
        assert page.status_code == 200
        assert "Content-Security-Policy" in page.headers
        assert (await client.get("/portal.js")).status_code == 200
        assert (await client.get("/billing/return?success=true")).status_code == 200
        result = await client.post(
            "/v1/auth/signup",
            json={
                "email": "web@example.com",
                "password": "a password more than 12 chars",
                "business_name": "Web",
            },
        )
        assert result.status_code == 201
        token = result.json()["access_token"]
        headers = {"Authorization": "Bearer " + token}
        secret = "a-private-value-that-must-not-be-echoed"
        bad = await client.post(
            "/v1/tools/set_credential", headers=headers, json={"name": "not_allowed", "secret": secret}
        )
        assert bad.status_code == 422 and secret not in bad.text
        brand = await client.post("/v1/tools/create_brand", headers=headers, json={"name": "Web"})
        assert brand.status_code == 200
        assert (await client.get("/v1/tools", headers=headers)).status_code == 200


def test_concurrent_credit_reservations_never_overspend(runtime):
    from growthos.accounting import reserve_job

    with runtime.session_factory() as db, db.begin():
        tenant = Tenant(name="Concurrent", credits=20)
        db.add(tenant)
        db.flush()
        tenant_id = tenant.id

    def reserve(i):
        try:
            with runtime.session_factory() as db, db.begin():
                reserve_job(db, tenant_id, "test", {}, digest({}), f"reserve-{i}", 10)
            return True
        except DomainError:
            return False

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(reserve, range(10)))
    assert sum(outcomes) == 2
    with runtime.session_factory() as db:
        assert db.get(Tenant, tenant_id).credits == 0
        assert db.scalar(select(func.count()).select_from(Job).where(Job.tenant_id == tenant_id)) == 2


def test_multiple_workers_cannot_claim_same_job(runtime):
    with runtime.session_factory() as db, db.begin():
        tenant = Tenant(name="Leases", credits=0)
        db.add(tenant)
        db.flush()
        db.add(
            Job(
                tenant_id=tenant.id,
                operation="test",
                payload={},
                payload_digest=digest({}),
                idempotency_key="lease-single",
                status="queued",
            )
        )
    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes = list(pool.map(lambda i: claim(runtime, f"w-{i}"), range(4)))
    assert sum(r is not None for r in outcomes) == 1
