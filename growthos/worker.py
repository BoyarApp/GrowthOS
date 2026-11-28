"""Durable leased jobs. PostgreSQL is authoritative; Celery is only a wake-up mechanism."""

import asyncio
from datetime import timedelta
from email.message import EmailMessage
from itertools import zip_longest
import logging
import smtplib
import ssl

from sqlalchemy import and_, case, or_, select, update

from growthos.accounting import reserve_job, settle
from growthos.db import aware, uid, utcnow
from growthos.errors import DomainError
from growthos.models import (
    Asset,
    Campaign,
    Job,
    Lead,
    Message,
    ProviderProfile,
    Publication,
    SocialAccount,
    Tenant,
    WebhookReceipt,
)
from growthos.providers import ProviderError, PublishRequest
from growthos.service import assert_execute, own
from growthos.util import digest, jsonable, post_digest

log = logging.getLogger("growthos.worker")
SIDE_EFFECTS = {"publish", "send_email"}
MAINTENANCE = {"reconcile_publication", "cancel_publication"}


def claim(runtime, worker_id):
    now = utcnow()
    with runtime.session_factory() as db, db.begin():
        due = or_(
            and_(Job.status == "queued", Job.run_at <= now),
            and_(Job.status == "running", Job.lease_until < now),
        )
        statement = select(Job).where(due).order_by(Job.run_at, Job.id).limit(1)
        if db.bind.dialect.name == "postgresql":
            statement = statement.with_for_update(skip_locked=True)
        row = db.scalar(statement)
        if row is None:
            return None
        changed = db.execute(
            update(Job)
            .where(Job.id == row.id, due)
            .execution_options(synchronize_session=False)
            .values(
                status="running",
                worker_id=worker_id,
                attempts=Job.attempts + 1,
                lease_until=now + timedelta(seconds=runtime.settings.worker_lease_seconds),
            )
        ).rowcount
        if not changed:
            return None
        db.flush()
        db.refresh(row)
        return row


def _authorized_job(db, job, runtime):
    tenant = db.get(Tenant, job.tenant_id)
    if not tenant or tenant.status == "deleted":
        raise DomainError("workspace_unavailable", "Workspace is unavailable", 409)
    if job.cancel_requested:
        raise DomainError("cancelled", "Cancellation requested", 409)
    if job.operation not in MAINTENANCE:
        if tenant.status != "active" or runtime.settings.global_pause:
            raise DomainError("workspace_paused", "Workspace execution is paused", 409)
        if job.campaign_id:
            campaign = own(db, Campaign, tenant.id, job.campaign_id)
            if job.operation in SIDE_EFFECTS or job.operation == "campaign_cycle":
                if campaign.status != "active" or aware(campaign.ends_at) <= utcnow():
                    raise DomainError("campaign_paused", "Campaign no longer authorizes execution", 409)
    return tenant


