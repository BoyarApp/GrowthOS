import json
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select

from growthos.auth import Principal
from growthos.config import Settings
from growthos.db import Base, uid, utcnow
from growthos.errors import DomainError
from growthos.intelligence import MarketingEngine
from growthos.marketing_jobs import compute_marketing, persist_marketing
from growthos.models import (
    Asset,
    Brand,
    Campaign,
    Job,
    Lead,
    Opportunity,
    ProviderProfile,
    Publication,
    Secret,
    SocialAccount,
    Tenant,
    UsageEntry,
)
from growthos.providers import PublishResult, Receipt
from growthos.runtime import Runtime
from growthos.service import Service
from growthos.util import cipher, digest
from growthos.worker import run_once


STRATEGY = {
    "positioning": "Useful organic marketing",
    "audience": ["small businesses"],
    "hypotheses": [
        {
            "channel": "linkedin",
            "action": "Share an evidenced guide",
            "metric": "qualified enquiries",
            "target": "Test 2 enquiries",
            "evidence_urls": [],
        }
    ],
    "calendar": [{"day": 1, "channel": "linkedin", "topic": "Customer problems", "cta": "Request a guide"}],
    "assumptions": ["Conversion is unproven"],
    "risks": [],
    "advertising_budget": 0,
}


class TestEngine(MarketingEngine):
    __test__ = False
    calls = []
    review_approved = True

    async def generate(self, task, payload):
        self.calls.append((task, payload))
        if task in {"strategy", "optimize_strategy"}:
            data = STRATEGY
        elif task == "qualify_lead":
            data = {
                "score": 80,
                "rationale": "The recorded enquiry matches the service",
                "next_action": "request_details",
                "confidence": "medium",
                "evidence_urls": [],
            }
        elif task == "review_content":
            data = {
                "approved": self.review_approved,
                "evidence_supported": self.review_approved,
                "issues": [] if self.review_approved else ["Unsupported sales claim"],
                "explanation": "Reviewed against supplied evidence",
            }
        elif task == "preview":
            data = {
                "summary": "A first organic marketing experiment",
                "findings": ["Based on supplied business information"],
                "posts": [
                    {
                        "title": "A useful guide",
                        "body": "Start with a customer problem.",
                        "channel": "linkedin",
                        "cta": "Explore",
                        "evidence_urls": [],
                        "review_notes": [],
                    }
                ],
                "seven_day_plan": STRATEGY["calendar"],
                "assumptions": ["Unverified conversion rate"],
            }
        else:
            data = {
                "title": "A useful guide",
                "body": "Start with a real customer problem.",
                "channel": payload.get("channel", "linkedin"),
                "cta": "Explore",
                "evidence_urls": [],
                "review_notes": [],
            }
        return {
            "task": task,
            "data": data,
            "requires_review": True,
            "usage": {
                "input_tokens": 100,
                "output_tokens": 100,
                "model_requests": 1,
                "estimated_cost_usd": 0.002,
            },
        }

    async def audit(self, url):
        return {
            "score": 50,
            "checks": [{"id": "title", "passed": True}],
            "brand": {"name": "Evidence", "website": url, "visible_text": "Public business facts"},
            "evidence": [{"url": url, "sha256": "a" * 64, "retrieved_at": utcnow().isoformat()}],
            "usage": {"model_requests": 0},
        }

    async def research(self, sources, query):
        source = sources[0]
        return {
            "query": query,
            "results": [
                {
                    "title": "Looking for marketing help",
                    "text": "Marketing assistance needed",
                    "url": source["url"] + "/article",
                    "source_url": source["url"],
                    "source_sha256": "b" * 64,
                    "retrieved_at": utcnow().isoformat(),
                }
            ],
            "evidence": [{"url": source["url"]}],
            "source_errors": [],
            "usage": {"model_requests": 0},
        }


