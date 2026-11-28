from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest
from sqlalchemy import select

from growthos.auth import Principal, authenticate_token, create_user
from growthos.auth_models import APIKey, Membership, User
from growthos.config import Settings
from growthos.db import Base
from growthos.errors import DomainError
from growthos.models import Asset, Campaign, Lead, Payment, ProviderProfile, Publication, SocialAccount
from growthos.runtime import Runtime
from growthos.service import Service
from integrations.growthos_client import GrowthOSClient, GrowthOSError


@pytest.fixture
def security_setup(tmp_path):
    runtime = Runtime(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'security.db'}",
            asset_dir=tmp_path / "assets",
            public_base_url="http://testserver",
            allowed_hosts=["testserver"],
            allowed_origins=["http://testserver"],
            external_actions_enabled=True,
            api_requests_per_minute=1000,
        )
    )
    Base.metadata.create_all(runtime.engine)
    a = create_user(runtime, email="one@example.com", password="secure-one-password", business_name="One")
    b = create_user(runtime, email="two@example.com", password="secure-two-password", business_name="Two")
    pa = Principal(a["tenant_id"], a["user_id"], frozenset({"*"}))
    pb = Principal(b["tenant_id"], b["user_id"], frozenset({"*"}))
    yield runtime, Service(runtime), a, b, pa, pb
    runtime.engine.dispose()


async def seeded_brand(service, principal, name="Brand"):
    return await service.execute(principal, "create_brand", {"name": name, "website": "https://example.com"})


def account(runtime, tenant_id):
    with runtime.session_factory() as db:
        profile = ProviderProfile(
            tenant_id=tenant_id, provider="post-upload", remote_id="profile-" + tenant_id
        )
        db.add(profile)
        db.flush()
        acc = SocialAccount(
            tenant_id=tenant_id,
            profile_id=profile.id,
            provider="post-upload",
            platform="linkedin",
            remote_id="account-" + tenant_id,
        )
        db.add(acc)
        db.commit()
        return acc.id


@pytest.mark.asyncio
async def test_cross_tenant_references_and_scopes_rejected(security_setup):
    runtime, service, a, b, pa, pb = security_setup
    foreign = await seeded_brand(service, pb, "PRIVATE BUSINESS")
    with pytest.raises(DomainError) as err:
        await service.execute(pa, "create_asset", {"brand_id": foreign["id"], "content": {"text": "leak"}})
    assert err.value.status == 404
    with pytest.raises(DomainError):
        await service.execute(
            pa, "analyze_brand", {"brand_id": foreign["id"], "idempotency_key": "cross-tenant"}
        )
    own_list = await service.execute(pa, "list_brands", {})
    assert own_list["items"] == []
    viewer = Principal(pa.tenant_id, pa.actor_id, frozenset({"marketing:read"}))
    with pytest.raises(DomainError) as err:
        await service.execute(viewer, "create_brand", {"name": "Unauthorized"})
    assert err.value.status == 403
    with pytest.raises(DomainError) as err:
        await service.execute(
            pa, "create_brand", {"name": "X", "tenant_id": pb.tenant_id, "secret": "DO-NOT-ECHO"}
        )
    assert err.value.status == 422
    assert "DO-NOT-ECHO" not in json.dumps(err.value.as_dict())


@pytest.mark.asyncio
async def test_paused_workspace_allows_read_cancel_resume_but_not_work(security_setup):
    runtime, service, a, _, pa, _ = security_setup
    brand = await seeded_brand(service, pa)
    job = await service.execute(
        pa, "analyze_brand", {"brand_id": brand["id"], "idempotency_key": "job-before-pause"}
    )
    await service.execute(pa, "pause_workspace", {"paused": True})
    assert (await service.execute(pa, "list_brands", {}))["items"]
    with pytest.raises(DomainError) as err:
        await service.execute(
            pa, "generate_content", {"brand_id": brand["id"], "idempotency_key": "job-after-pause"}
        )
    assert err.value.code == "workspace_paused"
    cancelled = await service.execute(pa, "cancel_job", {"id": job["job_id"]})
    assert cancelled["status"] == "cancelled"
    assert (await service.execute(pa, "get_balance", {}))[
        "credits"
    ] == runtime.settings.signup_initial_credits
    await service.execute(pa, "pause_workspace", {"paused": False})
    assert (await service.execute(pa, "create_brand", {"name": "Resumed"}))["name"] == "Resumed"


