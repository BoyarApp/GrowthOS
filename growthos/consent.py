"""Double opt-in: public enrollment never proves ownership of an email address."""

import asyncio
from email.message import EmailMessage
import secrets
import smtplib
import ssl
import time

from sqlalchemy import select, update

from growthos.auth import _throttle, digest
from growthos.consent_models import ConsentChallenge
from growthos.db import utcnow
from growthos.errors import DomainError
from growthos.models import Lead, Tenant


CONSENT_WORDING = "I agree to receive marketing emails from this business and can unsubscribe."


def lookup_enrollment(db, token):
    lead = db.scalar(select(Lead).where(Lead.unsubscribe_token == token))
    tenant = db.get(Tenant, lead.tenant_id) if lead else None
    if not lead or not tenant or tenant.status == "deleted":
        raise DomainError("not_found", "Email preference link not found", 404)
    return lead, tenant


def suppress_lead(db, lead, source="unsubscribe"):
    # Lock the recipient before challenges in every mutation. This serializes
    # unsubscribe against confirmation and new enrollment on PostgreSQL.
    db.scalar(select(Lead).where(Lead.id == lead.id).with_for_update())
    lead.consent = "suppressed"
    lead.consent_evidence = {"source": source, "at": utcnow().isoformat()}
    db.execute(
        update(ConsentChallenge)
        .where(ConsentChallenge.lead_id == lead.id, ConsentChallenge.consumed_at.is_(None))
        .values(revoked_at=int(time.time()))
    )


def lookup_confirmation(db, runtime, token):
    if len(token) > 128:
        raise DomainError("not_found", "Confirmation link is invalid or expired", 404)
    row = db.scalar(select(ConsentChallenge).where(ConsentChallenge.token_hash == digest(runtime, token)))
    lead = db.get(Lead, row.lead_id) if row else None
    tenant = db.get(Tenant, row.tenant_id) if row else None
    if (
        not row
        or not lead
        or not tenant
        or tenant.status == "deleted"
        or row.revoked_at is not None
        or row.consumed_at is not None
        or row.expires_at <= int(time.time())
    ):
        raise DomainError("not_found", "Confirmation link is invalid or expired", 404)
    return row, lead, tenant


def confirm_email(runtime, token):
    with runtime.session_factory() as db, db.begin():
        challenge, lead, _ = lookup_confirmation(db, runtime, token)
        db.scalar(select(Lead).where(Lead.id == lead.id).with_for_update())
        now = int(time.time())
        claimed = db.execute(
            update(ConsentChallenge)
            .where(
                ConsentChallenge.id == challenge.id,
                ConsentChallenge.consumed_at.is_(None),
                ConsentChallenge.revoked_at.is_(None),
                ConsentChallenge.expires_at > now,
            )
            .values(consumed_at=now)
        ).rowcount
        if claimed != 1:
            raise DomainError("not_found", "Confirmation link is invalid or expired", 404)
        lead.consent = "confirmed"
        lead.consent_evidence = {
            "source": "email_double_opt_in",
            "challenge_id": challenge.id,
            "at": utcnow().isoformat(),
            "wording": CONSENT_WORDING,
        }
        # Prior enrollment attempts cannot later re-enable mail after an unsubscribe.
        db.execute(
            update(ConsentChallenge)
            .where(
                ConsentChallenge.lead_id == lead.id,
                ConsentChallenge.id != challenge.id,
                ConsentChallenge.consumed_at.is_(None),
            )
            .values(revoked_at=now)
        )


async def request_verification(runtime, lead_id: str) -> dict:
    """Called only by recipient-facing enrollment routes, never imported-list automation.

    No caller receives the raw verification token. Delivery failures leave the lead
    unconfirmed; if SMTP accepted mail before a timeout, the recipient's valid link
    can still complete verification. A retry is a new bounded enrollment attempt.
    """
    with runtime.session_factory() as db:
        lead = db.get(Lead, lead_id)
        tenant = db.get(Tenant, lead.tenant_id) if lead else None
        if not lead or not tenant or tenant.status == "deleted":
            raise DomainError("not_found", "Email enrollment not found", 404)
        address, tenant_id, business_name = lead.email, tenant.id, tenant.name
    _throttle(runtime, "email-confirmation-address", address, 3, 86400)
    _throttle(runtime, "email-confirmation-workspace", tenant_id, 100, 86400)
    s = runtime.settings
    with runtime.session_factory() as db, db.begin():
        lead = db.scalar(select(Lead).where(Lead.id == lead_id).with_for_update())
        tenant = db.get(Tenant, tenant_id)
        if not lead or not tenant or tenant.status == "deleted":
            raise DomainError("not_found", "Email enrollment not found", 404)
        if lead.consent not in {"confirmed", "suppressed"}:
            lead.consent = "pending"
            lead.consent_evidence = {"source": "email_confirmation_requested", "at": utcnow().isoformat()}
        # Existing suppression is intentionally retained until the mailbox owner re-confirms.
        if (
            not s.external_actions_enabled
            or s.global_pause
            or tenant.status != "active"
            or not s.smtp_host
            or not s.smtp_from
            or (not s.smtp_starttls and not s.smtp_allow_insecure)
        ):
            return {"confirmation": "not_sent", "subscription_confirmed": False}
        raw = "gco_" + secrets.token_urlsafe(36)
        row = ConsentChallenge(
            tenant_id=tenant_id,
            lead_id=lead_id,
            token_hash=digest(runtime, raw),
            expires_at=int(time.time()) + 3600,
            delivery_state="sending",
        )
        db.add(row)
        db.flush()
        challenge_id = row.id
    url = s.public_base_url.rstrip("/") + "/confirm-email/" + raw
    msg = EmailMessage()
    clean_name = " ".join(business_name.splitlines())[:180]
    msg["From"], msg["To"] = s.smtp_from, address
    msg["Subject"] = "Confirm email updates from " + clean_name
    msg["Message-ID"] = f"<{challenge_id}@{s.smtp_from.split('@')[-1]}>"
    msg.set_content(
        f"Someone requested email updates from {clean_name} for this address.\n\n"
        f"To confirm that you own this address and consent to these emails, open:\n{url}\n\n"
        "Then choose Confirm on the page. This link expires in one hour.\n"
        "If you did not request these updates, ignore this message. It has not enabled a new subscription.\n"
    )

    def deliver():
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
            smtp.ehlo()
            if s.smtp_starttls:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if s.smtp_username:
                smtp.login(s.smtp_username, s.smtp_password)
            smtp.send_message(msg)

    state = "sent"
    try:
        await asyncio.to_thread(deliver)
    except Exception:
        state = "unknown"
    with runtime.session_factory() as db, db.begin():
        row = db.get(ConsentChallenge, challenge_id)
        if row:
            row.delivery_state = state
            if state == "sent":
                row.sent_at = int(time.time())
    # The response cannot be used by a workspace owner to confirm the lead themselves.
    return {"confirmation": state, "subscription_confirmed": False}
