import base64
import hashlib
import json
import re
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from growthos.auth import (
    authenticate_token,
    auth_router,
    create_user,
    mcp_resource,
    oauth_router,
)
from growthos.auth_models import APIKey, OAuthToken
from growthos.config import Settings
from growthos.db import Base
from growthos.models import Tenant, TrackingLink
from growthos.runtime import Runtime


@pytest.fixture
def auth_runtime(tmp_path):
    runtime = Runtime(
        Settings(
            database_url=f"sqlite:///{tmp_path / 'auth.db'}",
            asset_dir=tmp_path / "assets",
            public_base_url="http://testserver",
            allowed_hosts=["testserver"],
            allowed_origins=["http://testserver"],
        )
    )
    Base.metadata.create_all(runtime.engine)
    yield runtime
    runtime.engine.dispose()


@pytest.fixture
def auth_app(auth_runtime):
    app = FastAPI()
    app.state.runtime = auth_runtime
    app.include_router(auth_router)
    app.include_router(oauth_router)
    return app


@pytest.fixture
def owner(auth_runtime):
    return create_user(
        auth_runtime, email="owner@example.com", password="correct horse battery staple", business_name="One"
    )


def headers(owner):
    return {"Authorization": "Bearer " + owner["access_token"]}


@pytest.mark.asyncio
async def test_signup_login_key_rotation_revoke_and_tenant_binding(auth_app, auth_runtime):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://testserver"
    ) as client:
        first = await client.post(
            "/v1/auth/signup",
            json={"email": "one@example.com", "password": "test-password-is-long", "business_name": "First"},
        )
        assert first.status_code == 201
        a = first.json()
        second = await client.post(
            "/v1/auth/signup",
            json={"email": "two@example.com", "password": "test-password-is-long", "business_name": "Second"},
        )
        b = second.json()
        principal = await authenticate_token(auth_runtime, a["access_token"])
        assert principal.tenant_id == a["tenant_id"] != b["tenant_id"]
        stolen_selector = await client.post(
            "/v1/auth/login",
            json={
                "email": "one@example.com",
                "password": "test-password-is-long",
                "tenant_id": b["tenant_id"],
            },
        )
        assert stolen_selector.status_code == 403
        listed = (await client.get("/v1/auth/keys", headers=headers(a))).json()
        assert len(listed) == 1
        assert "token_hash" not in listed[0] and "access_token" not in listed[0]
        assert (await client.delete(f"/v1/auth/keys/{b['key_id']}", headers=headers(a))).status_code == 404
        rotated = await client.post(f"/v1/auth/keys/{a['key_id']}/rotate", headers=headers(a))
        assert rotated.status_code == 200
        assert (await client.get("/v1/auth/me", headers=headers(a))).status_code == 401
        new = {"access_token": rotated.json()["access_token"]}
        assert (await client.get("/v1/auth/me", headers=headers(new))).status_code == 200
        assert (
            await client.delete(f"/v1/auth/keys/{rotated.json()['id']}", headers=headers(new))
        ).status_code == 204
        assert (await client.get("/v1/auth/me", headers=headers(new))).status_code == 401
    with auth_runtime.session_factory() as db:
        records = db.scalars(select(APIKey)).all()
        assert all(not k.token_hash.startswith("gsk_") for k in records)


