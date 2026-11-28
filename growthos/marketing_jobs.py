"""Compute outside transactions; persist marketing outputs atomically with credits.

No function in this module sends a social post or an email. Campaign automation
creates exact, policy-reviewed publications; the publishing worker owns delivery.
"""

import copy
import secrets
from pathlib import Path

from sqlalchemy import func, select

from growthos.accounting import reserve_job
from growthos.db import aware, uid, utcnow
from growthos.errors import DomainError
from growthos.intelligence import EngineConfig, IntegrationUnavailable, MarketingEngine
from growthos.intelligence.artifacts import ArtifactBuilder
from growthos.models import (
    Asset,
    AuditLog,
    Brand,
    Campaign,
    Event,
    Job,
    Lead,
    Opportunity,
    Publication,
    Secret,
    SocialAccount,
    Source,
    Tenant,
)
from growthos.providers.capabilities import CAPABILITIES
from growthos.util import cipher, digest, jsonable, post_digest, serialize


def _own(db, model, tenant_id, entity_id):
    row = db.scalar(select(model).where(model.id == entity_id, model.tenant_id == tenant_id))
    if row is None:
        raise DomainError("not_found", "Resource is unavailable in this workspace", 404)
    return row


def _brand_data(brand):
    data = copy.deepcopy(brand.data)
    if isinstance(data.get("audit"), dict):
        audit = data["audit"]
        data["audit"] = {
            key: audit[key]
            for key in ("score", "score_definition", "checks", "evidence", "limitations")
            if key in audit
        }
    return {**data, "name": brand.name, "website": brand.website, "version": brand.version}


def _source_data(source):
    return {
        "id": source.id,
        "url": source.url,
        "kind": source.kind,
        "authorized": bool(source.enabled and source.permission_note),
        "permission_basis": source.permission_note,
    }


def _campaign_signature(campaign):
    state = {
        name: getattr(campaign, name)
        for name in ("brand_id", "objective", "autonomy", "strategy", "policy", "authorized_by")
    }
    state.update(
        authorized_at=jsonable(aware(campaign.authorized_at)) if campaign.authorized_at else None,
        ends_at=jsonable(aware(campaign.ends_at)) if campaign.ends_at else None,
    )
    return digest(state)