@pytest.fixture
def system(tmp_path):
    settings = Settings(
        database_url="sqlite:///:memory:",
        asset_dir=tmp_path / "assets",
        public_base_url="https://growth.example",
        external_actions_enabled=True,
        ai_model="test-model",
        ai_api_key="not-live",
    )
    runtime = Runtime(settings)
    Base.metadata.create_all(runtime.engine)
    runtime.intelligence = lambda config: TestEngine(config)
    TestEngine.calls = []
    TestEngine.review_approved = True
    with runtime.session_factory() as db, db.begin():
        tenant = Tenant(
            id=uid(),
            name="Example business",
            credits=500,
            plan="business",
            period_end=utcnow() + timedelta(days=30),
        )
        db.add(tenant)
        db.flush()
        brand = Brand(
            id=uid(), tenant_id=tenant.id, name="Example", website="https://business.example", data={}
        )
        db.add(brand)
        db.flush()
        ids = tenant.id, brand.id
    actor = Principal(ids[0], "test-owner", frozenset({"*"}))
    yield runtime, actor, ids[1]
    runtime.engine.dispose()


async def enqueue(runtime, actor, op, args):
    result = await Service(runtime).execute(actor, op, {**args, "idempotency_key": "request-" + uid()})
    with runtime.session_factory() as db:
        return db.get(Job, result["job_id"])


@pytest.mark.asyncio
async def test_worker_generates_and_settles_content_atomically(system):
    runtime, actor, brand_id = system
    job = await enqueue(runtime, actor, "generate_content", {"brand_id": brand_id, "platforms": ["linkedin"]})
    assert await run_once(runtime)
    with runtime.session_factory() as db:
        finished = db.get(Job, job.id)
        assert finished.status == "succeeded", finished.error
        asset = db.get(Asset, finished.result["asset_ids"][0])
        assert asset.content["text"] == "Start with a real customer problem."
        assert asset.review["generator_job_id"] == job.id
        assert db.get(Tenant, actor.tenant_id).credits == 497
        assert db.get(Tenant, actor.tenant_id).ai_cost_micros == 2000
        assert db.scalar(select(func.count(UsageEntry.id)).where(UsageEntry.reference == job.id)) == 2
    assert not await run_once(runtime)


@pytest.mark.asyncio
async def test_missing_managed_model_is_failed_and_reservation_released(system):
    runtime, actor, brand_id = system
    runtime.intelligence = None
    runtime.settings.ai_model = ""
    job = await enqueue(runtime, actor, "generate_content", {"brand_id": brand_id})
    await run_once(runtime)
    with runtime.session_factory() as db:
        finished = db.get(Job, job.id)
        assert finished.status == "failed"
        assert finished.error["code"] == "integration_unavailable"
        assert db.get(Tenant, actor.tenant_id).credits == 500
        assert db.scalar(select(func.count(Asset.id))) == 0


@pytest.mark.asyncio
async def test_execution_rechecks_tenant_ownership(system):
    runtime, actor, brand_id = system
    with runtime.session_factory() as db, db.begin():
        outsider = Tenant(id=uid(), name="Other", credits=100)
        db.add(outsider)
        db.flush()
        wrong = Brand(id=uid(), tenant_id=outsider.id, name="Private", data={})
        db.add(wrong)
        db.flush()
        job = Job(
            id=uid(),
            tenant_id=actor.tenant_id,
            operation="analyze_brand",
            payload={"brand_id": wrong.id},
            payload_digest="d",
            idempotency_key="cross-tenant",
        )
        db.add(job)
        db.flush()
    with pytest.raises(DomainError) as error:
        await compute_marketing(runtime, job)
    assert error.value.code == "not_found"


@pytest.mark.asyncio
async def test_brand_change_invalidates_completed_generation(system):
    runtime, actor, brand_id = system
    job = await enqueue(runtime, actor, "generate_content", {"brand_id": brand_id})
    result = await compute_marketing(runtime, job)
    with runtime.session_factory() as db, db.begin():
        db.get(Brand, brand_id).version += 1
    with runtime.session_factory() as db, pytest.raises(DomainError, match="Brand changed"):
        with db.begin():
            persist_marketing(db, db.get(Job, job.id), result)
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count(Asset.id))) == 0


@pytest.mark.asyncio
async def test_brand_audit_is_persisted_with_version_and_evidence(system):
    runtime, actor, brand_id = system
    job = await enqueue(runtime, actor, "analyze_brand", {"brand_id": brand_id})
    await run_once(runtime)
    with runtime.session_factory() as db:
        assert db.get(Job, job.id).status == "succeeded"
        brand = db.get(Brand, brand_id)
        assert brand.version == 2
        assert brand.data["evidence"][0]["sha256"] == "a" * 64


