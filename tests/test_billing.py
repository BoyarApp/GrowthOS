from copy import deepcopy
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import hmac
import inspect
import json
import os
import time
from threading import Barrier
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy import event as sql_event
from sqlalchemy.engine import make_url

from growthos.accounting import reserve_job
from growthos.billing import Billing, STRIPE_API_VERSION
from growthos.config import Settings
from growthos.db import Base, aware, utcnow
from growthos.errors import DomainError
from growthos.models import CommandReceipt, Payment, Tenant, UsageEntry, WebhookReceipt
from growthos.runtime import Runtime


@pytest.fixture
def billing_setup(tmp_path):
    # The same contract suite can run against a real PostgreSQL transaction
    # engine without touching any developer tables.
    pg_url = os.environ.get("GROWTHOS_TEST_DATABASE_URL")
    admin, schema = None, "billing_test_" + uuid4().hex
    if pg_url:
        admin = create_engine(pg_url)
        with admin.begin() as db:
            db.execute(text(f'CREATE SCHEMA "{schema}"'))
        url = (
            make_url(pg_url)
            .update_query_dict({"options": f"-csearch_path={schema}"})
            .render_as_string(hide_password=False)
        )
    else:
        url = f"sqlite:///{tmp_path / 'billing.db'}"
    settings = Settings(
        _env_file=None,
        database_url=url,
        asset_dir=tmp_path / "assets",
        public_base_url="https://growth.example",
        stripe_secret_key="sk_test_mock_only",
        stripe_webhook_secret="whsec_contract_test",
        stripe_price_id="price_business",
        stripe_credit_price_id="price_credits",
        monthly_credits=600,
        addon_credits=100,
    )
    runtime = Runtime(settings)
    Base.metadata.create_all(runtime.engine)
    with runtime.session_factory() as db, db.begin():
        tenant = Tenant(id=str(uuid4()), name="Billing One", credits=25, stripe_customer="cus_one")
        other = Tenant(id=str(uuid4()), name="Billing Two", credits=25, stripe_customer="cus_two")
        db.add_all([tenant, other])
    yield runtime, Billing(runtime), tenant, other
    runtime.engine.dispose()
    if admin is not None:
        with admin.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin.dispose()


def snapshot(runtime, tenant_id):
    with runtime.session_factory() as db:
        return db.get(Tenant, tenant_id)


def event(kind, obj, event_id=None, created=None, live=False):
    return {
        "id": event_id or "evt_" + uuid4().hex,
        "object": "event",
        "type": kind,
        "created": int(time.time()) if created is None else created,
        "livemode": live,
        "data": {"object": obj},
    }


def sign(raw, secret="whsec_contract_test", stamp=None):
    stamp = int(time.time()) if stamp is None else stamp
    digest = hmac.new(secret.encode(), str(stamp).encode() + b"." + raw, hashlib.sha256).hexdigest()
    return f"t={stamp},v1={digest}"


def receive(billing, value):
    raw = json.dumps(value).encode()
    return billing.receive_webhook(raw, sign(raw))


async def process(billing, value):
    receipt = receive(billing, value)
    return await billing.process_receipt(receipt["receipt_id"])


def invoice(tenant, **changes):
    now = int(time.time())
    result = {
        "id": "in_one",
        "object": "invoice",
        "customer": tenant.stripe_customer,
        "subscription": "sub_one",
        "status": "paid",
        "paid": True,
        "amount_paid": 2900,
        "currency": "usd",
        "billing_reason": "subscription_cycle",
        "paid_out_of_band": False,
        "payment_intent": "pi_invoice",
        "charge": "ch_invoice",
        "subscription_details": {"metadata": {"tenant_id": tenant.id, "kind": "subscription"}},
        "lines": {
            "data": [
                {
                    "id": "il_one",
                    "price": {"id": "price_business"},
                    "quantity": 1,
                    "period": {"start": now - 100, "end": now + 30 * 86400},
                }
            ],
            "has_more": False,
        },
    }
    return {**result, **changes}


def intent(tenant, **changes):
    result = {
        "id": "pi_credits",
        "object": "payment_intent",
        "customer": tenant.stripe_customer,
        "status": "succeeded",
        "amount_received": 1000,
        "currency": "usd",
        "livemode": False,
        "latest_charge": "ch_credits",
        "metadata": {"tenant_id": tenant.id, "kind": "credits", "price_id": "price_credits"},
    }
    return {**result, **changes}