def _snapshot(runtime, job):
    """Revalidate all ownership at execution, including campaign-derived IDs."""
    p = copy.deepcopy(job.payload)
    context = {
        "tenant_id": job.tenant_id,
        "job_id": job.id,
        "payload": p,
        "sources": [],
        "accounts": [],
        "performance": {},
        "previous": [],
    }
    with runtime.session_factory() as db:
        tenant = db.get(Tenant, job.tenant_id)
        if not tenant or tenant.status != "active":
            raise DomainError("workspace_paused", "Workspace is no longer active", 409)
        campaign_id = job.campaign_id or p.get("campaign_id")
        campaign = _own(db, Campaign, job.tenant_id, campaign_id) if campaign_id else None
        if campaign:
            if campaign.status in {"cancelled", "completed"}:
                raise DomainError("campaign_ended", "The campaign has ended", 409)
            context["campaign_signature"] = _campaign_signature(campaign)
            context["campaign"] = {
                "id": campaign.id,
                "objective": campaign.objective,
                "status": campaign.status,
                "autonomy": campaign.autonomy,
                "strategy": copy.deepcopy(campaign.strategy),
                "policy": copy.deepcopy(campaign.policy),
                "authorized_by": campaign.authorized_by,
                "authorized_at": jsonable(campaign.authorized_at),
            }
            counts = db.execute(
                select(Event.kind, func.count(Event.id))
                .where(Event.tenant_id == job.tenant_id, Event.campaign_id == campaign.id)
                .group_by(Event.kind)
            ).all()
            context["performance"] = {
                "events": dict(counts),
                "scope": "observed campaign events",
                "attribution_is_not_causal_proof": True,
            }
            assets = db.scalars(
                select(Asset)
                .where(Asset.tenant_id == job.tenant_id, Asset.campaign_id == campaign.id)
                .order_by(Asset.created_at.desc())
                .limit(5)
            ).all()
            context["previous"] = [
                {
                    "kind": a.kind,
                    "title": a.content.get("title", ""),
                    "body": a.content.get("body", "")[:1500],
                }
                for a in assets
            ]
        brand_id = p.get("brand_id") or (campaign.brand_id if campaign else None)
        if brand_id:
            brand = _own(db, Brand, job.tenant_id, brand_id)
            context["brand"] = _brand_data(brand)
            context["brand_id"] = brand.id
            context["brand_version"] = brand.version
            if campaign and campaign.brand_id != brand.id:
                raise DomainError("brand_mismatch", "Campaign and brand must match", 409)
        source_ids = p.get("source_ids", [])
        if job.operation == "campaign_cycle":
            if not campaign or campaign.status != "active" or not campaign.authorized_at:
                raise DomainError("campaign_not_authorized", "Campaign is not currently authorized", 409)
            if campaign.ends_at and aware(campaign.ends_at) <= utcnow():
                raise DomainError("campaign_ended", "Campaign execution period has ended", 409)
            source_ids = campaign.policy.get("source_ids", [])
            account_ids = campaign.policy.get("account_ids", [])
            all_accounts = [_own(db, SocialAccount, job.tenant_id, key) for key in account_ids]
            all_accounts = [a for a in all_accounts if a.status == "connected"]
            cycle_index = (
                db.scalar(
                    select(func.count(Job.id)).where(
                        Job.tenant_id == job.tenant_id,
                        Job.campaign_id == campaign.id,
                        Job.operation == "campaign_cycle",
                        Job.status == "succeeded",
                    )
                )
                or 0
            )
            count = min(len(all_accounts), campaign.policy.get("max_posts_per_cycle", 1))
            if all_accounts:
                start = cycle_index * max(1, count) % len(all_accounts)
                selected = (all_accounts[start:] + all_accounts[:start])[:count]
                context["accounts"] = [
                    {"id": a.id, "platform": a.platform, "provider": a.provider} for a in selected
                ]
            context["cycle_index"] = cycle_index
        context["sources"] = [_source_data(_own(db, Source, job.tenant_id, key)) for key in source_ids]
        if p.get("lead_id"):
            lead = _own(db, Lead, job.tenant_id, p["lead_id"])
            context["lead"] = {
                "id": lead.id,
                "name": lead.name,
                "email": lead.email,
                "consent": lead.consent,
                "attribution": copy.deepcopy(lead.attribution),
            }
        credential = db.scalar(select(Secret).where(Secret.tenant_id == job.tenant_id, Secret.name == "ai"))
        overrides = dict(credential.public_config) if credential else {}
        context["ai_mode"] = "byok" if credential else "managed"
        try:
            key = (
                cipher(runtime.settings).decrypt(credential.ciphertext.encode()).decode()
                if credential
                else runtime.settings.ai_api_key
            )
        except Exception as exc:
            raise IntegrationUnavailable(
                "The stored AI credential cannot be decrypted by this server."
            ) from exc
    settings = runtime.settings
    config = EngineConfig(
        base_url=overrides.get("base_url", settings.ai_base_url),
        api_key=key or None,
        model=overrides.get("model", settings.ai_model) or None,
        image_model=overrides.get("image_model", settings.ai_image_model) or None,
        speech_model=overrides.get("speech_model", settings.ai_speech_model) or None,
        speech_voice=settings.ai_speech_voice,
        image_unit_cost_usd=settings.ai_image_unit_cost_usd,
        speech_cost_per_million_chars=settings.ai_speech_cost_per_million_chars,
        require_cost_configuration=context["ai_mode"] != "byok" and not settings.allow_private_inference,
        max_cost_usd=(
            job.cost_reservation_micros / 1_000_000
            if context["ai_mode"] != "byok" and getattr(job, "cost_reservation_micros", 0)
            else None
        ),
        input_cost_per_million=overrides.get("input_cost_per_million", settings.ai_input_cost_per_million),
        output_cost_per_million=overrides.get("output_cost_per_million", settings.ai_output_cost_per_million),
        max_output_tokens=settings.ai_max_output_tokens,
        allow_private_inference=settings.allow_private_inference,
        asset_dir=Path(settings.asset_dir) / job.tenant_id / job.id,
        public_asset_base_url=settings.public_base_url.rstrip("/") + "/artifacts",
        max_research_sources=20,
    )
    # Never return the secret in context, results, job payloads or logs.
    context["base_url"] = settings.public_base_url.rstrip("/")
    return context, config