async def run_once(runtime, worker_id=None):
    worker_id = worker_id or uid()
    job = claim(runtime, worker_id)
    if job is None:
        return False
    result = None
    try:
        with runtime.session_factory() as db:
            _authorized_job(db, job, runtime)
        result = await asyncio.wait_for(_perform(runtime, job), timeout=runtime.settings.job_timeout_seconds)
        with runtime.session_factory() as db, db.begin():
            current = db.scalar(select(Job).where(Job.id == job.id).with_for_update())
            if current.worker_id != worker_id or current.status != "running":
                return True
            if job.operation not in SIDE_EFFECTS and job.operation not in MAINTENANCE:
                _authorized_job(db, current, runtime)
                from growthos.marketing_jobs import persist_marketing

                result = persist_marketing(db, current, result)
            current.result = jsonable(result)
            current.status = "needs_input" if result.get("needs_input") else "succeeded"
            if job.operation == "publish" and result.get("status") == "failed":
                current.status = "failed"
                current.error = {
                    "code": "publication_failed",
                    "message": "The provider confirmed publication failure.",
                }
            current.finished_at, current.lease_until = utcnow(), None
            cost = int(result.get("cost_micros", 0))
            settle(db, current, current.status != "failed", cost_micros=cost)
    except Exception as exc:
        code = getattr(exc, "code", "operation_failed")
        if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
            code = "timeout"
        safe_message = (
            exc.message
            if isinstance(exc, DomainError)
            else "Operation did not complete; inspect configuration and retry policy."
        )
        log.warning("job_failed operation=%s job=%s code=%s", job.operation, job.id, code)
        with runtime.session_factory() as db, db.begin():
            current = db.scalar(select(Job).where(Job.id == job.id).with_for_update())
            if current.worker_id != worker_id or current.status != "running":
                return True
            # A process timeout on external submission is not evidence that no publication occurred.
            ambiguous = getattr(exc, "ambiguous", False) or (
                code == "timeout" and job.operation in SIDE_EFFECTS
            )
            if ambiguous:
                current.status = "needs_input"
                if job.operation == "publish":
                    post = own(db, Publication, job.tenant_id, job.payload["id"])
                    db.refresh(post, with_for_update=True)
                    if post.status not in ("published", "cancelled"):
                        post.status = "unknown"
                        if not post.reconciliation_attempts:
                            post.next_reconcile_at = utcnow()
                if job.operation == "send_email":
                    message = own(db, Message, job.tenant_id, job.payload["id"])
                    message.status = "unknown"
            elif getattr(exc, "retryable", False) and current.attempts < runtime.settings.worker_max_attempts:
                current.status = "queued"
                current.run_at = utcnow() + timedelta(
                    seconds=max(10, getattr(exc, "retry_after", 0) or 2**current.attempts)
                )
                if job.operation == "publish":
                    post = own(db, Publication, job.tenant_id, job.payload["id"])
                    db.refresh(post, with_for_update=True)
                    # Only explicit nonambiguous rejections can be submitted
                    # again. A timed-out mutation remains in reconciliation.
                    if post.status == "submitting" and not post.remote_id:
                        post.status = "scheduled"
                        release_publication_quota(db, post)
            else:
                current.status = "cancelled" if code == "cancelled" else "failed"
                consumed = int((result or {}).get("cost_micros", 0) or getattr(exc, "cost_micros", 0))
                if code == "timeout" and job.operation not in SIDE_EFFECTS and not consumed:
                    consumed = current.cost_reservation_micros
                    safe_message = "Provider outcome unknown after timeout; the reserved cost is conservatively accounted."
                settle(db, current, False, cost_micros=consumed)
                if job.operation == "publish":
                    post = own(db, Publication, job.tenant_id, job.payload["id"])
                    if post.status == "submitting":
                        post.status = "failed"
                        release_publication_quota(db, post)
            current.error = {"code": code, "message": safe_message}
            current.lease_until = None
            if current.status != "queued":
                current.finished_at = utcnow()
    return True


async def _perform(runtime, job):
    if job.operation == "publish":
        return await publish(runtime, job)
    if job.operation in MAINTENANCE:
        return await reconcile(
            runtime, job.tenant_id, job.payload["id"], cancel=job.operation == "cancel_publication"
        )
    if job.operation == "send_email":
        return await send_email(runtime, job)
    from growthos.marketing_jobs import compute_marketing

    return await compute_marketing(runtime, job)


def reserve_publication_quota(db, runtime, tenant, post, account):
    if post.quota_reserved and aware(post.quota_period_start) == aware(tenant.period_start):
        return
    s = runtime.settings
    if tenant.plan != "business" or not tenant.period_end or aware(tenant.period_end) <= utcnow():
        raise DomainError(
            "subscription_required", "An active subscription is required for automated publishing", 402
        )
    conditions = [
        Tenant.id == tenant.id,
        Tenant.status == "active",
        Tenant.plan == "business",
        Tenant.period_end > utcnow(),
        Tenant.period_start == tenant.period_start,
        Tenant.publication_count < s.monthly_publications,
    ]
    values = {"publication_count": Tenant.publication_count + 1}
    if account.platform in ("x", "twitter"):
        conditions.append(Tenant.x_count < s.monthly_x_publications)
        values["x_count"] = Tenant.x_count + 1
    if not db.execute(
        update(Tenant).where(*conditions).execution_options(synchronize_session=False).values(**values)
    ).rowcount:
        raise DomainError("publication_quota", "Publication allowance exhausted", 402)
    post.quota_reserved = True
    post.quota_period_start = tenant.period_start