def subscription(tenant, **changes):
    result = {
        "id": "sub_one",
        "object": "subscription",
        "customer": tenant.stripe_customer,
        "status": "active",
        "cancel_at_period_end": False,
        "current_period_start": int(time.time()) - 100,
        "current_period_end": int(time.time()) + 30 * 86400,
        "metadata": {"tenant_id": tenant.id, "kind": "subscription"},
        "items": {"data": [{"price": {"id": "price_business"}}]},
    }
    return {**result, **changes}


def charge(tenant, total=1000, **changes):
    result = {
        "id": "ch_credits",
        "object": "charge",
        "customer": tenant.stripe_customer,
        "payment_intent": "pi_credits",
        "amount": 1000,
        "amount_refunded": total,
        "currency": "usd",
        "refunds": {"data": [{"id": "re_one", "status": "succeeded", "amount": total}], "has_more": False},
    }
    return {**result, **changes}


def price_object(price_id="price_business", **changes):
    subscription_price = price_id == "price_business"
    return {
        "id": price_id,
        "object": "price",
        "active": True,
        "livemode": False,
        "currency": "usd",
        "billing_scheme": "per_unit",
        "custom_unit_amount": None,
        "unit_amount": 2900 if subscription_price else 1000,
        "type": "recurring" if subscription_price else "one_time",
        "recurring": {"interval": "month", "interval_count": 1, "usage_type": "licensed"}
        if subscription_price
        else None,
        **changes,
    }


def stripe_transport(handler):
    async def respond(request):
        if request.method == "GET" and request.url.path.startswith("/v1/prices/"):
            return httpx.Response(200, json=price_object(request.url.path.rsplit("/", 1)[-1]))
        response = handler(request)
        return await response if inspect.isawaitable(response) else response

    return httpx.MockTransport(respond)


@pytest.mark.asyncio
async def test_checkout_server_price_mapping_idempotency_and_no_premature_credit(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    with runtime.session_factory() as db, db.begin():
        db.get(Tenant, tenant.id).stripe_customer = None
    requests = []

    def stripe(request):
        requests.append(request)
        form = parse_qs(request.content.decode())
        assert request.headers["Stripe-Version"] == STRIPE_API_VERSION
        if request.url.path.endswith("/customers"):
            assert form["metadata[tenant_id]"] == [tenant.id]
            return httpx.Response(200, json={"id": "cus_created", "livemode": False})
        assert request.url.path == "/v1/checkout/sessions"
        assert form["customer"] == ["cus_created"]
        assert form["line_items[0][price]"] == ["price_business"]
        assert form["subscription_data[metadata][tenant_id]"] == [tenant.id]
        assert form["metadata[kind]"] == ["subscription"]
        assert form["client_reference_id"] == [tenant.id]
        assert form["success_url"][0].startswith("https://growth.example/billing/return?")
        return httpx.Response(
            200,
            json={
                "id": "cs_test_one",
                "customer": "cus_created",
                "livemode": False,
                "url": "https://checkout.stripe.com/test_one",
            },
        )

    runtime.billing_transport = stripe_transport(stripe)
    result = await billing.checkout(tenant, "subscription", "stable_checkout_key")
    repeat = await Billing(runtime).checkout(tenant, "subscription", "stable_checkout_key")
    assert repeat == result and result["mode"] == "test" and not result["payment_verified"]
    assert len(requests) == 2
    current = snapshot(runtime, tenant.id)
    assert current.stripe_customer == "cus_created" and current.credits == 25 and current.plan == "trial"
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(CommandReceipt)) == 1
        assert db.scalar(select(func.count()).select_from(Payment)) == 0
    with pytest.raises(DomainError, match="another billing request"):
        await billing.checkout(tenant, "credits", "stable_checkout_key")


