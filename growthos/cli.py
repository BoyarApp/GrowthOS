import argparse
import asyncio
import getpass
import json
import os
from pathlib import Path

from sqlalchemy import select

from growthos.config import Settings
from growthos.db import aware, utcnow
from growthos.runtime import Runtime


def main():
    parser = argparse.ArgumentParser(prog="growthos")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate")
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    worker = sub.add_parser("worker")
    worker.add_argument("--once", action="store_true")
    signup = sub.add_parser("create-account")
    signup.add_argument("--email", required=True)
    signup.add_argument("--name", required=True)
    sub.add_parser("check-config")
    internal = sub.add_parser("grant-internal-plan")
    internal.add_argument("--tenant", required=True)
    internal.add_argument("--days", type=int, default=30)
    report = sub.add_parser("revenue-report")
    report.add_argument("--since", help="ISO-8601 kickoff with timezone; defaults to the trailing 30 days")
    oauth = sub.add_parser("register-mcp-client")
    oauth.add_argument("--name", required=True)
    oauth.add_argument("--redirect", action="append", required=True)
    campaign = sub.add_parser("self-campaign")
    campaign.add_argument("--website", required=True)
    campaign.add_argument("--name", default=None)
    args = parser.parse_args()
    if args.command == "migrate":
        from alembic.config import Config
        from alembic import command

        Path("var").mkdir(exist_ok=True)
        command.upgrade(Config("alembic.ini"), "head")
        print("Database migrated.")
        return
    if args.command == "serve":
        import uvicorn

        settings = Settings()
        uvicorn.run(
            "growthos.app:app",
            host=args.host,
            port=args.port,
            proxy_headers=bool(settings.trusted_proxy_ips),
            forwarded_allow_ips=",".join(settings.trusted_proxy_ips),
        )
        return
    settings = Settings()
    runtime = Runtime(settings)
    if args.command == "create-account":
        from growthos.auth import create_user

        password = os.getenv("GROWTHOS_BOOTSTRAP_PASSWORD") or getpass.getpass("New password: ")
        account = create_user(runtime, email=args.email, password=password, business_name=args.name)
        print(json.dumps(account))  # One-time credential delivered intentionally to the account operator.
    elif args.command == "register-mcp-client":
        from growthos.auth import register_oauth_client

        print(json.dumps(register_oauth_client(runtime, client_name=args.name, redirect_uris=args.redirect)))
    elif args.command == "worker":
        from growthos.worker import drain

        async def loop():
            try:
                while True:
                    await drain(runtime, limit=1)
                    if args.once:
                        break
                    await asyncio.sleep(settings.worker_poll_seconds)
            finally:
                await runtime.aclose()

        asyncio.run(loop())
    elif args.command == "check-config":
        report = {
            "environment": settings.environment,
            "database": "postgresql"
            if settings.database_url.startswith("postgresql")
            else "sqlite-development",
            "managed_ai": bool(settings.ai_api_key and settings.ai_model),
            "publishing": bool(settings.post_upload_api_key or settings.post_for_me_api_key),
            "billing": bool(
                settings.stripe_secret_key and settings.stripe_price_id and settings.stripe_webhook_secret
            ),
            "smtp": bool(settings.smtp_host and settings.smtp_from),
            "external_actions_enabled": settings.external_actions_enabled,
            "global_pause": settings.global_pause,
        }
        print(json.dumps(report, indent=2))
    elif args.command == "grant-internal-plan":
        from datetime import timedelta
        from growthos.accounting import grant
        from growthos.models import Tenant

        if not 1 <= args.days <= 365:
            parser.error("--days must be 1–365")
        with runtime.session_factory() as db, db.begin():
            tenant = db.get(Tenant, args.tenant)
            if not tenant:
                parser.error("Workspace not found")
            if tenant.stripe_subscription:
                parser.error("Do not override a billing-managed subscription")
            tenant.plan, tenant.stripe_status = "business", "internal"
            tenant.period_start, tenant.period_end = utcnow(), utcnow() + timedelta(days=args.days)
            grant(
                db,
                tenant.id,
                settings.monthly_credits,
                "internal:" + tenant.period_start.isoformat(),
                {"kind": "internal_entitlement_not_revenue"},
            )
        print("Internal workspace enabled. No payment or revenue was created.")
    elif args.command == "revenue-report":
        from datetime import datetime

        since = datetime.fromisoformat(args.since) if args.since else None
        if since is not None and since.tzinfo is None:
            parser.error("--since must include a timezone")
        if since is not None and since > utcnow():
            parser.error("--since cannot be in the future")
        print(json.dumps(revenue_report(runtime, since), indent=2))
    elif args.command == "self-campaign":
        from growthos.auth import authenticate_token
        from growthos.service import Service

        raw = os.environ.get("GROWTHOS_API_TOKEN")
        if not raw:
            parser.error("Set GROWTHOS_API_TOKEN for the self-marketing workspace")

        async def create():
            principal = await authenticate_token(runtime, raw)
            service = Service(runtime)
            brand = await service.execute(
                principal,
                "create_brand",
                {
                    "name": args.name or settings.app_name,
                    "website": args.website,
                    "data": {
                        "offer": "$29/month organic marketing via API and MCP",
                        "price_usd": 29,
                        "audience": "small service businesses and agencies",
                        "forbidden_claims": ["guaranteed revenue", "fabricated testimonials"],
                        "revenue_challenge": {
                            "days": 30,
                            "gross_usd_target": 1000,
                            "target_customers": 40,
                            "paid_ad_budget": 0,
                            "status": "unproven",
                        },
                    },
                },
            )
            return await service.execute(
                principal,
                "create_campaign",
                {
                    "brand_id": brand["id"],
                    "objective": "Acquire 40 paying businesses in 30 days using useful previews, partners and organic distribution. Measure verified payments and human intervention.",
                    "autonomy": "supervised",
                    "budget_credits": 600,
                    "duration_days": 30,
                    "policy": {"interval_hours": 24, "require_review": True},
                },
            )

        print(json.dumps(asyncio.run(create()), indent=2))


