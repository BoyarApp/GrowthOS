# Hosted billing and payment evidence

Growth OS creates hosted Stripe Checkout and customer portal sessions. It never
collects card numbers. A checkout URL, browser redirect, or customer-reported
conversion is not a verified payment. Only a correctly signed Stripe event and
its server-side customer mapping can change payment records or credits.

The operator revenue report uses the signed provider event timestamp for its
30-day window. It reports overall cash and subscription cash separately; only
net subscription cash counts toward the self-growth challenge. Current MRR
requires a matching live, unrefunded subscription payment for the active service
period. Test subscriptions cannot increase those figures. Refund totals use the
latest known state of the selected payments, including subsequently received
refunds, rather than claiming an immutable historical accounting snapshot.

## Configuration

Set these server-side environment variables, using separate staging and
production databases and Stripe modes:

```dotenv
GROWTHOS_STRIPE_SECRET_KEY=sk_test_REPLACE
GROWTHOS_STRIPE_WEBHOOK_SECRET=whsec_REPLACE
GROWTHOS_STRIPE_PRICE_ID=price_REPLACE_WITH_MONTHLY_SUBSCRIPTION
GROWTHOS_STRIPE_CREDIT_PRICE_ID=price_REPLACE_WITH_ONE_TIME_CREDIT_PACK
GROWTHOS_STRIPE_LIVE_MODE=false
GROWTHOS_PUBLIC_BASE_URL=https://growth.example.com
```

The business offer is configured as a recurring $29 monthly Stripe price. The
credit pack is a separate one-time price chosen by the operator. The runtime
defaults grant 600 credits per paid billing cycle and 100 credits per paid pack;
the corresponding settings must match the published offer. Billing price IDs
come exclusively from server configuration, never REST/MCP request bodies.
The Checkout metadata includes the workspace, purchase kind, and configured
price. Add-on metadata is also copied to the PaymentIntent; subscription
metadata is copied to the Subscription.

Before creating checkout, the service retrieves that Price from Stripe and
verifies its mode, active status, USD currency, fixed positive amount, and
billing type. Subscription prices must match the configured subscription amount
and recur monthly with one licensed unit; annual, metered, inactive, or
incorrect-amount prices fail closed. Credit packs must be one-time prices. The
checkout response includes the verified amount and billing interval. Local
customer and command records commit after the network calls; no database row
lock is held while waiting for Stripe.

Configure the Stripe customer portal in the same account and mode. Customers
use the portal to manage payment details and subscription cancellation.
Growth OS creates each portal session for its persisted Stripe customer. It
does not accept a caller-supplied customer selector.

Requests use `Stripe-Version: 2024-06-20` to keep response schemas stable. Set
the webhook endpoint to that API version where available. The handler also
understands newer invoice `parent.subscription_details` and `pricing` fields,
and retrieves a canonical invoice with the pinned version when the event omits
the payment identifiers needed to reconcile refunds.

## Webhook destination

Register `POST https://YOUR_HOST/webhooks/stripe` with these snapshot events:

- `invoice.paid` and `invoice.payment_succeeded`.
- `invoice.payment_failed`.
- `payment_intent.succeeded`.
- `checkout.session.completed` and `checkout.session.async_payment_succeeded`.
- `customer.subscription.created`, `customer.subscription.updated`,
  `customer.subscription.deleted`, `customer.subscription.paused`, and
  `customer.subscription.resumed`.
- `charge.refunded`, `refund.created`, and `refund.updated`.
  The legacy `charge.refund.updated` name is also handled.

The endpoint verifies a `v1` HMAC-SHA256 over the original request bytes and
signature timestamp. It permits multiple `v1` values during secret rotation,
rejects expired or excessively future timestamps with a five-minute tolerance,
and requires the event's live/test mode to match configuration. Parsing occurs
after signature verification. Raw request bodies must reach this route without
reformatting by a proxy or middleware.

Intake commits a durable `WebhookReceipt` before acknowledging delivery. The
worker processes the receipt separately, including while ordinary workspace
execution is paused. Event ID deduplication, canonical payment IDs, ledger
uniqueness, and PostgreSQL row locks protect against duplicate events and
simultaneous workers. Duplicate delivery still undergoes signature verification.

## Entitlements and records