@pytest.mark.asyncio
async def test_checkout_reuses_service_transaction_and_rolls_back_mapping(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    with runtime.session_factory() as db, db.begin():
        db.get(Tenant, tenant.id).stripe_customer = None
    runtime.billing_transport = stripe_transport(
        lambda req: httpx.Response(
            200,
            json=(
                {"id": "cus_created", "livemode": False}
                if req.url.path.endswith("/customers")
                else {"id": "cs_test_one", "url": "https://checkout.stripe.com/test_one", "livemode": False}
            ),
        )
    )
    with pytest.raises(RuntimeError):
        with runtime.session_factory() as db, db.begin():
            attached = db.get(Tenant, tenant.id)
            result = await billing.checkout(attached, "credits", "transaction_key")
            assert result["id"] == "cs_test_one"
            raise RuntimeError("parent transaction failed")
    assert snapshot(runtime, tenant.id).stripe_customer is None


@pytest.mark.asyncio
async def test_portal_reloads_mapping_instead_of_trusting_detached_input(billing_setup):
    runtime, billing, tenant, other = billing_setup
    tenant.stripe_customer = other.stripe_customer
    requests = []

    def stripe(req):
        requests.append(req)
        form = parse_qs(req.content.decode())
        assert form["customer"] == ["cus_one"]
        assert form["return_url"] == ["https://growth.example/billing/return"]
        return httpx.Response(200, json={"url": "https://billing.stripe.com/test_portal"})

    runtime.billing_transport = stripe_transport(stripe)
    assert (await billing.portal(tenant))["mode"] == "test"
    assert requests[0].url.path == "/v1/billing_portal/sessions"


@pytest.mark.asyncio
async def test_addon_checkout_metadata_and_tenant_scoped_request_keys(billing_setup):
    runtime, billing, tenant, other = billing_setup
    keys = []

    def stripe(req):
        keys.append(req.headers["Idempotency-Key"])
        form = parse_qs(req.content.decode())
        assert form["mode"] == ["payment"]
        assert form["payment_intent_data[metadata][price_id]"] == ["price_credits"]
        assert form["line_items[0][quantity]"] == ["1"]
        return httpx.Response(200, json={"id": "cs_test_one", "url": "https://checkout.stripe.com/test_one"})

    runtime.billing_transport = stripe_transport(stripe)
    await billing.checkout(tenant, "credits", "same_user_key")
    await billing.checkout(other, "credits", "same_user_key")
    assert len(set(keys)) == 2


@pytest.mark.asyncio
async def test_existing_subscription_uses_portal_not_a_second_subscription(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    with runtime.session_factory() as db, db.begin():
        row = db.get(Tenant, tenant.id)
        row.stripe_subscription, row.stripe_status = "sub_one", "active"
    with pytest.raises(DomainError) as exc:
        await billing.checkout(tenant, "subscription", "duplicate_subscription")
    assert exc.value.code == "subscription_exists"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "server_error", "redirect"])
async def test_stripe_errors_are_redacted_and_mutations_are_not_retried(billing_setup, failure):
    runtime, billing, tenant, _ = billing_setup
    calls = []

    def stripe(req):
        calls.append(req)
        if failure == "timeout":
            raise httpx.ReadTimeout("contains sk_test_secret and customer@example.com", request=req)
        return httpx.Response(
            500 if failure == "server_error" else 302,
            json={"secret": "sk_test_secret", "email": "customer@example.com"},
            headers={"Location": "https://evil.invalid"},
        )

    runtime.billing_transport = stripe_transport(stripe)
    with pytest.raises(DomainError) as exc:
        await billing.checkout(tenant, "credits", "original_retry_key")
    assert len(calls) == 1
    assert "sk_test_secret" not in str(exc.value) and "customer@example.com" not in str(exc.value)
    assert snapshot(runtime, tenant.id).credits == 25


@pytest.mark.parametrize(
    "case", ["forged", "tampered", "stale", "future", "duplicate_timestamp", "mode", "malformed"]
)
def test_webhook_rejects_forged_stale_or_wrong_mode_payloads(billing_setup, case):
    runtime, billing, tenant, _ = billing_setup
    value = event("invoice.paid", invoice(tenant))
    raw = json.dumps(value).encode()
    signature = sign(raw)
    if case == "forged":
        signature = sign(raw, secret="whsec_attacker")
    elif case == "tampered":
        raw = raw.replace(b"2900", b"9900")
    elif case in {"stale", "future"}:
        signature = sign(raw, stamp=int(time.time()) + (-600 if case == "stale" else 600))
    elif case == "duplicate_timestamp":
        signature += ",t=" + str(int(time.time()))
    elif case == "mode":
        value["livemode"] = True
        raw = json.dumps(value).encode()
        signature = sign(raw)
    elif case == "malformed":
        raw = b"{broken"
        signature = sign(raw)
    with pytest.raises(DomainError):
        billing.receive_webhook(raw, signature)
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(WebhookReceipt)) == 0