def revenue_report(runtime, since=None):
    from datetime import datetime, timedelta, timezone
    from growthos.models import Payment, Tenant

    with runtime.session_factory() as db:
        payments = db.scalars(select(Payment)).all()
        tenants = {t.id: t for t in db.scalars(select(Tenant))}
    now = utcnow()
    since = since or now - timedelta(days=30)
    if since.tzinfo is None or since > now:
        raise ValueError("Revenue report kickoff must include a timezone and cannot be in the future")
    end = min(now, since + timedelta(days=30))

    def evidence_time(payment):
        stamp = payment.evidence.get("event_created")
        if type(stamp) is not int:
            return None
        try:
            return datetime.fromtimestamp(stamp, timezone.utc)
        except (ValueError, OverflowError, OSError):
            return None

    verified = [p for p in payments if p.provider == "stripe" and p.live and p.currency.lower() == "usd"]
    live = [p for p in verified if evidence_time(p) is not None and since <= evidence_time(p) <= end]
    subscriptions = [p for p in live if p.evidence.get("kind") == "subscription"]
    cohorts = {}
    for payment in live:
        cohort = tenants[payment.tenant_id].attribution.get("cohort", "unattributed")
        cohorts[cohort] = cohorts.get(cohort, 0) + payment.amount_cents - payment.refunded_cents
    current_paid = set()
    for payment in verified:
        tenant = tenants[payment.tenant_id]
        if (
            payment.evidence.get("kind") != "subscription"
            or payment.evidence.get("subscription_id") != tenant.stripe_subscription
            or payment.amount_cents <= payment.refunded_cents
            or evidence_time(payment) is None
            or evidence_time(payment) > now
        ):
            continue
        try:
            paid_start = aware(datetime.fromisoformat(payment.evidence.get("service_period_start") or ""))
            paid_end = aware(datetime.fromisoformat(payment.evidence.get("service_period_end") or ""))
        except (TypeError, ValueError):
            continue
        if paid_start <= now < paid_end and tenant.period_end and paid_end >= aware(tenant.period_end):
            current_paid.add(tenant.id)
    active = sum(
        1
        for t in tenants.values()
        if t.plan == "business"
        and t.stripe_subscription
        and t.stripe_status in {"active", "past_due"}
        and t.id in current_paid
        and t.status != "deleted"
        and t.period_end
        and aware(t.period_end) > now
    )
    gross, refunds = sum(p.amount_cents for p in live), sum(p.refunded_cents for p in live)
    subscription_gross = sum(p.amount_cents for p in subscriptions)
    subscription_refunds = sum(p.refunded_cents for p in subscriptions)
    return {
        "generated_at": now.isoformat(),
        "window_start": since.isoformat(),
        "window_end": end.isoformat(),
        "verified_live_usd_cents": gross,
        "refunded_usd_cents": refunds,
        "net_collected_usd_cents": gross - refunds,
        "verified_subscription_usd_cents": subscription_gross,
        "subscription_refunded_usd_cents": subscription_refunds,
        "net_subscription_collected_usd_cents": subscription_gross - subscription_refunds,
        "active_subscriptions": active,
        "list_price_mrr_usd_cents": active * runtime.settings.subscription_price_cents,
        "test_payments_excluded": sum(1 for p in payments if not p.live),
        "payments_without_verified_time_excluded": sum(1 for p in verified if evidence_time(p) is None),
        "net_cash_by_cohort": cohorts,
        "target_usd_cents": 100000,
        "target_reached": subscription_gross - subscription_refunds >= 100000,
        "notes": [
            "This report contains real signed-payment records only.",
            "MRR is a run-rate, not collected cash.",
            "The target counts subscription receipts only; credit-pack sales are separate cash.",
            "The window uses signed provider event time, not local webhook processing time.",
            "Refunds reflect the latest known state of the selected payments.",
            "Unattributed sales remain unattributed; no incremental growth claim is inferred.",
        ],
    }


if __name__ == "__main__":
    main()