def release_publication_quota(db, post):
    if not post.quota_reserved:
        return
    account = db.get(SocialAccount, post.account_id)
    values = {
        "publication_count": case((Tenant.publication_count > 0, Tenant.publication_count - 1), else_=0)
    }
    if account and account.platform in ("x", "twitter"):
        values["x_count"] = case((Tenant.x_count > 0, Tenant.x_count - 1), else_=0)
    # Old asynchronous submissions may fail after a paid renewal reset. They
    # belong to the old allowance and must never debit the new period.
    if post.quota_period_start is not None:
        db.execute(
            update(Tenant)
            .where(Tenant.id == post.tenant_id, Tenant.period_start == post.quota_period_start)
            .values(**values)
        )
    post.quota_reserved = False


async def publish(runtime, job):
    with runtime.session_factory() as db, db.begin():
        tenant = _authorized_job(db, job, runtime)
        post = own(db, Publication, tenant.id, job.payload["id"])
        db.refresh(post, with_for_update=True)
        if post.status in ("published", "manually_reported", "cancelled"):
            return {"publication_id": post.id, "status": post.status, "receipt": post.receipt}
        needs_reconciliation = post.status in ("submitting", "accepted", "unknown", "partial") or bool(
            post.remote_id
        )
        if not needs_reconciliation:
            assert_execute(runtime, tenant)
            if post.status != "scheduled":
                raise DomainError("invalid_state", "Publication is not queued for execution", 409)
            asset = own(db, Asset, tenant.id, post.asset_id)
            if not post.approved_by or post.approved_digest != post_digest(post, asset):
                raise DomainError("approval_required", "Content or schedule changed after approval", 409)
            account = own(db, SocialAccount, tenant.id, post.account_id)
            if account.status != "connected":
                raise DomainError("account_disconnected", "Social authorization is unavailable", 409)
            profile = own(db, ProviderProfile, tenant.id, account.profile_id)
            reserve_publication_quota(db, runtime, tenant, post, account)
            content = asset.content
            request = PublishRequest(
                profile_id=profile.remote_id,
                platforms=(account.platform,),
                account_ids=(account.remote_id,),
                text=content.get("text", content.get("caption", "")),
                title=content.get("title", ""),
                media_urls=tuple(content.get("media_urls", [])),
                idempotency_key=post.id,
                options=post.options,
                media_type=content.get("media_type", "auto"),
            )
            provider_name = account.provider
            post.status = "submitting"
        post_id = post.id
    if needs_reconciliation:
        return await reconcile(runtime, job.tenant_id, post_id)
    # Re-check the lease and emergency controls immediately before the irreversible call.
    with runtime.session_factory() as db:
        current = db.get(Job, job.id)
        tenant = _authorized_job(db, current, runtime)
        assert_execute(runtime, tenant)
        if current.worker_id != job.worker_id:
            raise DomainError("lease_lost", "Worker lease no longer belongs to this execution", 409)
    provider = runtime.provider(provider_name)
    outcome = await provider.publish(request)
    return save_outcome(runtime, job.tenant_id, post_id, outcome)


def _reconciliation_due(post, *, attempted):
    if attempted:
        post.reconciliation_attempts += 1
    if post.status not in ("accepted", "unknown", "partial") or post.reconciliation_attempts >= 20:
        post.next_reconcile_at = None
        return
    delay = min(1800, 5 * 2 ** min(max(0, post.reconciliation_attempts - 1), 9)) if attempted else 0
    post.next_reconcile_at = utcnow() + timedelta(seconds=delay)