@pytest.mark.asyncio
async def test_signed_inbox_survives_replay_restart_and_dual_invoice_events(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    value = event("invoice.paid", invoice(tenant), event_id="evt_one")
    raw = json.dumps(value).encode()
    # Rotation may temporarily provide multiple valid signature candidates.
    receipt = billing.receive_webhook(raw, sign(raw) + ",v1=" + "0" * 64)
    assert snapshot(runtime, tenant.id).credits == 25
    assert Billing(runtime).receive_webhook(raw, sign(raw))["duplicate"]
    assert (await Billing(runtime).process_receipt(receipt["receipt_id"]))["status"] == "processed"
    await billing.process_receipt(receipt["receipt_id"])
    await process(billing, event("invoice.payment_succeeded", invoice(tenant), event_id="evt_second"))
    current = snapshot(runtime, tenant.id)
    assert current.credits == 625 and current.plan == "business" and current.stripe_status == "active"
    with runtime.session_factory() as db:
        payment = db.scalar(select(Payment))
        assert payment.amount_cents == 2900 and payment.live is False
        assert db.scalar(select(func.count()).select_from(Payment)) == 1
        assert db.scalar(select(func.count()).select_from(UsageEntry).where(UsageEntry.kind == "grant")) == 1
        assert db.scalar(select(func.sum(Payment.amount_cents)).where(Payment.live.is_(True))) is None


@pytest.mark.asyncio
async def test_metadata_cannot_bind_an_unmapped_customer_or_override_mapping(billing_setup):
    runtime, billing, tenant, other = billing_setup
    unknown = invoice(tenant, customer="cus_unknown")
    assert (await process(billing, event("invoice.paid", unknown)))["status"] == "ignored"
    mismatched = invoice(tenant, customer=other.stripe_customer)
    result = await process(billing, event("invoice.paid", mismatched))
    assert result["status"] == "failed" and result["error"] == "billing_tenant_mismatch"
    assert snapshot(runtime, tenant.id).credits == snapshot(runtime, other.id).credits == 25


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["different_price", "out_of_band", "proration", "invalid_currency"])
async def test_invoice_scope_and_paid_evidence_constraints(billing_setup, case):
    runtime, billing, tenant, _ = billing_setup
    obj = invoice(tenant)
    if case == "different_price":
        obj["lines"]["data"][0]["price"]["id"] = "price_unrelated"
    elif case == "out_of_band":
        obj["paid_out_of_band"] = True
    elif case == "proration":
        obj["billing_reason"] = "subscription_update"
    else:
        obj["currency"] = "invalid"
    result = await process(billing, event("invoice.paid", obj))
    assert snapshot(runtime, tenant.id).credits == 25
    assert snapshot(runtime, tenant.id).plan == "trial"
    assert result["status"] == (
        "processed" if case == "proration" else "failed" if case == "invalid_currency" else "ignored"
    )