@pytest.mark.asyncio
async def test_scope_attenuation_and_membership_revocation(auth_app, auth_runtime, owner):
    colleague = create_user(
        auth_runtime,
        email="colleague@example.com",
        password="another long safe password",
        business_name="Second",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://testserver"
    ) as client:
        created = await client.post(
            "/v1/auth/keys", headers=headers(owner), json={"name": "Read only", "scopes": ["marketing:read"]}
        )
        readonly = {"access_token": created.json()["access_token"]}
        assert (
            await client.post("/v1/auth/keys", headers=headers(readonly), json={"scopes": ["*"]})
        ).status_code == 403
        assert (
            await client.post("/v1/auth/keys", headers=headers(readonly), json={"scopes": ["marketing:read"]})
        ).status_code == 403
        assert (
            await client.delete(f"/v1/auth/keys/{owner['key_id']}", headers=headers(readonly))
        ).status_code == 403
        assert (await client.get("/v1/auth/members", headers=headers(readonly))).status_code == 403
        assigned = await client.post(
            "/v1/auth/members",
            headers=headers(owner),
            json={"email": "colleague@example.com", "role": "viewer"},
        )
        assert assigned.status_code == 200
        login = await client.post(
            "/v1/auth/login",
            json={
                "email": "colleague@example.com",
                "password": "another long safe password",
                "tenant_id": owner["tenant_id"],
            },
        )
        scoped = login.json()
        assert scoped["scopes"] == ["marketing:read"]
        await client.delete(f"/v1/auth/members/{assigned.json()['id']}", headers=headers(owner))
        assert (await client.get("/v1/auth/me", headers=headers(scoped))).status_code == 401
        # The colleague's independent owner workspace remains accessible.
        assert (await client.get("/v1/auth/me", headers=headers(colleague))).status_code == 200


async def begin_oauth(client, runtime, scopes="marketing:read marketing:write"):
    registration = await client.post(
        "/oauth/register",
        json={"client_name": "Steward test", "redirect_uris": ["http://127.0.0.1:4471/callback"]},
    )
    assert registration.status_code == 201
    client_id = registration.json()["client_id"]
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": "http://127.0.0.1:4471/callback",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": mcp_resource(runtime),
        "scope": scopes,
        "state": "unpredictable-client-state",
    }
    authorization = await client.get("/oauth/authorize", params=params)
    assert authorization.status_code == 200
    request_id = re.search(r'name="request_id" value="([^"]+)"', authorization.text).group(1)
    csrf = re.search(r'name="csrf" value="([^"]+)"', authorization.text).group(1)
    return client_id, verifier, params, request_id, csrf


async def grant_code(client, runtime):
    client_id, verifier, params, request_id, csrf = await begin_oauth(client, runtime)
    consent = await client.post(
        "/oauth/consent",
        headers={"Origin": "http://testserver"},
        data={
            "request_id": request_id,
            "csrf": csrf,
            "decision": "allow",
            "email": "owner@example.com",
            "password": "correct horse battery staple",
        },
    )
    assert consent.status_code == 303, consent.text
    query = parse_qs(urlsplit(consent.headers["location"]).query)
    assert query["state"] == ["unpredictable-client-state"]
    assert query["iss"] == ["http://testserver"]
    return {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": query["code"][0],
        "redirect_uri": params["redirect_uri"],
        "code_verifier": verifier,
        "resource": mcp_resource(runtime),
    }


@pytest.mark.asyncio
async def test_oauth_pkce_resource_binding_single_use_and_refresh_reuse(auth_app, auth_runtime, owner):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://testserver"
    ) as client:
        exchange = await grant_code(client, auth_runtime)
        bad = {**exchange, "code_verifier": "z" * 64}
        assert (await client.post("/oauth/token", data=bad)).status_code == 400
        assert (
            await client.post("/oauth/token", data={**exchange, "resource": "https://other.example/mcp"})
        ).status_code == 400
        response = await client.post("/oauth/token", data=exchange)
        assert response.status_code == 200, response.text
        pair = response.json()
        principal = await authenticate_token(auth_runtime, pair["access_token"], "mcp")
        assert principal.tenant_id == owner["tenant_id"]
        assert principal.scopes == frozenset({"marketing:read", "marketing:write"})
        assert response.headers["cache-control"] == "no-store"
        refresh = {
            "grant_type": "refresh_token",
            "client_id": exchange["client_id"],
            "refresh_token": pair["refresh_token"],
            "resource": mcp_resource(auth_runtime),
        }
        assert (
            await client.post("/oauth/token", data={**refresh, "scope": "tenant:manage"})
        ).status_code == 400
        rotated = await client.post("/oauth/token", data=refresh)
        assert rotated.status_code == 200
        replacement = rotated.json()
        assert replacement["refresh_token"] != pair["refresh_token"]
        # Reusing the old refresh token invalidates the entire grant family.
        assert (await client.post("/oauth/token", data=refresh)).status_code == 400
        with pytest.raises(HTTPException):
            await authenticate_token(auth_runtime, replacement["access_token"], "mcp")
        assert (await client.post("/oauth/token", data=exchange)).status_code == 400
        with auth_runtime.session_factory() as db:
            assert all(t.revoked_at is not None for t in db.scalars(select(OAuthToken)).all())


