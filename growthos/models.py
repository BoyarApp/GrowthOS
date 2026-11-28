from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from growthos.db import Base, uid, utcnow


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(180))
    status: Mapped[str] = mapped_column(String(32), default="active")
    credits: Mapped[int] = mapped_column(Integer, default=0)
    plan: Mapped[str] = mapped_column(String(32), default="trial")
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    publication_count: Mapped[int] = mapped_column(Integer, default=0)
    x_count: Mapped[int] = mapped_column(Integer, default=0)
    ai_cost_micros: Mapped[int] = mapped_column(Integer, default=0)
    ai_reserved_micros: Mapped[int] = mapped_column(Integer, default=0)
    stripe_customer: Mapped[str | None] = mapped_column(String(100), nullable=True, unique=True)
    stripe_subscription: Mapped[str | None] = mapped_column(String(100), nullable=True, unique=True)
    stripe_status: Mapped[str] = mapped_column(String(32), default="none")
    stripe_event_created: Mapped[int] = mapped_column(Integer, default=0)
    stripe_event_id: Mapped[str | None] = mapped_column(String(180), nullable=True)
    stripe_cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False)
    attribution: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class TenantRow:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Brand(TenantRow, Base):
    __tablename__ = "brands"
    name: Mapped[str] = mapped_column(String(180))
    website: Mapped[str | None] = mapped_column(Text, nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)


class Secret(TenantRow, Base):
    __tablename__ = "secrets"
    __table_args__ = (UniqueConstraint("tenant_id", "name"),)
    name: Mapped[str] = mapped_column(String(80))
    ciphertext: Mapped[str] = mapped_column(Text)
    public_config: Mapped[dict] = mapped_column(JSON, default=dict)


class Campaign(TenantRow, Base):
    __tablename__ = "campaigns"
    brand_id: Mapped[str] = mapped_column(ForeignKey("brands.id"))
    objective: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True)
    autonomy: Mapped[str] = mapped_column(String(32), default="supervised")
    strategy: Mapped[dict] = mapped_column(JSON, default=dict)
    policy: Mapped[dict] = mapped_column(JSON, default=dict)
    budget_credits: Mapped[int] = mapped_column(Integer, default=100)
    spent_credits: Mapped[int] = mapped_column(Integer, default=0)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    authorized_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Asset(TenantRow, Base):
    __tablename__ = "assets"
    brand_id: Mapped[str | None] = mapped_column(ForeignKey("brands.id"), nullable=True)
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(40))
    content: Mapped[dict] = mapped_column(JSON)
    digest: Mapped[str] = mapped_column(String(64))
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    review: Mapped[dict] = mapped_column(JSON, default=dict)
    public_token: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)


class Source(TenantRow, Base):
    __tablename__ = "sources"
    url: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(32), default="website")
    permission_note: Mapped[str] = mapped_column(Text)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class Opportunity(TenantRow, Base):
    __tablename__ = "opportunities"
    source_id: Mapped[str | None] = mapped_column(ForeignKey("sources.id"), nullable=True)
    title: Mapped[str] = mapped_column(Text)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    evidence: Mapped[dict] = mapped_column(JSON)
    score: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(32), default="new")
    kind: Mapped[str] = mapped_column(String(32), default="buyer")


class ProviderProfile(TenantRow, Base):
    __tablename__ = "provider_profiles"
    __table_args__ = (UniqueConstraint("tenant_id", "provider"), UniqueConstraint("provider", "remote_id"))
    provider: Mapped[str] = mapped_column(String(40))
    remote_id: Mapped[str] = mapped_column(String(180))


class SocialAccount(TenantRow, Base):
    __tablename__ = "social_accounts"
    __table_args__ = (UniqueConstraint("provider", "remote_id", "profile_id"),)
    profile_id: Mapped[str] = mapped_column(ForeignKey("provider_profiles.id"))
    provider: Mapped[str] = mapped_column(String(40))
    platform: Mapped[str] = mapped_column(String(40))
    remote_id: Mapped[str] = mapped_column(String(180))
    status: Mapped[str] = mapped_column(String(32), default="connected")
    label: Mapped[str] = mapped_column(String(180), default="")


class Publication(TenantRow, Base):
    __tablename__ = "publications"
    asset_id: Mapped[str] = mapped_column(ForeignKey("assets.id"))
    account_id: Mapped[str] = mapped_column(ForeignKey("social_accounts.id"))
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id"), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="draft", index=True)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    approved_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    options: Mapped[dict] = mapped_column(JSON, default=dict)
    remote_id: Mapped[str | None] = mapped_column(String(180), nullable=True, index=True)
    receipt: Mapped[dict] = mapped_column(JSON, default=dict)
    quota_reserved: Mapped[bool] = mapped_column(Boolean, default=False)
    quota_period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_reconcile_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, default=utcnow
    )
    reconciliation_attempts: Mapped[int] = mapped_column(Integer, default=0)