@pytest.mark.asyncio
async def test_research_persists_provenance_and_deduplicates_sources(system):
    runtime, actor, brand_id = system
    source = await Service(runtime).execute(
        actor,
        "create_source",
        {
            "url": "https://source.example/feed",
            "kind": "rss",
            "permission_note": "Customer-owned authorized feed",
        },
    )
    for _ in range(2):
        job = await enqueue(
            runtime, actor, "research_market", {"source_ids": [source["id"]], "query": "marketing"}
        )
        await run_once(runtime)
        with runtime.session_factory() as db:
            assert db.get(Job, job.id).status == "succeeded", db.get(Job, job.id).error
    with runtime.session_factory() as db:
        opportunities = db.scalars(select(Opportunity)).all()
        assert len(opportunities) == 1
        assert opportunities[0].source_id == source["id"]
        assert opportunities[0].evidence["source_sha256"] == "b" * 64


@pytest.mark.asyncio
async def test_preview_has_real_files_and_no_server_paths_in_result(system):
    runtime, actor, brand_id = system
    job = await enqueue(runtime, actor, "create_preview", {"brand_id": brand_id})
    await run_once(runtime)
    with runtime.session_factory() as db:
        finished = db.get(Job, job.id)
        assert finished.status == "succeeded", finished.error
        assert len(finished.result["assets"]) == 3  # exactly one draft from fixture, one graphic, one page
        assert str(runtime.settings.asset_dir) not in json.dumps(finished.result)
        page = next(a for a in finished.result["assets"] if a["kind"] == "page")
        assert page["public_token"]
        for asset in finished.result["assets"]:
            for item in asset["content"].get("files", []):
                assert Path(runtime.settings.asset_dir / actor.tenant_id / item["storage_key"]).is_file()
                assert item["mime"] == item["content_type"]
        assert "audit" in finished.result["value"]


@pytest.mark.asyncio
async def test_hosted_page_submits_only_to_token_bound_local_endpoint(system):
    runtime, actor, brand_id = system
    job = await enqueue(
        runtime,
        actor,
        "create_marketing_tool",
        {"brand_id": brand_id, "spec": {"title": "Staffing budget", "calculator": "staffing_markup"}},
    )
    await run_once(runtime)
    with runtime.session_factory() as db:
        finished = db.get(Job, job.id)
        assert finished.status == "succeeded", finished.error
        asset = finished.result["assets"][0]
        assert f"/forms/{asset['public_token']}" in asset["content"]["html"]
        assert "onerror" not in asset["content"]["html"]


def campaign_fixture(runtime, actor, brand_id, *, autonomous=False, platform="linkedin"):
    with runtime.session_factory() as db, db.begin():
        profile = ProviderProfile(
            id=uid(), tenant_id=actor.tenant_id, provider="post-upload", remote_id="test-profile"
        )
        db.add(profile)
        db.flush()
        account = SocialAccount(
            id=uid(),
            tenant_id=actor.tenant_id,
            provider="post-upload",
            profile_id=profile.id,
            platform=platform,
            remote_id="test-account",
        )
        db.add(account)
        db.flush()
        campaign = Campaign(
            id=uid(),
            tenant_id=actor.tenant_id,
            brand_id=brand_id,
            objective="Generate relevant business enquiries",
            status="active",
            strategy=STRATEGY,
            autonomy="autonomous" if autonomous else "supervised",
            policy={
                "account_ids": [account.id],
                "source_ids": [],
                "max_posts_per_cycle": 1,
                "require_review": not autonomous,
            },
            authorized_by=actor.actor_id,
            authorized_at=utcnow(),
            ends_at=utcnow() + timedelta(days=30),
            budget_credits=100,
        )
        db.add(campaign)
        db.flush()
        job = Job(
            id=uid(),
            tenant_id=actor.tenant_id,
            campaign_id=campaign.id,
            operation="campaign_cycle",
            payload={"campaign_id": campaign.id},
            payload_digest=digest({"campaign_id": campaign.id}),
            idempotency_key="cycle-test",
        )
        db.add(job)
        db.flush()
        return job, campaign.id