def save_outcome(runtime, tenant_id, post_id, outcome, *, reconciled=False):
    with runtime.session_factory() as db, db.begin():
        post = own(db, Publication, tenant_id, post_id)
        db.refresh(post, with_for_update=True)
        # Stale callbacks must not regress confirmed success.
        if post.status == "published" and outcome.state != "published":
            return {"publication_id": post.id, "status": post.status, "receipt": post.receipt}
        if post.status == "cancelled" and outcome.state not in ("published", "partial"):
            return {"publication_id": post.id, "status": post.status, "receipt": post.receipt}
        if post.status == "failed" and outcome.state in ("accepted", "unknown"):
            return {"publication_id": post.id, "status": post.status, "receipt": post.receipt}
        if outcome.remote_id:
            if post.remote_id and outcome.remote_id != post.remote_id:
                raise DomainError(
                    "provider_identity_changed", "Provider returned inconsistent publication identity", 502
                )
            post.remote_id = outcome.remote_id
        post.status = outcome.state
        post.receipt = jsonable(outcome)
        _reconciliation_due(post, attempted=reconciled)
        if outcome.state in ("failed", "cancelled"):
            release_publication_quota(db, post)
        elif (
            outcome.state in ("published", "partial") and not post.quota_reserved and post.quota_period_start
        ):
            # A publish/cancel race can yield real publication after a confirmed
            # cancel. Record the evidence and restore its consumed allowance,
            # even when this exceeds the limit; never hide a successful post.
            account = db.get(SocialAccount, post.account_id)
            values = {"publication_count": Tenant.publication_count + 1}
            if account and account.platform in ("x", "twitter"):
                values["x_count"] = Tenant.x_count + 1
            changed = db.execute(
                update(Tenant)
                .where(Tenant.id == post.tenant_id, Tenant.period_start == post.quota_period_start)
                .values(**values)
            ).rowcount
            post.quota_reserved = bool(changed)
        return {
            "publication_id": post.id,
            "status": post.status,
            "receipt": post.receipt,
            "needs_input": outcome.state == "unknown"
            or (outcome.state in ("accepted", "partial") and post.reconciliation_attempts >= 20),
        }


async def reconcile(runtime, tenant_id, post_id, cancel=False):
    with runtime.session_factory() as db:
        post = own(db, Publication, tenant_id, post_id)
        account = own(db, SocialAccount, tenant_id, post.account_id)
        remote_id = post.remote_id
        if post.status == "cancelled":
            return {"publication_id": post.id, "status": "cancelled"}
    try:
        provider = runtime.provider(account.provider)
        if remote_id:
            outcome = await (provider.cancel(remote_id) if cancel else provider.status(remote_id))
        else:
            outcome = await provider.reconcile(post_id)
            if cancel and outcome.remote_id and outcome.state == "accepted":
                outcome = await provider.cancel(outcome.remote_id)
    except (DomainError, ProviderError) as exc:
        with runtime.session_factory() as db, db.begin():
            current = own(db, Publication, tenant_id, post_id)
            db.refresh(current, with_for_update=True)
            if current.status in ("published", "cancelled", "failed"):
                return {"publication_id": current.id, "status": current.status, "receipt": current.receipt}
            if current.status == "submitting":
                current.status = "unknown"
            _reconciliation_due(current, attempted=True)
            current.receipt = {**current.receipt, "reconciliation_error": exc.code}
        # A failed read is not evidence that a preceding mutation failed.
        raise ProviderError("RECONCILIATION_PENDING", ambiguous=True) from None
    return save_outcome(runtime, tenant_id, post_id, outcome, reconciled=True)