@pytest.mark.asyncio
async def test_oauth_consent_csrf_redirect_and_downgrade_rejected(auth_app, auth_runtime, owner):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://testserver"
    ) as client:
        assert (
            await client.post("/oauth/register", json={"redirect_uris": ["http://evil.example/callback"]})
        ).status_code == 400
        assert (
            await client.post("/oauth/register", json={"redirect_uris": ["https://good.example/#secret"]})
        ).status_code == 400
        assert (
            await client.post(
                "/oauth/register", json={"redirect_uris": ["https://good.example/callback"], "grant_types": 1}
            )
        ).status_code == 400
        _, _, params, request_id, csrf = await begin_oauth(client, auth_runtime)
        assert (
            await client.get("/oauth/authorize", params={**params, "redirect_uri": "https://evil.example/"})
        ).status_code == 400
        assert (
            await client.get("/oauth/authorize", params={**params, "code_challenge_method": "plain"})
        ).status_code == 400
        form = {
            "request_id": request_id,
            "csrf": csrf,
            "decision": "allow",
            "email": "owner@example.com",
            "password": "correct horse battery staple",
        }
        assert (
            await client.post("/oauth/consent", headers={"Origin": "https://evil.example"}, data=form)
        ).status_code == 403
        assert (await client.post("/oauth/consent", data={**form, "csrf": "wrong"})).status_code == 403
        assert (
            await client.post("/oauth/consent", data={**form, "csrf": "\u00e9-invalid"})
        ).status_code == 403
        denied = await client.post("/oauth/consent", data={**form, "decision": "deny"})
        assert denied.status_code == 303
        assert parse_qs(urlsplit(denied.headers["location"]).query)["error"] == ["access_denied"]
        assert (await client.post("/oauth/consent", data=form)).status_code == 403


@pytest.mark.asyncio
async def test_bad_login_throttled_without_account_existence_leak(auth_app, auth_runtime, owner):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://testserver"
    ) as client:
        bad = await client.post("/v1/auth/login", json={"email": "owner@example.com", "password": "bad"})
        absent = await client.post("/v1/auth/login", json={"email": "absent@example.com", "password": "bad"})
        assert bad.status_code == absent.status_code == 401
        assert bad.json() == absent.json()
        for _ in range(15):
            last = await client.post("/v1/auth/login", json={"email": "owner@example.com", "password": "bad"})
        assert last.status_code == 429
        assert "retry-after" in last.headers


