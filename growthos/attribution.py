"""First-party, signed last-click attribution. No fabricated 'AI-acquired' labels."""

import base64
import hashlib
import hmac
import json
import time

from sqlalchemy import select

from growthos.models import Tenant, TrackingLink


def sign_link(runtime, link):
    data = {"link_id": link.id, "source_tenant_id": link.tenant_id, "exp": int(time.time()) + 30 * 86400}
    body = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    signature = hmac.new(
        runtime.settings.auth_secret.encode(), b"attribution:" + body.encode(), hashlib.sha256
    ).hexdigest()
    return body + "." + signature


def capture_signup(runtime, tenant_id, cookie):
    if not cookie or not isinstance(cookie, str) or len(cookie) > 2048:
        return False
    try:
        body, signature = cookie.rsplit(".", 1)
        expected = hmac.new(
            runtime.settings.auth_secret.encode(), b"attribution:" + body.encode(), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature):
            return False
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if data["exp"] < time.time():
            return False
    except (ValueError, KeyError, TypeError):
        return False
    with runtime.session_factory() as db, db.begin():
        link = db.scalar(
            select(TrackingLink).where(
                TrackingLink.id == data["link_id"], TrackingLink.tenant_id == data["source_tenant_id"]
            )
        )
        tenant = db.get(Tenant, tenant_id)
        if not link or not tenant or tenant.attribution:
            return False
        tenant.attribution = {
            "cohort": link.cohort,
            "campaign_id": link.campaign_id,
            "source_tenant_id": link.tenant_id,
            "tracking_link_id": link.id,
            "model": "signed_first_party_last_click",
            "captured_at": int(time.time()),
        }
    return True