async def send_email(runtime, job):
    s = runtime.settings
    if not s.smtp_host or not s.smtp_from:
        raise DomainError("configuration_required", "SMTP delivery is not configured", 503)
    if not s.smtp_starttls and not s.smtp_allow_insecure:
        raise DomainError("smtp_tls_required", "SMTP must use TLS", 503)
    with runtime.session_factory() as db, db.begin():
        tenant = _authorized_job(db, job, runtime)
        assert_execute(runtime, tenant)
        message = own(db, Message, tenant.id, job.payload["id"])
        lead = own(db, Lead, tenant.id, message.lead_id)
        if message.status == "sent":
            return {"id": message.id, "status": "sent"}
        if message.status in ("sending", "unknown"):
            return {"id": message.id, "status": "unknown", "needs_input": True}
        if lead.consent != "confirmed":
            raise DomainError("suppressed", "Recipient consent was withdrawn", 409)
        if message.approved_digest != message.digest:
            raise DomainError("approval_required", "Exact email content must be approved", 409)
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = s.smtp_from, lead.email, message.subject
        msg["Message-ID"] = f"<{message.id}@{s.smtp_from.split('@')[-1]}>"
        unsub = f"{s.public_base_url}/unsubscribe/{lead.unsubscribe_token}"
        msg["List-Unsubscribe"] = f"<{unsub}>"
        msg["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        msg.set_content(message.body + "\n\nUnsubscribe: " + unsub)
        message.status, message.message_id = "sending", str(msg["Message-ID"])

    def send():
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=20) as smtp:
            smtp.ehlo()
            if s.smtp_starttls:
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
            if s.smtp_username:
                smtp.login(s.smtp_username, s.smtp_password)
            smtp.send_message(msg)

    try:
        await asyncio.to_thread(send)
    except Exception:
        with runtime.session_factory() as db, db.begin():
            db.get(Message, job.payload["id"]).status = "unknown"
        raise ProviderError("SMTP_OUTCOME_UNKNOWN", ambiguous=True) from None
    with runtime.session_factory() as db, db.begin():
        db.get(Message, job.payload["id"]).status = "sent"
    return {"id": job.payload["id"], "status": "sent", "message_id": str(msg["Message-ID"])}