@pytest.mark.asyncio
async def test_approval_digest_roundtrips_offsets_and_revision_invalidates(security_setup):
    runtime, service, _, _, pa, _ = security_setup
    brand = await seeded_brand(service, pa)
    asset = await service.execute(
        pa, "create_asset", {"brand_id": brand["id"], "content": {"text": "Original post"}}
    )
    account_id = account(runtime, pa.tenant_id)
    scheduled = datetime.now(timezone(timedelta(hours=5, minutes=30))) + timedelta(hours=2)
    post = await service.execute(
        pa,
        "schedule_post",
        {
            "asset_id": asset["id"],
            "account_id": account_id,
            "scheduled_at": scheduled.isoformat(),
            "idempotency_key": "schedule-test-offset",
        },
    )
    reloaded = await service.execute(pa, "get_post", {"id": post["id"]})
    assert post["approval_digest"] == reloaded["approval_digest"]
    approved = await service.execute(
        pa, "approve_post", {"id": post["id"], "digest": post["approval_digest"]}
    )
    assert approved["status"] == "approved"
    with runtime.session_factory() as db:
        row = db.get(Publication, post["id"])
        persisted = (
            row.scheduled_at.replace(tzinfo=timezone.utc)
            if row.scheduled_at.tzinfo is None
            else row.scheduled_at
        )
        assert persisted == scheduled.astimezone(timezone.utc)
    await service.execute(
        pa, "revise_asset", {"id": asset["id"], "content": {"text": "Changed after approval"}}
    )
    assert (await service.execute(pa, "get_post", {"id": post["id"]}))["status"] == "cancelled"
    with pytest.raises(DomainError):
        await service.execute(pa, "publish_post", {"id": post["id"], "idempotency_key": "cannot-publish-old"})


