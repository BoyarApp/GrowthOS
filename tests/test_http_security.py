import re
from urllib.parse import urlsplit

import httpx
import pytest
from sqlalchemy import select

from growthos.app import create_app
from growthos.auth import Principal, create_user
from growthos.config import Settings
from growthos.consent_models import ConsentChallenge
from growthos.db import Base
from growthos.models import Asset, Lead
from growthos.runtime import Runtime
from growthos.service import Service
from growthos.util import digest


@pytest.fixture
def public_setup(tmp_path):
    runtime = Runtime(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'public.db'}",
            asset_dir=tmp_path / "assets",
            public_base_url="http://testserver",
            allowed_hosts=["testserver"],
            allowed_origins=["http://testserver"],
            api_requests_per_minute=1000,
        )
    )
    Base.metadata.create_all(runtime.engine)
    owner = create_user(
        runtime, email="owner@example.com", password="secure-owner-password", business_name="Test business"
    )
    principal = Principal(owner["tenant_id"], owner["user_id"], frozenset({"*"}))
    yield runtime, create_app(runtime), owner, principal
    runtime.engine.dispose()


def auth(owner):
    return {"Authorization": "Bearer " + owner["access_token"]}


def seed_page(runtime, owner, storage_key="public.html"):
    directory = runtime.settings.asset_dir / owner["tenant_id"]
    directory.mkdir(parents=True, exist_ok=True)
    content = "<html><body><h1>Calculator</h1><script>document.title = 'Useful tool';</script></body></html>"
    (directory / "public.html").write_text(content)
    with runtime.session_factory() as db, db.begin():
        asset = Asset(
            tenant_id=owner["tenant_id"],
            kind="landing_page",
            digest=digest(content),
            public_token="public-page-token",
            content={"files": [{"filename": "index.html", "storage_key": storage_key, "mime": "text/html"}]},
        )
        db.add(asset)
    return "/p/public-page-token"


