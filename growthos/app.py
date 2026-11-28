import base64
from contextlib import asynccontextmanager
import hashlib
import html
import json
import mimetypes
import re
import secrets
import time

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from growthos.auth import Principal, _throttle, auth_router, get_principal, oauth_router
from growthos.config import Settings
from growthos.consent import (
    confirm_email,
    lookup_confirmation,
    lookup_enrollment,
    request_verification,
    suppress_lead,
)
from growthos.errors import DomainError
from growthos.models import Asset, Event, Experiment, Lead, Tenant, TrackingLink, WebhookReceipt
from growthos.operations import OPERATIONS
from growthos.providers import ProviderError
from growthos.runtime import Runtime
from growthos.service import Service
from growthos.util import digest


def html_headers(content, *, public=False):
    hashes = []
    for script in re.findall(r"<script[^>]*>(.*?)</script>", content, re.DOTALL | re.IGNORECASE):
        hashes.append("'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'")
    isolation = (
        "; connect-src 'none'; frame-ancestors *; sandbox allow-scripts allow-forms"
        if public
        else "; connect-src 'self'; frame-ancestors 'none'"
    )
    return {
        "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' " + " ".join(hashes) + isolation + "; base-uri 'none'; form-action 'self'",
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


def create_app(runtime=None):
    runtime = runtime or Runtime(Settings())
    from growthos.mcp_server import build_mcp_app

    mcp, mcp_app = build_mcp_app(runtime)

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await runtime.aclose()

    app = FastAPI(
        title=runtime.settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        description="Standalone organic marketing API. Identical operations are exposed through remote MCP at /mcp.",
    )
    app.state.runtime = runtime
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=runtime.settings.allowed_hosts)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=runtime.settings.allowed_origins,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Idempotency-Key",
            "MCP-Protocol-Version",
            "MCP-Session-Id",
        ],
        expose_headers=["MCP-Session-Id", "X-Request-ID"],
    )

    @app.middleware("http")
    async def boundaries(request: Request, call_next):
        request_id = secrets.token_hex(12)
        request.state.request_id = request_id
        if request.method in ("POST", "PUT", "PATCH"):
            chunks, size = [], 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > runtime.settings.request_max_bytes:
                    return JSONResponse({"error": {"code": "request_too_large"}}, status_code=413)
                chunks.append(chunk)
            request._body = b"".join(chunks)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith(("/v1/", "/oauth/", "/webhooks/")):
            response.headers["Cache-Control"] = "no-store"
        if runtime.settings.environment == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    @app.exception_handler(DomainError)
    async def domain_error(request, error):
        return JSONResponse(error.as_dict(), status_code=error.status)

    @app.exception_handler(ProviderError)
    async def provider_error(request, error):
        return JSONResponse(
            {
                "error": {
                    "code": error.code,
                    "message": "Publishing provider rejected or could not confirm the operation.",
                    "ambiguous": error.ambiguous,
                }
            },
            status_code=502,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        return JSONResponse(
            {
                "error": {
                    "code": "invalid_input",
                    "fields": [{"loc": list(e["loc"]), "type": e["type"]} for e in error.errors()],
                }
            },
            status_code=422,
        )

    @app.get("/health/live", tags=["operations"])
    async def live():
        return {"status": "ok", "version": "0.1.0"}

    @app.get("/health/ready", tags=["operations"])
    async def ready():
        try:
            with runtime.session_factory() as db:
                db.execute(text("SELECT 1"))
                db.execute(select(Tenant.id).limit(1))
            return {"status": "ready"}
        except Exception:
            return JSONResponse({"status": "not_ready", "reason": "database_or_migrations"}, status_code=503)

    app.include_router(auth_router)
    app.include_router(oauth_router)

    def tool_endpoint(spec):
        async def execute(data, request: Request, principal: Principal = Depends(get_principal)):
            _throttle(runtime, "api", principal.tenant_id, runtime.settings.api_requests_per_minute, 60)
            return await Service(runtime).execute(
                principal, spec.name, data.model_dump(mode="json"), request_id=request.state.request_id
            )

        execute.__annotations__["data"] = spec.schema
        execute.__name__ = spec.name
        return execute

    for name, spec in OPERATIONS.items():
        app.add_api_route(
            f"/v1/tools/{name}",
            tool_endpoint(spec),
            methods=["POST"],
            operation_id=name,
            description=spec.description,
            tags=["marketing"],
        )

    @app.get("/v1/tools", tags=["marketing"])
    async def tools(principal: Principal = Depends(get_principal)):
        return {
            "tools": [
                {
                    "name": o.name,
                    "description": o.description,
                    "scope": o.scope,
                    "credits": o.credits,
                    "background": o.background,
                    "input_schema": o.schema.model_json_schema(),
                }
                for o in OPERATIONS.values()
                if "*" in principal.scopes or o.scope in principal.scopes
            ]
        }

    @app.get("/v1/jobs/{job_id}", tags=["jobs"])
    async def job_status(job_id: str, principal: Principal = Depends(get_principal)):
        return await Service(runtime).execute(principal, "get_job_status", {"id": job_id})

    @app.get("/v1/campaigns/{campaign_id}", tags=["campaigns"])
    async def campaign(campaign_id: str, principal: Principal = Depends(get_principal)):
        return await Service(runtime).execute(principal, "get_campaign", {"id": campaign_id})

    @app.get("/v1/usage", tags=["usage"])
    async def usage(principal: Principal = Depends(get_principal)):
        return await Service(runtime).execute(principal, "get_balance", {})

    @app.post("/webhooks/stripe", tags=["webhooks"])
    async def stripe_webhook(request: Request):
        from growthos.billing import Billing

        return Billing(runtime).receive_webhook(
            await request.body(), request.headers.get("stripe-signature", "")
        )

    @app.post("/webhooks/{provider}", tags=["webhooks"])
    async def social_webhook(provider: str, request: Request):
        if provider not in ("post-upload", "post-for-me"):
            raise DomainError("not_found", "Unknown webhook provider", 404)
        raw = await request.body()
        adapter = runtime.provider(provider)
        if not adapter.verify_webhook(raw, request.headers):
            raise DomainError("invalid_signature", "Webhook authentication failed", 401)
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError()
        except (ValueError, UnicodeDecodeError):
            raise DomainError("invalid_payload", "Webhook payload must be a JSON object") from None
        identity = hashlib.sha256(provider.encode() + b":" + raw).hexdigest()
        try:
            with runtime.session_factory() as db, db.begin():
                if db.get(WebhookReceipt, identity):
                    return {"accepted": True, "duplicate": True}
                db.add(WebhookReceipt(id=identity, provider=provider, payload=payload))
            return {"accepted": True, "receipt_id": identity}
        except IntegrityError:
            return {"accepted": True, "duplicate": True}

    @app.get("/connect/complete", response_class=HTMLResponse, include_in_schema=False)
    async def connection_complete():
        # Provider URL query parameters never authorize or choose a tenant/profile.
        return HTMLResponse(
            "<h1>Account authorization returned</h1><p>Return to your assistant and run sync_accounts. "
            "The service will verify the connection directly with the provider.</p><a href='/console'>Return to workspace</a>"
        )

    @app.get("/billing/return", response_class=HTMLResponse, include_in_schema=False)
    async def billing_return():
        return HTMLResponse(
            "<h1>Billing return</h1><p>Payment status is confirmed by a signed provider webhook. "
            "A redirect alone does not activate a subscription.</p><a href='/console'>Check workspace usage</a>"
        )

    @app.get("/r/{token}", include_in_schema=False)
    async def redirect(token: str, request: Request):
        _throttle(runtime, "track", request.client.host if request.client else "unknown", 120, 60)
        with runtime.session_factory() as db, db.begin():
            link = db.scalar(select(TrackingLink).where(TrackingLink.token == token))
            if not link or db.get(Tenant, link.tenant_id).status == "deleted":
                raise DomainError("not_found", "Link not found", 404)
            visitor = request.cookies.get("growthos_visit") or secrets.token_urlsafe(18)
            key = hashlib.sha256(f"{link.id}:{visitor}:{int(time.time()) // 3600}".encode()).hexdigest()
            exists = db.scalar(
                select(Event).where(Event.tenant_id == link.tenant_id, Event.external_id == key)
            )
            if not exists:
                db.add(
                    Event(
                        tenant_id=link.tenant_id,
                        external_id=key,
                        kind="visit",
                        campaign_id=link.campaign_id,
                        data={
                            "link_id": link.id,
                            "cohort": link.cohort,
                            "measurement": "redirect_visit_not_verified_person",
                        },
                    )
                )
            response = RedirectResponse(link.target_url, status_code=302)
            response.set_cookie(
                "growthos_visit",
                visitor,
                max_age=86400,
                httponly=True,
                secure=runtime.settings.environment == "production",
                samesite="lax",
            )
            from growthos.attribution import sign_link

            response.set_cookie(
                "growthos_attribution",
                sign_link(runtime, link),
                max_age=30 * 86400,
                httponly=True,
                secure=runtime.settings.environment == "production",
                samesite="lax",
            )
            return response

    def public_asset(db, token):
        asset = db.scalar(select(Asset).where(Asset.public_token == token))
        if not asset or db.get(Tenant, asset.tenant_id).status == "deleted":
            raise DomainError("not_found", "Artifact not found", 404)
        return asset

    @app.get("/artifacts/{token}/{filename}", include_in_schema=False)
    async def artifact(token: str, filename: str):
        with runtime.session_factory() as db:
            asset = public_asset(db, token)
            files = asset.content.get("files", [])
            file = next((f for f in files if f["filename"] == filename), None)
            if not file:
                raise DomainError("not_found", "Artifact file not found", 404)
            base = (runtime.settings.asset_dir / asset.tenant_id).resolve()
            path = (base / file["storage_key"]).resolve()
            if not path.is_relative_to(base) or not path.is_file():
                raise DomainError("not_found", "Artifact file not found", 404)
            mime = file.get("mime") or mimetypes.guess_type(filename)[0] or "application/octet-stream"
            if mime.startswith("text/html"):
                content = path.read_text()
                content = inject_lead_form(content, token)
                return HTMLResponse(content, headers=html_headers(content, public=True))
            return FileResponse(
                path,
                media_type=mime,
                headers={
                    "Cache-Control": "private, max-age=300",
                    "Content-Security-Policy": "default-src 'none'; sandbox",
                },
            )

    @app.get("/p/{token}", include_in_schema=False)
    async def page(token: str):
        with runtime.session_factory() as db:
            asset = public_asset(db, token)
            file = next(
                (f for f in asset.content.get("files", []) if f.get("mime", "").startswith("text/html")), None
            )
            if not file:
                raise DomainError("not_found", "Public page not found", 404)
        return await artifact(token, file["filename"])

    @app.post("/forms/{token}", include_in_schema=False)
    async def lead_form(token: str, request: Request):
        _throttle(runtime, "lead_form", request.client.host if request.client else "unknown", 8, 3600)
        from email_validator import validate_email, EmailNotValidError

        form = await request.form()
        if form.get("website_check"):
            return {"received": True}
        try:
            email = validate_email(str(form.get("email", "")), check_deliverability=False).normalized.lower()
        except EmailNotValidError:
            raise DomainError("invalid_email", "Enter a valid email address") from None
        with runtime.session_factory() as db, db.begin():
            asset = public_asset(db, token)
            lead = db.scalar(select(Lead).where(Lead.tenant_id == asset.tenant_id, Lead.email == email))
            if not lead:
                lead = Lead(
                    tenant_id=asset.tenant_id,
                    email=email,
                    name=str(form.get("name", ""))[:180],
                    attribution={"asset_id": asset.id, "campaign_id": asset.campaign_id},
                )
                db.add(lead)
                db.flush()
            lead_id = lead.id
        if form.get("marketing_consent") == "yes":
            await request_verification(runtime, lead_id)
        content = "<h1>Thank you</h1><p>Your enquiry has been recorded. Marketing email requires a separate confirmation sent to your mailbox.</p>"
        return HTMLResponse(content, headers={**html_headers(content), "Cache-Control": "no-store"})

    @app.get("/consent/{token}", response_class=HTMLResponse, include_in_schema=False)
    async def consent_page(token: str):
        with runtime.session_factory() as db:
            _, tenant = lookup_enrollment(db, token)
            name = html.escape(tenant.name)
        content = (
            f"<h1>Email preferences for {name}</h1><form method='post'><p>Request a verification email. "
            "Marketing stays disabled until you confirm the link sent to your mailbox.</p>"
            "<button name='confirm' value='yes'>Send verification email</button></form>"
        )
        return HTMLResponse(content, headers={**html_headers(content), "Cache-Control": "no-store"})

    @app.post("/consent/{token}", include_in_schema=False)
    async def confirm_consent(token: str, request: Request):
        form = await request.form()
        if form.get("confirm") != "yes":
            raise DomainError("consent_required", "Explicit consent is required")
        _throttle(runtime, "consent_request", request.client.host if request.client else "unknown", 8, 3600)
        with runtime.session_factory() as db:
            lead, _ = lookup_enrollment(db, token)
            lead_id = lead.id
        await request_verification(runtime, lead_id)
        content = "<h1>Request recorded</h1><p>If email delivery is available, check your mailbox for a separate confirmation. This page has not enabled marketing.</p>"
        return HTMLResponse(content, headers={**html_headers(content), "Cache-Control": "no-store"})

    @app.get("/confirm-email/{token}", response_class=HTMLResponse, include_in_schema=False)
    async def email_confirmation_page(token: str):
        with runtime.session_factory() as db:
            _, _, tenant = lookup_confirmation(db, runtime, token)
            name = html.escape(tenant.name)
        content = (
            f"<h1>Confirm email updates from {name}</h1><form method='post'><p>I agree to receive marketing "
            "emails from this business and can unsubscribe at any time.</p>"
            "<button name='confirm' value='yes'>Confirm email subscription</button></form>"
        )
        return HTMLResponse(content, headers={**html_headers(content), "Cache-Control": "no-store"})

    @app.post("/confirm-email/{token}", include_in_schema=False)
    async def verify_email_confirmation(token: str, request: Request):
        form = await request.form()
        if form.get("confirm") != "yes":
            raise DomainError("consent_required", "Explicit confirmation is required")
        confirm_email(runtime, token)
        content = "<h1>Email subscription confirmed</h1><p>You can unsubscribe using the link in every marketing email.</p>"
        return HTMLResponse(content, headers={**html_headers(content), "Cache-Control": "no-store"})

    @app.api_route("/unsubscribe/{token}", methods=["GET", "POST"], include_in_schema=False)
    async def unsubscribe(token: str, request: Request):
        with runtime.session_factory() as db, db.begin():
            lead, _ = lookup_enrollment(db, token)
            if request.method == "POST":
                suppress_lead(db, lead)
                content = "<h1>Unsubscribed</h1><p>No further marketing email will be sent.</p>"
                return HTMLResponse(content, headers={**html_headers(content), "Cache-Control": "no-store"})
        content = (
            "<h1>Email preferences</h1><form method='post'><button>Unsubscribe from marketing</button></form>"
        )
        return HTMLResponse(content, headers={**html_headers(content), "Cache-Control": "no-store"})

    @app.get("/experiments/{experiment_id}/assign", include_in_schema=False)
    async def assign(experiment_id: str, request: Request):
        with runtime.session_factory() as db, db.begin():
            ex = db.get(Experiment, experiment_id)
            if (
                not ex
                or ex.status != "active"
                or len(ex.variants) < 2
                or db.get(Tenant, ex.tenant_id).status == "deleted"
            ):
                raise DomainError("not_found", "Experiment not found", 404)
            visitor = request.cookies.get("growthos_experiment") or secrets.token_urlsafe(18)
            key = digest({"experiment": ex.id, "visitor": visitor})
            variant = sorted(ex.variants)[int(key, 16) % len(ex.variants)]
            if not db.scalar(select(Event).where(Event.tenant_id == ex.tenant_id, Event.external_id == key)):
                db.add(
                    Event(
                        tenant_id=ex.tenant_id,
                        external_id=key,
                        kind="experiment_exposure",
                        data={"experiment_id": ex.id, "variant": variant},
                    )
                )
            response = JSONResponse(
                {"experiment_id": ex.id, "variant": variant, "content": ex.variants[variant]}
            )
            response.set_cookie(
                "growthos_experiment",
                visitor,
                httponly=True,
                samesite="lax",
                secure=runtime.settings.environment == "production",
                max_age=86400 * 30,
            )
            return response

    @app.post("/public/audit", tags=["public tools"])
    async def free_audit(request: Request):
        _throttle(runtime, "free_audit", request.client.host if request.client else "unknown", 5, 3600)
        try:
            payload = await request.json()
        except ValueError:
            raise DomainError("invalid_input", "Expected JSON") from None
        url = payload.get("url") if isinstance(payload, dict) else None
        if not isinstance(url, str) or len(url) > 2000:
            raise DomainError("invalid_input", "Provide a public website URL")
        from growthos.intelligence import EngineConfig, MarketingEngine

        engine = MarketingEngine(EngineConfig(asset_dir=runtime.settings.asset_dir / "public"))
        try:
            result = await engine.audit(url)
        except Exception as exc:
            raise DomainError(
                getattr(exc, "code", "audit_failed"), "Website could not be safely audited", 422
            ) from None
        return {"audit": result, "next_step": "/console", "generated_by": "deterministic_website_checks"}

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    @app.get("/console", response_class=HTMLResponse, include_in_schema=False)
    async def console():
        from growthos.portal import portal_html

        content = portal_html(runtime.settings)
        return HTMLResponse(content, headers=html_headers(content))

    @app.get("/portal.js", include_in_schema=False)
    async def console_js():
        from growthos.portal import PORTAL_JS

        return Response(PORTAL_JS, media_type="application/javascript")

    # Mount last: MCP at /mcp, while FastAPI owns the explicit REST/OAuth routes.
    app.mount("/", mcp_app)
    return app


def inject_lead_form(content, token):
    if "data-growthos-lead-form" in content:
        return content
    safe_token = html.escape(token, quote=True)
    form = (
        f"<section><h2>Get in touch</h2><form method='post' action='/forms/{safe_token}'>"
        "<label>Name <input name='name' maxlength='180'></label>"
        "<label>Email <input name='email' type='email' required></label>"
        "<input name='website_check' tabindex='-1' aria-hidden='true' style='display:none'>"
        "<label><input type='checkbox' name='marketing_consent' value='yes'> I agree to receive marketing emails from this business and can unsubscribe.</label>"
        "<button type='submit'>Send enquiry</button></form></section>"
    )
    return content.replace("</body>", form + "</body>") if "</body>" in content else content + form


app = create_app()