def _engine(runtime, config):
    if runtime.intelligence is None:
        return MarketingEngine(config)
    if callable(runtime.intelligence) and not hasattr(runtime.intelligence, "generate"):
        return runtime.intelligence(config)
    return runtime.intelligence


def _usage(outputs):
    result = {"input_tokens": 0, "output_tokens": 0, "model_requests": 0, "estimated_cost_usd": 0.0}
    for output in outputs:
        usage = output.get("usage", {})
        for key in result:
            result[key] += usage.get(key, 0)
    result["estimated_cost_usd"] = round(result["estimated_cost_usd"], 6)
    return result


def _asset(kind, content, context, *, review=None, token=None):
    return {
        "kind": kind,
        "content": content,
        "brand_id": context.get("brand_id"),
        "campaign_id": context.get("campaign", {}).get("id"),
        "public_token": token,
        "review": {
            "generator_job_id": context["job_id"],
            "requires_review": True,
            "brand_version": context.get("brand_version"),
            **(review or {}),
        },
    }


def _normalize_artifact(output, config, context, token, *, file_label=None):
    """Remove server filesystem paths and whitelist exact generated files."""
    files = []
    root = Path(config.asset_dir).resolve()

    def visit(item):
        if isinstance(item, dict):
            if "path" in item and "content_type" in item:
                path = Path(item["path"]).resolve()
                if not path.is_relative_to(root) or path.parent != root or not path.is_file():
                    raise DomainError(
                        "invalid_artifact", "Media worker returned a file outside its job directory", 500
                    )
                file = {
                    "filename": path.name,
                    "storage_key": context["job_id"] + "/" + path.name,
                    "content_type": item["content_type"],
                    "bytes": item.get("bytes", path.stat().st_size),
                    "mime": item["content_type"],
                    "sha256": item.get("sha256"),
                    "url": f"{context['base_url']}/artifacts/{token}/{path.name}",
                }
                for key in ("width", "height", "duration_seconds", "template"):
                    if key in item:
                        file[key] = item[key]
                files.append(file)
                return file
            return {key: visit(value) for key, value in item.items() if key != "path"}
        if isinstance(item, list):
            return [visit(value) for value in item]
        return item

    cleaned = visit(output)
    cleaned["files"] = files
    primary = cleaned.get("artifact", {})
    if primary.get("content_type", "").startswith(("image/", "video/", "audio/")):
        cleaned["media_urls"] = [primary["url"]]
    if file_label:
        cleaned["title"] = file_label
    return cleaned


async def compute_marketing(runtime, job) -> dict:
    context, config = _snapshot(runtime, job)
    engine = _engine(runtime, config)
    try:
        result = await _compute_marketing(runtime, job, context, config, engine)
        result["cost_micros"] = (
            0
            if context["ai_mode"] == "byok"
            else max(
                getattr(engine, "consumed_cost_micros", 0),
                round(result.get("usage", {}).get("estimated_cost_usd", 0) * 1_000_000),
            )
        )
        return result
    except Exception as exc:
        # Preserve already-consumed provider cost even when later validation or
        # another campaign step fails. BYOK costs belong to the customer's provider.
        cost = max(getattr(exc, "cost_micros", 0), getattr(engine, "consumed_cost_micros", 0))
        exc.cost_micros = 0 if context["ai_mode"] == "byok" else cost
        raise