@pytest.mark.asyncio
async def test_approval_binds_options_and_destination(security_setup):
    runtime, service, _, _, pa, _ = security_setup
    brand = await seeded_brand(service, pa)
    asset = await service.execute(
        pa, "create_asset", {"brand_id": brand["id"], "content": {"text": "Scoped"}}
    )
    acc = account(runtime, pa.tenant_id)
    post = await service.execute(
        pa,
        "schedule_post",
        {
            "asset_id": asset["id"],
            "account_id": acc,
            "scheduled_at": (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat(),
            "idempotency_key": "options-bound",
        },
    )
    with runtime.session_factory() as db:
        db.get(Publication, post["id"]).options = {"visibility": "public"}
        db.commit()
    with pytest.raises(DomainError) as err:
        await service.execute(pa, "approve_post", {"id": post["id"], "digest": post["approval_digest"]})
    assert err.value.code == "stale_approval"


@pytest.mark.asyncio
async def test_job_retry_is_idempotent_and_credits_cannot_go_negative(security_setup):
    runtime, service, _, _, pa, _ = security_setup
    brand = await seeded_brand(service, pa)
    args = {
        "brand_id": brand["id"],
        "brief": "A useful announcement",
        "idempotency_key": "stable-operation-key",
    }
    first = await service.execute(pa, "generate_content", args)
    second = await service.execute(pa, "generate_content", args)
    assert first["job_id"] == second["job_id"]
    assert (await service.execute(pa, "get_balance", {}))["credits"] == 22
    with pytest.raises(DomainError) as err:
        await service.execute(pa, "generate_content", {**args, "brief": "Different request"})
    assert err.value.code == "idempotency_conflict"
    for n in range(7):
        await service.execute(pa, "generate_content", {**args, "idempotency_key": f"credit-test-{n:03}"})
    with pytest.raises(DomainError) as err:
        await service.execute(pa, "generate_content", {**args, "idempotency_key": "credit-exhaustion"})
    assert err.value.code == "insufficient_credits"
    assert (await service.execute(pa, "get_balance", {}))["credits"] == 1
    await service.execute(pa, "cancel_job", {"id": first["job_id"]})
    await service.execute(pa, "cancel_job", {"id": first["job_id"]})
    assert (await service.execute(pa, "get_balance", {}))["credits"] == 4


@pytest.mark.asyncio
async def test_unconsenting_and_suppressed_recipients_cannot_be_sent(security_setup):
    runtime, service, _, _, pa, _ = security_setup
    lead = await service.execute(pa, "create_lead", {"email": "recipient@example.com"})
    message = await service.execute(
        pa, "create_message", {"lead_id": lead["id"], "subject": "Useful message", "body": "Draft only"}
    )
    with pytest.raises(DomainError) as err:
        await service.execute(
            pa,
            "send_message",
            {"id": message["id"], "digest": message["digest"], "idempotency_key": "mail-without-consent"},
        )
    assert err.value.code == "consent_required"
    await service.execute(pa, "manage_consent", {"id": lead["id"], "action": "suppress"})
    with pytest.raises(DomainError):
        await service.execute(pa, "manage_consent", {"id": lead["id"], "action": "request_confirmation"})
    with runtime.session_factory() as db:
        assert db.get(Lead, lead["id"]).consent == "suppressed"


@pytest.mark.asyncio
async def test_customer_events_never_become_verified_revenue(security_setup):
    runtime, service, _, _, pa, _ = security_setup
    await service.execute(
        pa,
        "record_event",
        {
            "external_id": "reported-conversion",
            "kind": "conversion",
            "data": {"amount_cents": 100000000, "verified": True, "currency": "usd"},
        },
    )
    with pytest.raises(DomainError):
        await service.execute(
            pa, "record_event", {"external_id": "forged-payment", "kind": "payment", "data": {}}
        )
    with runtime.session_factory() as db:
        db.add(
            Payment(
                tenant_id=pa.tenant_id,
                provider="stripe",
                external_id="test_invoice",
                amount_cents=2900,
                currency="usd",
                live=False,
                evidence={"mode": "test"},
            )
        )
        db.commit()
    revenue = await service.execute(pa, "get_revenue_attribution", {})
    assert revenue["live_paid_usd_cents"] == 0
    assert revenue["reported_customer_conversions"] == 1


@pytest.mark.asyncio
async def test_delete_workspace_revokes_identity_and_scrubs_personal_data(security_setup):
    runtime, service, a, _, pa, _ = security_setup
    brand = await seeded_brand(service, pa, "PRIVATE MARKETING FIRM")
    campaign = await service.execute(
        pa, "create_campaign", {"brand_id": brand["id"], "objective": "PRIVATE CUSTOMER DATA ACQUISITION"}
    )
    asset = await service.execute(
        pa, "create_asset", {"brand_id": brand["id"], "content": {"text": "PRIVATE ASSET"}}
    )
    await service.execute(
        pa,
        "record_event",
        {"external_id": "private-activity", "kind": "conversion", "data": {"private": "CUSTOMER"}},
    )
    result = await service.execute(pa, "delete_workspace", {"confirmation": "DELETE MY WORKSPACE"})
    assert result["deleted"] is True
    with pytest.raises(Exception):
        await authenticate_token(runtime, a["access_token"])
    with pytest.raises(DomainError):
        await service.execute(pa, "get_balance", {})
    with runtime.session_factory() as db:
        assert db.get(User, a["user_id"]).active is False
        assert db.get(User, a["user_id"]).email.startswith("deleted-")
        assert db.get(APIKey, a["key_id"]).revoked_at is not None
        assert db.get(Campaign, campaign["id"]).objective == "Deleted"
        assert db.get(Asset, asset["id"]).content == {}


@pytest.mark.asyncio
async def test_deleting_one_workspace_keeps_shared_identity_for_another(security_setup):
    runtime, service, a, b, pa, _ = security_setup
    with runtime.session_factory() as db:
        db.add(
            Membership(
                tenant_id=b["tenant_id"], user_id=a["user_id"], role="viewer", scopes=["marketing:read"]
            )
        )
        db.commit()
    await service.execute(pa, "delete_workspace", {"confirmation": "DELETE MY WORKSPACE"})
    with runtime.session_factory() as db:
        user = db.get(User, a["user_id"])
        assert user.active is True and user.email == "one@example.com"
        other = db.scalar(
            select(Membership).where(
                Membership.tenant_id == b["tenant_id"], Membership.user_id == a["user_id"]
            )
        )
        assert other.active is True


@pytest.mark.asyncio
async def test_real_rest_sdk_enforces_boundaries_and_retains_job_handles(security_setup):
    runtime, _, a, b, _, _ = security_setup
    from growthos.app import create_app

    app = create_app(runtime)
    async with GrowthOSClient(
        "http://testserver", a["access_token"], transport=httpx.ASGITransport(app=app), allow_http=True
    ) as sdk:
        brand = await sdk.create_brand("SDK brand", "https://example.com")
        generated = await sdk.generate_content(
            brand["id"], "A test campaign", idempotency_key="sdk-stable-key"
        )
        assert generated["idempotency_key"] == "sdk-stable-key"
        assert generated["status"] == "queued"
        with pytest.raises(TimeoutError):
            await sdk.wait_for_job(generated["job_id"], timeout=0.03, poll_interval=0.01)
        with pytest.raises(GrowthOSError) as err:
            await sdk.call("create_brand", {"name": "Invalid", "tenant_id": b["tenant_id"]})
        assert err.value.status == 422
        await sdk.call("cancel_job", {"id": generated["job_id"]})
        assert (await sdk.wait_for_job(generated["job_id"]))["status"] == "cancelled"
