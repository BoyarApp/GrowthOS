"""Tenant-bound API credentials and OAuth authorization-code/PKCE support.

The OAuth UI authenticates the owner and obtains per-client consent. No external
identity claim or MCP argument can select a workspace without a membership.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
import secrets
import time
from dataclasses import dataclass
from typing import Annotated
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from growthos.auth_models import (
    APIKey,
    AuthRateLimit,
    ExternalIdentity,
    Membership,
    OAuthAuthorization,
    OAuthClient,
    OAuthCode,
    OAuthToken,
    User,
)
from growthos.consent_models import ConsentChallenge
from growthos.models import AuditLog, Tenant, UsageEntry


SCOPES = frozenset(
    {
        "marketing:read",
        "marketing:write",
        "marketing:execute",
        "billing:manage",
        "tenant:manage",
    }
)
auth_router = APIRouter(prefix="/v1/auth", tags=["Authentication"])
oauth_router = APIRouter(tags=["OAuth"])
ROLE_SCOPES = {
    "owner": frozenset({"*"}),
    "admin": SCOPES,
    "marketer": frozenset({"marketing:read", "marketing:write", "marketing:execute"}),
    "viewer": frozenset({"marketing:read"}),
}


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    actor_id: str
    scopes: frozenset[str]
    channel: str = "api"
    credential_id: str | None = None

    def require(self, scope: str) -> None:
        if "*" not in self.scopes and scope not in self.scopes:
            raise HTTPException(403, "Insufficient scope")


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)


class SignupInput(StrictInput):
    email: str = Field(max_length=320)
    password: str = Field(min_length=12, max_length=1024)
    business_name: str = Field(min_length=1, max_length=180)

    @field_validator("email")
    @classmethod
    def valid_email(cls, value):
        return normalize_email(value)

    @field_validator("business_name")
    @classmethod
    def valid_name(cls, value):
        if not value.strip():
            raise ValueError("Business name is required")
        return value.strip()


class LoginInput(StrictInput):
    email: str = Field(max_length=320)
    password: str = Field(min_length=1, max_length=1024)
    tenant_id: str | None = Field(default=None, max_length=36)


class KeyInput(StrictInput):
    name: str = Field(default="API integration", min_length=1, max_length=100)
    scopes: list[str] = Field(default_factory=lambda: ["marketing:read"], min_length=1, max_length=10)
    expires_in_days: int | None = Field(default=90, ge=1, le=365)


class MemberInput(StrictInput):
    email: str = Field(max_length=320)
    role: str = "marketer"


class IdentityInput(StrictInput):
    access_token: str = Field(min_length=20, max_length=16000)


def normalize_email(value: str) -> str:
    value = value.strip().casefold()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value) or len(value) > 320:
        raise ValueError("A valid email address is required")
    return value


def digest(runtime, value: str) -> str:
    pepper = runtime.settings.api_key_pepper or runtime.settings.auth_secret
    return hmac.new(pepper.encode(), value.encode(), hashlib.sha256).hexdigest()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    result = hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    return "scrypt$16384$8$1$" + salt.hex() + "$" + result.hex()


def check_password(password: str, encoded: str) -> bool:
    try:
        kind, n, r, p, salt, expected = encoded.split("$")
        if kind != "scrypt" or (n, r, p) != ("16384", "8", "1") or len(password) > 1024:
            return False
        result = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32)
        return hmac.compare_digest(result.hex(), expected)
    except (ValueError, TypeError):
        return False


_DUMMY_PASSWORD = "scrypt$16384$8$1$" + "00" * 16 + "$" + "00" * 32


def mcp_resource(runtime) -> str:
    return runtime.settings.public_base_url.rstrip("/") + "/mcp"


def _unauthorized(runtime) -> HTTPException:
    url = runtime.settings.public_base_url.rstrip("/") + "/.well-known/oauth-protected-resource/mcp"
    return HTTPException(
        401,
        "Invalid or expired credentials",
        headers={
            "WWW-Authenticate": f'Bearer resource_metadata="{url}"',
        },
    )


def _scope_intersection(left, right) -> frozenset[str]:
    left, right = frozenset(left), frozenset(right)
    if "*" in left:
        return right
    if "*" in right:
        return left
    return left & right


def _membership(db, user_id: str, tenant_id: str) -> Membership | None:
    membership = db.scalar(
        select(Membership).where(
            Membership.user_id == user_id,
            Membership.tenant_id == tenant_id,
            Membership.active.is_(True),
        )
    )
    tenant, user = db.get(Tenant, tenant_id), db.get(User, user_id)
    if (
        not membership
        or not user
        or not user.active
        or not tenant
        or tenant.status not in {"active", "paused"}
    ):
        return None
    return membership


def _select_membership(db, user_id: str, tenant_id: str | None) -> Membership:
    if tenant_id:
        membership = _membership(db, user_id, tenant_id)
        if not membership:
            raise HTTPException(403, "Workspace is not available to this account")
        return membership
    memberships = db.scalars(
        select(Membership).where(
            Membership.user_id == user_id,
            Membership.active.is_(True),
        )
    ).all()
    memberships = [m for m in memberships if _membership(db, user_id, m.tenant_id)]
    if len(memberships) != 1:
        raise HTTPException(
            409,
            {
                "code": "workspace_required",
                "message": "Select a workspace",
                "workspaces": [
                    {"id": m.tenant_id, "name": db.get(Tenant, m.tenant_id).name} for m in memberships
                ],
            },
        )
    return memberships[0]


def _throttle(runtime, category: str, source: str, limit: int, seconds: int = 900) -> None:
    now = int(time.time())
    key = digest(runtime, f"rate:{category}:{source}")
    with runtime.session_factory() as db:
        row = db.scalar(select(AuthRateLimit).where(AuthRateLimit.key == key).with_for_update())
        if row is None:
            row = AuthRateLimit(key=key, window_start=now, attempts=0)
            db.add(row)
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                row = db.scalar(select(AuthRateLimit).where(AuthRateLimit.key == key).with_for_update())
        if row.window_start + seconds <= now:
            row.window_start, row.attempts = now, 0
        row.attempts += 1
        attempts, retry_after = row.attempts, max(1, row.window_start + seconds - now)
        db.commit()
    if attempts > limit:
        raise HTTPException(
            429, "Too many authentication attempts", headers={"Retry-After": str(retry_after)}
        )


def _peer(request) -> str:
    # Do not trust arbitrary X-Forwarded-For headers. Proxy trust belongs in ASGI server configuration.
    return request.client.host if request.client else "unknown"


def _audit(db, principal: Principal, action: str, entity_id: str | None = None, **data):
    db.add(
        AuditLog(
            tenant_id=principal.tenant_id,
            actor_id=principal.actor_id,
            action=action,
            entity_id=entity_id,
            channel=principal.channel,
            data=data,
        )
    )


def revoke_workspace_identity(db, tenant_id: str) -> None:
    """Revoke a deleted workspace while preserving identities used by other workspaces."""
    now = int(time.time())
    db.execute(delete(ConsentChallenge).where(ConsentChallenge.tenant_id == tenant_id))
    members = db.scalars(select(Membership).where(Membership.tenant_id == tenant_id)).all()
    db.execute(update(APIKey).where(APIKey.tenant_id == tenant_id).values(revoked_at=now))
    db.execute(update(OAuthToken).where(OAuthToken.tenant_id == tenant_id).values(revoked_at=now))
    db.execute(
        update(OAuthCode).where(OAuthCode.tenant_id == tenant_id).values(expires_at=now, consumed_at=now)
    )
    db.execute(delete(ExternalIdentity).where(ExternalIdentity.tenant_id == tenant_id))
    for member in members:
        member.active = False
        other = db.scalar(
            select(Membership.id)
            .join(Tenant, Tenant.id == Membership.tenant_id)
            .where(
                Membership.user_id == member.user_id,
                Membership.tenant_id != tenant_id,
                Membership.active.is_(True),
                Tenant.status.in_(["active", "paused"]),
            )
            .limit(1)
        )
        if not other:
            user = db.get(User, member.user_id)
            if user:
                user.active = False
                user.email = f"deleted-{user.id}@invalid.example"
                user.password_hash = "disabled"


def issue_api_key(
    db,
    runtime,
    user_id: str,
    tenant_id: str,
    *,
    name="API integration",
    scopes=None,
    expires_at: int | None = None,
) -> tuple[APIKey, str]:
    raw = "gsk_" + secrets.token_urlsafe(36)
    key = APIKey(
        user_id=user_id,
        tenant_id=tenant_id,
        name=name,
        prefix=raw[:12],
        token_hash=digest(runtime, raw),
        scopes=list(scopes or ["*"]),
        expires_at=expires_at,
    )
    db.add(key)
    db.flush()
    return key, raw


def create_user(runtime, *, email: str, password: str, business_name: str) -> dict:
    """Transactional signup used by HTTP and CLI. Returns a one-time API credential."""
    data = SignupInput(email=email, password=password, business_name=business_name)
    with runtime.session_factory() as db:
        if db.scalar(select(User).where(User.email == data.email)):
            raise HTTPException(409, "Account cannot be created; use an existing account if registered")
        user = User(email=data.email, password_hash=hash_password(data.password))
        tenant = Tenant(name=data.business_name, credits=runtime.settings.signup_initial_credits)
        db.add_all([user, tenant])
        try:
            db.flush()
            db.add(Membership(user_id=user.id, tenant_id=tenant.id, role="owner", scopes=["*"]))
            key, raw = issue_api_key(
                db, runtime, user.id, tenant.id, name="Initial key", expires_at=int(time.time()) + 90 * 86400
            )
            db.add(
                UsageEntry(
                    tenant_id=tenant.id,
                    reference=f"signup:{tenant.id}",
                    kind="grant",
                    credits=runtime.settings.signup_initial_credits,
                    details={"source": "trial"},
                )
            )
            _audit(db, Principal(tenant.id, user.id, frozenset({"*"})), "auth.signup", user.id)
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(
                409, "Account cannot be created; use an existing account if registered"
            ) from exc
        return {
            "user_id": user.id,
            "tenant_id": tenant.id,
            "access_token": raw,
            "token_type": "Bearer",
            "key_id": key.id,
            "expires_at": key.expires_at,
            "scopes": ["*"],
        }


async def _jwt_claims(runtime, raw: str, audience: str) -> dict:
    settings = runtime.settings
    if not settings.jwt_issuer or not settings.jwt_jwks_url or not audience:
        raise _unauthorized(runtime)
    algorithms = settings.jwt_algorithms
    if not algorithms or any(
        a not in {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "EdDSA"} for a in algorithms
    ):
        raise _unauthorized(runtime)
    try:
        header = jwt.get_unverified_header(raw)
        if header.get("alg") not in algorithms or not isinstance(header.get("kid"), str):
            raise ValueError("Untrusted signing algorithm")
        jwks_url = settings.jwt_jwks_url
        if not jwks_url.startswith("https://") and settings.environment == "production":
            raise ValueError("JWKS must use HTTPS")
        cache = getattr(runtime, "_auth_jwks", None)
        # Unknown attacker-supplied key IDs must not force an outbound fetch on
        # every unauthorized request. Issuer key rotations use the bounded cache
        # lifetime; issuers should overlap signing keys for that interval.
        if not cache or cache[0] < time.time():
            async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
                response = await client.get(jwks_url)
                response.raise_for_status()
                if len(response.content) > 256_000:
                    raise ValueError("JWKS response too large")
                keys = response.json()["keys"]
                if not isinstance(keys, list) or any(not isinstance(key, dict) for key in keys):
                    raise ValueError("Invalid JWKS document")
            runtime._auth_jwks = (time.time() + 300, keys)
        else:
            keys = cache[1]
        candidates = [k for k in keys if k.get("kid") == header["kid"] and k.get("use", "sig") == "sig"]
        if len(candidates) != 1:
            raise ValueError("Unrecognized signing key")
        key = jwt.PyJWK.from_dict(candidates[0], algorithm=header["alg"])
        return jwt.decode(
            raw,
            key.key,
            algorithms=algorithms,
            issuer=settings.jwt_issuer,
            audience=audience,
            options={"require": ["exp", "iss", "aud", "sub"]},
            leeway=15,
        )
    except (jwt.PyJWTError, ValueError, KeyError, TypeError, httpx.HTTPError) as exc:
        raise _unauthorized(runtime) from exc


async def authenticate_token(runtime, raw: str, channel: str = "api") -> Principal:
    if not raw or len(raw) > 16000:
        raise _unauthorized(runtime)
    now = int(time.time())
    with runtime.session_factory() as db:
        if raw.startswith("gsk_"):
            key = db.scalar(select(APIKey).where(APIKey.token_hash == digest(runtime, raw)))
            if not key or key.revoked_at or (key.expires_at is not None and key.expires_at <= now):
                raise _unauthorized(runtime)
            member = _membership(db, key.user_id, key.tenant_id)
            if not member:
                raise _unauthorized(runtime)
            return Principal(
                key.tenant_id, key.user_id, _scope_intersection(key.scopes, member.scopes), channel, key.id
            )
        if raw.startswith("goa_"):
            token = db.scalar(
                select(OAuthToken).where(
                    OAuthToken.token_hash == digest(runtime, raw), OAuthToken.kind == "access"
                )
            )
            if (
                not token
                or token.revoked_at
                or token.expires_at <= now
                or token.resource != mcp_resource(runtime)
            ):
                raise _unauthorized(runtime)
            client = db.get(OAuthClient, token.client_id)
            member = _membership(db, token.user_id, token.tenant_id)
            if not member or not client or not client.active:
                raise _unauthorized(runtime)
            return Principal(
                token.tenant_id,
                token.user_id,
                _scope_intersection(token.scopes, member.scopes),
                channel,
                token.id,
            )
    audience = mcp_resource(runtime) if channel == "mcp" else runtime.settings.jwt_audience
    claims = await _jwt_claims(runtime, raw, audience)
    with runtime.session_factory() as db:
        binding = db.scalar(
            select(ExternalIdentity).where(
                ExternalIdentity.issuer == claims["iss"],
                ExternalIdentity.subject == claims["sub"],
            )
        )
        member = _membership(db, binding.user_id, binding.tenant_id) if binding else None
        if not member:
            raise _unauthorized(runtime)
        claim_scopes = claims.get("scope", "")
        claim_scopes = claim_scopes.split() if isinstance(claim_scopes, str) else []
        return Principal(
            binding.tenant_id, binding.user_id, _scope_intersection(claim_scopes, member.scopes), channel
        )


async def get_principal(request: Request) -> Principal:
    header = request.headers.get("authorization", "")
    scheme, _, raw = header.partition(" ")
    if scheme.casefold() != "bearer" or not raw:
        raise _unauthorized(request.app.state.runtime)
    return await authenticate_token(request.app.state.runtime, raw)


PrincipalDependency = Annotated[Principal, Depends(get_principal)]


@auth_router.post("/signup", status_code=201)
async def signup(data: SignupInput, request: Request, response: Response):
    runtime = request.app.state.runtime
    if not runtime.settings.allow_signup:
        raise HTTPException(403, "Self-service registration is disabled")
    _throttle(runtime, "signup", _peer(request), runtime.settings.signup_requests_per_hour, 3600)
    response.headers["Cache-Control"] = "no-store"
    result = create_user(runtime, **data.model_dump())
    from growthos.attribution import capture_signup

    capture_signup(runtime, result["tenant_id"], request.cookies.get("growthos_attribution"))
    return result


@auth_router.post("/login")
async def login(data: LoginInput, request: Request, response: Response):
    runtime = request.app.state.runtime
    _throttle(runtime, "login-ip", _peer(request), 30)
    _throttle(runtime, "login-account", data.email.casefold().strip(), 15)
    with runtime.session_factory() as db:
        user = db.scalar(select(User).where(User.email == data.email.casefold().strip()))
        valid = check_password(data.password, user.password_hash if user else _DUMMY_PASSWORD)
        if not user or not valid or not user.active:
            raise _unauthorized(runtime)
        member = _select_membership(db, user.id, data.tenant_id)
        key, raw = issue_api_key(
            db,
            runtime,
            user.id,
            member.tenant_id,
            name="Login session",
            scopes=member.scopes,
            expires_at=int(time.time()) + 86400,
        )
        _audit(db, Principal(member.tenant_id, user.id, frozenset(member.scopes)), "auth.login", key.id)
        db.commit()
        response.headers["Cache-Control"] = "no-store"
        return {
            "access_token": raw,
            "token_type": "Bearer",
            "expires_at": key.expires_at,
            "tenant_id": member.tenant_id,
            "user_id": user.id,
            "scopes": member.scopes,
            "key_id": key.id,
        }


@auth_router.get("/me")
async def me(principal: PrincipalDependency):
    return {
        "tenant_id": principal.tenant_id,
        "user_id": principal.actor_id,
        "scopes": sorted(principal.scopes),
    }


@auth_router.post("/logout")
async def logout(request: Request, principal: PrincipalDependency):
    """Revoke the current local credential without requiring key-management scope."""
    now = int(time.time())
    with request.app.state.runtime.session_factory() as db:
        key = db.get(APIKey, principal.credential_id) if principal.credential_id else None
        token = db.get(OAuthToken, principal.credential_id) if principal.credential_id else None
        if key and key.tenant_id == principal.tenant_id and key.user_id == principal.actor_id:
            key.revoked_at = now
        elif token and token.tenant_id == principal.tenant_id and token.user_id == principal.actor_id:
            _revoke_family(db, token.family_id, now)
        else:
            return {
                "revoked": False,
                "action": "Remove the client token and sign out through the external identity provider",
            }
        _audit(db, principal, "auth.logout", principal.credential_id)
        db.commit()
    return {"revoked": True}


@auth_router.get("/keys")
async def list_keys(request: Request, principal: PrincipalDependency):
    with request.app.state.runtime.session_factory() as db:
        query = select(APIKey).where(APIKey.tenant_id == principal.tenant_id)
        if "*" not in principal.scopes and "tenant:manage" not in principal.scopes:
            query = query.where(APIKey.user_id == principal.actor_id)
        return [
            {
                "id": k.id,
                "name": k.name,
                "prefix": k.prefix,
                "scopes": k.scopes,
                "expires_at": k.expires_at,
                "revoked": k.revoked_at is not None,
            }
            for k in db.scalars(query).all()
        ]


@auth_router.post("/keys", status_code=201)
async def create_key(data: KeyInput, request: Request, principal: PrincipalDependency, response: Response):
    principal.require("tenant:manage")
    runtime = request.app.state.runtime
    requested = frozenset(data.scopes)
    if not requested <= SCOPES | {"*"} or ("*" not in principal.scopes and not requested <= principal.scopes):
        raise HTTPException(403, "Cannot grant scopes outside the current credential")
    with runtime.session_factory() as db:
        key, raw = issue_api_key(
            db,
            runtime,
            principal.actor_id,
            principal.tenant_id,
            name=data.name,
            scopes=requested,
            expires_at=int(time.time()) + data.expires_in_days * 86400 if data.expires_in_days else None,
        )
        _audit(db, principal, "auth.key.create", key.id, scopes=sorted(requested))
        db.commit()
        response.headers["Cache-Control"] = "no-store"
        return {
            "id": key.id,
            "access_token": raw,
            "prefix": key.prefix,
            "expires_at": key.expires_at,
            "scopes": key.scopes,
        }


def _owned_key(db, principal, key_id):
    key = db.scalar(select(APIKey).where(APIKey.id == key_id, APIKey.tenant_id == principal.tenant_id))
    if not key or (
        key.user_id != principal.actor_id
        and "*" not in principal.scopes
        and "tenant:manage" not in principal.scopes
    ):
        raise HTTPException(404, "Credential not found")
    return key


@auth_router.delete("/keys/{key_id}", status_code=204)
async def revoke_key(key_id: str, request: Request, principal: PrincipalDependency):
    principal.require("tenant:manage")
    with request.app.state.runtime.session_factory() as db:
        key = _owned_key(db, principal, key_id)
        key.revoked_at = int(time.time())
        _audit(db, principal, "auth.key.revoke", key.id)
        db.commit()


@auth_router.post("/keys/{key_id}/rotate")
async def rotate_key(key_id: str, request: Request, principal: PrincipalDependency, response: Response):
    principal.require("tenant:manage")
    runtime = request.app.state.runtime
    with runtime.session_factory() as db:
        old = _owned_key(db, principal, key_id)
        if old.revoked_at is not None:
            raise HTTPException(409, "Credential is already revoked")
        scopes = _scope_intersection(old.scopes, principal.scopes)
        if not scopes:
            raise HTTPException(403, "No scopes available for the rotated key")
        old.revoked_at = int(time.time())
        key, raw = issue_api_key(
            db, runtime, old.user_id, old.tenant_id, name=old.name, scopes=scopes, expires_at=old.expires_at
        )
        _audit(db, principal, "auth.key.rotate", old.id, replacement=key.id)
        db.commit()
        response.headers["Cache-Control"] = "no-store"
        return {"id": key.id, "access_token": raw, "expires_at": key.expires_at, "scopes": key.scopes}


@auth_router.get("/members")
async def members(request: Request, principal: PrincipalDependency):
    principal.require("tenant:manage")
    with request.app.state.runtime.session_factory() as db:
        rows = db.execute(
            select(Membership, User.email)
            .join(User, User.id == Membership.user_id)
            .where(
                Membership.tenant_id == principal.tenant_id,
            )
        ).all()
        return [
            {
                "id": m.id,
                "user_id": m.user_id,
                "email": email,
                "role": m.role,
                "active": m.active,
                "scopes": m.scopes,
            }
            for m, email in rows
        ]


@auth_router.post("/members")
async def add_member(data: MemberInput, request: Request, principal: PrincipalDependency):
    principal.require("tenant:manage")
    if data.role not in ROLE_SCOPES or data.role == "owner":
        raise HTTPException(422, "Assignable roles are admin, marketer, viewer")
    scopes = ROLE_SCOPES[data.role]
    if "*" not in principal.scopes and not scopes <= principal.scopes:
        raise HTTPException(403, "Cannot grant scopes outside the current credential")
    with request.app.state.runtime.session_factory() as db:
        user = db.scalar(
            select(User).where(User.email == data.email.strip().casefold(), User.active.is_(True))
        )
        if not user:
            raise HTTPException(404, "Ask the user to register before adding them")
        member = db.scalar(
            select(Membership).where(
                Membership.user_id == user.id, Membership.tenant_id == principal.tenant_id
            )
        )
        if member and member.role == "owner":
            raise HTTPException(409, "The owner cannot be replaced through this operation")
        if member is None:
            member = Membership(user_id=user.id, tenant_id=principal.tenant_id)
            db.add(member)
        member.role, member.scopes, member.active = data.role, sorted(scopes), True
        db.flush()
        _audit(db, principal, "auth.member.set", member.id, role=data.role)
        db.commit()
        return {"id": member.id, "user_id": user.id, "role": member.role, "scopes": member.scopes}


@auth_router.delete("/members/{member_id}", status_code=204)
async def remove_member(member_id: str, request: Request, principal: PrincipalDependency):
    principal.require("tenant:manage")
    with request.app.state.runtime.session_factory() as db:
        member = db.scalar(
            select(Membership).where(Membership.id == member_id, Membership.tenant_id == principal.tenant_id)
        )
        if not member:
            raise HTTPException(404, "Membership not found")
        if member.role == "owner":
            raise HTTPException(409, "Owner membership cannot be revoked")
        member.active = False
        _audit(db, principal, "auth.member.revoke", member.id)
        db.commit()


@auth_router.post("/identities", status_code=201)
async def bind_identity(data: IdentityInput, request: Request, principal: PrincipalDependency):
    principal.require("tenant:manage")
    runtime = request.app.state.runtime
    claims = await _jwt_claims(runtime, data.access_token, runtime.settings.jwt_audience)
    with runtime.session_factory() as db:
        identity = db.scalar(
            select(ExternalIdentity).where(
                ExternalIdentity.issuer == claims["iss"], ExternalIdentity.subject == claims["sub"]
            )
        )
        if identity and (identity.user_id != principal.actor_id or identity.tenant_id != principal.tenant_id):
            raise HTTPException(409, "External identity is already linked")
        if not identity:
            identity = ExternalIdentity(
                user_id=principal.actor_id,
                tenant_id=principal.tenant_id,
                issuer=claims["iss"],
                subject=claims["sub"],
            )
            db.add(identity)
            db.flush()
        _audit(db, principal, "auth.identity.link", identity.id, issuer=identity.issuer)
        db.commit()
        return {"id": identity.id, "issuer": identity.issuer}


@auth_router.delete("/identities/{identity_id}", status_code=204)
async def unbind_identity(identity_id: str, request: Request, principal: PrincipalDependency):
    principal.require("tenant:manage")
    with request.app.state.runtime.session_factory() as db:
        identity = db.scalar(
            select(ExternalIdentity).where(
                ExternalIdentity.id == identity_id, ExternalIdentity.tenant_id == principal.tenant_id
            )
        )
        if not identity:
            raise HTTPException(404, "Identity not found")
        db.delete(identity)
        _audit(db, principal, "auth.identity.unlink", identity_id)
        db.commit()


def _validate_redirect(uri: str) -> str:
    if re.search(r"[\x00-\x20\x7f]", uri):
        raise HTTPException(400, "Redirect URI must not contain unescaped whitespace or control characters")
    try:
        parsed = urlsplit(uri)
        _ = parsed.port
    except ValueError as exc:
        raise HTTPException(400, "Invalid redirect URI") from exc
    if (
        len(uri) > 2048
        or parsed.username
        or parsed.password
        or parsed.fragment
        or not parsed.hostname
        or "*" in uri
        or parsed.scheme not in {"https", "http"}
        or (parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"})
    ):
        raise HTTPException(400, "Redirect URI must be HTTPS or an exact loopback HTTP URI")
    return uri


def register_oauth_client(
    runtime,
    *,
    client_name: str,
    redirect_uris: list[str],
    scopes=None,
    client_id: str | None = None,
    confidential=False,
) -> dict:
    if not redirect_uris or len(redirect_uris) > 10:
        raise HTTPException(400, "Between one and ten redirect URIs are required")
    redirects = list(dict.fromkeys(_validate_redirect(uri) for uri in redirect_uris))
    requested = frozenset(scopes or SCOPES)
    if not requested <= SCOPES:
        raise HTTPException(400, "Invalid OAuth scope")
    secret = secrets.token_urlsafe(36) if confidential else None
    client = OAuthClient(
        id=client_id or "goc_" + secrets.token_urlsafe(24),
        name=client_name[:180],
        redirect_uris=redirects,
        scopes=sorted(requested),
        secret_hash=digest(runtime, secret) if secret else None,
        auth_method="client_secret_basic" if confidential else "none",
    )
    with runtime.session_factory() as db:
        db.add(client)
        db.commit()
    result = {
        "client_id": client.id,
        "client_name": client.name,
        "redirect_uris": client.redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": client.auth_method,
        "scope": " ".join(client.scopes),
    }
    if secret:
        result["client_secret"] = secret
    return result


@oauth_router.get("/.well-known/oauth-authorization-server")
async def oauth_metadata(request: Request):
    base = request.app.state.runtime.settings.public_base_url.rstrip("/")
    return {
        "issuer": base,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "registration_endpoint": base + "/oauth/register",
        "revocation_endpoint": base + "/oauth/revoke",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_basic"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": sorted(SCOPES),
        "authorization_response_iss_parameter_supported": True,
    }


@oauth_router.get("/.well-known/oauth-protected-resource")
@oauth_router.get("/.well-known/oauth-protected-resource/mcp")
async def resource_metadata(request: Request):
    runtime = request.app.state.runtime
    return {
        "resource": mcp_resource(runtime),
        "authorization_servers": [runtime.settings.public_base_url.rstrip("/")],
        "scopes_supported": sorted(SCOPES),
        "bearer_methods_supported": ["header"],
    }


@oauth_router.post("/oauth/register", status_code=201)
async def oauth_register(request: Request):
    runtime = request.app.state.runtime
    _throttle(runtime, "oauth-register", _peer(request), 20, 3600)
    try:
        data = await request.json()
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, "Invalid registration document") from exc
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("redirect_uris"), list)
        or any(not isinstance(x, str) for x in data["redirect_uris"])
    ):
        raise HTTPException(400, "redirect_uris is required")
    if data.get("token_endpoint_auth_method", "none") != "none":
        raise HTTPException(
            400,
            "Public registration uses PKCE without a client secret; provision confidential clients with the CLI",
        )
    grants = data.get("grant_types", ["authorization_code", "refresh_token"])
    if (
        not isinstance(grants, list)
        or any(not isinstance(grant, str) for grant in grants)
        or "authorization_code" not in grants
        or set(grants) - {"authorization_code", "refresh_token"}
    ):
        raise HTTPException(400, "Unsupported grant type")
    if data.get("response_types", ["code"]) != ["code"]:
        raise HTTPException(400, "Only the code response type is supported")
    name = data.get("client_name", "MCP client")
    scopes = data.get("scope", " ".join(sorted(SCOPES)))
    if not isinstance(name, str) or not isinstance(scopes, str) or len(name) > 180:
        raise HTTPException(400, "Invalid registration metadata")
    result = register_oauth_client(
        runtime, client_name=name, redirect_uris=data["redirect_uris"], scopes=scopes.split()
    )
    return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})


def _oauth_error(code, description, status=400):
    return JSONResponse(
        {"error": code, "error_description": description},
        status_code=status,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _redirect_with(uri: str, values: dict) -> RedirectResponse:
    parsed = urlsplit(uri)
    query = parse_qsl(parsed.query, keep_blank_values=True) + [
        (k, v) for k, v in values.items() if v is not None
    ]
    return RedirectResponse(
        urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), "")),
        status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


def _consent_page(runtime, authorization, client_name, csrf):
    e = html.escape
    scopes = "".join(f"<li>{e(s)}</li>" for s in authorization.scopes)
    title = e(runtime.settings.app_name)
    content = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Authorize {title}</title></head><body><main><h1>Connect {e(client_name)} to {title}</h1>
<p>This application will receive access to the workspace you select with these permissions:</p><ul>{scopes}</ul>
<p>Only authorize applications you trust. Your password is sent to {title}, never to the client application.</p>
<form method="post" action="/oauth/consent"><input type="hidden" name="request_id" value="{e(authorization.id)}">
<input type="hidden" name="csrf" value="{e(csrf)}"><p><label>Email <input name="email" type="email" autocomplete="username" required maxlength="320"></label></p>
<p><label>Password <input name="password" type="password" autocomplete="current-password" required maxlength="1024"></label></p>
<p><label>Workspace ID (only if you belong to several) <input name="tenant_id" maxlength="36"></label></p>
<button name="decision" value="allow" type="submit">Authorize access</button>
<button name="decision" value="deny" type="submit" formnovalidate>Cancel</button></form></main></body></html>"""
    response = HTMLResponse(
        content,
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
        },
    )
    response.set_cookie(
        "growthos_oauth_csrf",
        csrf,
        max_age=600,
        httponly=True,
        secure=runtime.settings.public_base_url.startswith("https://"),
        samesite="lax",
        path="/oauth",
    )
    return response