async def _compute_marketing(runtime, job, context, config, engine) -> dict:
    renderer = ArtifactBuilder(config)
    p = context["payload"]
    brand = context.get("brand", {})
    campaign = context.get("campaign", {})
    base = {
        "brand": brand,
        "objective": campaign.get("objective"),
        "strategy": campaign.get("strategy", {}),
        "performance": context["performance"],
        "previous_content": context["previous"],
    }
    result = {
        "operation": job.operation,
        "assets": [],
        "usage": {},
        "meta": {
            key: context[key]
            for key in ("brand_id", "brand_version", "ai_mode", "campaign_signature")
            if key in context
        },
    }
    if campaign:
        result["meta"]["campaign_id"] = campaign["id"]
    op = job.operation
    if op == "analyze_brand":
        if not brand.get("website"):
            raise DomainError("website_required", "This brand has no website to audit")
        output = await engine.audit(brand["website"])
        result.update(value=output, usage=output.get("usage", {}))
    elif op == "research_market":
        output = await engine.research(context["sources"], p["query"])
        ranked = engine.rank_opportunities(output["results"], p["query"])
        result.update(
            value=output,
            opportunities=ranked["opportunities"],
            source_map={s["url"]: s["id"] for s in context["sources"]},
            usage=output.get("usage", {}),
        )
    elif op in {"create_strategy", "optimize_strategy"}:
        output = await engine.generate("strategy" if op == "create_strategy" else "optimize_strategy", base)
        result.update(value=output, usage=output.get("usage", {}))
    elif op == "generate_content":
        task = {
            "social": "content",
            "email": "content",
            "qualification": "qualify_lead",
            "optimization": "optimize_strategy",
            "image": "content",
        }.get(p.get("task"), p.get("task", "content"))
        platforms = p.get("platforms") or [
            "email" if p.get("task") == "email" else "website" if task == "article" else "linkedin"
        ]
        outputs = []
        for platform in platforms:
            output = await engine.generate(
                task,
                base
                | {"brief": p.get("brief", ""), "channel": platform, "language": p.get("language", "en")},
            )
            outputs.append(output)
            data = output["data"]
            if "body" in data:
                data = {**data, "channel": platform, "platform": platform, "text": data["body"]}
            result["assets"].append(
                _asset(
                    "article" if task == "article" else "email" if platform == "email" else "social",
                    data,
                    context,
                )
            )
        result.update(value={"outputs": outputs}, usage=_usage(outputs))
    elif op == "create_preview":
        preview_brand = brand
        audit = None
        if brand.get("website") and not brand.get("website_snapshot"):
            audit = await engine.audit(brand["website"])
            preview_brand = {
                **brand,
                "website_snapshot": audit["brand"],
                "evidence": audit["evidence"],
                "audit_checks": audit["checks"],
            }
        output = await engine.create_preview(preview_brand)
        if audit:
            output = {**output, "audit": audit}
        data = output["data"]
        for post in data["posts"]:
            result["assets"].append(_asset("social", {**post, "text": post["body"]}, context))
        graphic = renderer.render_graphic(
            {
                "title": data["posts"][0]["title"],
                "brand": brand.get("name", ""),
                "cta": "Explore your growth plan",
            }
        )
        token = secrets.token_urlsafe(24)
        graphic_content = _normalize_artifact(graphic, config, context, token)
        result["assets"].append(_asset("image", graphic_content, context, token=token))
        token = secrets.token_urlsafe(24)
        page = renderer.build_page(
            {
                "title": f"Marketing plan for {brand.get('name', 'your business')}"[:200],
                "brand": brand.get("name", ""),
                "description": data["summary"],
                "sections": [{"title": post["title"], "body": post["body"]} for post in data["posts"]],
                "cta": "Activate your campaign",
                "cta_url": context["base_url"] + "/portal",
            }
        )
        content = _normalize_artifact(page, config, context, token)
        content["calendar"] = data["seven_day_plan"]
        content["preview"] = data
        result["assets"].append(_asset("page", content, context, token=token))
        result.update(value=output, usage=output.get("usage", {}))
    elif op in {
        "generate_graphic",
        "generate_image",
        "generate_video",
        "create_landing_page",
        "create_marketing_tool",
    }:
        token = secrets.token_urlsafe(24)
        spec = {"brand": brand.get("name", ""), **p.get("spec", {})}
        if op == "generate_graphic":
            output, kind = renderer.render_graphic(spec), "image"
        elif op == "generate_image":
            output, kind = (
                await engine.generate_image({"prompt": p.get("brief", ""), "brand": brand}),
                "image",
            )
        elif op == "generate_video":
            output, kind = await engine.render_video(spec), "video"
        else:
            spec["kind"] = "landing" if op == "create_landing_page" else spec.get("kind", "calculator")
            if op == "create_marketing_tool" and spec["kind"] not in {"calculator", "assessment"}:
                raise DomainError(
                    "invalid_template", "Marketing tools support calculator or assessment templates"
                )
            spec.setdefault("cta_url", brand.get("website") or context["base_url"])
            # The application generates tokens; callers cannot send captured lead data to arbitrary servers.
            spec["form_action"] = f"/forms/{token}"
            spec["form_token"] = token
            output, kind = renderer.build_page(spec), "page" if op == "create_landing_page" else spec["kind"]
        content = _normalize_artifact(output, config, context, token, file_label=spec.get("title"))
        result["assets"].append(_asset(kind, content, context, token=token))
        result.update(value={"generated_kind": kind}, usage=output.get("usage", {}))
    elif op == "qualify_lead":
        output = await engine.generate(
            "qualify_lead", base | {"lead": context["lead"], "notes": p.get("notes", "")}
        )
        result.update(value=output, usage=output.get("usage", {}), lead_id=context["lead"]["id"])
    elif op == "campaign_cycle":
        result.update(await _campaign_cycle(engine, renderer, config, context))
    else:
        raise DomainError("unsupported_job", "Unknown marketing operation", 500)
    return result


