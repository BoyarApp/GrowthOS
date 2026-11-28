"""One typed command catalog shared by REST, MCP, workers and the Python SDK."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Empty(Input):
    pass


class Page(Input):
    limit: int = Field(50, ge=1, le=100)
    offset: int = Field(0, ge=0, le=100000)


class Entity(Input):
    id: str = Field(min_length=1, max_length=100)


class Idempotent(Input):
    idempotency_key: str = Field(min_length=8, max_length=180)


class BrandInput(Input):
    name: str = Field(min_length=1, max_length=180)
    website: str | None = Field(None, max_length=2000)
    data: dict = Field(default_factory=dict)


class AnalyzeInput(Idempotent):
    brand_id: str


class SourceInput(Input):
    url: str = Field(max_length=2000)
    kind: Literal["website", "rss"] = "website"
    permission_note: str = Field(min_length=10, max_length=2000)


class ResearchInput(Idempotent):
    query: str = Field(min_length=3, max_length=2000)
    source_ids: list[str] = Field(min_length=1, max_length=20)
    campaign_id: str | None = None


class CampaignInput(Input):
    brand_id: str
    objective: str = Field(min_length=10, max_length=4000)
    autonomy: Literal["advisory", "assisted", "supervised", "autonomous"] = "supervised"
    budget_credits: int = Field(100, ge=1, le=100000)
    duration_days: int = Field(30, ge=1, le=365)
    policy: dict = Field(default_factory=dict)


class CampaignAction(Input):
    id: str
    authorize: bool = False


class CampaignWork(Idempotent):
    campaign_id: str


class GenerateInput(Idempotent):
    brand_id: str
    campaign_id: str | None = None
    task: Literal[
        "social", "article", "email", "strategy", "qualification", "image", "video_script", "optimization"
    ] = "social"
    brief: str = Field("", max_length=6000)
    platforms: list[str] = Field(default_factory=list, max_length=10)
    language: str = Field("en", max_length=30)


class AssetSpecInput(Idempotent):
    brand_id: str
    campaign_id: str | None = None
    spec: dict


class CreateAssetInput(Input):
    brand_id: str
    campaign_id: str | None = None
    kind: Literal["social", "article", "email", "image", "video", "page", "calculator", "assessment"] = (
        "social"
    )
    content: dict


class ReviseAssetInput(Entity):
    content: dict


class ConnectInput(Idempotent):
    platforms: list[str] = Field(min_length=1, max_length=10)
    provider: Literal["post-upload", "post-for-me"] | None = None


class ProviderInput(Input):
    provider: Literal["post-upload", "post-for-me"] | None = None


class ScheduleInput(Idempotent):
    asset_id: str
    account_id: str
    scheduled_at: datetime
    campaign_id: str | None = None
    options: dict = Field(default_factory=dict)

    @field_validator("scheduled_at")
    @classmethod
    def require_timezone(cls, v):
        if v.tzinfo is None:
            raise ValueError("scheduled_at requires an explicit UTC offset")
        return v


class ApproveInput(Entity):
    digest: str = Field(min_length=64, max_length=64)


class PublicationAction(Idempotent):
    id: str


class ManualConfirmation(Entity):
    published_url: str = Field(max_length=2000)


class LeadInput(Input):
    email: EmailStr
    name: str = Field("", max_length=180)
    attribution: dict = Field(default_factory=dict)


class ConsentInput(Entity):
    action: Literal["request_confirmation", "suppress"]


class LeadWork(Idempotent):
    lead_id: str
    brand_id: str
    notes: str = Field("", max_length=6000)


class MessageInput(Input):
    lead_id: str
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=20000)


class MessageAction(Idempotent):
    id: str
    digest: str = Field(min_length=64, max_length=64)


class LinkInput(Input):
    target_url: str = Field(max_length=2000)
    campaign_id: str | None = None
    cohort: Literal["inherited", "ai_discovered", "independent", "partner", "referral"] = "independent"


class EventInput(Input):
    external_id: str = Field(min_length=8, max_length=180)
    kind: Literal[
        "visit", "preview_activated", "signup", "qualified_lead", "human_intervention", "conversion"
    ]
    campaign_id: str | None = None
    data: dict = Field(default_factory=dict)


class PerformanceInput(Input):
    campaign_id: str | None = None


class ExperimentInput(Input):
    name: str = Field(min_length=1, max_length=180)
    hypothesis: str = Field(min_length=10, max_length=3000)
    variants: dict = Field(min_length=2, max_length=5)
    metric: Literal["qualified_lead", "preview_activated", "signup", "conversion"] = "qualified_lead"


class NetworkInput(Input):
    enabled: bool
    data: dict = Field(default_factory=dict)


class EstimateInput(Input):
    operation: str
    count: int = Field(1, ge=1, le=1000)


class SecretInput(Input):
    name: Literal["ai"]
    secret: str = Field(min_length=10, max_length=4096)
    public_config: dict = Field(default_factory=dict)


class CheckoutInput(Idempotent):
    kind: Literal["subscription", "credits"] = "subscription"


class TenantPause(Input):
    paused: bool


class DeleteInput(Input):
    confirmation: Literal["DELETE MY WORKSPACE"]


@dataclass(frozen=True)
class OperationSpec:
    name: str
    schema: type[BaseModel]
    scope: str
    description: str
    readonly: bool = False
    credits: int = 0
    background: bool = False


OPERATIONS: dict[str, OperationSpec] = {}


def op(name, schema, scope, description, readonly=False, credits=0, background=False):
    OPERATIONS[name] = OperationSpec(name, schema, scope, description, readonly, credits, background)


R, W, X, B, A = "marketing:read", "marketing:write", "marketing:execute", "billing:manage", "tenant:manage"
op("create_brand", BrandInput, W, "Save business facts, audience, tone and brand constraints.")
op("list_brands", Page, R, "List businesses in the authenticated workspace.", True)
op(
    "analyze_brand",
    AnalyzeInput,
    W,
    "Audit the business website with cited evidence.",
    credits=5,
    background=True,
)
op("create_source", SourceInput, W, "Register an authorized research website or RSS feed.")
op("list_sources", Page, R, "List configured research sources.", True)
op(
    "research_market",
    ResearchInput,
    W,
    "Research configured sources with provenance; no unrestricted social scraping.",
    credits=10,
    background=True,
)
op("list_opportunities", Page, R, "List evidenced, ranked marketing and buyer opportunities.", True)
op("create_campaign", CampaignInput, W, "Create a budgeted marketing campaign in draft state.")
op("list_campaigns", Page, R, "List campaign states and budgets.", True)
op("get_campaign", Entity, R, "Read a campaign and its execution policy.", True)
op(
    "start_campaign",
    CampaignAction,
    X,
    "Authorize and start a persistent campaign; runs after clients disconnect.",
)
op("pause_campaign", Entity, X, "Pause future campaign work and scheduled publications.")
op("cancel_campaign", Entity, X, "Cancel campaign work; already published posts remain recorded.")
op(
    "create_strategy",
    CampaignWork,
    W,
    "Generate an evidence-informed structured marketing strategy.",
    credits=10,
    background=True,
)
op(
    "optimize_strategy",
    CampaignWork,
    W,
    "Review measured campaign results and propose improvements.",
    credits=10,
    background=True,
)
op(
    "generate_content",
    GenerateInput,
    W,
    "Generate schema-validated branded content through configured AI.",
    credits=3,
    background=True,
)
op(
    "create_preview",
    AnalyzeInput,
    W,
    "Generate an executable business marketing preview.",
    credits=8,
    background=True,
)
op("create_asset", CreateAssetInput, W, "Store customer-authored content as an immutable asset version.")
op("revise_asset", ReviseAssetInput, W, "Create an asset revision and invalidate unpublished approvals.")
op(
    "generate_graphic",
    AssetSpecInput,
    W,
    "Render a real branded SVG graphic from a validated template.",
    credits=1,
    background=True,
)
op(
    "generate_image",
    GenerateInput,
    W,
    "Generate an image through configured AI image service.",
    credits=10,
    background=True,
)
op(
    "generate_video",
    AssetSpecInput,
    W,
    "Render a real template video using FFmpeg.",
    credits=15,
    background=True,
)
op(
    "create_landing_page",
    AssetSpecInput,
    W,
    "Build and host a safe landing page with lead capture.",
    credits=3,
    background=True,
)
op(
    "create_marketing_tool",
    AssetSpecInput,
    W,
    "Build a calculator or assessment from validated templates.",
    credits=5,
    background=True,
)
op("list_assets", Page, R, "List content and rendered artifacts.", True)
op("get_asset", Entity, R, "Get an immutable content version and its approval digest.", True)
op(
    "connect_account",
    ConnectInput,
    X,
    "Create a tenant-bound provider authorization link; does not grant campaign permission.",
)
op("sync_accounts", ProviderInput, W, "Refresh connected accounts from canonical provider data.")
op("list_accounts", Page, R, "List authorized social account mappings.", True)
op("disconnect_account", Entity, X, "Disable an account and revoke its provider connection.")
op(
    "schedule_post",
    ScheduleInput,
    W,
    "Prepare a publication for an exact asset, account and time; approval required.",
)
op("approve_post", ApproveInput, X, "Approve the exact content, account, options and schedule digest.")
op("publish_post", PublicationAction, X, "Queue an approved publication with quota and duplicate protection.")
op("list_posts", Page, R, "List pending and completed social publications.", True)
op("get_post", Entity, R, "Read canonical publication state and receipts.", True)
op("reconcile_post", PublicationAction, X, "Reconcile uncertain provider outcomes without blindly reposting.")
op(
    "cancel_post",
    PublicationAction,
    X,
    "Cancel queued or provider-scheduled publication when still possible.",
)
op("export_post", Entity, R, "Export approved text, media and schedule for native publishing.", True)
op(
    "confirm_manual_post",
    ManualConfirmation,
    X,
    "Record a human-reported publication URL separately from provider-verified success.",
)
op("create_lead", LeadInput, W, "Save a prospect; does not imply marketing consent.")
op("list_leads", Page, R, "List CRM prospects and qualification status.", True)
op(
    "qualify_lead",
    LeadWork,
    W,
    "Qualify a prospect against the business criteria.",
    credits=3,
    background=True,
)
op("manage_consent", ConsentInput, X, "Request email opt-in confirmation or suppress a recipient.")
op("create_message", MessageInput, W, "Prepare an email draft for a consenting lead.")
op(
    "send_message",
    MessageAction,
    X,
    "Approve and send the exact email via SMTP, subject to consent and suppression.",
)
op("create_tracking_link", LinkInput, W, "Create first-party campaign/referral tracking.")
op("record_event", EventInput, W, "Record a deduplicated event; cannot create verified revenue.")
op(
    "get_performance",
    PerformanceInput,
    R,
    "Report observed activity, leads and conversions without invented reach.",
    True,
)
op(
    "get_revenue_attribution",
    Empty,
    R,
    "Report signed-payment revenue/refunds, cohorts and test/live distinction.",
    True,
)
op(
    "create_experiment",
    ExperimentInput,
    W,
    "Create a hypothesis and deterministic visitor variant assignment.",
)
op(
    "get_experiment",
    Entity,
    R,
    "Compare observed outcomes by variant; no significance claim for insufficient data.",
    True,
)
op("set_network_profile", NetworkInput, W, "Opt into or leave the business partner discovery network.")
op("discover_partners", Page, R, "Match voluntarily published complementary business profiles.", True)
op("get_balance", Empty, R, "Read subscription, credits, publication quotas and model spend.", True)
op("list_usage", Page, R, "Read immutable usage accounting entries.", True)
op("estimate_cost", EstimateInput, R, "Estimate credits before performing an operation.", True)
op("list_jobs", Page, R, "List persistent background jobs.", True)
op("get_job_status", Entity, R, "Get status/result/error for a tenant-owned durable job.", True)
op("cancel_job", Entity, W, "Request cancellation and release unspent reservations.")
op("set_credential", SecretInput, A, "Encrypt an optional BYOK credential; values never appear in outputs.")
op("delete_credential", Empty, A, "Remove the workspace AI credential.")
op(
    "create_checkout",
    CheckoutInput,
    B,
    "Create a hosted payment session for subscription or explicit credit top-up.",
)
op("billing_portal", Empty, B, "Open provider-hosted billing and cancellation management.")
op("pause_workspace", TenantPause, A, "Emergency stop or resume all future workspace external actions.")
op("export_workspace", Empty, A, "Export tenant data without credentials or bearer tokens.", True)
op(
    "delete_workspace",
    DeleteInput,
    A,
    "Erase workspace personal data and revoke access after disabling external execution.",
)