@oauth_router.get("/oauth/authorize")
async def oauth_authorize(request: Request):
    runtime, params = request.app.state.runtime, request.query_params
    _throttle(runtime, "oauth-authorize", _peer(request), 60)
    with runtime.session_factory() as db:
        client = db.get(OAuthClient, params.get("client_id", ""))
        redirect = params.get("redirect_uri", "")
        if not client or not client.active or redirect not in client.redirect_uris:
            return _oauth_error("invalid_request", "Unknown client or unregistered redirect URI")
        if params.get("response_type") != "code" or params.get("code_challenge_method") != "S256":
            return _oauth_error("invalid_request", "Authorization code flow with PKCE S256 is required")
        challenge = params.get("code_challenge", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", challenge):
            return _oauth_error("invalid_request", "Invalid S256 code challenge")
        if params.get("resource") != mcp_resource(runtime):
            return _oauth_error("invalid_target", "The resource must be this server's MCP URL")
        scopes = frozenset(params.get("scope", "marketing:read").split())
        if not scopes or not scopes <= set(client.scopes) or not scopes <= SCOPES:
            return _oauth_error("invalid_scope", "Requested scopes are not allowed")
        state = params.get("state")
        if state is not None and len(state) > 2048:
            return _oauth_error("invalid_request", "State is too long")
        csrf = secrets.token_urlsafe(32)
        authorization = OAuthAuthorization(
            id=secrets.token_urlsafe(32),
            client_id=client.id,
            redirect_uri=redirect,
            resource=mcp_resource(runtime),
            scopes=sorted(scopes),
            state=state,
            challenge=challenge,
            csrf_hash=digest(runtime, csrf),
            expires_at=int(time.time()) + 600,
        )
        db.add(authorization)
        db.commit()
        return _consent_page(runtime, authorization, client.name, csrf)


def _same_origin(request: Request, runtime):
    origin = request.headers.get("origin")
    expected = urlsplit(runtime.settings.public_base_url)
    expected_origin = f"{expected.scheme}://{expected.netloc}"
    if origin and origin != expected_origin:
        raise HTTPException(403, "Cross-origin authorization is forbidden")


async def _form(request: Request) -> dict[str, str]:
    raw = await request.body()
    if (
        len(raw) > 24000
        or request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded"
    ):
        raise HTTPException(400, "Expected a bounded URL-encoded form")
    try:
        pairs = parse_qsl(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=30)
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(400, "Invalid form") from exc
    if len({key for key, _ in pairs}) != len(pairs):
        raise HTTPException(400, "Duplicate form parameters are forbidden")
    return dict(pairs)


@oauth_router.post("/oauth/consent")
async def oauth_consent(request: Request):
    runtime = request.app.state.runtime
    _same_origin(request, runtime)
    form = await _form(request)
    _throttle(runtime, "oauth-consent", _peer(request), 30)
    if form.get("decision") == "allow":
        _throttle(runtime, "login-account", form.get("email", "").strip().casefold(), 15)
    now = int(time.time())
    with runtime.session_factory() as db:
        authorization = db.scalar(
            select(OAuthAuthorization)
            .where(
                OAuthAuthorization.id == form.get("request_id", ""),
            )
            .with_for_update()
        )
        cookie, csrf = request.cookies.get("growthos_oauth_csrf", ""), form.get("csrf", "")
        if (
            not authorization
            or authorization.completed
            or authorization.expires_at <= now
            or not cookie
            or not csrf
            or not hmac.compare_digest(cookie.encode(), csrf.encode())
            or not hmac.compare_digest(authorization.csrf_hash, digest(runtime, csrf))
        ):
            raise HTTPException(403, "Invalid or expired consent request")
        client = db.get(OAuthClient, authorization.client_id)
        if not client or not client.active:
            raise HTTPException(403, "Application is disabled")
        if form.get("decision") == "deny":
            authorization.completed = True
            db.commit()
            return _redirect_with(
                authorization.redirect_uri,
                {
                    "error": "access_denied",
                    "state": authorization.state,
                    "iss": runtime.settings.public_base_url.rstrip("/"),
                },
            )
        if form.get("decision") != "allow":
            raise HTTPException(400, "Explicit consent is required")
        email, password = form.get("email", "").strip().casefold(), form.get("password", "")
        user = db.scalar(select(User).where(User.email == email))
        valid = check_password(password, user.password_hash if user else _DUMMY_PASSWORD)
        if not user or not user.active or not valid:
            raise _unauthorized(runtime)
        member = _select_membership(db, user.id, form.get("tenant_id") or None)
        if "*" not in member.scopes and not set(authorization.scopes) <= set(member.scopes):
            raise HTTPException(403, "The account cannot grant the requested permissions")
        raw = "gocd_" + secrets.token_urlsafe(36)
        db.add(
            OAuthCode(
                code_hash=digest(runtime, raw),
                client_id=authorization.client_id,
                tenant_id=member.tenant_id,
                user_id=user.id,
                redirect_uri=authorization.redirect_uri,
                resource=authorization.resource,
                scopes=authorization.scopes,
                challenge=authorization.challenge,
                expires_at=now + 300,
            )
        )
        authorization.completed = True
        _audit(
            db,
            Principal(member.tenant_id, user.id, frozenset(member.scopes), "oauth"),
            "auth.oauth.consent",
            client.id,
            scopes=authorization.scopes,
        )
        db.commit()
        response = _redirect_with(
            authorization.redirect_uri,
            {"code": raw, "state": authorization.state, "iss": runtime.settings.public_base_url.rstrip("/")},
        )
        response.delete_cookie("growthos_oauth_csrf", path="/oauth")
        return response


def _oauth_client(db, runtime, request: Request, form):
    auth = request.headers.get("authorization", "")
    cid, secret = form.get("client_id", ""), None
    if auth:
        scheme, _, value = auth.partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            cid_header, secret = base64.b64decode(value, validate=True).decode().split(":", 1)
        except (ValueError, UnicodeDecodeError):
            return None
        if cid and cid != cid_header:
            return None
        cid = cid_header
    client = db.get(OAuthClient, cid)
    if not client or not client.active:
        return None
    if client.auth_method == "client_secret_basic":
        if (
            not secret
            or not client.secret_hash
            or not hmac.compare_digest(client.secret_hash, digest(runtime, secret))
        ):
            return None
    elif secret is not None or "client_secret" in form:
        return None
    return client


def _tokens(db, runtime, *, client_id, tenant_id, user_id, scopes, resource, family_id):
    now = int(time.time())
    access, refresh = "goa_" + secrets.token_urlsafe(36), "gor_" + secrets.token_urlsafe(36)
    for kind, raw, lifetime in [("access", access, 3600), ("refresh", refresh, 30 * 86400)]:
        db.add(
            OAuthToken(
                token_hash=digest(runtime, raw),
                kind=kind,
                client_id=client_id,
                tenant_id=tenant_id,
                user_id=user_id,
                family_id=family_id,
                resource=resource,
                scopes=list(scopes),
                expires_at=now + lifetime,
            )
        )
    return {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": 3600,
        "refresh_token": refresh,
        "scope": " ".join(scopes),
    }


def _revoke_family(db, family_id, now):
    db.execute(update(OAuthToken).where(OAuthToken.family_id == family_id).values(revoked_at=now))


@oauth_router.post("/oauth/token")
async def oauth_token(request: Request):
    runtime = request.app.state.runtime
    _throttle(runtime, "oauth-token", _peer(request), 90)
    form, now = await _form(request), int(time.time())
    with runtime.session_factory() as db:
        client = _oauth_client(db, runtime, request, form)
        if not client:
            return _oauth_error("invalid_client", "Client authentication failed", 401)
        if form.get("grant_type") == "authorization_code":
            code = db.scalar(
                select(OAuthCode)
                .where(OAuthCode.code_hash == digest(runtime, form.get("code", "")))
                .with_for_update()
            )
            if not code or code.client_id != client.id:
                return _oauth_error("invalid_grant", "Authorization code is invalid")
            if code.consumed_at:
                _revoke_family(db, code.family_id, now)
                db.commit()
                return _oauth_error("invalid_grant", "Authorization code was already used")
            if (
                code.expires_at <= now
                or form.get("redirect_uri") != code.redirect_uri
                or form.get("resource") != code.resource
                or code.resource != mcp_resource(runtime)
            ):
                return _oauth_error("invalid_grant", "Authorization code binding is invalid")
            verifier = form.get("code_verifier", "")
            if not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
                return _oauth_error("invalid_grant", "PKCE verifier is invalid")
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            )
            if not hmac.compare_digest(code.challenge, challenge):
                return _oauth_error("invalid_grant", "PKCE verifier is invalid")
            member = _membership(db, code.user_id, code.tenant_id)
            if not member or ("*" not in member.scopes and not set(code.scopes) <= set(member.scopes)):
                return _oauth_error("invalid_grant", "Workspace permission is no longer available")
            consumed = db.execute(
                update(OAuthCode)
                .where(OAuthCode.id == code.id, OAuthCode.consumed_at.is_(None))
                .values(consumed_at=now)
            ).rowcount
            if consumed != 1:
                return _oauth_error("invalid_grant", "Authorization code was already used")
            result = _tokens(
                db,
                runtime,
                client_id=client.id,
                tenant_id=code.tenant_id,
                user_id=code.user_id,
                scopes=code.scopes,
                resource=code.resource,
                family_id=code.family_id,
            )
        elif form.get("grant_type") == "refresh_token":
            token = db.scalar(
                select(OAuthToken)
                .where(
                    OAuthToken.token_hash == digest(runtime, form.get("refresh_token", "")),
                    OAuthToken.kind == "refresh",
                )
                .with_for_update()
            )
            if not token or token.client_id != client.id:
                return _oauth_error("invalid_grant", "Refresh token is invalid")
            if token.consumed_at:
                _revoke_family(db, token.family_id, now)
                db.commit()
                return _oauth_error("invalid_grant", "Refresh token reuse detected")
            if token.revoked_at or token.expires_at <= now or form.get("resource") != token.resource:
                return _oauth_error("invalid_grant", "Refresh token is invalid")
            member = _membership(db, token.user_id, token.tenant_id)
            requested = frozenset(form.get("scope", " ".join(token.scopes)).split())
            if (
                not member
                or not requested
                or not requested <= set(token.scopes)
                or ("*" not in member.scopes and not requested <= set(member.scopes))
            ):
                return _oauth_error(
                    "invalid_scope", "Cannot expand scopes or use revoked workspace permissions"
                )
            consumed = db.execute(
                update(OAuthToken)
                .where(
                    OAuthToken.id == token.id,
                    OAuthToken.consumed_at.is_(None),
                    OAuthToken.revoked_at.is_(None),
                )
                .values(consumed_at=now)
            ).rowcount
            if consumed != 1:
                return _oauth_error("invalid_grant", "Refresh token was already used")
            result = _tokens(
                db,
                runtime,
                client_id=client.id,
                tenant_id=token.tenant_id,
                user_id=token.user_id,
                scopes=sorted(requested),
                resource=token.resource,
                family_id=token.family_id,
            )
        else:
            return _oauth_error("unsupported_grant_type", "Use authorization_code or refresh_token")
        db.commit()
        return JSONResponse(result, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})


@oauth_router.post("/oauth/revoke")
async def oauth_revoke(request: Request):
    runtime, now = request.app.state.runtime, int(time.time())
    _throttle(runtime, "oauth-revoke", _peer(request), 90)
    form = await _form(request)
    with runtime.session_factory() as db:
        client = _oauth_client(db, runtime, request, form)
        if not client:
            return _oauth_error("invalid_client", "Client authentication failed", 401)
        token = db.scalar(
            select(OAuthToken).where(
                OAuthToken.token_hash == digest(runtime, form.get("token", "")),
                OAuthToken.client_id == client.id,
            )
        )
        if token:
            if token.kind == "refresh":
                _revoke_family(db, token.family_id, now)
            else:
                token.revoked_at = now
            db.commit()
    return Response(status_code=200, headers={"Cache-Control": "no-store"})
