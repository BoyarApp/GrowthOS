"""Application boundary: all clients use this exact authorization and accounting path."""

from datetime import timedelta
from urllib.parse import urlparse

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from growthos.accounting import reserve_job, settle
from growthos.db import aware, utcnow
from growthos.errors import DomainError
from growthos.models import (
    Asset,
    AuditLog,
    Brand,
    Campaign,
    CommandReceipt,
    Event,
    Experiment,
    Job,
    Lead,
    Message,
    NetworkProfile,
    Opportunity,
    Payment,
    ProviderProfile,
    Secret,
    SocialAccount,
    Source,
    Tenant,
    TrackingLink,
    UsageEntry,
    Publication,
)
from growthos.operations import OPERATIONS
from growthos.util import check_url, cipher, digest, jsonable, post_digest, serialize


def own(db, model, tenant_id, entity_id):
    row = db.scalar(select(model).where(model.id == entity_id, model.tenant_id == tenant_id))
    if row is None:
        raise DomainError("not_found", "Resource was not found in this workspace", 404)
    return row


def assert_execute(runtime, tenant):
    if tenant.status != "active" or runtime.settings.global_pause:
        raise DomainError("execution_paused", "Workspace execution is paused", 409)
    if not runtime.settings.external_actions_enabled:
        raise DomainError(
            "external_actions_disabled", "Server operator has not enabled external actions", 409
        )