@pytest.mark.asyncio
async def test_external_jwt_requires_verified_server_owned_binding(
    auth_app, auth_runtime, owner, monkeypatch
):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private.public_key()))
    jwk.update({"kid": "trusted", "use": "sig"})
    auth_runtime.settings.jwt_issuer = "https://identity.example"
    auth_runtime.settings.jwt_audience = "growthos-api"
    auth_runtime.settings.jwt_jwks_url = "https://identity.example/jwks"
    auth_runtime._auth_jwks = (time.time() + 3600, [jwk])

    def token(**overrides):
        claims = {
            "sub": "external-user",
            "iss": "https://identity.example",
            "aud": "growthos-api",
            "exp": int(time.time()) + 300,
            "scope": "marketing:read",
            "tenant_id": "attacker-controlled",
            **overrides,
        }
        return jwt.encode(claims, private, algorithm="RS256", headers={"kid": "trusted"})

    with pytest.raises(HTTPException):
        await authenticate_token(auth_runtime, token())
    with monkeypatch.context() as network:

        def forbidden_fetch(*args, **kwargs):
            raise AssertionError("An unknown key ID must not bypass the JWKS cache")

        network.setattr("growthos.auth.httpx.AsyncClient", forbidden_fetch)
        unknown_key = jwt.encode(
            {
                "sub": "user",
                "iss": "https://identity.example",
                "aud": "growthos-api",
                "exp": int(time.time()) + 300,
            },
            private,
            algorithm="RS256",
            headers={"kid": "unknown"},
        )
        with pytest.raises(HTTPException):
            await authenticate_token(auth_runtime, unknown_key)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://testserver"
    ) as client:
        linked = await client.post(
            "/v1/auth/identities", headers=headers(owner), json={"access_token": token()}
        )
        assert linked.status_code == 201
        principal = await authenticate_token(auth_runtime, token())
        assert principal.tenant_id == owner["tenant_id"]
        assert principal.scopes == frozenset({"marketing:read"})
        with pytest.raises(HTTPException):
            await authenticate_token(auth_runtime, token(aud="other-api"))
        with pytest.raises(HTTPException):
            await authenticate_token(auth_runtime, token(exp=int(time.time()) - 60))
        # Remote MCP requires its exact resource audience, not a generic VUMYO token.
        with pytest.raises(HTTPException):
            await authenticate_token(auth_runtime, token(), "mcp")
        assert (
            await authenticate_token(auth_runtime, token(aud=mcp_resource(auth_runtime)), "mcp")
        ).tenant_id == owner["tenant_id"]
        await client.delete(f"/v1/auth/identities/{linked.json()['id']}", headers=headers(owner))
        with pytest.raises(HTTPException):
            await authenticate_token(auth_runtime, token())


@pytest.mark.asyncio
async def test_signup_rejects_forged_privileges_and_weak_password(auth_app):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://testserver"
    ) as client:
        base = {"email": "test@example.com", "password": "not-a-short-password", "business_name": "A"}
        assert (await client.post("/v1/auth/signup", json={**base, "scopes": ["*"]})).status_code == 422
        assert (await client.post("/v1/auth/signup", json={**base, "password": "short"})).status_code == 422
        assert (await client.post("/v1/auth/signup", json={**base, "tenant_id": "other"})).status_code == 422


@pytest.mark.asyncio
async def test_signup_accepts_only_signed_unexpired_tracking_cookie(
    auth_app, auth_runtime, owner, monkeypatch
):
    from growthos.attribution import sign_link

    with auth_runtime.session_factory() as db, db.begin():
        link = TrackingLink(
            tenant_id=owner["tenant_id"], target_url="https://example.com", cohort="organic-calculator"
        )
        db.add(link)
        db.flush()
        signed = sign_link(auth_runtime, link)
        link_id = link.id
        with monkeypatch.context() as clock:
            clock.setattr("growthos.attribution.time.time", lambda: 0)
            expired = sign_link(auth_runtime, link)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=auth_app), base_url="http://testserver"
    ) as client:
        credentials = []
        for index, cookie in enumerate([signed, signed + "corrupt", expired]):
            client.cookies.set("growthos_attribution", cookie)
            response = await client.post(
                "/v1/auth/signup",
                json={
                    "email": f"customer{index}@example.com",
                    "password": "new-customer-safe-password",
                    "business_name": "Customer",
                },
            )
            assert response.status_code == 201
            credentials.append(response.json())
        # The source and cohort are never accepted as unsigned user input.
        forged = await client.post(
            "/v1/auth/signup",
            json={
                "email": "forged@example.com",
                "password": "safe-long-password",
                "business_name": "Forged",
                "attribution": {"source_tenant_id": owner["tenant_id"], "cohort": "organic-calculator"},
            },
        )
        assert forged.status_code == 422
    with auth_runtime.session_factory() as db:
        attributed = db.get(Tenant, credentials[0]["tenant_id"]).attribution
        assert attributed["tracking_link_id"] == link_id
        assert attributed["source_tenant_id"] == owner["tenant_id"]
        assert attributed["cohort"] == "organic-calculator"
        assert attributed["model"] == "signed_first_party_last_click"
        assert db.get(Tenant, credentials[1]["tenant_id"]).attribution == {}
        assert db.get(Tenant, credentials[2]["tenant_id"]).attribution == {}
        assert db.get(Tenant, owner["tenant_id"]).attribution == {}