class Job(TenantRow, Base):
    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "operation", "idempotency_key"),
        Index("ix_jobs_due", "status", "run_at"),
    )
    operation: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSON)
    payload_digest: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(180))
    status: Mapped[str] = mapped_column(String(32), default="queued")
    credits: Mapped[int] = mapped_column(Integer, default=0)
    cost_reservation_micros: Mapped[int] = mapped_column(Integer, default=0)
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id"), nullable=True)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    worker_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    error: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UsageEntry(TenantRow, Base):
    __tablename__ = "usage_entries"
    __table_args__ = (UniqueConstraint("tenant_id", "reference", "kind"),)
    reference: Mapped[str] = mapped_column(String(180))
    kind: Mapped[str] = mapped_column(String(32))
    credits: Mapped[int] = mapped_column(Integer)
    cost_micros: Mapped[int] = mapped_column(Integer, default=0)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class AuditLog(TenantRow, Base):
    __tablename__ = "audit_logs"
    actor_id: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(100))
    entity_id: Mapped[str | None] = mapped_column(String(180), nullable=True)
    channel: Mapped[str] = mapped_column(String(32), default="api")
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class Lead(TenantRow, Base):
    __tablename__ = "leads"
    __table_args__ = (UniqueConstraint("tenant_id", "email"),)
    email: Mapped[str] = mapped_column(String(320))
    name: Mapped[str] = mapped_column(String(180), default="")
    status: Mapped[str] = mapped_column(String(32), default="new")
    consent: Mapped[str] = mapped_column(String(32), default="none")
    consent_evidence: Mapped[dict] = mapped_column(JSON, default=dict)
    unsubscribe_token: Mapped[str] = mapped_column(String(64), unique=True, default=uid)
    qualification: Mapped[dict] = mapped_column(JSON, default=dict)
    attribution: Mapped[dict] = mapped_column(JSON, default=dict)


class Message(TenantRow, Base):
    __tablename__ = "messages"
    lead_id: Mapped[str] = mapped_column(ForeignKey("leads.id"))
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(32), default="draft")
    digest: Mapped[str] = mapped_column(String(64))
    approved_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message_id: Mapped[str | None] = mapped_column(String(180), nullable=True)


class TrackingLink(TenantRow, Base):
    __tablename__ = "tracking_links"
    token: Mapped[str] = mapped_column(String(64), unique=True, default=uid)
    target_url: Mapped[str] = mapped_column(Text)
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id"), nullable=True)
    cohort: Mapped[str] = mapped_column(String(64), default="independent")
    referrer_tenant_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class Event(TenantRow, Base):
    __tablename__ = "events"
    __table_args__ = (UniqueConstraint("tenant_id", "external_id"),)
    external_id: Mapped[str] = mapped_column(String(180))
    kind: Mapped[str] = mapped_column(String(50))
    campaign_id: Mapped[str | None] = mapped_column(ForeignKey("campaigns.id"), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class Payment(TenantRow, Base):
    __tablename__ = "payments"
    __table_args__ = (UniqueConstraint("provider", "external_id"),)
    provider: Mapped[str] = mapped_column(String(32), default="stripe")
    external_id: Mapped[str] = mapped_column(String(180))
    amount_cents: Mapped[int] = mapped_column(Integer)
    refunded_cents: Mapped[int] = mapped_column(Integer, default=0)
    currency: Mapped[str] = mapped_column(String(8))
    live: Mapped[bool] = mapped_column(Boolean, default=False)
    evidence: Mapped[dict] = mapped_column(JSON, default=dict)


class WebhookReceipt(Base):
    __tablename__ = "webhook_receipts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    provider: Mapped[str] = mapped_column(String(40), index=True)
    payload: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(32), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error: Mapped[str | None] = mapped_column(String(100), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=True
    )


class Experiment(TenantRow, Base):
    __tablename__ = "experiments"
    name: Mapped[str] = mapped_column(String(180))
    hypothesis: Mapped[str] = mapped_column(Text)
    variants: Mapped[dict] = mapped_column(JSON)
    metric: Mapped[str] = mapped_column(String(64), default="qualified_lead")
    status: Mapped[str] = mapped_column(String(32), default="active")


class NetworkProfile(TenantRow, Base):
    __tablename__ = "network_profiles"
    __table_args__ = (UniqueConstraint("tenant_id"),)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class CommandReceipt(TenantRow, Base):
    __tablename__ = "command_receipts"
    __table_args__ = (UniqueConstraint("tenant_id", "operation", "idempotency_key"),)
    operation: Mapped[str] = mapped_column(String(64))
    idempotency_key: Mapped[str] = mapped_column(String(180))
    digest: Mapped[str] = mapped_column(String(64))
    result: Mapped[dict] = mapped_column(JSON)