@pytest.mark.asyncio
async def test_new_invoice_shape_is_canonicalized_for_refund_evidence(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    obj = invoice(tenant)
    obj["parent"] = {
        "subscription_details": {
            "subscription": obj.pop("subscription"),
            "metadata": obj.pop("subscription_details")["metadata"],
        }
    }
    obj.pop("payment_intent")
    obj["lines"]["data"][0]["pricing"] = {"price_details": {"price": "price_business"}}
    obj["lines"]["data"][0].pop("price")
    requests = []

    def stripe(req):
        requests.append(req)
        assert req.url.path == "/v1/invoices/in_one"
        return httpx.Response(200, json=invoice(tenant))

    runtime.billing_transport = stripe_transport(stripe)
    assert (await process(billing, event("invoice.paid", obj)))["status"] == "processed"
    assert len(requests) == 1 and snapshot(runtime, tenant.id).credits == 625


@pytest.mark.asyncio
async def test_active_subscription_without_paid_invoice_does_not_grant_or_unlock(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    result = await process(billing, event("customer.subscription.created", subscription(tenant)))
    current = snapshot(runtime, tenant.id)
    assert result["status"] == "processed" and current.stripe_status == "active"
    assert current.credits == 25 and current.plan == "trial" and current.period_end is None


@pytest.mark.asyncio
async def test_cancellation_and_out_of_order_invoice_cannot_restore_access(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    stamp = int(time.time())
    await process(billing, event("invoice.paid", invoice(tenant), created=stamp))
    paid_until = snapshot(runtime, tenant.id).period_end
    await process(
        billing,
        event(
            "customer.subscription.updated",
            subscription(tenant, cancel_at_period_end=True),
            created=stamp + 1,
        ),
    )
    current = snapshot(runtime, tenant.id)
    assert current.plan == "business" and current.stripe_cancel_at_period_end
    assert current.period_end == paid_until
    await process(
        billing,
        event("customer.subscription.deleted", subscription(tenant, status="canceled"), created=stamp + 3),
    )
    old = await process(
        billing, event("customer.subscription.updated", subscription(tenant), created=stamp + 2)
    )
    assert old["reason"] == "older_subscription_event"
    await process(
        billing,
        event("invoice.payment_failed", invoice(tenant, status="open", paid=False), created=stamp + 4),
    )
    assert snapshot(runtime, tenant.id).stripe_status == "canceled"
    # Even a delayed paid notification created after cancellation must not
    # reactivate this canceled subscription.
    await process(billing, event("invoice.paid", invoice(tenant), created=stamp + 5))
    current = snapshot(runtime, tenant.id)
    assert current.plan == "trial" and current.stripe_status == "canceled" and current.credits == 625
    assert aware(current.period_end) <= utcnow()


@pytest.mark.asyncio
async def test_equal_timestamp_subscription_events_fetch_canonical_state(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    stamp = int(time.time())
    await process(billing, event("customer.subscription.created", subscription(tenant), created=stamp))
    calls = []

    def stripe(req):
        calls.append(req)
        assert req.url.path == "/v1/subscriptions/sub_one"
        return httpx.Response(200, json=subscription(tenant, status="canceled"))

    runtime.billing_transport = stripe_transport(stripe)
    result = await process(
        billing, event("customer.subscription.updated", subscription(tenant), created=stamp)
    )
    assert result["status"] == "processed" and len(calls) == 1
    assert snapshot(runtime, tenant.id).stripe_status == "canceled"


@pytest.mark.asyncio
@pytest.mark.parametrize("checkout_first", [False, True])
async def test_checkout_and_payment_intent_share_one_credit_grant(billing_setup, checkout_first):
    runtime, billing, tenant, _ = billing_setup
    pi = intent(tenant)
    checkout = {
        "id": "cs_paid",
        "customer": tenant.stripe_customer,
        "mode": "payment",
        "payment_status": "paid",
        "payment_intent": pi["id"],
        "metadata": {"tenant_id": tenant.id, "kind": "credits"},
    }
    runtime.billing_transport = stripe_transport(lambda req: httpx.Response(200, json=pi))
    events = [event("checkout.session.completed", checkout), event("payment_intent.succeeded", pi)]
    if not checkout_first:
        events.reverse()
    for value in events:
        assert (await process(billing, value))["status"] == "processed"
    assert snapshot(runtime, tenant.id).credits == 125
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Payment)) == 1
        assert db.scalar(select(func.count()).select_from(UsageEntry)) == 1


@pytest.mark.asyncio
async def test_unpaid_checkout_and_subscription_payment_intent_do_not_mint_credits(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    checkout = {
        "id": "cs_unpaid",
        "customer": tenant.stripe_customer,
        "mode": "payment",
        "payment_status": "unpaid",
        "metadata": {"tenant_id": tenant.id, "kind": "credits"},
    }
    result = await process(billing, event("checkout.session.completed", checkout))
    assert result["awaiting_payment"]
    pi = intent(tenant, metadata={"kind": "subscription", "tenant_id": tenant.id})
    assert (await process(billing, event("payment_intent.succeeded", pi)))["status"] == "ignored"
    assert snapshot(runtime, tenant.id).credits == 25


@pytest.mark.asyncio
async def test_refund_partial_full_replay_and_old_event_are_exactly_once(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    await process(billing, event("payment_intent.succeeded", intent(tenant)))
    half = event("charge.refunded", charge(tenant, total=500))
    result = await process(billing, half)
    assert result["credits_reversed"] == 50 and snapshot(runtime, tenant.id).credits == 75
    await process(billing, half)
    full = await process(billing, event("charge.refunded", charge(tenant)))
    assert full["credits_reversed"] == 50 and snapshot(runtime, tenant.id).credits == 25
    await process(billing, event("charge.refunded", charge(tenant, total=500)))
    with runtime.session_factory() as db:
        payment = db.scalar(select(Payment))
        assert payment.refunded_cents == 1000 and payment.evidence["credits_reversed"] == 100
        assert db.scalar(select(func.count()).select_from(UsageEntry)) == 3


@pytest.mark.asyncio
async def test_spent_refund_creates_explicit_debt_that_blocks_new_reservations(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    await process(billing, event("payment_intent.succeeded", intent(tenant)))
    with runtime.session_factory() as db, db.begin():
        reserve_job(db, tenant.id, "test_paid_work", {}, "a" * 64, "spent_before_refund", 120)
    result = await process(billing, event("charge.refunded", charge(tenant)))
    assert result["credit_balance"] == -95
    with pytest.raises(DomainError) as exc:
        with runtime.session_factory() as db, db.begin():
            reserve_job(db, tenant.id, "test_more_work", {}, "b" * 64, "blocked_after_refund", 1)
    assert exc.value.code == "insufficient_credits"


@pytest.mark.asyncio
async def test_refund_before_paid_delivery_remains_pending_then_reconciles(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    receipt = receive(billing, event("charge.refunded", charge(tenant)))
    first = await billing.process_receipt(receipt["receipt_id"])
    assert first["status"] == "pending" and first["error"] == "payment_not_reconciled"
    await process(billing, event("payment_intent.succeeded", intent(tenant)))
    assert (await billing.process_receipt(receipt["receipt_id"]))["status"] == "processed"
    assert snapshot(runtime, tenant.id).credits == 25


@pytest.mark.asyncio
async def test_pending_failed_refunds_do_not_debit_and_success_is_reconciled(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    await process(billing, event("payment_intent.succeeded", intent(tenant)))
    for state in ("pending", "failed", "canceled"):
        result = await process(
            billing, event("refund.updated", {"id": "re_one", "charge": "ch_credits", "status": state})
        )
        assert result["status"] == "ignored"
    runtime.billing_transport = stripe_transport(lambda req: httpx.Response(200, json=charge(tenant)))
    result = await process(
        billing, event("refund.updated", {"id": "re_one", "charge": "ch_credits", "status": "succeeded"})
    )
    assert result["status"] == "processed" and snapshot(runtime, tenant.id).credits == 25


@pytest.mark.asyncio
async def test_refund_amount_and_tenant_mismatch_cannot_mutate_balances(billing_setup):
    runtime, billing, tenant, other = billing_setup
    await process(billing, event("payment_intent.succeeded", intent(tenant)))
    excessive = await process(billing, event("charge.refunded", charge(tenant, total=1001)))
    assert excessive["status"] == "failed" and excessive["error"] == "invalid_refund"
    wrong_tenant = await process(
        billing, event("charge.refunded", charge(tenant, metadata={"tenant_id": other.id}))
    )
    assert wrong_tenant["error"] == "billing_tenant_mismatch"
    assert snapshot(runtime, tenant.id).credits == 125


@pytest.mark.asyncio
async def test_failed_reconciliation_is_durable_bounded_and_redacted(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    checkout = {
        "id": "cs_paid",
        "customer": tenant.stripe_customer,
        "mode": "payment",
        "payment_status": "paid",
        "payment_intent": "pi_credits",
        "metadata": {"tenant_id": tenant.id, "kind": "credits"},
    }
    receipt = receive(billing, event("checkout.session.completed", checkout))
    runtime.billing_transport = stripe_transport(
        lambda req: httpx.Response(503, json={"secret": "should_not_store"})
    )
    result = await billing.process_receipt(receipt["receipt_id"])
    assert result["status"] == "pending" and result["retryable"]
    with runtime.session_factory() as db, db.begin():
        row = db.get(WebhookReceipt, receipt["receipt_id"])
        assert row.error == "billing_unavailable"
        row.created_at = utcnow() - timedelta(seconds=runtime.settings.webhook_max_age_seconds + 1)
    result = await billing.process_receipt(receipt["receipt_id"])
    assert result["status"] == "failed" and not result["retryable"]


@pytest.mark.asyncio
async def test_renewal_resets_usage_only_for_newer_paid_service_period(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    now = int(time.time())
    first = invoice(tenant)
    await process(billing, event("invoice.paid", first, created=now))
    with runtime.session_factory() as db, db.begin():
        current = db.get(Tenant, tenant.id)
        current.publication_count, current.x_count, current.ai_cost_micros = 30, 2, 500
    late = invoice(tenant, id="in_old")
    late["lines"]["data"][0]["period"] = {"start": now - 40 * 86400, "end": now - 10 * 86400}
    await process(billing, event("invoice.paid", late, created=now - 40 * 86400))
    assert snapshot(runtime, tenant.id).publication_count == 30
    newer = deepcopy(first)
    newer["id"] = "in_next"
    newer["lines"]["data"][0]["period"] = {"start": now + 30 * 86400, "end": now + 60 * 86400}
    await process(billing, event("invoice.paid", newer, created=now + 30 * 86400))
    current = snapshot(runtime, tenant.id)
    assert current.publication_count == current.x_count == current.ai_cost_micros == 0


@pytest.mark.asyncio
async def test_missing_key_or_mode_mismatch_fails_closed(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    runtime.settings.stripe_secret_key = ""
    with pytest.raises(DomainError) as exc:
        await billing.checkout(tenant, "credits", "never_charge_key")
    assert exc.value.code == "billing_not_configured"
    runtime.settings.stripe_secret_key = "sk_live_real_looking_but_fake"
    with pytest.raises(DomainError) as exc:
        await billing.portal(tenant)
    assert exc.value.code == "billing_mode_mismatch"


@pytest.mark.asyncio
async def test_full_current_subscription_refund_revokes_access_and_replay_cannot_restore(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    paid = invoice(tenant)
    await process(billing, event("invoice.paid", paid))
    refunded = charge(
        tenant, total=2900, id="ch_invoice", amount=2900, payment_intent="pi_invoice", invoice="in_one"
    )
    result = await process(billing, event("charge.refunded", refunded))
    assert result["credits_reversed"] == 600
    assert snapshot(runtime, tenant.id).plan == "trial"
    await process(billing, event("invoice.payment_succeeded", paid))
    await process(
        billing, event("customer.subscription.updated", subscription(tenant), created=int(time.time()) + 10)
    )
    assert snapshot(runtime, tenant.id).plan == "trial"
    assert snapshot(runtime, tenant.id).credits == 25


@pytest.mark.asyncio
@pytest.mark.parametrize("paid_first", [True, False])
async def test_unpaid_subscription_recovery_is_order_independent_without_duplicate_grant(
    billing_setup, paid_first
):
    runtime, billing, tenant, _ = billing_setup
    stamp = int(time.time())
    await process(
        billing, event("customer.subscription.created", subscription(tenant, status="unpaid"), created=stamp)
    )
    events = [
        event("invoice.paid", invoice(tenant), created=stamp + 1),
        event("customer.subscription.updated", subscription(tenant), created=stamp + 2),
    ]
    if not paid_first:
        events.reverse()
    for value in events:
        assert (await process(billing, value))["status"] == "processed"
    current = snapshot(runtime, tenant.id)
    assert current.plan == "business" and current.stripe_status == "active" and current.credits == 625
    assert aware(current.period_end) > utcnow()
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(UsageEntry)) == 1


@pytest.mark.asyncio
async def test_resuming_already_paid_period_preserves_consumed_allowance(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    stamp = int(time.time())
    await process(billing, event("invoice.paid", invoice(tenant), created=stamp))
    with runtime.session_factory() as db, db.begin():
        row = db.get(Tenant, tenant.id)
        row.publication_count, row.x_count, row.ai_cost_micros = 12, 2, 300
    await process(
        billing,
        event("customer.subscription.paused", subscription(tenant, status="paused"), created=stamp + 1),
    )
    await process(billing, event("customer.subscription.resumed", subscription(tenant), created=stamp + 2))
    current = snapshot(runtime, tenant.id)
    assert current.plan == "business" and current.credits == 625
    assert current.publication_count == 12 and current.x_count == 2 and current.ai_cost_micros == 300


@pytest.mark.asyncio
async def test_refund_list_counts_only_successful_refunds(billing_setup):
    runtime, billing, tenant, _ = billing_setup
    await process(billing, event("payment_intent.succeeded", intent(tenant)))
    calls = []

    def stripe(req):
        calls.append(req)
        assert req.url.path == "/v1/refunds" and req.url.params["charge"] == "ch_credits"
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "re_paid", "status": "succeeded", "amount": 500},
                    {"id": "re_pending", "status": "pending", "amount": 500},
                ],
                "has_more": False,
            },
        )

    runtime.billing_transport = stripe_transport(stripe)
    result = await process(billing, event("charge.refunded", charge(tenant, refunds=None)))
    assert result["refunded_cents"] == 500 and result["credits_reversed"] == 50 and len(calls) == 1


@pytest.mark.asyncio
async def test_canonical_subscription_cannot_change_tenants(billing_setup):
    runtime, billing, tenant, other = billing_setup
    stamp = int(time.time())
    await process(billing, event("customer.subscription.created", subscription(tenant), created=stamp))
    runtime.billing_transport = stripe_transport(lambda req: httpx.Response(200, json=subscription(other)))
    result = await process(
        billing, event("customer.subscription.updated", subscription(tenant), created=stamp)
    )
    assert result["status"] == "failed" and result["error"] == "payment_evidence_conflict"
    assert snapshot(runtime, other.id).stripe_subscription is None


@pytest.mark.parametrize("same_event", [True, False])
def test_postgres_concurrent_receipts_grant_invoice_exactly_once(billing_setup, same_event):
    runtime, _, tenant, _ = billing_setup
    if runtime.engine.dialect.name != "postgresql":
        pytest.skip("Row-lock concurrency is verified by the PostgreSQL integration run")
    barrier = Barrier(8)

    def deliver(index):
        billing = Billing(runtime)
        value = event(
            "invoice.paid", invoice(tenant), event_id="evt_concurrent" if same_event else f"evt_{index}"
        )
        barrier.wait(timeout=10)
        receipt = receive(billing, value)
        return asyncio.run(billing.process_receipt(receipt["receipt_id"]))

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(deliver, range(8)))
    assert all(row["status"] == "processed" for row in results)
    assert snapshot(runtime, tenant.id).credits == 625
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Payment)) == 1
        assert db.scalar(select(func.count()).select_from(UsageEntry)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["amount", "currency", "yearly", "inactive", "metered", "identifier", "addon_recurring"]
)
async def test_price_must_match_advertised_offer_before_any_mutation(billing_setup, case):
    runtime, billing, tenant, _ = billing_setup
    obj = price_object()
    kind = "subscription"
    if case == "amount":
        obj["unit_amount"] = 9900
    elif case == "currency":
        obj["currency"] = "eur"
    elif case == "yearly":
        obj["recurring"]["interval"] = "year"
    elif case == "inactive":
        obj["active"] = False
    elif case == "metered":
        obj["recurring"]["usage_type"] = "metered"
    elif case == "identifier":
        obj["id"] = "price_other"
    else:
        kind, obj["id"] = "credits", "price_credits"
    seen = []

    def stripe(request):
        seen.append(request)
        return httpx.Response(200, json=obj)

    runtime.billing_transport = httpx.MockTransport(stripe)
    with pytest.raises(DomainError) as exc:
        await billing.checkout(tenant, kind, "must_validate_price")
    assert exc.value.code == "billing_price_mismatch"
    assert len(seen) == 1 and seen[0].method == "GET"
    assert snapshot(runtime, tenant.id).credits == 25


@pytest.mark.asyncio
@pytest.mark.parametrize("has_customer", [True, False])
async def test_same_tenant_concurrent_checkout_has_no_database_locks_during_http(billing_setup, has_customer):
    runtime, billing, tenant, _ = billing_setup
    if not has_customer:
        with runtime.session_factory() as db, db.begin():
            db.get(Tenant, tenant.id).stripe_customer = None

    # A regression would block the ASGI event loop in a synchronous row lock.
    # A short DB timeout makes that failure deterministic instead of hanging
    # the test runner; an asyncio timeout alone cannot interrupt a sync lock.
    @sql_event.listens_for(runtime.engine, "connect")
    def bounded_lock(dbapi_connection, _):
        cursor = dbapi_connection.cursor()
        try:
            if runtime.engine.dialect.name == "postgresql":
                cursor.execute("SET statement_timeout = 1500")
                dbapi_connection.commit()
            else:
                cursor.execute("PRAGMA busy_timeout=1500")
        finally:
            cursor.close()

    runtime.engine.dispose()
    seen = []

    async def stripe(request):
        seen.append(request)
        await asyncio.sleep(0.02)
        if request.url.path == "/v1/customers":
            return httpx.Response(200, json={"id": "cus_created", "livemode": False})
        return httpx.Response(
            200,
            json={
                "id": "cs_test_parallel",
                "livemode": False,
                "customer": "cus_one" if has_customer else "cus_created",
                "url": "https://checkout.stripe.com/test_parallel",
            },
        )

    runtime.billing_transport = stripe_transport(stripe)
    first, second = await asyncio.wait_for(
        asyncio.gather(
            billing.checkout(tenant, "subscription", "parallel_checkout_key"),
            Billing(runtime).checkout(tenant, "subscription", "parallel_checkout_key"),
        ),
        timeout=5,
    )
    assert first == second and first["amount_cents"] == 2900 and first["billing_interval"] == "month"
    requests = [request for request in seen if request.url.path == "/v1/checkout/sessions"]
    assert (
        len(requests) == 2
        and requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
    )
    with runtime.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(CommandReceipt)) == 1
        assert db.get(Tenant, tenant.id).stripe_customer == ("cus_one" if has_customer else "cus_created")