@pytest.mark.parametrize(
    "autonomous,review_passed,expected",
    [(False, True, "draft"), (True, False, "draft"), (True, True, "scheduled")],
)
@pytest.mark.asyncio
async def test_campaign_cycle_review_and_authorization_gate(system, autonomous, review_passed, expected):
    runtime, actor, brand_id = system
    TestEngine.review_approved = review_passed
    job, campaign_id = campaign_fixture(runtime, actor, brand_id, autonomous=autonomous)
    await run_once(runtime)
    with runtime.session_factory() as db:
        finished = db.get(Job, job.id)
        assert finished.status == "succeeded", finished.error
        post = db.scalar(select(Publication).where(Publication.campaign_id == campaign_id))
        assert post.status == expected
        queued = db.scalars(select(Job).where(Job.operation == "publish")).all()
        assert len(queued) == (1 if expected == "scheduled" else 0)
        assert post.approved_by == ("campaign:" + campaign_id if expected == "scheduled" else None)
        assert db.get(Asset, post.asset_id).content["text"]


@pytest.mark.asyncio
async def test_autonomous_campaign_reaches_publishing_worker(system):
    runtime, actor, brand_id = system
    published = []

    class Provider:
        async def publish(self, request):
            published.append(request)
            return PublishResult(
                "remote-post",
                "published",
                (Receipt("linkedin", "published", "post-1", "https://linkedin.com/posts/example"),),
            )

    runtime.providers["post-upload"] = Provider()
    job, campaign_id = campaign_fixture(runtime, actor, brand_id, autonomous=True)
    assert await run_once(runtime)
    assert await run_once(runtime)
    with runtime.session_factory() as db:
        post = db.scalar(select(Publication).where(Publication.campaign_id == campaign_id))
        assert post.status == "published"
        assert db.get(Tenant, actor.tenant_id).publication_count == 1
    assert len(published) == 1
    assert published[0].text == "Start with a real customer problem."
    assert not await run_once(runtime)


@pytest.mark.asyncio
async def test_campaign_paused_during_compute_does_not_save_or_publish(system):
    runtime, actor, brand_id = system
    job, campaign_id = campaign_fixture(runtime, actor, brand_id, autonomous=True)
    output = await compute_marketing(runtime, job)
    with runtime.session_factory() as db, db.begin():
        db.get(Campaign, campaign_id).status = "paused"
    with runtime.session_factory() as db, pytest.raises(DomainError, match="Campaign changed"):
        with db.begin():
            persist_marketing(db, db.get(Job, job.id), output)
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count(Asset.id))) == 0


@pytest.mark.asyncio
async def test_changed_destination_options_revoke_in_flight_auto_approval(system):
    runtime, actor, brand_id = system
    job, campaign_id = campaign_fixture(runtime, actor, brand_id, autonomous=True)
    output = await compute_marketing(runtime, job)
    with runtime.session_factory() as db, db.begin():
        campaign = db.get(Campaign, campaign_id)
        account_id = campaign.policy["account_ids"][0]
        campaign.policy = {
            **campaign.policy,
            "account_options": {account_id: {"linkedin_visibility": "CONNECTIONS"}},
        }
    with runtime.session_factory() as db, pytest.raises(DomainError, match="settings or authorization"):
        with db.begin():
            persist_marketing(db, db.get(Job, job.id), output)
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count(Publication.id))) == 0
        assert db.scalar(select(func.count(Asset.id))) == 0


@pytest.mark.asyncio
async def test_finalization_rejection_still_accounts_for_consumed_inference(system):
    runtime, actor, brand_id = system
    job, campaign_id = campaign_fixture(runtime, actor, brand_id, autonomous=True)

    class ChangingPolicyEngine(TestEngine):
        async def generate(self, task, payload):
            result = await super().generate(task, payload)
            if task == "review_content":
                with runtime.session_factory() as db, db.begin():
                    campaign = db.get(Campaign, campaign_id)
                    campaign.policy = {**campaign.policy, "require_review": True}
            return result

    runtime.intelligence = lambda config: ChangingPolicyEngine(config)
    assert await run_once(runtime)
    with runtime.session_factory() as db:
        finished = db.get(Job, job.id)
        assert finished.status == "failed"
        assert finished.error["code"] == "campaign_changed"
        assert db.scalar(select(func.count(Publication.id))) == 0
        assert db.scalar(select(func.count(Asset.id))) == 0
        assert db.get(Tenant, actor.tenant_id).ai_cost_micros == 4000


