"""Provider-neutral publishing contracts.

Adapters never retry a mutation automatically. An unknown outcome is a request
to reconcile the durable local operation, not permission to publish again.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Mapping
from urllib.parse import urlsplit

import httpx

PublishState = Literal["accepted", "published", "partial", "failed", "cancelled", "unknown"]


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    api_key: str = field(repr=False)
    base_url: str | None = None
    webhook_secret: str | None = field(default=None, repr=False)
    timeout_seconds: float = 30.0
    callback_url: str | None = None


@dataclass(frozen=True, slots=True)
class Profile:
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class ConnectionLink:
    url: str = field(repr=False)
    expires_at: str | None = None
    platforms: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SocialAccount:
    id: str
    platform: str
    profile_id: str
    status: str
    username: str | None = None


@dataclass(frozen=True, slots=True)
class PublishRequest:
    profile_id: str
    platforms: tuple[str, ...]
    text: str
    idempotency_key: str
    title: str = ""
    media_urls: tuple[str, ...] = ()
    publish_at: datetime | None = None
    account_ids: tuple[str, ...] = ()
    media_type: Literal["auto", "text", "image", "video"] = "auto"
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Receipt:
    destination: str
    state: PublishState
    post_id: str | None = None
    url: str | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class PublishResult:
    remote_id: str | None
    state: PublishState
    receipts: tuple[Receipt, ...] = ()
    provider_status: str | None = None
    retry_after: float | None = None


class ProviderError(Exception):
    """Safe-to-log error with no provider body, request URL or credentials."""

    def __init__(
        self,
        code: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
        retryable: bool = False,
        ambiguous: bool = False,
    ) -> None:
        self.code = code if re.fullmatch(r"[A-Z0-9_]{1,80}", code) else "PROVIDER_ERROR"
        self.status_code = status_code
        self.retry_after = retry_after
        self.retryable = retryable
        self.ambiguous = ambiguous
        super().__init__(self.code)


def safe_public_url(value: str) -> str:
    """Reject obvious private/credential URLs; fetchers also need DNS pinning.

    This function does not fetch a URL. Media is fetched by the publishing
    provider. Growth OS's own crawler must additionally verify resolved IPs.
    """
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").rstrip(".").lower()
        port = parts.port
    except (ValueError, TypeError):
        raise ProviderError("INVALID_PUBLIC_URL") from None
    if (
        parts.scheme != "https"
        or not host
        or parts.username is not None
        or parts.password is not None
        or port not in (None, 443)
        or any(char.isspace() for char in value)
        or host in {"localhost", "metadata.google.internal"}
        or host.endswith((".localhost", ".local", ".internal"))
    ):
        raise ProviderError("INVALID_PUBLIC_URL")
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or not re.fullmatch(r"[a-z0-9.-]+", host):
            raise ProviderError("INVALID_PUBLIC_URL") from None
    else:
        if not addr.is_global:
            raise ProviderError("INVALID_PUBLIC_URL")
    return value


def validate_request(request: PublishRequest) -> str:
    if not request.profile_id or not request.idempotency_key:
        raise ProviderError("MISSING_PUBLISH_IDENTITY")
    if len(request.idempotency_key) > 100:
        raise ProviderError("INVALID_IDEMPOTENCY_KEY")
    if not request.platforms or len(set(request.platforms)) != len(request.platforms):
        raise ProviderError("INVALID_DESTINATIONS")
    if len(set(request.account_ids)) != len(request.account_ids):
        raise ProviderError("DUPLICATE_ACCOUNTS")
    if not request.text.strip() and not request.media_urls:
        raise ProviderError("EMPTY_CONTENT")
    if request.publish_at is not None:
        if request.publish_at.tzinfo is None or request.publish_at.utcoffset() is None:
            raise ProviderError("TIMEZONE_REQUIRED")
        ahead = (request.publish_at.astimezone(UTC) - datetime.now(UTC)).total_seconds()
        if ahead <= 0 or ahead > 366 * 86400:
            raise ProviderError("INVALID_PUBLISH_TIME")
    for value in request.media_urls:
        safe_public_url(value)
    kind = request.media_type
    if kind == "auto":
        if not request.media_urls:
            kind = "text"
        elif any(
            urlsplit(url).path.lower().endswith((".mp4", ".mov", ".webm", ".m4v"))
            for url in request.media_urls
        ):
            kind = "video"
        else:
            kind = "image"
    if kind not in {"text", "image", "video"}:
        raise ProviderError("INVALID_MEDIA_TYPE")
    if (kind == "text" and request.media_urls) or (kind != "text" and not request.media_urls):
        raise ProviderError("MEDIA_TYPE_MISMATCH")
    if kind == "video" and len(request.media_urls) != 1:
        raise ProviderError("ONE_VIDEO_REQUIRED")
    return kind


def webhook_fingerprint(raw: bytes) -> str:
    """Durable inbox key; allows later outcomes of a deferred original upload."""
    return hashlib.sha256(raw).hexdigest()


def safe_identifier(value: Any) -> str | None:
    if isinstance(value, (str, int)) and 0 < len(str(value)) <= 512:
        return str(value)
    return None


def safe_code(value: Any) -> str | None:
    if isinstance(value, str) and re.fullmatch(r"[A-Z0-9_]{1,80}", value):
        return value
    return None


def retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, min(float(value), 86400.0))
    except ValueError:
        try:
            return max(0.0, min((parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds(), 86400.0))
        except (TypeError, ValueError, OverflowError):
            return None


class ProviderClient(ABC):
    name: str
    default_base_url: str

    def __init__(
        self,
        config: ProviderConfig,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not config.api_key or any(c in config.api_key for c in "\r\n"):
            raise ProviderError("PROVIDER_NOT_CONFIGURED")
        base = (config.base_url or self.default_base_url).rstrip("/")
        parsed = urlsplit(base)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ProviderError("INVALID_PROVIDER_BASE_URL")
        if config.timeout_seconds <= 0 or config.timeout_seconds > 300:
            raise ProviderError("INVALID_PROVIDER_TIMEOUT")
        self.config = config
        self.base_url = base
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=config.timeout_seconds,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"{type(self).__name__}(configured=True)"

    @property
    @abstractmethod
    def auth_headers(self) -> dict[str, str]: ...

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        headers = self.auth_headers | kwargs.pop("headers", {})
        mutating = method not in {"GET", "HEAD"}
        try:
            response = await self._client.request(
                method,
                self.base_url + path,
                headers=headers,
                timeout=self.config.timeout_seconds,
                follow_redirects=False,
                **kwargs,
            )
        except (httpx.TimeoutException, httpx.TransportError):
            raise ProviderError(
                "PROVIDER_TRANSPORT_ERROR", retryable=not mutating, ambiguous=mutating
            ) from None
        retry_after = retry_after_seconds(response.headers.get("Retry-After"))
        if 300 <= response.status_code < 400:
            raise ProviderError(
                "UNEXPECTED_PROVIDER_REDIRECT", status_code=response.status_code, ambiguous=mutating
            )
        if len(response.content) > 2_000_000:
            raise ProviderError("INVALID_PROVIDER_RESPONSE", ambiguous=mutating)
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = {}
            if 200 <= response.status_code < 300:
                raise ProviderError("INVALID_PROVIDER_RESPONSE", ambiguous=mutating) from None
        if response.status_code >= 400:
            code = safe_code(body.get("error_code") or body.get("code")) if isinstance(body, dict) else None
            raise ProviderError(
                code or f"PROVIDER_HTTP_{response.status_code}",
                status_code=response.status_code,
                retry_after=retry_after,
                retryable=response.status_code == 429 or (response.status_code >= 500 and not mutating),
                ambiguous=mutating and (response.status_code >= 500 or response.status_code == 408),
            )
        if not isinstance(body, dict):
            raise ProviderError("INVALID_PROVIDER_RESPONSE", ambiguous=mutating)
        if body.get("success") is False:
            raise ProviderError(safe_code(body.get("error_code")) or "PROVIDER_REJECTED", ambiguous=False)
        return body

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> ProviderClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    @abstractmethod
    async def create_profile(self, name: str) -> Profile: ...

    @abstractmethod
    async def connection_link(
        self, profile_id: str, platforms: tuple[str, ...], redirect_url: str
    ) -> ConnectionLink: ...

    @abstractmethod
    async def list_accounts(self, profile_id: str) -> list[SocialAccount]: ...

    @abstractmethod
    async def disconnect(self, profile_id: str, platform: str, account_id: str | None = None) -> bool: ...

    @abstractmethod
    async def publish(self, request: PublishRequest) -> PublishResult: ...

    @abstractmethod
    async def status(self, remote_id: str) -> PublishResult: ...

    @abstractmethod
    async def cancel(self, remote_id: str) -> PublishResult: ...

    @abstractmethod
    def verify_webhook(self, raw: bytes, headers: Mapping[str, str]) -> bool: ...