async def tick(runtime):
    """Advance campaigns and fairly reconcile receipts/posts within a wall-clock budget."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + runtime.settings.worker_maintenance_seconds
    now = utcnow()
    with runtime.session_factory() as db, db.begin():
        query = (
            select(Campaign)
            .join(Tenant)
            .where(Campaign.status == "active", Tenant.status == "active", Campaign.next_run_at <= now)
            .order_by(Campaign.next_run_at)
            .limit(25)
        )
        if db.bind.dialect.name == "postgresql":
            query = query.with_for_update(skip_locked=True)
        for campaign in db.scalars(query):
            if aware(campaign.ends_at) <= now:
                campaign.status, campaign.next_run_at = "completed", None
                continue
            if runtime.settings.global_pause:
                continue
            # Same cycle identifier after scheduler restart prevents duplicate work.
            key = f"cycle:{campaign.id}:{aware(campaign.next_run_at).isoformat()}"
            payload = {"campaign_id": campaign.id}
            tenant = db.get(Tenant, campaign.tenant_id)
            if tenant.credits < 10 or campaign.spent_credits + 10 > campaign.budget_credits:
                campaign.status, campaign.next_run_at = "paused", None
                continue
            try:
                with db.begin_nested():
                    reserve_job(
                        db,
                        tenant.id,
                        "campaign_cycle",
                        payload,
                        digest(payload),
                        key,
                        10,
                        campaign_id=campaign.id,
                        max_cost_micros=100000,
                        cost_ceiling_micros=runtime.settings.ai_monthly_cost_ceiling_cents * 10000,
                    )
            except DomainError:
                # One exhausted workspace cannot roll back every other due campaign.
                campaign.status, campaign.next_run_at = "paused", None
                continue
            campaign.next_run_at = now + timedelta(hours=campaign.policy.get("interval_hours", 24))
    with runtime.session_factory() as db:
        inbox = [
            (r.id, r.provider)
            for r in db.scalars(
                select(WebhookReceipt)
                .where(WebhookReceipt.status == "pending", WebhookReceipt.next_attempt_at <= now)
                .order_by(WebhookReceipt.next_attempt_at)
                .limit(25)
            )
        ]
        posts = [
            (p.tenant_id, p.id)
            for p in db.scalars(
                select(Publication)
                .where(
                    Publication.status.in_(["accepted", "partial", "unknown"]),
                    Publication.next_reconcile_at <= now,
                )
                .order_by(Publication.next_reconcile_at)
                .limit(25)
            )
        ]
    # Alternation prevents a busy webhook inbox from starving publication receipts.
    for inbox_item, post_item in zip_longest(inbox, posts):
        for kind, item in (("receipt", inbox_item), ("post", post_item)):
            if item is None:
                continue
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            timeout = min(remaining, runtime.settings.provider_read_timeout_seconds)
            if kind == "receipt":
                receipt_id, provider = item
                with runtime.session_factory() as db, db.begin():
                    receipt = db.scalar(
                        select(WebhookReceipt).where(WebhookReceipt.id == receipt_id).with_for_update()
                    )
                    if (
                        not receipt
                        or receipt.status != "pending"
                        or aware(receipt.next_attempt_at) > utcnow()
                    ):
                        continue
                    if aware(receipt.created_at) < now - timedelta(
                        seconds=runtime.settings.webhook_max_age_seconds
                    ):
                        receipt.status, receipt.error = "failed", "reconciliation_window_expired"
                        continue
                    receipt.attempts += 1
                    receipt.next_attempt_at = utcnow() + timedelta(
                        seconds=min(1800, 10 * 2 ** min(receipt.attempts, 8))
                    )
                try:
                    async with asyncio.timeout(timeout):
                        if provider == "stripe":
                            from growthos.billing import Billing

                            await Billing(runtime).process_receipt(receipt_id)
                        else:
                            await process_social_receipt(runtime, receipt_id)
                except Exception as exc:
                    log.warning(
                        "webhook_processing_failed receipt=%s code=%s",
                        receipt_id,
                        getattr(exc, "code", "processing_failed"),
                    )
            else:
                tenant_id, post_id = item
                with runtime.session_factory() as db, db.begin():
                    post = db.scalar(select(Publication).where(Publication.id == post_id).with_for_update())
                    if not post or post.status not in ("accepted", "partial", "unknown"):
                        continue
                    if not post.next_reconcile_at or aware(post.next_reconcile_at) > utcnow():
                        continue
                    # Short claim survives process death and prevents overlapping scheduler reads.
                    post.next_reconcile_at = utcnow() + timedelta(seconds=timeout + 5)
                try:
                    async with asyncio.timeout(timeout):
                        await reconcile(runtime, tenant_id, post_id)
                except TimeoutError:
                    with runtime.session_factory() as db, db.begin():
                        post = db.scalar(
                            select(Publication).where(Publication.id == post_id).with_for_update()
                        )
                        if post.status in ("accepted", "partial", "unknown"):
                            _reconciliation_due(post, attempted=True)
                            post.receipt = {**post.receipt, "reconciliation_error": "RECONCILIATION_TIMEOUT"}
                except (DomainError, ProviderError):
                    pass


async def process_social_receipt(runtime, receipt_id):
    with runtime.session_factory() as db:
        receipt = db.get(WebhookReceipt, receipt_id)
        if not receipt or receipt.status != "pending":
            return
        data = receipt.payload
        nested = data.get("data", {}) if isinstance(data.get("data"), dict) else {}
        remote_id = (
            data.get("upload_id")
            or data.get("social_post_id")
            or nested.get("social_post_id")
            or nested.get("id")
        )
        request_id = data.get("request_id")
        statement = (
            select(Publication)
            .join(SocialAccount, Publication.account_id == SocialAccount.id)
            .where(SocialAccount.provider == receipt.provider)
        )
        if remote_id:
            statement = statement.where(Publication.remote_id == str(remote_id))
        elif request_id:
            statement = statement.where(Publication.id == str(request_id))
        else:
            with runtime.session_factory() as writer, writer.begin():
                writer.get(WebhookReceipt, receipt_id).status = "ignored"
            return
        post = db.scalar(statement)
        if not post:
            return  # Receipt can arrive before the response that binds the remote ID.
        tenant_id, post_id = post.tenant_id, post.id
    try:
        await reconcile(runtime, tenant_id, post_id)
    except (DomainError, ProviderError):
        return
    with runtime.session_factory() as db, db.begin():
        receipt = db.get(WebhookReceipt, receipt_id)
        receipt.status, receipt.processed_at = "processed", utcnow()


async def drain(runtime, limit=20):
    await tick(runtime)
    count = 0
    while count < limit and await run_once(runtime):
        count += 1
    return count