@pytest.mark.asyncio
async def test_byok_secret_is_not_in_result_and_platform_cost_is_zero(system):
    runtime, actor, brand_id = system
    with runtime.session_factory() as db, db.begin():
        db.add(
            Secret(
                tenant_id=actor.tenant_id,
                name="ai",
                ciphertext=cipher(runtime.settings).encrypt(b"private-tenant-key").decode(),
                public_config={"model": "tenant-model"},
            )
        )
    captured = []

    def factory(config):
        captured.append(config)
        return TestEngine(config)

    runtime.intelligence = factory
    job = await enqueue(runtime, actor, "generate_content", {"brand_id": brand_id})
    await run_once(runtime)
    with runtime.session_factory() as db:
        result = db.get(Job, job.id).result
        assert result["cost_micros"] == 0
        assert result["usage"]["billing_mode"] == "byok"
        assert "private-tenant-key" not in json.dumps(result)
    assert captured[0].api_key == "private-tenant-key"
    assert captured[0].model == "tenant-model"
    assert captured[0].max_cost_usd is None


@pytest.mark.asyncio
async def test_managed_engine_receives_reserved_job_cost_ceiling(system):
    runtime, actor, brand_id = system
    captured = []

    def factory(config):
        captured.append(config)
        return TestEngine(config)

    runtime.intelligence = factory
    job = await enqueue(runtime, actor, "generate_content", {"brand_id": brand_id})
    assert job.cost_reservation_micros > 0
    await run_once(runtime)
    assert captured[0].max_cost_usd == job.cost_reservation_micros / 1_000_000


@pytest.mark.asyncio
async def test_lead_qualification_is_persisted_without_consent_upgrade(system):
    runtime, actor, brand_id = system
    lead = await Service(runtime).execute(
        actor, "create_lead", {"email": "buyer@example.com", "name": "Buyer"}
    )
    job = await enqueue(runtime, actor, "qualify_lead", {"brand_id": brand_id, "lead_id": lead["id"]})
    await run_once(runtime)
    with runtime.session_factory() as db:
        assert db.get(Job, job.id).status == "succeeded"
        saved = db.get(Lead, lead["id"])
        assert saved.qualification["score"] == 80
        assert saved.status == "qualified"
        assert saved.consent == "none"


@pytest.mark.asyncio
async def test_pinterest_requires_customer_board_selection_before_auto_publish(system):
    runtime, actor, brand_id = system
    job, campaign_id = campaign_fixture(runtime, actor, brand_id, autonomous=True, platform="pinterest")
    await run_once(runtime)
    with runtime.session_factory() as db:
        assert db.get(Job, job.id).status == "succeeded", db.get(Job, job.id).error
        post = db.scalar(select(Publication).where(Publication.campaign_id == campaign_id))
        assert post.status == "draft"
        asset = db.get(Asset, post.asset_id)
        assert asset.review["required_account_options"] == ["pinterest_board_id"]
        assert asset.review["requires_input"] is True
        assert db.scalar(select(func.count(Job.id)).where(Job.operation == "publish")) == 0


@pytest.mark.asyncio
async def test_instagram_cycle_generates_jpeg_for_primary_provider(system):
    runtime, actor, brand_id = system
    job, campaign_id = campaign_fixture(runtime, actor, brand_id, autonomous=False, platform="instagram")
    await run_once(runtime)
    with runtime.session_factory() as db:
        assert db.get(Job, job.id).status == "succeeded", db.get(Job, job.id).error
        post = db.scalar(select(Publication).where(Publication.campaign_id == campaign_id))
        asset = db.get(Asset, post.asset_id)
        assert asset.content["media_urls"][0].endswith(".jpg")
        assert any(file["mime"] == "image/jpeg" for file in asset.content["files"])


@pytest.mark.parametrize(
    "account_options",
    [
        {"other-account": {"privacy_level": "SELF_ONLY"}},
        {"account-id": {"remote_id": "another-tenant"}},
        {"account-id": {"privacy_level": {"nested": "bad"}}},
    ],
)
def test_campaign_option_maps_are_tenant_bounded(account_options):
    with pytest.raises(DomainError, match="options|option"):
        Service._campaign_policy(
            {"account_ids": ["account-id"], "account_options": account_options}, "autonomous"
        )
