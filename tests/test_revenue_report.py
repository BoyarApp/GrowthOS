from datetime import datetime, timedelta, timezone

import pytest

from growthos.cli import revenue_report
from growthos.config import Settings
from growthos.db import Base, uid
from growthos.models import Payment, Tenant
from growthos.runtime import Runtime


NOW = datetime(2026, 11, 28, 12, tzinfo=timezone.utc)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr("growthos.cli.utcnow", lambda: NOW)
    runtime = Runtime(
        Settings(
            _env_file=None, database_url=f"sqlite:///{tmp_path / 'report.db'}", asset_dir=tmp_path / "assets"
        )
    )
    Base.metadata.create_all(runtime.engine)
    yield runtime
    runtime.engine.dispose()


def customer(db, name, **overrides):
    values = dict(
        name=name,
        plan="business",
        stripe_status="active",
        stripe_subscription="sub_" + name,
        period_start=NOW - timedelta(days=5),
        period_end=NOW + timedelta(days=25),
    )
    tenant = Tenant(**(values | overrides))
    db.add(tenant)
    db.flush()
    return tenant


def payment(
    db,
    tenant,
    *,
    live=True,
    amount=2900,
    refunded=0,
    kind="subscription",
    event_at=NOW,
    subscription=None,
    evidence_extra=None,
):
    evidence = {
        "kind": kind,
        "subscription_id": subscription or tenant.stripe_subscription,
        "service_period_start": tenant.period_start.isoformat(),
        "service_period_end": tenant.period_end.isoformat(),
    }
    if event_at is not None:
        evidence["event_created"] = int(event_at.timestamp())
    evidence.update(evidence_extra or {})
    row = Payment(
        tenant_id=tenant.id,
        provider="stripe",
        external_id="invoice_" + uid(),
        live=live,
        amount_cents=amount,
        refunded_cents=refunded,
        currency="usd",
        evidence=evidence,
        created_at=NOW,
    )
    db.add(row)
    db.flush()
    return row.id


def test_active_mrr_requires_matching_live_unrefunded_current_subscription(runtime):
    with runtime.session_factory() as db, db.begin():
        for name in ("paid", "test", "refunded", "wrong-subscription", "addon", "internal", "expired"):
            overrides = {"stripe_status": "internal"} if name == "internal" else {}
            if name == "expired":
                overrides["period_end"] = NOW - timedelta(days=1)
            tenant = customer(db, name, **overrides)
            payment(
                db,
                tenant,
                live=name != "test",
                refunded=2900 if name == "refunded" else 0,
                kind="credits" if name == "addon" else "subscription",
                subscription="sub_other" if name == "wrong-subscription" else None,
            )
    result = revenue_report(runtime)
    assert result["active_subscriptions"] == 1
    assert result["list_price_mrr_usd_cents"] == 2900
    assert result["test_payments_excluded"] == 1


def test_credit_sales_do_not_prove_subscription_target_and_refunds_reduce_it(runtime):
    with runtime.session_factory() as db, db.begin():
        tenant = customer(db, "target", attribution={"cohort": "inherited"})
        payment(db, tenant, amount=200000, kind="credits")
        payment(db, tenant, live=False, amount=1000000)
        subscription = payment(db, tenant, amount=100000, refunded=1)
    result = revenue_report(runtime)
    assert result["net_collected_usd_cents"] == 299999
    assert result["net_subscription_collected_usd_cents"] == 99999
    assert result["net_cash_by_cohort"] == {"inherited": 299999}
    assert result["target_reached"] is False
    with runtime.session_factory() as db, db.begin():
        db.get(Payment, subscription).refunded_cents = 0
    assert revenue_report(runtime)["target_reached"] is True


def test_delayed_receipts_and_missing_evidence_cannot_move_sales_into_window(runtime):
    since = NOW - timedelta(days=35)
    with runtime.session_factory() as db, db.begin():
        tenant = customer(db, "late")
        payment(db, tenant, event_at=since + timedelta(days=1))
        payment(db, tenant, event_at=since - timedelta(seconds=1))
        payment(db, tenant, event_at=since + timedelta(days=30, seconds=1))
        payment(db, tenant, event_at=None)
    result = revenue_report(runtime, since)
    assert result["verified_live_usd_cents"] == 2900
    assert result["payments_without_verified_time_excluded"] == 1
    assert result["window_end"] == (since + timedelta(days=30)).isoformat()
    assert result["net_cash_by_cohort"] == {"unattributed": 2900}