async def _campaign_cycle(engine, renderer, config, context):
    campaign, brand = context["campaign"], context["brand"]
    outputs, assets, publications = [], [], []
    research = {"results": [], "evidence": [], "source_errors": []}
    if context["sources"]:
        research = await engine.research(context["sources"], campaign["objective"][:1000])
        outputs.append(research)
    strategy = campaign["strategy"]
    base = {
        "brand": brand,
        "objective": campaign["objective"],
        "research": research,
        "performance": context["performance"],
        "previous_content": context["previous"],
        "language": campaign["policy"].get("language", "en"),
    }
    if not strategy:
        generated = await engine.generate("strategy", base)
        strategy = generated["data"]
        outputs.append(generated)
    elif (
        context.get("cycle_index", 0) > 0
        and context["cycle_index"] % 4 == 0
        and any(context["performance"].get("events", {}).values())
    ):
        # Revisit strategy only when observed campaign events exist. Targets are
        # hypotheses; an empty funnel is never represented as measured success.
        generated = await engine.generate("optimize_strategy", base | {"current_strategy": strategy})
        strategy = generated["data"]
        outputs.append(generated)
    for account in context["accounts"]:
        account_options = campaign["policy"].get("account_options", {}).get(account["id"], {})
        capability = CAPABILITIES.get(account["provider"].replace("-", "_"), {}).get(account["platform"])
        missing_options = [
            key for key in (capability.required_options if capability else ()) if not account_options.get(key)
        ]
        generated = await engine.generate(
            "content", base | {"strategy": strategy, "channel": account["platform"]}
        )
        outputs.append(generated)
        data = {
            **generated["data"],
            "channel": account["platform"],
            "platform": account["platform"],
            "text": generated["data"]["body"],
        }
        # A separate review call checks the exact text against this brand/evidence.
        review = await engine.generate(
            "review_content",
            base
            | {
                "content": data,
                "review_policy": "Reject unsupported factual claims, misleading guarantees or policy concerns.",
            },
        )
        outputs.append(review)
        verdict = review["data"]
        approved = bool(
            verdict.get("approved") and verdict.get("evidence_supported") and not verdict.get("issues")
        )
        if (
            missing_options
            or not capability
            or (capability.caption_limit and len(data["text"]) > capability.caption_limit)
        ):
            approved = False
        needs_visual = account["platform"] in {"instagram", "pinterest", "tiktok", "youtube"}
        token = None
        if needs_visual:
            token = secrets.token_urlsafe(24)
            if account["platform"] in {"tiktok", "youtube"}:
                rendered = await renderer.render_video(
                    {
                        "brand": brand["name"],
                        "cta": data.get("cta", "")[:100],
                        "scenes": [{"text": data["title"][:180], "seconds": 5}],
                    }
                )
            else:
                rendered = renderer.render_graphic(
                    {
                        "brand": brand["name"],
                        "title": data["title"][:200],
                        "cta": data.get("cta", "")[:100],
                        "format": "jpeg" if account["platform"] == "instagram" else "png",
                    }
                )
            visual = _normalize_artifact(rendered, config, context, token)
            data.update(files=visual["files"], media_urls=visual.get("media_urls", []))
            outputs.append(rendered)
        assets.append(
            _asset(
                "social",
                data,
                context,
                token=token,
                review={
                    "model_review": verdict,
                    "model_review_passed": approved,
                    "required_account_options": missing_options,
                    "requires_input": bool(missing_options),
                    "requires_review": not approved or campaign["policy"].get("require_review", True),
                },
            )
        )
        publications.append(
            {
                "asset_index": len(assets) - 1,
                "account_id": account["id"],
                "review_passed": approved,
                "platform": account["platform"],
                "options": account_options,
            }
        )
    return {
        "value": {"strategy": strategy, "research": research, "generated_count": len(publications)},
        "assets": assets,
        "publications": publications,
        "usage": _usage(outputs),
        "opportunities": engine.rank_opportunities(research["results"], campaign["objective"])[
            "opportunities"
        ],
        "source_map": {s["url"]: s["id"] for s in context["sources"]},
    }