| Evidence | Result |
| --- | --- |
| Hosted checkout created or browser returns | No payment record or credit grant |
| Active subscription event without a paid invoice | Subscription status recorded; no paid publishing entitlement |
| Paid invoice for the configured recurring price, with a creation/cycle billing reason | One invoice payment record and one monthly credit grant |
| Proration or adjustment invoice for that price | Payment evidence recorded; no additional monthly credit grant |
| Invoice manually marked paid out of band | Ignored as unsupported payment proof |
| Successful add-on PaymentIntent with matching customer and server metadata | One payment record and one configured credit-pack grant |
| Checkout completion plus the same add-on's PaymentIntent event | The same canonical PaymentIntent is credited once |
| Payment event for an unmapped customer | Ignored; metadata alone cannot bind a customer |
| Payment metadata names a different workspace from its customer mapping | Rejected without credits |

A newer paid invoice's service period resets the publishing and AI usage
counters. A delayed older invoice cannot reset the current period's counters.
Subscription events are ordered by their provider creation time. Events with
the same second-resolution timestamp require a canonical subscription read;
random event IDs are not treated as a sequence.

When a paid invoice arrives before recovery from an unpaid or paused
subscription, its credits are recorded once. A later active event can restore
access only from an existing, matching, unrefunded paid period. Resuming the
same period preserves already-consumed allowances; a bare active event does
not manufacture payment evidence.

Scheduling cancellation at period end keeps already-paid access until that
period ends. A Stripe deletion/canceled event revokes it immediately; Stripe
normally emits that event at the end of a scheduled cancellation. An older
event or late invoice notification cannot reactivate the same canceled
subscription. New work independently checks the paid period before publishing.

## Refunds

Refund processing matches the original payment using its customer and recorded
charge, PaymentIntent, or invoice identifiers. When a refund arrives before its
payment event, its receipt remains pending for later reconciliation. Successful
refunds are summed; pending, failed, or canceled refunds do not reduce the
verified net amount. A late partial-refund event cannot undo a newer full
refund.

Credits reverse in proportion to the cumulative successfully refunded amount,
using integer arithmetic. Repeated events reverse nothing twice. A full refund
of the currently paid subscription period also revokes its business publishing
entitlement. Refunding a charge does not itself cancel the recurring Stripe
subscription; a future paid renewal may restore access.

If refunded credits were already consumed, the balance deliberately becomes
negative. New work's atomic reservation rejects insufficient balances until
the debt is repaid. This behavior is recorded explicitly in the credit ledger;
silently clamping the balance to zero would allow consumption followed by a
refund to evade payment.

## Recovery and proof boundaries

Provider lookup failures preserve pending receipts and a short, redacted error
code. The scheduler backs off retries. Receipts that cannot reconcile within
the configured webhook age window become failed for operator investigation;
they do not silently grant credits. Correct the configuration or event mapping,
inspect the Stripe event and matching local payment, then explicitly restore
the failed receipt to pending through controlled operator database access.
Restarting a worker or receiving an already-processed event does not duplicate
its payment or grant.

Payment rows retain their actual currency and a `live` boolean. Revenue reports
separate test payments and sum USD evidence only; amounts are not currency
conversions. Refunds are reported separately so net receipts can be computed.
Contract tests and Stripe test-mode payments demonstrate integration behavior;
they are never proof of actual revenue, paid conversion rates, or the proposed
30-day commercial target.

Automated tests cover forged/raw-body signatures, event replay, canonical
customer isolation, both invoice schemas, subscription ordering, duplicate
Checkout/PaymentIntent fulfillment, refund ordering and debt, expired retries,
and concurrent PostgreSQL processing. The optional local integration runner is:

```bash
.venv/bin/python scripts/verify_postgres.py tests/test_billing.py -q
```

The release operator must separately complete a Stripe test checkout, verify
its webhook and credit balance, issue a test refund, and then verify one
authorized live payment/refund before describing production billing as live.
No live payment was performed by the repository's automated tests.

## Primary references

- [Create a Checkout Session](https://docs.stripe.com/api/checkout/sessions/create)
- [Customer portal sessions](https://docs.stripe.com/api/customer_portal/sessions)
- [Subscription webhook lifecycle](https://docs.stripe.com/billing/subscriptions/webhooks)
- [Webhook signatures, delivery recovery, and deduplication](https://docs.stripe.com/events/manage-webhook-endpoints)
- [Stripe's official signature verifier](https://github.com/stripe/stripe-node/blob/master/src/Webhooks.ts)
- [Invoice fields and service periods](https://docs.stripe.com/api/invoices/object?api-version=2024-10-28.acacia)
- [Charge and refund evidence](https://docs.stripe.com/api/charges/object)
