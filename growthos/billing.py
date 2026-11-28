"""Stripe hosted billing with a signed, durable, idempotent event inbox.

Money is recorded only from verified paid objects. Test payments are explicitly
labelled; a Checkout redirect never proves a payment. Credits and their payment
evidence commit in the same database transaction. No network mutation is retried
automatically; callers can repeat a checkout with its original idempotency key.
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
import time
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import object_session

from growthos.accounting import grant
from growthos.db import aware, utcnow
from growthos.errors import DomainError
from growthos.models import AuditLog, CommandReceipt, Payment, Tenant, WebhookReceipt


# Pin request schemas; webhook endpoints can use either this version or the
# newer parent/pricing invoice schema, both parsed below.
STRIPE_API_VERSION = "2024-06-20"
SIGNATURE_TOLERANCE_SECONDS = 300
_ID = re.compile(r"^[a-z][a-z0-9]*_[A-Za-z0-9_]{1,170}$")
_SUBSCRIPTION_EVENTS = {
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "customer.subscription.paused",
    "customer.subscription.resumed",
}
_INVOICE_EVENTS = {"invoice.paid", "invoice.payment_succeeded"}
_REFUND_EVENTS = {"charge.refunded", "refund.created", "refund.updated", "charge.refund.updated"}
_CHECKOUT_EVENTS = {"checkout.session.completed", "checkout.session.async_payment_succeeded"}
_HANDLED_EVENTS = (
    _SUBSCRIPTION_EVENTS
    | _INVOICE_EVENTS
    | _REFUND_EVENTS
    | _CHECKOUT_EVENTS
    | {
        "payment_intent.succeeded",
        "invoice.payment_failed",
    }
)
_TERMINAL_RECEIPTS = {"processed", "ignored", "failed"}


def _identifier(value):
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def _metadata(value):
    value = value.get("metadata", {}) if isinstance(value, dict) else {}
    return value if isinstance(value, dict) else {}


def _timestamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _nonnegative(value):
    return value if type(value) is int and value >= 0 else None


def _price(line):
    return _identifier(line.get("price")) or _identifier(
        (line.get("pricing") or {}).get("price_details", {}).get("price")
    )


def _subscription(invoice):
    return _identifier(invoice.get("subscription")) or _identifier(
        (invoice.get("parent") or {}).get("subscription_details", {}).get("subscription")
    )


def _invoice_metadata(invoice):
    details = (invoice.get("parent") or {}).get("subscription_details") or invoice.get(
        "subscription_details", {}
    )
    return _metadata(details) or _metadata(invoice)


def _subscription_period(obj):
    start, end = _timestamp(obj.get("current_period_start")), _timestamp(obj.get("current_period_end"))
    items = (obj.get("items") or {}).get("data", [])
    for item in items:
        start = start or _timestamp(item.get("current_period_start"))
        end = end or _timestamp(item.get("current_period_end"))
    return start, end


class Billing:
    def __init__(self, runtime):
        self.runtime = runtime
        self.settings = runtime.settings

    def _api_configured(self):
        key = self.settings.stripe_secret_key
        if not key:
            raise DomainError("billing_not_configured", "Billing is not configured on this server", 503)
        mode = "live" if self.settings.stripe_live_mode else "test"
        if not key.startswith((f"sk_{mode}_", f"rk_{mode}_")):
            raise DomainError("billing_mode_mismatch", "Stripe key and configured billing mode differ", 503)
        base = urlsplit(self.settings.stripe_base_url)
        if (
            base.scheme != "https"
            or not base.hostname
            or base.username
            or base.password
            or base.query
            or base.fragment
        ):
            raise DomainError("billing_not_configured", "Stripe API URL must be an HTTPS endpoint", 503)

    async def _api(self, method, path, *, data=None, params=None, idempotency_key=None):
        self._api_configured()
        headers = {
            "Authorization": f"Bearer {self.settings.stripe_secret_key}",
            "Stripe-Version": STRIPE_API_VERSION,
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            async with httpx.AsyncClient(
                transport=self.runtime.billing_transport,
                timeout=20.0,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.request(
                    method,
                    self.settings.stripe_base_url.rstrip("/") + path,
                    headers=headers,
                    data=data,
                    params=params,
                )
        except httpx.RequestError:
            raise DomainError(
                "billing_unavailable", "Stripe could not be reached; retry with the same key", 503
            ) from None
        if not 200 <= response.status_code < 300:
            # Provider response bodies can contain customer data and credentials.
            raise DomainError(
                "billing_unavailable"
                if response.status_code >= 500 or response.status_code == 429
                else "billing_rejected",
                "Stripe did not accept the billing request",
                503,
                {"upstream_status": response.status_code},
            )
        if len(response.content) > 2_000_000:
            raise DomainError("billing_invalid_response", "Stripe response exceeded the size limit", 502)
        try:
            result = response.json()
        except (ValueError, UnicodeDecodeError):
            raise DomainError(
                "billing_invalid_response", "Stripe returned an invalid response", 502
            ) from None
        if not isinstance(result, dict):
            raise DomainError("billing_invalid_response", "Stripe returned an invalid response", 502)
        if "livemode" in result and result["livemode"] is not self.settings.stripe_live_mode:
            raise DomainError(
                "billing_mode_mismatch", "Stripe response is from a different billing mode", 502
            )
        return result

    @contextmanager
    def _tenant_transaction(self, tenant):
        # Service already has a transaction. Reuse it to avoid a second writer
        # and keep its command receipt atomic with the customer mapping.
        attached = object_session(tenant)
        if attached is not None:
            current = attached.scalar(select(Tenant).where(Tenant.id == tenant.id))
            if current is None or current.status == "deleted":
                raise DomainError("not_found", "Workspace was not found", 404)
            yield attached, current
        else:
            with self.runtime.session_factory() as db, db.begin():
                current = db.scalar(select(Tenant).where(Tenant.id == tenant.id))
                if current is None or current.status == "deleted":
                    raise DomainError("not_found", "Workspace was not found", 404)
                yield db, current

    @staticmethod
    def _hosted_url(obj):
        value = obj.get("url")
        parsed = urlsplit(value) if isinstance(value, str) else None
        if (
            not parsed
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise DomainError("billing_invalid_response", "Stripe did not return a hosted billing URL", 502)
        return value

    @staticmethod
    def _key(*values):
        return "growthos-" + hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()

    async def _validate_price(self, kind, price_id):
        price = await self._api("GET", "/prices/" + price_id)
        amount = price.get("unit_amount")
        common = (
            _identifier(price) == price_id
            and price.get("active") is True
            and price.get("livemode") is self.settings.stripe_live_mode
            and price.get("currency") == "usd"
            and price.get("billing_scheme") == "per_unit"
            and type(amount) is int
            and amount > 0
            and not price.get("custom_unit_amount")
        )
        if kind == "subscription":
            recurring = price.get("recurring") or {}
            matches = (
                price.get("type") == "recurring"
                and recurring.get("interval") == "month"
                and recurring.get("interval_count") == 1
                and recurring.get("usage_type") == "licensed"
                and amount == self.settings.subscription_price_cents
            )
        else:
            matches = price.get("type") == "one_time" and not price.get("recurring")
        if not common or not matches:
            raise DomainError(
                "billing_price_mismatch", "Configured Stripe price does not match this offer", 503
            )
        return amount

    async def checkout(self, tenant, kind, idempotency_key):
        if kind not in {"subscription", "credits"}:
            raise DomainError("invalid_billing_kind", "Choose subscription or credits", 422)
        if not isinstance(idempotency_key, str) or not 8 <= len(idempotency_key) <= 180:
            raise DomainError(
                "invalid_idempotency_key", "A billing idempotency key of 8 to 180 characters is required", 422
            )
        self._api_configured()
        price = (
            self.settings.stripe_price_id if kind == "subscription" else self.settings.stripe_credit_price_id
        )
        if not _identifier(price) or not price.startswith("price_"):
            raise DomainError("billing_not_configured", "The selected billing price is not configured", 503)
        with self._tenant_transaction(tenant) as (db, current):
            digest = self._key(
                kind,
                price,
                self.settings.stripe_live_mode,
                self.settings.subscription_price_cents if kind == "subscription" else None,
            ).removeprefix("growthos-")
            previous = db.scalar(
                select(CommandReceipt).where(
                    CommandReceipt.tenant_id == current.id,
                    CommandReceipt.operation == "billing_checkout",
                    CommandReceipt.idempotency_key == idempotency_key,
                )
            )
            if previous:
                if previous.digest != digest:
                    raise DomainError(
                        "idempotency_conflict", "This key was already used for another billing request", 409
                    )
                return previous.result
            if (
                kind == "subscription"
                and current.stripe_subscription
                and current.stripe_status
                not in {
                    "none",
                    "canceled",
                    "incomplete_expired",
                }
            ):
                raise DomainError(
                    "subscription_exists", "Manage your current subscription in the billing portal", 409
                )
            # No row locks or ORM writes span these network awaits. A second
            # synchronous SELECT FOR UPDATE in the same ASGI event loop would
            # block the loop needed to finish the first request's HTTP call.
            amount = await self._validate_price(kind, price)
            customer_id = current.stripe_customer
            if not customer_id:
                customer = await self._api(
                    "POST",
                    "/customers",
                    data={
                        "name": current.name,
                        "metadata[tenant_id]": current.id,
                    },
                    idempotency_key=self._key("customer", current.id, self.settings.stripe_live_mode),
                )
                customer_id = _identifier(customer)
                if not customer_id or not customer_id.startswith("cus_"):
                    raise DomainError(
                        "billing_invalid_response", "Stripe did not return a customer identifier", 502
                    )
            metadata = {"tenant_id": current.id, "kind": kind, "price_id": price}
            base = self.settings.public_base_url.rstrip("/")
            data = {
                "customer": customer_id,
                "mode": "subscription" if kind == "subscription" else "payment",
                "line_items[0][price]": price,
                "line_items[0][quantity]": "1",
                "client_reference_id": current.id,
                "success_url": base + "/billing/return?checkout=success&session_id={CHECKOUT_SESSION_ID}",
                "cancel_url": base + "/billing/return?checkout=cancelled",
            }
            for name, value in metadata.items():
                data[f"metadata[{name}]"] = value
                target = "subscription_data" if kind == "subscription" else "payment_intent_data"
                data[f"{target}[metadata][{name}]"] = value
            result = await self._api(
                "POST",
                "/checkout/sessions",
                data=data,
                idempotency_key=self._key("checkout", current.id, kind, idempotency_key),
            )
            session_id = _identifier(result)
            if not session_id or not session_id.startswith("cs_"):
                raise DomainError(
                    "billing_invalid_response", "Stripe did not return a checkout identifier", 502
                )
            if result.get("customer") and _identifier(result["customer"]) != customer_id:
                raise DomainError(
                    "billing_customer_mismatch", "Stripe returned an unexpected billing customer", 502
                )
            response = {
                "id": session_id,
                "url": self._hosted_url(result),
                "kind": kind,
                "mode": "live" if self.settings.stripe_live_mode else "test",
                "expires_at": result.get("expires_at"),
                "payment_verified": False,
                "amount_cents": amount,
                "currency": "usd",
                "billing_interval": "month" if kind == "subscription" else None,
            }
            # All HTTP calls have finished. Lock only this short commit phase
            # to reconcile concurrent customer/session creation safely.
            db.refresh(current, with_for_update=True)
            if current.status == "deleted":
                raise DomainError("not_found", "Workspace was deleted during checkout", 404)
            if current.stripe_customer and current.stripe_customer != customer_id:
                raise DomainError(
                    "billing_customer_mismatch", "Workspace customer mapping changed during checkout", 409
                )
            current.stripe_customer = customer_id
            previous = db.scalar(
                select(CommandReceipt).where(
                    CommandReceipt.tenant_id == current.id,
                    CommandReceipt.operation == "billing_checkout",
                    CommandReceipt.idempotency_key == idempotency_key,
                )
            )
            if previous:
                if previous.digest != digest:
                    raise DomainError(
                        "idempotency_conflict", "This key was already used for another billing request", 409
                    )
                return previous.result
            db.add(
                CommandReceipt(
                    tenant_id=current.id,
                    operation="billing_checkout",
                    idempotency_key=idempotency_key,
                    digest=digest,
                    result=response,
                )
            )
            return response

    async def portal(self, tenant):
        self._api_configured()
        with self._tenant_transaction(tenant) as (_, current):
            if not current.stripe_customer:
                raise DomainError(
                    "billing_customer_missing", "Start checkout before opening the billing portal", 409
                )
            result = await self._api(
                "POST",
                "/billing_portal/sessions",
                data={
                    "customer": current.stripe_customer,
                    "return_url": self.settings.public_base_url.rstrip("/") + "/billing/return",
                },
            )
            return {
                "url": self._hosted_url(result),
                "mode": "live" if self.settings.stripe_live_mode else "test",
            }

    def receive_webhook(self, raw: bytes, signature: str):
        secret = self.settings.stripe_webhook_secret
        if not secret:
            raise DomainError("billing_not_configured", "Stripe webhooks are not configured", 503)
        if not isinstance(raw, bytes) or len(raw) > self.settings.request_max_bytes:
            raise DomainError("invalid_webhook", "Webhook body is invalid or too large", 413)
        if not isinstance(signature, str) or len(signature) > 8192:
            raise DomainError("invalid_webhook_signature", "Webhook signature is invalid", 400)
        parts = [part.strip().split("=", 1) for part in signature.split(",")]
        stamps = [value for pair in parts if len(pair) == 2 for name, value in [pair] if name == "t"]
        signatures = [value for pair in parts if len(pair) == 2 for name, value in [pair] if name == "v1"]
        try:
            stamp = int(stamps[0]) if len(stamps) == 1 else 0
        except ValueError:
            stamp = 0
        signed = str(stamp).encode() + b"." + raw
        expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        matched = any(len(value) == 64 and hmac.compare_digest(expected, value) for value in signatures)
        if not matched or abs(time.time() - stamp) > SIGNATURE_TOLERANCE_SECONDS:
            raise DomainError("invalid_webhook_signature", "Webhook signature is invalid or expired", 400)
        try:
            event = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            raise DomainError("invalid_webhook", "Webhook payload is not valid JSON", 400) from None
        if (
            not isinstance(event, dict)
            or not _identifier(event.get("id"))
            or not isinstance(event.get("type"), str)
        ):
            raise DomainError("invalid_webhook", "Webhook event is invalid", 400)
        if type(event.get("created")) is not int or not _timestamp(event["created"]):
            raise DomainError("invalid_webhook", "Webhook event timestamp is invalid", 400)
        if not isinstance(event.get("data"), dict) or not isinstance(event["data"].get("object"), dict):
            raise DomainError("invalid_webhook", "Webhook event object is missing", 400)
        if event.get("livemode") is not self.settings.stripe_live_mode:
            raise DomainError("billing_mode_mismatch", "Webhook belongs to a different billing mode", 400)
        receipt_id = hashlib.sha256(("stripe:" + event["id"]).encode()).hexdigest()
        try:
            with self.runtime.session_factory() as db, db.begin():
                previous = db.get(WebhookReceipt, receipt_id)
                if previous:
                    return {"receipt_id": previous.id, "status": previous.status, "duplicate": True}
                db.add(WebhookReceipt(id=receipt_id, provider="stripe", payload=event))
            return {"receipt_id": receipt_id, "status": "pending", "duplicate": False}
        except IntegrityError:
            # Another delivery committed the same event concurrently.
            with self.runtime.session_factory() as db:
                previous = db.get(WebhookReceipt, receipt_id)
                if previous:
                    return {"receipt_id": previous.id, "status": previous.status, "duplicate": True}
            raise

    async def process_receipt(self, receipt_id):
        with self.runtime.session_factory() as db:
            receipt = db.get(WebhookReceipt, receipt_id)
            if receipt is None or receipt.provider != "stripe":
                raise DomainError("not_found", "Stripe receipt was not found", 404)
            if receipt.status in _TERMINAL_RECEIPTS:
                return {"receipt_id": receipt.id, "status": receipt.status, "duplicate": True}
            event = receipt.payload
        try:
            prepared = await self._prepare(event)
            with self.runtime.session_factory() as db, db.begin():
                receipt = db.scalar(
                    select(WebhookReceipt).where(WebhookReceipt.id == receipt_id).with_for_update()
                )
                if receipt.status in _TERMINAL_RECEIPTS:
                    return {"receipt_id": receipt.id, "status": receipt.status, "duplicate": True}
                result = self._apply(db, event, prepared)
                receipt.status = result.get("status", "processed")
                receipt.error = result.get("error")
                if receipt.status in _TERMINAL_RECEIPTS:
                    receipt.processed_at = utcnow()
                return {"receipt_id": receipt.id, **result}
        except DomainError as exc:
            retryable = exc.status >= 500 or exc.code in {
                "payment_not_reconciled",
                "subscription_order_pending",
            }
            with self.runtime.session_factory() as db, db.begin():
                receipt = db.scalar(
                    select(WebhookReceipt).where(WebhookReceipt.id == receipt_id).with_for_update()
                )
                if receipt.status not in _TERMINAL_RECEIPTS:
                    age = (utcnow() - aware(receipt.created_at)).total_seconds()
                    receipt.status = (
                        "pending" if retryable and age < self.settings.webhook_max_age_seconds else "failed"
                    )
                    receipt.error = exc.code[:100]
                    if receipt.status == "failed":
                        receipt.processed_at = utcnow()
                return {
                    "receipt_id": receipt.id,
                    "status": receipt.status,
                    "error": receipt.error,
                    "retryable": receipt.status == "pending",
                }

    async def _prepare(self, event):
        kind, obj = event["type"], event["data"]["object"]
        prepared = {"object": obj}
        if kind not in _HANDLED_EVENTS:
            return prepared
        if kind in _SUBSCRIPTION_EVENTS:
            with self.runtime.session_factory() as db:
                tenant = db.scalar(
                    select(Tenant).where(Tenant.stripe_customer == _identifier(obj.get("customer")))
                )
                # Events have second-resolution timestamps. Equal timestamps
                # cannot be ordered by random event IDs; fetch current state.
                tie = (
                    tenant
                    and tenant.stripe_event_created == event["created"]
                    and tenant.stripe_event_id != event["id"]
                )
            if tie and _identifier(obj):
                prepared["object"] = await self._api("GET", "/subscriptions/" + obj["id"])
                if _identifier(prepared["object"]) != _identifier(obj) or _identifier(
                    prepared["object"].get("customer")
                ) != _identifier(obj.get("customer")):
                    raise DomainError(
                        "payment_evidence_conflict", "Retrieved subscription differs from its event", 400
                    )
                prepared["canonical"] = True
        elif kind in _INVOICE_EVENTS:
            invoice_id = _identifier(obj)
            if not invoice_id:
                raise DomainError("invalid_paid_invoice", "Invoice identifier is missing", 400)
            # Current Stripe invoice events no longer include the legacy
            # payment_intent field. Retrieve with our pinned schema to retain
            # the payment/charge identifiers needed for later refunds.
            if obj.get("amount_paid", 0) and not _identifier(obj.get("payment_intent")):
                obj = await self._api(
                    "GET", "/invoices/" + invoice_id, params={"expand[]": "payment_intent.latest_charge"}
                )
                if _identifier(obj) != invoice_id or _identifier(obj.get("customer")) != _identifier(
                    event["data"]["object"].get("customer")
                ):
                    raise DomainError(
                        "payment_evidence_conflict", "Retrieved invoice differs from its event", 400
                    )
            if (obj.get("lines") or {}).get("has_more"):
                lines = await self._pages("/invoices/" + invoice_id + "/lines")
                obj = {**obj, "lines": {"data": lines, "has_more": False}}
            prepared["object"] = obj
        elif (
            kind in _CHECKOUT_EVENTS and obj.get("mode") == "payment" and obj.get("payment_status") == "paid"
        ):
            intent = _identifier(obj.get("payment_intent"))
            if intent:
                prepared["intent"] = await self._api("GET", "/payment_intents/" + intent)
                if _identifier(prepared["intent"]) != intent:
                    raise DomainError(
                        "payment_evidence_conflict", "Retrieved payment differs from its checkout", 400
                    )
        elif kind in _REFUND_EVENTS:
            if kind != "charge.refunded" and obj.get("status") != "succeeded":
                return prepared
            charge_id = _identifier(obj) if kind == "charge.refunded" else _identifier(obj.get("charge"))
            if not charge_id or not charge_id.startswith("ch_"):
                raise DomainError("invalid_refund", "Refund charge is missing", 400)
            charge = obj if kind == "charge.refunded" else await self._api("GET", "/charges/" + charge_id)
            if _identifier(charge) != charge_id:
                raise DomainError(
                    "payment_evidence_conflict", "Retrieved charge differs from its refund", 400
                )
            refunds_page = charge.get("refunds") or {}
            if refunds_page.get("has_more") or not isinstance(refunds_page.get("data"), list):
                # Ignore provider-supplied URLs; paginate only the fixed API path.
                refunds = await self._pages("/refunds", {"charge": charge_id})
                charge = {**charge, "refunds": {"data": refunds, "has_more": False}}
            prepared["charge"] = charge
        return prepared

    async def _pages(self, path, params=None):
        results, cursor = [], None
        for _ in range(100):
            query = {**(params or {}), "limit": "100"}
            if cursor:
                query["starting_after"] = cursor
            page = await self._api("GET", path, params=query)
            items = page.get("data", [])
            if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
                raise DomainError("billing_invalid_response", "Invalid billing list", 502)
            results.extend(items)
            if not page.get("has_more"):
                return results
            next_cursor = _identifier(items[-1]) if items else None
            if not next_cursor or next_cursor == cursor:
                raise DomainError("billing_invalid_response", "Invalid billing pagination", 502)
            cursor = next_cursor
        raise DomainError("billing_invalid_response", "Billing pagination exceeded its bound", 502)

    @staticmethod
    def _tenant_for(db, obj, metadata=None):
        customer = _identifier(obj.get("customer"))
        if not customer:
            return None
        tenant = db.scalar(select(Tenant).where(Tenant.stripe_customer == customer).with_for_update())
        if tenant is None or tenant.status == "deleted":
            return None
        stated_tenant = (metadata or _metadata(obj)).get("tenant_id")
        if stated_tenant and stated_tenant != tenant.id:
            raise DomainError("billing_tenant_mismatch", "Billing metadata and customer mapping differ", 400)
        return tenant

    def _apply(self, db, event, prepared):
        kind, obj = event["type"], prepared["object"]
        if event.get("livemode") is not self.settings.stripe_live_mode:
            raise DomainError("billing_mode_mismatch", "Stored event belongs to a different mode", 400)
        if kind not in _HANDLED_EVENTS:
            return {"status": "ignored"}
        if kind in _REFUND_EVENTS:
            charge = prepared.get("charge")
            return self._refund(db, event, charge) if charge else {"status": "ignored"}
        metadata = (
            _invoice_metadata(obj) if kind in _INVOICE_EVENTS | {"invoice.payment_failed"} else _metadata(obj)
        )
        tenant = self._tenant_for(db, obj, metadata)
        if tenant is None:
            return {"status": "ignored", "reason": "unmapped_customer"}
        if kind in _SUBSCRIPTION_EVENTS:
            return self._update_subscription(db, tenant, event, obj, bool(prepared.get("canonical")))
        if kind in _INVOICE_EVENTS:
            return self._invoice_paid(db, tenant, event, obj)
        if kind == "payment_intent.succeeded":
            return self._intent_paid(db, tenant, event, obj)
        if kind in _CHECKOUT_EVENTS:
            return self._checkout_paid(db, tenant, event, obj, prepared.get("intent"))
        # Payment failures do not erase prepaid credits. Only the current
        # subscription can alter this tenant's recurring access.
        if (
            kind == "invoice.payment_failed"
            and _subscription(obj)
            and _subscription(obj) == tenant.stripe_subscription
        ):
            if event["created"] > tenant.stripe_event_created and tenant.stripe_status not in {
                "canceled",
                "incomplete_expired",
                "unpaid",
                "paused",
            }:
                tenant.stripe_status = "past_due"
                tenant.stripe_event_created, tenant.stripe_event_id = event["created"], event["id"]
            return {"status": "processed"}
        return {"status": "ignored"}

    def _update_subscription(self, db, tenant, event, obj, canonical=False):
        subscription = _identifier(obj)
        items = (obj.get("items") or {}).get("data", [])
        if not subscription or not any(_price(line) == self.settings.stripe_price_id for line in items):
            return {"status": "ignored", "reason": "unrecognized_price"}
        if event["created"] < tenant.stripe_event_created:
            return {"status": "ignored", "reason": "older_subscription_event"}
        if (
            event["created"] == tenant.stripe_event_created
            and tenant.stripe_event_id != event["id"]
            and not canonical
        ):
            raise DomainError("subscription_order_pending", "Subscription order needs reconciliation", 409)
        if tenant.stripe_subscription and tenant.stripe_subscription != subscription:
            if tenant.stripe_status not in {"none", "canceled", "incomplete_expired"}:
                return {"status": "ignored", "reason": "different_subscription"}
        status = obj.get("status")
        allowed = {
            "active",
            "trialing",
            "past_due",
            "canceled",
            "unpaid",
            "incomplete",
            "incomplete_expired",
            "paused",
        }
        if status not in allowed:
            raise DomainError("invalid_subscription", "Subscription status is invalid", 400)
        tenant.stripe_subscription, tenant.stripe_status = subscription, status
        tenant.stripe_event_created, tenant.stripe_event_id = event["created"], event["id"]
        tenant.stripe_cancel_at_period_end = bool(obj.get("cancel_at_period_end", False))
        _, end = _subscription_period(obj)
        # Only paid invoices set/extend period_end. An active subscription can
        # be unpaid, and a free trial must not unlock automatic publishing.
        if status in {"canceled", "unpaid", "incomplete_expired", "paused"}:
            tenant.plan = "trial"
            if tenant.period_end:
                tenant.period_end = min(aware(tenant.period_end), utcnow())
        elif status == "active":
            self._restore_paid_period(db, tenant, subscription)
        self._audit(
            db,
            tenant,
            event,
            "billing.subscription",
            {"status": status, "cancel_at_period_end": tenant.stripe_cancel_at_period_end},
        )
        return {
            "status": "processed",
            "subscription_status": status,
            "period_end": end.isoformat() if end else None,
        }

    def _restore_paid_period(self, db, tenant, subscription):
        """Restore only existing paid evidence when recovery events arrive late.

        Stripe may deliver invoice.paid before the subscription resumes from
        unpaid/paused. A bare active event is insufficient, but its matching
        unrefunded paid invoice can restore access without another credit grant.
        """
        candidates = []
        for payment in db.scalars(
            select(Payment).where(
                Payment.provider == "stripe",
                Payment.tenant_id == tenant.id,
                Payment.live.is_(self.settings.stripe_live_mode),
            )
        ):
            evidence = payment.evidence
            if (
                evidence.get("kind") != "subscription"
                or evidence.get("subscription_id") != subscription
                or not evidence.get("credits_granted")
                or payment.amount_cents > 0
                and payment.refunded_cents >= payment.amount_cents
            ):
                continue
            try:
                start = aware(datetime.fromisoformat(evidence.get("service_period_start") or ""))
                end = aware(datetime.fromisoformat(evidence.get("service_period_end") or ""))
            except (TypeError, ValueError):
                continue
            if start < end and end > utcnow():
                candidates.append((end, start))
        if not candidates:
            return
        end, start = max(candidates)
        if not tenant.period_end or start > aware(tenant.period_start):
            tenant.publication_count = tenant.x_count = tenant.ai_cost_micros = 0
        tenant.period_start, tenant.period_end, tenant.plan = start, end, "business"

    def _invoice_paid(self, db, tenant, event, obj):
        invoice = _identifier(obj)
        subscription = _subscription(obj)
        amount = _nonnegative(obj.get("amount_paid"))
        if not invoice or not subscription or amount is None or obj.get("status") != "paid":
            raise DomainError(
                "invalid_paid_invoice", "Invoice is not a verified paid subscription invoice", 400
            )
        if obj.get("paid_out_of_band"):
            return {"status": "ignored", "reason": "out_of_band_payment"}
        lines = (obj.get("lines") or {}).get("data", [])
        relevant = [line for line in lines if _price(line) == self.settings.stripe_price_id]
        if not relevant:
            if (obj.get("lines") or {}).get("has_more"):
                raise DomainError(
                    "billing_invalid_response", "Configured invoice price is outside the received page", 502
                )
            return {"status": "ignored", "reason": "unrecognized_price"}
        # Proration/manual adjustment invoices cannot mint another month of
        # credits. The price is fixed and quantity is one in this product.
        recurring = obj.get("billing_reason") in {"subscription_create", "subscription_cycle"}
        line = relevant[0]
        start, end = (
            _timestamp((line.get("period") or {}).get("start")),
            _timestamp((line.get("period") or {}).get("end")),
        )
        if recurring and (not start or not end or end <= start):
            raise DomainError("invalid_paid_invoice", "Invoice service period is invalid", 400)
        intent = _identifier(obj.get("payment_intent"))
        intent_obj = obj.get("payment_intent") if isinstance(obj.get("payment_intent"), dict) else {}
        charge = _identifier(obj.get("charge")) or _identifier(intent_obj.get("latest_charge"))
        evidence = {
            "event_id": event["id"],
            "kind": "subscription",
            "invoice_id": invoice,
            "subscription_id": subscription,
            "payment_intent_id": intent,
            "charge_id": charge,
            "credits_granted": self.settings.monthly_credits if recurring else 0,
            "price_id": self.settings.stripe_price_id,
            "event_created": event["created"],
            "service_period_start": start.isoformat() if start else None,
            "service_period_end": end.isoformat() if end else None,
        }
        payment, created = self._payment(db, tenant, event, invoice, amount, obj.get("currency"), evidence)
        if created and recurring:
            grant(
                db,
                tenant.id,
                self.settings.monthly_credits,
                "stripe:invoice:" + invoice,
                {"payment_id": payment.id, "mode": "live" if payment.live else "test"},
            )
            db.refresh(tenant, ["credits"])
        can_apply_subscription = not tenant.stripe_subscription or tenant.stripe_subscription == subscription
        if not can_apply_subscription and tenant.stripe_status in {"canceled", "incomplete_expired", "none"}:
            can_apply_subscription = event["created"] > tenant.stripe_event_created
        blocked_same_subscription = tenant.stripe_subscription == subscription and tenant.stripe_status in {
            "canceled",
            "incomplete_expired",
            "paused",
            "unpaid",
        }
        fully_refunded = payment.amount_cents > 0 and payment.refunded_cents == payment.amount_cents
        if (
            recurring
            and can_apply_subscription
            and not blocked_same_subscription
            and not fully_refunded
            and end > utcnow()
        ):
            if event["created"] > tenant.stripe_event_created or tenant.stripe_status == "none":
                tenant.stripe_status = "active"
                tenant.stripe_event_created, tenant.stripe_event_id = event["created"], event["id"]
            if tenant.stripe_status in {"active", "none", "past_due", "incomplete"}:
                old_end = aware(tenant.period_end)
                if old_end is None or end > old_end:
                    tenant.stripe_subscription = subscription
                    tenant.period_start, tenant.period_end = start, end
                    tenant.publication_count = tenant.x_count = tenant.ai_cost_micros = 0
                tenant.plan = "business"
        return {
            "status": "processed",
            "payment_id": payment.id,
            "credits_granted": bool(created and recurring),
            "live": payment.live,
        }

    def _intent_paid(self, db, tenant, event, obj):
        metadata = _metadata(obj)
        if (
            metadata.get("kind") != "credits"
            or metadata.get("price_id") != self.settings.stripe_credit_price_id
        ):
            return {"status": "ignored", "reason": "unrecognized_payment"}
        if metadata.get("tenant_id") != tenant.id:
            raise DomainError(
                "billing_tenant_mismatch", "Credit purchase metadata does not match its customer", 400
            )
        amount, intent = _nonnegative(obj.get("amount_received")), _identifier(obj)
        if obj.get("status") != "succeeded" or amount is None or amount <= 0 or not intent:
            raise DomainError("invalid_paid_intent", "Credit purchase has not settled", 400)
        evidence = {
            "event_id": event["id"],
            "kind": "credits",
            "payment_intent_id": intent,
            "charge_id": _identifier(obj.get("latest_charge")),
            "invoice_id": None,
            "credits_granted": self.settings.addon_credits,
            "price_id": self.settings.stripe_credit_price_id,
            "event_created": event["created"],
        }
        payment, created = self._payment(db, tenant, event, intent, amount, obj.get("currency"), evidence)
        if created:
            grant(
                db,
                tenant.id,
                self.settings.addon_credits,
                "stripe:intent:" + intent,
                {"payment_id": payment.id, "mode": "live" if payment.live else "test"},
            )
            db.refresh(tenant, ["credits"])
        return {
            "status": "processed",
            "payment_id": payment.id,
            "credits_granted": created,
            "live": payment.live,
        }

    def _checkout_paid(self, db, tenant, event, obj, intent):
        metadata = _metadata(obj)
        if metadata.get("tenant_id") != tenant.id:
            raise DomainError("billing_tenant_mismatch", "Checkout metadata does not match its customer", 400)
        if obj.get("mode") == "subscription":
            # Invoice paid is the only subscription credit authority.
            return {"status": "processed", "awaiting_invoice": True}
        if obj.get("payment_status") != "paid" or intent is None:
            return {"status": "processed", "awaiting_payment": True}
        if _identifier(intent.get("customer")) != tenant.stripe_customer:
            raise DomainError(
                "billing_customer_mismatch", "Checkout payment belongs to another customer", 400
            )
        if intent.get("livemode", event["livemode"]) is not event["livemode"]:
            raise DomainError("billing_mode_mismatch", "Checkout payment belongs to another mode", 400)
        return self._intent_paid(db, tenant, event, intent)

    @staticmethod
    def _payment(db, tenant, event, external_id, amount, currency, evidence):
        if (
            not isinstance(currency, str)
            or len(currency) != 3
            or not currency.isascii()
            or not currency.isalpha()
        ):
            raise DomainError("invalid_currency", "Payment currency is invalid", 400)
        prior = db.scalar(
            select(Payment)
            .where(Payment.provider == "stripe", Payment.external_id == external_id)
            .with_for_update()
        )
        if prior:
            if (
                prior.tenant_id != tenant.id
                or prior.live is not event["livemode"]
                or prior.amount_cents != amount
                or prior.currency != currency.lower()
            ):
                raise DomainError(
                    "payment_evidence_conflict", "Payment evidence conflicts with an existing record", 400
                )
            return prior, False
        payment = Payment(
            tenant_id=tenant.id,
            provider="stripe",
            external_id=external_id,
            amount_cents=amount,
            currency=currency.lower(),
            live=event["livemode"],
            evidence=evidence,
        )
        db.add(payment)
        db.flush()
        Billing._audit(
            db,
            tenant,
            event,
            "billing.payment",
            {
                "payment_id": payment.id,
                "amount_cents": amount,
                "currency": currency.lower(),
                "live": event["livemode"],
            },
        )
        return payment, True

    def _refund(self, db, event, charge):
        tenant = self._tenant_for(db, charge)
        if tenant is None:
            return {"status": "ignored", "reason": "unmapped_customer"}
        identifiers = {
            _identifier(charge),
            _identifier(charge.get("payment_intent")),
            _identifier(charge.get("invoice")),
        } - {None}
        # Per-customer rows bound the scan; use JSON-neutral comparisons for
        # SQLite development and PostgreSQL production alike.
        payments = db.scalars(
            select(Payment)
            .where(Payment.tenant_id == tenant.id, Payment.provider == "stripe")
            .with_for_update()
        ).all()
        matches = [
            p
            for p in payments
            if p.external_id in identifiers
            or any(
                p.evidence.get(key) in identifiers for key in ("charge_id", "payment_intent_id", "invoice_id")
            )
        ]
        if not matches:
            raise DomainError("payment_not_reconciled", "Refund is waiting for its paid event", 409)
        if len(matches) != 1:
            raise DomainError("payment_evidence_conflict", "Refund matches more than one payment", 400)
        payment = matches[0]
        if (
            payment.live is not event["livemode"]
            or charge.get("currency", payment.currency) != payment.currency
        ):
            raise DomainError(
                "payment_evidence_conflict", "Refund mode or currency differs from its payment", 400
            )
        total = _nonnegative(charge.get("amount_refunded"))
        refunds = charge.get("refunds") or {}
        if isinstance(refunds.get("data"), list):
            total = sum(
                item.get("amount", 0)
                for item in refunds["data"]
                if item.get("status") == "succeeded" and _nonnegative(item.get("amount")) is not None
            )
        if total is None or total > payment.amount_cents:
            raise DomainError("invalid_refund", "Refund amount exceeds the recorded payment", 400)
        # A late partial-refund event must not undo a newer cumulative refund.
        if total <= payment.refunded_cents:
            return {"status": "processed", "payment_id": payment.id, "duplicate": True}
        credits = payment.evidence.get("credits_granted", 0)
        reversed_before = payment.evidence.get("credits_reversed", 0)
        reversed_total = credits * total // payment.amount_cents if payment.amount_cents else 0
        debit = max(0, reversed_total - reversed_before)
        if debit:
            # A refund after consumption deliberately produces credit debt.
            # Atomic credit reservation rejects further work until repaid;
            # silently clamping to zero would allow refund-and-repurchase abuse.
            grant(
                db,
                tenant.id,
                -debit,
                f"stripe:refund:{payment.external_id}:{total}",
                {
                    "payment_id": payment.id,
                    "refund_cents": total,
                    "reason": "refund",
                    "credit_debt_allowed": True,
                },
            )
            db.refresh(tenant, ["credits"])
        payment.refunded_cents = total
        payment.evidence = {
            **payment.evidence,
            "credits_reversed": reversed_total,
            "last_refund_event": event["id"],
        }
        try:
            refunded_period_end = datetime.fromisoformat(payment.evidence.get("service_period_end") or "")
        except (TypeError, ValueError):
            refunded_period_end = None
        if (
            total == payment.amount_cents
            and payment.evidence.get("kind") == "subscription"
            and payment.evidence.get("subscription_id") == tenant.stripe_subscription
            and tenant.period_end
            and refunded_period_end
            and aware(refunded_period_end) == aware(tenant.period_end)
        ):
            # Refunding a charge does not cancel Stripe's subscription. Revoke
            # this paid period locally; a future paid renewal may restore it.
            tenant.plan = "trial"
        self._audit(
            db,
            tenant,
            event,
            "billing.refund",
            {
                "payment_id": payment.id,
                "refunded_cents": total,
                "credits_reversed": debit,
                "live": payment.live,
            },
        )
        return {
            "status": "processed",
            "payment_id": payment.id,
            "refunded_cents": total,
            "credits_reversed": debit,
            "credit_balance": tenant.credits,
        }

    @staticmethod
    def _audit(db, tenant, event, action, data):
        db.add(
            AuditLog(
                tenant_id=tenant.id,
                actor_id="stripe",
                action=action,
                entity_id=event["id"],
                channel="webhook",
                data=data,
            )
        )