class Service:
    def __init__(self, runtime):
        self.runtime = runtime

    async def execute(self, principal, name, args, request_id=None):
        spec = OPERATIONS.get(name)
        if not spec:
            raise DomainError("unknown_operation", "Unknown operation", 404)
        if "*" not in principal.scopes and spec.scope not in principal.scopes:
            raise DomainError("forbidden", f"Required scope: {spec.scope}", 403)
        try:
            value = spec.schema.model_validate(args)
        except ValidationError as exc:
            # Never echo rejected secrets, prompts or tokens in validation responses.
            raise DomainError(
                "invalid_input",
                "Input validation failed",
                422,
                {"fields": [{"loc": list(e["loc"]), "type": e["type"]} for e in exc.errors()]},
            ) from None
        p = value.model_dump(mode="json")
        key = p.get("idempotency_key")
        try:
            with self.runtime.session_factory() as db, db.begin():
                tenant = db.get(Tenant, principal.tenant_id)
                if not tenant or tenant.status == "deleted":
                    raise DomainError("forbidden", "Workspace is unavailable", 403)
                if (
                    tenant.status != "active"
                    and not spec.readonly
                    and name
                    not in (
                        "pause_workspace",
                        "cancel_job",
                        "cancel_post",
                        "pause_campaign",
                        "cancel_campaign",
                        "delete_workspace",
                        "disconnect_account",
                        "delete_credential",
                        "billing_portal",
                    )
                ):
                    raise DomainError(
                        "workspace_paused", "Resume the workspace before creating new work", 409
                    )
                self._references(db, principal.tenant_id, p)
                if key and not spec.background:
                    old = db.scalar(
                        select(CommandReceipt).where(
                            CommandReceipt.tenant_id == tenant.id,
                            CommandReceipt.operation == name,
                            CommandReceipt.idempotency_key == key,
                        )
                    )
                    if old:
                        if old.digest != digest(p):
                            raise DomainError(
                                "idempotency_conflict", "Idempotency key has a different payload", 409
                            )
                        if old.result.get("encrypted_response"):
                            import json

                            return json.loads(
                                cipher(self.runtime.settings).decrypt(
                                    old.result["encrypted_response"].encode()
                                )
                            )
                        return old.result
                if spec.background:
                    if tenant.ai_cost_micros >= self.runtime.settings.ai_monthly_cost_ceiling_cents * 10000:
                        raise DomainError(
                            "ai_budget_exhausted", "Workspace provider cost ceiling reached", 402
                        )
                    credits = spec.credits
                    if name == "generate_content":
                        credits *= max(1, len(p.get("platforms", [])))
                    if name == "research_market":
                        credits *= max(1, (len(p["source_ids"]) + 4) // 5)
                    job = reserve_job(
                        db,
                        tenant.id,
                        name,
                        p,
                        digest(p),
                        key,
                        credits,
                        campaign_id=p.get("campaign_id"),
                        max_cost_micros=credits * 10000,
                        cost_ceiling_micros=self.runtime.settings.ai_monthly_cost_ceiling_cents * 10000,
                    )
                    result = self._job_response(job)
                else:
                    result = await self._dispatch(db, tenant, principal, name, p)
                    result = jsonable(result)
                    if key:
                        cached_result = result
                        if name in ("connect_account", "create_checkout"):
                            import json

                            cached_result = {
                                "encrypted_response": cipher(self.runtime.settings)
                                .encrypt(json.dumps(result).encode())
                                .decode()
                            }
                        db.add(
                            CommandReceipt(
                                tenant_id=tenant.id,
                                operation=name,
                                idempotency_key=key,
                                digest=digest(p),
                                result=cached_result,
                            )
                        )
                if not spec.readonly:
                    # Input bodies may contain private content; log only identity and operation metadata.
                    db.add(
                        AuditLog(
                            tenant_id=tenant.id,
                            actor_id=principal.actor_id,
                            action=name,
                            entity_id=result.get("id") or result.get("job_id"),
                            channel=getattr(principal, "channel", "api"),
                            data={"request_id": request_id, "autonomous": False},
                        )
                    )
                return result
        except IntegrityError:
            raise DomainError(
                "conflict", "Concurrent or duplicate operation; retry with the same idempotency key", 409
            ) from None

    def _references(self, db, tenant_id, payload):
        for field, model in (
            ("brand_id", Brand),
            ("campaign_id", Campaign),
            ("asset_id", Asset),
            ("account_id", SocialAccount),
            ("lead_id", Lead),
        ):
            if payload.get(field):
                own(db, model, tenant_id, payload[field])
        for source_id in payload.get("source_ids", []):
            own(db, Source, tenant_id, source_id)

    def _list(self, db, model, tenant_id, p):
        rows = db.scalars(
            select(model)
            .where(model.tenant_id == tenant_id)
            .order_by(model.created_at.desc(), model.id)
            .offset(p.get("offset", 0))
            .limit(p.get("limit", 50))
        ).all()
        return {
            "items": [serialize(r) for r in rows],
            "limit": p.get("limit", 50),
            "offset": p.get("offset", 0),
        }

    @staticmethod
    def _job_response(job):
        return {
            "job_id": job.id,
            "status": job.status,
            "reserved_credits": job.credits,
            "status_url": f"/v1/jobs/{job.id}",
        }

    async def _dispatch(self, db, tenant, actor, name, p):
        list_types = {
            "list_brands": Brand,
            "list_sources": Source,
            "list_opportunities": Opportunity,
            "list_campaigns": Campaign,
            "list_assets": Asset,
            "list_accounts": SocialAccount,
            "list_posts": Publication,
            "list_leads": Lead,
            "list_usage": UsageEntry,
            "list_jobs": Job,
        }
        if name in list_types:
            return self._list(db, list_types[name], tenant.id, p)
        get_types = {
            "get_campaign": Campaign,
            "get_asset": Asset,
            "get_post": Publication,
            "get_job_status": Job,
        }
        if name in get_types:
            row = own(db, get_types[name], tenant.id, p["id"])
            output = serialize(row)
            if isinstance(row, Publication):
                output["approval_digest"] = post_digest(row, own(db, Asset, tenant.id, row.asset_id))
            return output
        if name == "create_brand":
            if p.get("website"):
                check_url(p["website"])
            row = Brand(tenant_id=tenant.id, **p)
            db.add(row)
            db.flush()
            return serialize(row)
        if name == "create_source":
            check_url(p["url"])
            row = Source(tenant_id=tenant.id, **p)
            db.add(row)
            db.flush()
            return serialize(row)
        if name == "create_campaign":
            policy = self._campaign_policy(p["policy"], p["autonomy"])
            row = Campaign(
                tenant_id=tenant.id,
                brand_id=p["brand_id"],
                objective=p["objective"],
                autonomy=p["autonomy"],
                budget_credits=p["budget_credits"],
                policy=policy,
                ends_at=utcnow() + timedelta(days=p["duration_days"]),
            )
            for account in policy.get("account_ids", []):
                own(db, SocialAccount, tenant.id, account)
            for source in policy.get("source_ids", []):
                own(db, Source, tenant.id, source)
            db.add(row)
            db.flush()
            return serialize(row)
        if name == "start_campaign":
            row = own(db, Campaign, tenant.id, p["id"])
            if not p["authorize"]:
                raise DomainError(
                    "authorization_required", "Set authorize=true after reviewing the campaign policy", 409
                )
            if row.status == "active":
                return serialize(row)
            if row.status in ("cancelled", "completed") or aware(row.ends_at) <= utcnow():
                raise DomainError("invalid_state", "This campaign has ended", 409)
            if not row.policy.get("account_ids") and row.autonomy == "autonomous":
                raise DomainError(
                    "account_required",
                    "Autonomous social campaigns require approved destination accounts",
                    409,
                )
            row.status, row.authorized_by, row.authorized_at = "active", actor.actor_id, utcnow()
            row.next_run_at = utcnow()
            return serialize(row)
        if name in ("pause_campaign", "cancel_campaign"):
            row = own(db, Campaign, tenant.id, p["id"])
            row.status = "paused" if name == "pause_campaign" else "cancelled"
            row.next_run_at = None
            for j in db.scalars(
                select(Job).where(Job.campaign_id == row.id, Job.status.in_(["queued", "running"]))
            ):
                j.cancel_requested = True
                if j.status == "queued":
                    j.status = "cancelled"
                    settle(db, j, False)
            for post in db.scalars(
                select(Publication).where(
                    Publication.campaign_id == row.id,
                    Publication.status.in_(["draft", "approved", "scheduled"]),
                )
            ):
                if post.remote_id:
                    self._queue(db, tenant.id, "cancel_publication", {"id": post.id}, f"pause:{post.id}")
                else:
                    post.status = "cancelled"
            return serialize(row)
        if name in ("create_asset", "revise_asset"):
            if name == "revise_asset":
                old = own(db, Asset, tenant.id, p["id"])
                row = Asset(
                    tenant_id=tenant.id,
                    brand_id=old.brand_id,
                    campaign_id=old.campaign_id,
                    kind=old.kind,
                    content=p["content"],
                    digest=digest(p["content"]),
                    parent_id=old.id,
                )
                for post in db.scalars(
                    select(Publication).where(
                        Publication.asset_id == old.id,
                        Publication.status.in_(["draft", "approved", "scheduled"]),
                    )
                ):
                    if post.remote_id:
                        self._queue(
                            db, tenant.id, "cancel_publication", {"id": post.id}, f"revision:{post.id}"
                        )
                    else:
                        post.status, post.approved_digest = "cancelled", None
            else:
                row = Asset(tenant_id=tenant.id, **p, digest=digest(p["content"]))
            db.add(row)
            db.flush()
            return serialize(row)
        if name == "connect_account":
            return await self._connect(db, tenant, p)
        if name == "sync_accounts":
            return await self._sync_accounts(db, tenant, p)
        if name == "disconnect_account":
            account = own(db, SocialAccount, tenant.id, p["id"])
            profile = own(db, ProviderProfile, tenant.id, account.profile_id)
            account.status = "disconnected"
            # Provider failure rolls back account change; credential revocation is never falsely reported.
            provider = self.runtime.provider(account.provider)
            if not await provider.disconnect(profile.remote_id, account.platform, account.remote_id):
                raise DomainError(
                    "revocation_unconfirmed", "The provider has not confirmed account revocation", 502
                )
            return {"id": account.id, "status": "disconnected"}
        if name == "schedule_post":
            account = own(db, SocialAccount, tenant.id, p["account_id"])
            if account.status != "connected":
                raise DomainError(
                    "account_disconnected", "Connect this social account before scheduling", 409
                )
            from datetime import datetime, timezone

            when = datetime.fromisoformat(p["scheduled_at"]).astimezone(timezone.utc)
            if when < utcnow() - timedelta(minutes=5):
                raise DomainError("past_schedule", "Publication time is in the past")
            asset = own(db, Asset, tenant.id, p["asset_id"])
            if p["campaign_id"] and asset.campaign_id and asset.campaign_id != p["campaign_id"]:
                raise DomainError("campaign_mismatch", "Asset belongs to another campaign")
            row = Publication(
                tenant_id=tenant.id,
                asset_id=asset.id,
                account_id=account.id,
                campaign_id=p["campaign_id"],
                scheduled_at=when,
                options=p["options"],
            )
            db.add(row)
            db.flush()
            return {**serialize(row), "approval_digest": post_digest(row, asset)}
        if name == "approve_post":
            post = own(db, Publication, tenant.id, p["id"])
            if post.status not in ("draft", "approved"):
                raise DomainError("invalid_state", "Only an unpublished draft can be approved", 409)
            expected = post_digest(post, own(db, Asset, tenant.id, post.asset_id))
            if p["digest"] != expected:
                raise DomainError(
                    "stale_approval", "Review the current content and schedule before approving", 409
                )
            post.approved_digest, post.approved_by, post.status = expected, actor.actor_id, "approved"
            return serialize(post)
        if name == "publish_post":
            post = own(db, Publication, tenant.id, p["id"])
            if post.status != "approved":
                raise DomainError("approval_required", "Approve this publication before queueing", 409)
            assert_execute(self.runtime, tenant)
            post.status = "scheduled"
            job = self._queue(
                db,
                tenant.id,
                "publish",
                {"id": post.id},
                f"publish:{post.id}",
                run_at=post.scheduled_at,
                campaign_id=post.campaign_id,
            )
            return {**self._job_response(job), "publication_id": post.id}
        if name in ("reconcile_post", "cancel_post"):
            post = own(db, Publication, tenant.id, p["id"])
            if (
                name == "cancel_post"
                and not post.remote_id
                and post.status in ("draft", "approved", "scheduled")
            ):
                post.status = "cancelled"
                for job in db.scalars(
                    select(Job).where(
                        Job.tenant_id == tenant.id, Job.operation == "publish", Job.status == "queued"
                    )
                ):
                    if job.payload.get("id") == post.id:
                        job.status, job.cancel_requested = "cancelled", True
                        settle(db, job, False)
                return serialize(post)
            operation = "reconcile_publication" if name == "reconcile_post" else "cancel_publication"
            job = self._queue(db, tenant.id, operation, {"id": post.id}, p["idempotency_key"])
            return self._job_response(job)
        if name == "export_post":
            post = own(db, Publication, tenant.id, p["id"])
            asset = own(db, Asset, tenant.id, post.asset_id)
            account = own(db, SocialAccount, tenant.id, post.account_id)
            return {
                "id": post.id,
                "platform": account.platform,
                "content": asset.content,
                "scheduled_at": post.scheduled_at,
                "status": post.status,
                "requires_manual_publication": True,
            }
        if name == "confirm_manual_post":
            post = own(db, Publication, tenant.id, p["id"])
            if post.status not in ("draft", "approved"):
                raise DomainError(
                    "invalid_state", "Cancel queued automation before recording a manual publication", 409
                )
            check_url(p["published_url"])
            post.status = "manually_reported"
            post.receipt = {
                "url": p["published_url"],
                "source": "customer_confirmation",
                "actor": actor.actor_id,
            }
            return serialize(post)
        if name == "create_lead":
            old = db.scalar(select(Lead).where(Lead.tenant_id == tenant.id, Lead.email == p["email"].lower()))
            if old:
                return serialize(old)
            row = Lead(
                tenant_id=tenant.id, email=p["email"].lower(), name=p["name"], attribution=p["attribution"]
            )
            db.add(row)
            db.flush()
            return serialize(row)
        if name == "manage_consent":
            lead = own(db, Lead, tenant.id, p["id"])
            if p["action"] == "suppress":
                from growthos.consent import suppress_lead

                suppress_lead(db, lead, "workspace_suppression")
                return serialize(lead)
            if lead.consent == "suppressed":
                raise DomainError("suppressed", "A suppressed recipient must opt in themselves", 409)
            # Return a link for the recipient. We do not automatically email an unconsenting imported list.
            return {
                "id": lead.id,
                "consent_url": f"{self.runtime.settings.public_base_url}/consent/{lead.unsubscribe_token}",
                "delivery": "Public enrollment link only. The recipient must separately verify their mailbox. No email was sent.",
            }
        if name == "create_message":
            row = Message(tenant_id=tenant.id, **p, digest=digest(p))
            db.add(row)
            db.flush()
            return serialize(row)
        if name == "send_message":
            row = own(db, Message, tenant.id, p["id"])
            lead = own(db, Lead, tenant.id, row.lead_id)
            if lead.consent != "confirmed":
                raise DomainError("consent_required", "Recipient has not confirmed marketing consent", 409)
            if row.digest != p["digest"]:
                raise DomainError("stale_approval", "Review the exact email draft before approving", 409)
            if row.status != "draft":
                raise DomainError("invalid_state", "This message is already queued or sent", 409)
            assert_execute(self.runtime, tenant)
            row.approved_digest, row.status = row.digest, "queued"
            return self._job_response(
                self._queue(db, tenant.id, "send_email", {"id": row.id}, f"email:{row.id}")
            )
        if name == "create_tracking_link":
            check_url(p["target_url"])
            row = TrackingLink(tenant_id=tenant.id, **p)
            db.add(row)
            db.flush()
            return {
                "id": row.id,
                "url": f"{self.runtime.settings.public_base_url}/r/{row.token}",
                "cohort": row.cohort,
            }
        if name == "record_event":
            old = db.scalar(
                select(Event).where(Event.tenant_id == tenant.id, Event.external_id == p["external_id"])
            )
            if old:
                return {"id": old.id, "duplicate": True}
            row = Event(tenant_id=tenant.id, **p)
            db.add(row)
            db.flush()
            return {"id": row.id, "verified_payment": False}
        if name == "get_performance":
            return self._performance(db, tenant.id, p.get("campaign_id"))
        if name == "get_revenue_attribution":
            payments = db.scalars(select(Payment).where(Payment.tenant_id == tenant.id)).all()
            live = [r for r in payments if r.live and r.currency == "usd"]
            return {
                "subscription_payments_to_service": [serialize(r) for r in payments],
                "live_paid_usd_cents": sum(r.amount_cents for r in live),
                "live_refunded_usd_cents": sum(r.refunded_cents for r in live),
                "reported_customer_conversions": self._performance(db, tenant.id)["events"].get(
                    "conversion", 0
                ),
                "customer_revenue_verification": "Customer-reported conversions are not independently verified revenue.",
                "cohort": tenant.attribution,
            }
        if name == "create_experiment":
            row = Experiment(tenant_id=tenant.id, **p)
            db.add(row)
            db.flush()
            return serialize(row)
        if name == "get_experiment":
            ex = own(db, Experiment, tenant.id, p["id"])
            outcomes = {v: {"exposures": 0, "conversions": 0} for v in ex.variants}
            for event in db.scalars(select(Event).where(Event.tenant_id == tenant.id)):
                data = event.data
                if data.get("experiment_id") == ex.id and data.get("variant") in outcomes:
                    if event.kind == "experiment_exposure":
                        outcomes[data["variant"]]["exposures"] += 1
                    if event.kind == ex.metric:
                        outcomes[data["variant"]]["conversions"] += 1
            return {
                **serialize(ex),
                "outcomes": outcomes,
                "conclusion": "Descriptive counts; no causal lift or significance claim.",
            }
        if name == "set_network_profile":
            row = db.scalar(select(NetworkProfile).where(NetworkProfile.tenant_id == tenant.id))
            if not row:
                row = NetworkProfile(tenant_id=tenant.id)
                db.add(row)
            allowed = {"name", "website", "industry", "offers", "seeks", "description", "contact_url"}
            row.enabled = p["enabled"]
            row.data = {k: v for k, v in p["data"].items() if k in allowed}
            for k in ("website", "contact_url"):
                if row.data.get(k):
                    check_url(row.data[k])
            db.flush()
            return serialize(row)
        if name == "discover_partners":
            mine = db.scalar(
                select(NetworkProfile).where(
                    NetworkProfile.tenant_id == tenant.id, NetworkProfile.enabled.is_(True)
                )
            )
            if not mine:
                raise DomainError(
                    "opt_in_required", "Opt into the network before discovering partner profiles", 409
                )
            rows = db.scalars(
                select(NetworkProfile)
                .where(NetworkProfile.enabled.is_(True), NetworkProfile.tenant_id != tenant.id)
                .order_by(NetworkProfile.created_at)
                .limit(p["limit"])
                .offset(p["offset"])
            ).all()
            return {
                "items": [{"profile_id": r.id, "public_profile": r.data} for r in rows],
                "contact_lists_shared": False,
            }
        if name == "get_balance":
            s = self.runtime.settings
            return {
                "credits": tenant.credits,
                "plan": tenant.plan,
                "period_end": tenant.period_end,
                "publications_used": tenant.publication_count,
                "publications_limit": s.monthly_publications,
                "x_used": tenant.x_count,
                "x_limit": s.monthly_x_publications,
                "provider_cost_usd_micros": tenant.ai_cost_micros,
                "reserved_provider_cost_usd_micros": tenant.ai_reserved_micros,
                "provider_cost_ceiling_usd_micros": s.ai_monthly_cost_ceiling_cents * 10000,
                "automatic_overage": False,
            }
        if name == "estimate_cost":
            spec = OPERATIONS.get(p["operation"])
            if not spec:
                raise DomainError("unknown_operation", "Unknown operation")
            return {
                "operation": spec.name,
                "credits": spec.credits * p["count"],
                "count": p["count"],
                "provider_cost": "Metered actual usage; hard workspace ceiling applies.",
            }
        if name == "cancel_job":
            row = own(db, Job, tenant.id, p["id"])
            if row.status in ("succeeded", "failed", "cancelled"):
                return serialize(row)
            row.cancel_requested = True
            if row.status == "queued":
                row.status = "cancelled"
                row.finished_at = utcnow()
                settle(db, row, False)
            return serialize(row)
        if name == "set_credential":
            config = p["public_config"]
            allowed = {
                "base_url",
                "model",
                "input_cost_per_million",
                "output_cost_per_million",
                "image_model",
                "speech_model",
            }
            if set(config) - allowed:
                raise DomainError("invalid_config", "Unrecognized AI configuration fields")
            if config.get("base_url"):
                check_url(config["base_url"])
                # BYOK cannot use credentials to probe arbitrary internal services. Server operator controls endpoint.
                hosts = {
                    urlparse(self.runtime.settings.ai_base_url).hostname,
                    "api.openai.com",
                    "generativelanguage.googleapis.com",
                    "api.anthropic.com",
                }
                if urlparse(config["base_url"]).hostname not in hosts:
                    raise DomainError(
                        "endpoint_not_allowed", "Ask the operator to configure this AI endpoint", 403
                    )
            row = db.scalar(select(Secret).where(Secret.tenant_id == tenant.id, Secret.name == p["name"]))
            if not row:
                row = Secret(tenant_id=tenant.id, name=p["name"])
                db.add(row)
            row.ciphertext = cipher(self.runtime.settings).encrypt(p["secret"].encode()).decode()
            row.public_config = config
            return {"configured": True, "name": p["name"], "config": config}
        if name == "delete_credential":
            row = db.scalar(select(Secret).where(Secret.tenant_id == tenant.id, Secret.name == "ai"))
            if row:
                db.delete(row)
            return {"removed": True}
        if name in ("create_checkout", "billing_portal"):
            from growthos.billing import Billing

            billing = Billing(self.runtime)
            return await (
                billing.checkout(tenant, p["kind"], p["idempotency_key"])
                if name == "create_checkout"
                else billing.portal(tenant)
            )
        if name == "pause_workspace":
            tenant.status = "paused" if p["paused"] else "active"
            return {"status": tenant.status}
        if name == "export_workspace":
            models = (
                Brand,
                Campaign,
                Asset,
                Source,
                Opportunity,
                Publication,
                SocialAccount,
                Job,
                UsageEntry,
                AuditLog,
                Lead,
                Message,
                TrackingLink,
                Event,
                Payment,
                Experiment,
                NetworkProfile,
            )
            return {
                "workspace": {"id": tenant.id, "name": tenant.name},
                "records": {
                    m.__tablename__: [
                        serialize(r) for r in db.scalars(select(m).where(m.tenant_id == tenant.id))
                    ]
                    for m in models
                },
                "excluded": ["credentials", "authentication tokens", "provider secrets"],
            }
        if name == "delete_workspace":
            return self._delete_workspace(db, tenant)
        raise DomainError("unavailable", "Unknown command implementation", 500)

    @staticmethod
    def _campaign_policy(policy, autonomy):
        allowed = {
            "account_ids",
            "source_ids",
            "interval_hours",
            "language",
            "require_review",
            "max_posts_per_cycle",
            "account_options",
        }
        if set(policy) - allowed:
            raise DomainError("invalid_policy", "Unknown campaign execution policy fields")
        interval = policy.get("interval_hours", 24)
        if not isinstance(interval, int) or not 6 <= interval <= 168:
            raise DomainError("invalid_policy", "interval_hours must be between 6 and 168")
        count = policy.get("max_posts_per_cycle", 1)
        if not isinstance(count, int) or not 1 <= count <= 5:
            raise DomainError("invalid_policy", "max_posts_per_cycle must be 1–5")
        for key in ("account_ids", "source_ids"):
            if not isinstance(policy.get(key, []), list) or len(policy.get(key, [])) > 10:
                raise DomainError("invalid_policy", "Campaign sources/accounts must be bounded lists")
            if any(not isinstance(value, str) for value in policy.get(key, [])):
                raise DomainError("invalid_policy", "Campaign source and account IDs must be strings")
        account_options = policy.get("account_options", {})
        option_keys = {
            "privacy_level",
            "pinterest_board_id",
            "reddit_subreddit",
            "youtube_privacy",
            "youtube_category",
            "is_aigc",
            "disable_comment",
            "disable_duet",
            "disable_stitch",
            "brand_content_toggle",
            "brand_organic_toggle",
            "youtube_self_declared_made_for_kids",
            "youtube_contains_synthetic_media",
            "linkedin_visibility",
            "instagram_media_type",
        }
        if (
            not isinstance(account_options, dict)
            or len(account_options) > 10
            or set(account_options) - set(policy.get("account_ids", []))
        ):
            raise DomainError("invalid_policy", "Account options must belong to selected campaign accounts")
        for options in account_options.values():
            if not isinstance(options, dict) or set(options) - option_keys:
                raise DomainError("invalid_policy", "Unsupported campaign account options")
            if any(
                not isinstance(value, (str, bool)) or (isinstance(value, str) and len(value) > 200)
                for value in options.values()
            ):
                raise DomainError(
                    "invalid_policy", "Campaign account option values must be bounded strings or booleans"
                )
        return {
            **policy,
            "interval_hours": interval,
            "max_posts_per_cycle": count,
            "require_review": autonomy != "autonomous" or bool(policy.get("require_review", False)),
        }

    def _queue(self, db, tenant_id, operation, payload, key, run_at=None, campaign_id=None):
        return reserve_job(
            db, tenant_id, operation, payload, digest(payload), key, 0, campaign_id=campaign_id, run_at=run_at
        )

    async def _connect(self, db, tenant, p):
        if tenant.plan != "business" or not tenant.period_end or aware(tenant.period_end) <= utcnow():
            raise DomainError(
                "subscription_required", "Activate the subscription before connecting social accounts", 402
            )
        provider_name = p["provider"] or self.runtime.settings.publishing_provider
        provider = self.runtime.provider(provider_name)
        profile = db.scalar(
            select(ProviderProfile).where(
                ProviderProfile.tenant_id == tenant.id, ProviderProfile.provider == provider_name
            )
        )
        if not profile:
            opaque = "t-" + tenant.id.replace("-", "")
            remote = await provider.create_profile(opaque)
            remote_id = remote.id
        else:
            remote_id = profile.remote_id
        # All provider I/O finishes before acquiring a database write lock.
        # The tenant-derived opaque name lets providers reconcile a preceding
        # create when link generation fails or concurrent requests race.
        link = await provider.connection_link(
            remote_id, p["platforms"], f"{self.runtime.settings.public_base_url}/connect/complete"
        )
        if not profile:
            profile = ProviderProfile(tenant_id=tenant.id, provider=provider_name, remote_id=remote_id)
            db.add(profile)
            db.flush()
        return {
            "url": link.url,
            "expires_at": jsonable(link.expires_at),
            "provider": provider_name,
            "instruction": "Authorize accounts, then call sync_accounts. This does not start posting.",
        }

    async def _sync_accounts(self, db, tenant, p):
        provider_name = p["provider"] or self.runtime.settings.publishing_provider
        profile = db.scalar(
            select(ProviderProfile).where(
                ProviderProfile.tenant_id == tenant.id, ProviderProfile.provider == provider_name
            )
        )
        if not profile:
            raise DomainError("connect_first", "Start account authorization first", 409)
        rows = await self.runtime.provider(provider_name).list_accounts(profile.remote_id)
        existing = db.scalars(
            select(SocialAccount).where(
                SocialAccount.tenant_id == tenant.id, SocialAccount.provider == provider_name
            )
        ).all()
        known = {r.remote_id: r for r in existing}
        seen = set()
        for account in rows:
            if account.profile_id != profile.remote_id:
                raise DomainError(
                    "provider_ownership_mismatch", "Provider returned an account outside this profile", 502
                )
            seen.add(account.id)
            row = known.get(account.id)
            if row is None:
                row = SocialAccount(
                    tenant_id=tenant.id,
                    profile_id=profile.id,
                    provider=provider_name,
                    platform=account.platform,
                    remote_id=account.id,
                )
                db.add(row)
            row.label, row.status = account.username or account.platform, account.status
        for row in existing:
            if row.remote_id not in seen:
                row.status = "disconnected"
        db.flush()
        active = db.scalar(
            select(func.count())
            .select_from(SocialAccount)
            .where(SocialAccount.tenant_id == tenant.id, SocialAccount.status == "connected")
        )
        if active > self.runtime.settings.max_accounts:
            raise DomainError("account_limit", "Disconnect unused accounts to stay within the plan", 402)
        return self._list(db, SocialAccount, tenant.id, {"limit": 100, "offset": 0})

    @staticmethod
    def _performance(db, tenant_id, campaign_id=None):
        q = select(Event.kind, func.count(Event.id)).where(Event.tenant_id == tenant_id)
        posts = select(Publication.status, func.count(Publication.id)).where(
            Publication.tenant_id == tenant_id
        )
        if campaign_id:
            q = q.where(Event.campaign_id == campaign_id)
            posts = posts.where(Publication.campaign_id == campaign_id)
        events = dict(db.execute(q.group_by(Event.kind)).all())
        statuses = dict(db.execute(posts.group_by(Publication.status)).all())
        leads = db.scalars(select(Lead).where(Lead.tenant_id == tenant_id, Lead.status == "qualified")).all()
        return {
            "events": events,
            "publications": statuses,
            "qualified_leads": sum(
                1 for lead in leads if not campaign_id or lead.attribution.get("campaign_id") == campaign_id
            ),
            "social_impressions": None,
            "social_impressions_note": "No imported or verified platform metrics available.",
            "revenue_is_not_inferred_from_clicks": True,
        }

    def _delete_workspace(self, db, tenant):
        running = db.scalar(
            select(func.count()).select_from(Job).where(Job.tenant_id == tenant.id, Job.status == "running")
        )
        if running:
            raise DomainError(
                "work_in_progress",
                "Pause the workspace and allow in-flight jobs to stop before deletion",
                409,
            )
        connected = db.scalar(
            select(func.count())
            .select_from(SocialAccount)
            .where(SocialAccount.tenant_id == tenant.id, SocialAccount.status == "connected")
        )
        if connected:
            raise DomainError(
                "disconnect_first", "Revoke social connections before deleting the workspace", 409
            )
        tenant.status = "deleted"
        from growthos.auth import revoke_workspace_identity

        revoke_workspace_identity(db, tenant.id)
        tenant.name = "Deleted workspace"
        tenant.attribution = {}
        for model in (Secret, Brand, Source, Asset, Opportunity, Lead, Message, NetworkProfile):
            for row in db.scalars(select(model).where(model.tenant_id == tenant.id)):
                if isinstance(row, Secret):
                    db.delete(row)
                elif isinstance(row, Lead):
                    row.email = f"deleted-{row.id}@invalid.example"
                    row.name = ""
                    row.consent = "suppressed"
                    row.attribution, row.qualification, row.consent_evidence = {}, {}, {}
                elif isinstance(row, Brand):
                    row.name, row.website, row.data = "Deleted", None, {}
                elif isinstance(row, Asset):
                    row.content, row.public_token = {}, None
                elif isinstance(row, Source):
                    row.url, row.permission_note, row.enabled = "https://invalid.example", "Deleted", False
                elif isinstance(row, Opportunity):
                    row.title, row.url, row.evidence = "Deleted", None, {}
                elif isinstance(row, Message):
                    row.subject, row.body = "Deleted", ""
                elif isinstance(row, NetworkProfile):
                    row.enabled, row.data = False, {}
        for row in db.scalars(select(Job).where(Job.tenant_id == tenant.id)):
            if row.status == "queued":
                settle(db, row, False)
            row.status, row.payload, row.result, row.error = "cancelled", {}, None, None
        for row in db.scalars(select(Campaign).where(Campaign.tenant_id == tenant.id)):
            row.objective, row.strategy, row.policy, row.status = "Deleted", {}, {}, "cancelled"
        for row in db.scalars(select(Publication).where(Publication.tenant_id == tenant.id)):
            row.options, row.receipt = {}, {}
        for row in db.scalars(select(TrackingLink).where(TrackingLink.tenant_id == tenant.id)):
            row.target_url = "https://invalid.example"
        for row in db.scalars(select(Event).where(Event.tenant_id == tenant.id)):
            row.data = {}
        for row in db.scalars(select(CommandReceipt).where(CommandReceipt.tenant_id == tenant.id)):
            row.result = {"deleted": True}
        for row in db.scalars(select(Experiment).where(Experiment.tenant_id == tenant.id)):
            row.name, row.hypothesis, row.variants = "Deleted", "Deleted", {}
        for row in db.scalars(select(AuditLog).where(AuditLog.tenant_id == tenant.id)):
            row.data = {}
        return {
            "deleted": True,
            "retained": "Minimal billing and security evidence; authorization is revoked by tenant status.",
        }