def persist_marketing(db, job, result) -> dict:
    """Called in the worker's successful-finalization transaction. No network I/O."""
    tenant = db.get(Tenant, job.tenant_id)
    if not tenant or tenant.status != "active" or job.cancel_requested:
        raise DomainError("work_cancelled", "Workspace or job no longer authorizes this result", 409)
    meta = result.get("meta", {})
    brand = _own(db, Brand, job.tenant_id, meta["brand_id"]) if meta.get("brand_id") else None
    campaign = _own(db, Campaign, job.tenant_id, meta["campaign_id"]) if meta.get("campaign_id") else None
    if campaign and campaign.status in {"cancelled", "completed", "paused"}:
        raise DomainError("campaign_paused", "Campaign changed while the work was running", 409)
    if campaign and meta.get("campaign_signature") != _campaign_signature(campaign):
        raise DomainError(
            "campaign_changed", "Campaign settings or authorization changed while work was running", 409
        )
    if brand and meta.get("brand_version") != brand.version:
        raise DomainError(
            "brand_changed", "Brand changed while work was running; regenerate against the new version", 409
        )
    value = result.get("value", {})
    if job.operation == "analyze_brand":
        brand.data = {
            **brand.data,
            "audit": value,
            "website_snapshot": value["brand"],
            "evidence": value["evidence"],
        }
        brand.version += 1
    if job.operation in {"create_strategy", "optimize_strategy"}:
        if campaign is None:
            raise DomainError("campaign_required", "Strategy requires a campaign", 409)
        campaign.strategy = value["data"]
    if job.operation == "qualify_lead":
        lead = _own(db, Lead, job.tenant_id, result["lead_id"])
        lead.qualification = value["data"]
        if lead.status != "suppressed":
            lead.status = "qualified" if value["data"]["score"] >= 70 else "reviewed"
    opportunities = []
    for item in result.get("opportunities", []):
        source_id = result.get("source_map", {}).get(item.get("source_url"))
        if source_id:
            _own(db, Source, job.tenant_id, source_id)
        existing = db.scalar(
            select(Opportunity).where(
                Opportunity.tenant_id == job.tenant_id,
                Opportunity.url == item["url"],
                Opportunity.source_id == source_id,
            )
        )
        if existing:
            # Keep existing review status, but update observed evidence and ranking.
            existing.evidence = item
            existing.score = item["score"]
            row = existing
        else:
            row = Opportunity(
                tenant_id=job.tenant_id,
                source_id=source_id,
                title=item["title"],
                url=item["url"],
                evidence=item,
                score=item["score"],
            )
            db.add(row)
            db.flush()
        opportunities.append(row.id)
    assets = []
    for definition in result.get("assets", []):
        if definition.get("brand_id"):
            _own(db, Brand, job.tenant_id, definition["brand_id"])
        if definition.get("campaign_id"):
            _own(db, Campaign, job.tenant_id, definition["campaign_id"])
        content = definition["content"]
        row = Asset(id=uid(), tenant_id=job.tenant_id, **definition, digest=digest(content))
        db.add(row)
        db.flush()
        assets.append(row)
    publications = []
    if job.operation == "campaign_cycle":
        if (
            not campaign
            or campaign.status != "active"
            or not campaign.authorized_by
            or not campaign.authorized_at
        ):
            raise DomainError(
                "campaign_not_authorized", "Campaign standing authorization is unavailable", 409
            )
        campaign.strategy = value["strategy"]
        for definition in result.get("publications", []):
            account = _own(db, SocialAccount, job.tenant_id, definition["account_id"])
            if account.status != "connected" or account.id not in campaign.policy.get("account_ids", []):
                raise DomainError(
                    "account_not_authorized", "Campaign destination is no longer authorized", 409
                )
            asset = assets[definition["asset_index"]]
            row = Publication(
                id=uid(),
                tenant_id=job.tenant_id,
                campaign_id=campaign.id,
                asset_id=asset.id,
                account_id=account.id,
                status="draft",
                scheduled_at=utcnow(),
                options=definition.get("options", {}),
            )
            db.add(row)
            db.flush()
            autonomous = (
                campaign.autonomy == "autonomous"
                and campaign.policy.get("require_review") is False
                and definition["review_passed"]
                and asset.review.get("model_review_passed")
            )
            if autonomous:
                row.approved_digest = post_digest(row, asset)
                row.approved_by = "campaign:" + campaign.id
                row.status = "scheduled"
                payload = {"id": row.id}
                reserve_job(
                    db,
                    job.tenant_id,
                    "publish",
                    payload,
                    digest(payload),
                    "publish:" + row.id,
                    0,
                    campaign_id=campaign.id,
                )
            publications.append(serialize(row))
            db.add(
                AuditLog(
                    tenant_id=job.tenant_id,
                    actor_id="campaign:" + campaign.id,
                    action="campaign_publication_prepared",
                    entity_id=row.id,
                    channel="worker",
                    data={"autonomous": autonomous, "generator_job_id": job.id},
                )
            )
    db.flush()
    summary = {
        "operation": job.operation,
        "assets": [serialize(asset) for asset in assets],
        "opportunity_ids": opportunities,
        "publications": publications,
        "usage": result.get("usage", {}),
        "value": value,
    }
    summary["cost_micros"] = (
        0
        if meta.get("ai_mode") == "byok"
        else round(result.get("usage", {}).get("estimated_cost_usd", 0) * 1_000_000)
    )
    summary["usage"]["billing_mode"] = meta.get("ai_mode", "managed")
    if assets:
        summary["asset_ids"] = [asset.id for asset in assets]
    if brand:
        summary["brand_id"] = brand.id
    if campaign:
        summary["campaign_id"] = campaign.id
    return summary
