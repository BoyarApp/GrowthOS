"""Atomic, append-only credit reservations. Money uses integer micro-USD."""

from sqlalchemy import select, update

from growthos.db import uid, utcnow
from growthos.errors import DomainError
from growthos.models import Campaign, Job, Tenant, UsageEntry


def reserve_job(
    db,
    tenant_id,
    operation,
    payload,
    digest,
    key,
    credits,
    campaign_id=None,
    run_at=None,
    max_cost_micros=0,
    cost_ceiling_micros=None,
):
    existing = db.scalar(
        select(Job).where(Job.tenant_id == tenant_id, Job.operation == operation, Job.idempotency_key == key)
    )
    if existing:
        if existing.payload_digest != digest:
            raise DomainError("idempotency_conflict", "This key already identifies a different request", 409)
        return existing
    job = Job(
        id=uid(),
        tenant_id=tenant_id,
        operation=operation,
        payload=payload,
        payload_digest=digest,
        idempotency_key=key,
        credits=credits,
        campaign_id=campaign_id,
        run_at=run_at or utcnow(),
        cost_reservation_micros=max_cost_micros,
    )
    db.add(job)
    db.flush()
    conditions = [Tenant.id == tenant_id, Tenant.status == "active", Tenant.credits >= credits]
    if cost_ceiling_micros is not None:
        conditions.append(
            Tenant.ai_cost_micros + Tenant.ai_reserved_micros + max_cost_micros <= cost_ceiling_micros
        )
    changed = db.execute(
        update(Tenant)
        .where(*conditions)
        .values(
            credits=Tenant.credits - credits, ai_reserved_micros=Tenant.ai_reserved_micros + max_cost_micros
        )
    ).rowcount
    if not changed:
        raise DomainError(
            "insufficient_credits", "Insufficient credits, provider budget or workspace is paused", 402
        )
    if campaign_id:
        changed = db.execute(
            update(Campaign)
            .where(
                Campaign.id == campaign_id,
                Campaign.tenant_id == tenant_id,
                Campaign.spent_credits + credits <= Campaign.budget_credits,
                Campaign.status.not_in(["cancelled", "completed"]),
            )
            .values(spent_credits=Campaign.spent_credits + credits)
        ).rowcount
        if not changed:
            raise DomainError(
                "campaign_budget_exceeded", "Campaign budget or state prevents this operation", 409
            )
    db.add(UsageEntry(tenant_id=tenant_id, reference=job.id, kind="reserve", credits=-credits))
    return job


def settle(db, job, success, cost_micros=0):
    prior = db.scalar(
        select(UsageEntry).where(
            UsageEntry.tenant_id == job.tenant_id,
            UsageEntry.reference == job.id,
            UsageEntry.kind.in_(["settle", "release"]),
        )
    )
    if prior:
        return
    kind = "settle" if success else "release"
    db.add(
        UsageEntry(
            tenant_id=job.tenant_id,
            reference=job.id,
            kind=kind,
            credits=0 if success else job.credits,
            cost_micros=cost_micros,
        )
    )
    if job.cost_reservation_micros:
        db.execute(
            update(Tenant)
            .where(Tenant.id == job.tenant_id)
            .values(ai_reserved_micros=Tenant.ai_reserved_micros - job.cost_reservation_micros)
        )
    if not success:
        db.execute(
            update(Tenant).where(Tenant.id == job.tenant_id).values(credits=Tenant.credits + job.credits)
        )
        if job.campaign_id:
            db.execute(
                update(Campaign)
                .where(Campaign.id == job.campaign_id)
                .values(spent_credits=Campaign.spent_credits - job.credits)
            )
    if cost_micros:
        db.execute(
            update(Tenant)
            .where(Tenant.id == job.tenant_id)
            .values(ai_cost_micros=Tenant.ai_cost_micros + cost_micros)
        )


def grant(db, tenant_id, amount, reference, details=None):
    prior = db.scalar(
        select(UsageEntry).where(
            UsageEntry.tenant_id == tenant_id, UsageEntry.reference == reference, UsageEntry.kind == "grant"
        )
    )
    if prior:
        return False
    db.add(
        UsageEntry(
            tenant_id=tenant_id, reference=reference, kind="grant", credits=amount, details=details or {}
        )
    )
    db.flush()
    db.execute(update(Tenant).where(Tenant.id == tenant_id).values(credits=Tenant.credits + amount))
    return True