@pytest.mark.asyncio
async def test_public_calculator_scripts_cannot_read_portal_session_storage(public_setup):
    runtime, app, owner, _ = public_setup
    page = seed_page(runtime, owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        public = await client.get(page)
        assert public.status_code == 200
        policy = public.headers["content-security-policy"]
        assert "sandbox allow-scripts allow-forms" in policy
        assert "allow-same-origin" not in policy
        assert "connect-src 'none'" in policy
        assert "'sha256-" in policy
        assert "action='/forms/public-page-token'" in public.text
        console = await client.get("/console")
        assert console.status_code == 200
        assert "sandbox" not in console.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in console.headers["content-security-policy"]


@pytest.mark.asyncio
async def test_public_artifact_metadata_cannot_escape_tenant_directory(public_setup, tmp_path):
    runtime, app, owner, _ = public_setup
    (tmp_path / "private.html").write_text("PRIVATE FILE MUST NOT BE EXPOSED")
    page = seed_page(runtime, owner, str(tmp_path / "private.html"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.get(page)
        assert response.status_code == 404
        assert "PRIVATE FILE" not in response.text
        assert (await client.get("/p/unknown-token")).status_code == 404


@pytest.mark.asyncio
async def test_arbitrary_address_checkbox_and_owner_link_cannot_confirm_mailbox(public_setup):
    runtime, app, owner, principal = public_setup
    seed_page(runtime, owner)
    service = Service(runtime)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        form = await client.post(
            "/forms/public-page-token", data={"email": "recipient@example.com", "marketing_consent": "yes"}
        )
        assert form.status_code == 200
        assert "gco_" not in form.text
        with runtime.session_factory() as db:
            lead = db.scalar(select(Lead).where(Lead.email == "recipient@example.com"))
            lead_id = lead.id
            assert lead.consent == "pending"
            assert db.scalars(select(ConsentChallenge)).all() == []
        enrollment = await service.execute(
            principal, "manage_consent", {"id": lead_id, "action": "request_confirmation"}
        )
        assert "No email was sent" in enrollment["delivery"]
        response = await client.post(enrollment["consent_url"], data={"confirm": "yes"})
        assert response.status_code == 200
        assert "gco_" not in response.text
        with runtime.session_factory() as db:
            assert db.get(Lead, lead_id).consent == "pending"


@pytest.mark.asyncio
async def test_mailbox_proof_single_use_suppression_and_recipient_reenrollment(public_setup, monkeypatch):
    runtime, app, owner, principal = public_setup
    runtime.settings.external_actions_enabled = True
    runtime.settings.smtp_host = "mail.example.test"
    runtime.settings.smtp_from = "updates@example.com"
    messages = []

    class SMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def ehlo(self):
            pass

        def starttls(self, **kwargs):
            pass

        def send_message(self, message):
            messages.append(message)

    monkeypatch.setattr("growthos.consent.smtplib.SMTP", SMTP)
    service = Service(runtime)
    lead = await service.execute(principal, "create_lead", {"email": "recipient@example.com"})
    enrollment = await service.execute(
        principal, "manage_consent", {"id": lead["id"], "action": "request_confirmation"}
    )
    assert messages == []

    def confirmation_path(index):
        body = messages[index].get_content()
        url = re.search(r"http://testserver/confirm-email/[^\s]+", body).group(0)
        return urlsplit(url).path

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        response = await client.post(enrollment["consent_url"], data={"confirm": "yes"})
        assert response.status_code == 200 and len(messages) == 1
        verify = confirmation_path(0)
        assert "gco_" not in response.text
        with runtime.session_factory() as db:
            challenge = db.scalar(select(ConsentChallenge))
            assert not challenge.token_hash.startswith("gco_")
            assert challenge.delivery_state == "sent"
            assert db.get(Lead, lead["id"]).consent == "pending"
        # Mail scanners may open the link; explicit POST is needed for consent.
        assert (await client.get(verify)).status_code == 200
        with runtime.session_factory() as db:
            assert db.get(Lead, lead["id"]).consent == "pending"
        assert (await client.post(verify, data={"confirm": "yes"})).status_code == 200
        assert (await client.post(verify, data={"confirm": "yes"})).status_code == 404
        with runtime.session_factory() as db:
            assert db.get(Lead, lead["id"]).consent == "confirmed"
            assert db.get(Lead, lead["id"]).consent_evidence["source"] == "email_double_opt_in"
        # An outstanding old request must not restore an unsubscribe.
        assert (await client.post(enrollment["consent_url"], data={"confirm": "yes"})).status_code == 200
        prior = confirmation_path(1)
        unsubscribe = urlsplit(enrollment["consent_url"]).path.replace("/consent/", "/unsubscribe/")
        assert (await client.post(unsubscribe)).status_code == 200
        assert (await client.post(prior, data={"confirm": "yes"})).status_code == 404
        # Only a freshly issued mailbox proof may re-enable the recipient.
        assert (await client.post(enrollment["consent_url"], data={"confirm": "yes"})).status_code == 200
        with runtime.session_factory() as db:
            assert db.get(Lead, lead["id"]).consent == "suppressed"
        assert (await client.post(confirmation_path(2), data={"confirm": "yes"})).status_code == 200
        assert (await client.post(enrollment["consent_url"], data={"confirm": "yes"})).status_code == 429
        assert len(messages) == 3


@pytest.mark.asyncio
async def test_public_audit_blocks_private_targets_and_request_body_limit(public_setup):
    runtime, app, _, _ = public_setup
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        for url in ["http://127.0.0.1:8000/secret", "http://169.254.169.254/metadata", "file:///etc/passwd"]:
            response = await client.post("/public/audit", json={"url": url})
            assert response.status_code == 422
        assert (
            await client.post("/public/audit", content=b"x" * (runtime.settings.request_max_bytes + 1))
        ).status_code == 413


@pytest.mark.asyncio
async def test_logout_revokes_current_token_and_deleted_workspace_hides_public_page(public_setup):
    runtime, app, owner, principal = public_setup
    page = seed_page(runtime, owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        assert (await client.post("/v1/auth/logout", headers=auth(owner))).status_code == 200
        assert (await client.get("/v1/auth/me", headers=auth(owner))).status_code == 401
        await Service(runtime).execute(principal, "delete_workspace", {"confirmation": "DELETE MY WORKSPACE"})
        assert (await client.get(page)).status_code == 404
