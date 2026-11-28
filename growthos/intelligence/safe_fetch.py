"""Public-only, DNS-pinned fetching. No ambient credentials, proxies or cookies.

DNS is validated before each request (including redirects); the validated IP is
used as the connection destination while HTTP Host and TLS SNI remain the real
hostname. This closes the validation/connect DNS-rebinding window.
"""

import asyncio
import hashlib
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx

from .errors import SourceUnavailable, UnsafeSource

Resolver = Callable[[str, int], Awaitable[list[str]]]
USER_AGENT = "GrowthOSResearch/1.0"
RESTRICTED_HOSTS = (
    "linkedin.com",
    "facebook.com",
    "instagram.com",
    "x.com",
    "twitter.com",
    "tiktok.com",
    "reddit.com",
    "discord.com",
    "web.whatsapp.com",
)


async def resolve_public(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        values = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SourceUnavailable("Source hostname could not be resolved.") from exc
    return list(dict.fromkeys(item[4][0] for item in values))


def validate_ip(address: str) -> None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError as exc:
        raise UnsafeSource("Source resolved to an invalid address.") from exc
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast or ip.is_unspecified:
        raise UnsafeSource("Private, local, reserved and multicast sources are forbidden.")


def validate_url(url: str) -> tuple[str, str, int]:
    if not isinstance(url, str) or len(url) > 4096 or any(ord(c) < 32 for c in url):
        raise UnsafeSource("Invalid source URL.")
    try:
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        host = (parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
    except (ValueError, UnicodeError) as exc:
        raise UnsafeSource("Invalid source URL.") from exc
    if parsed.scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
        raise UnsafeSource("Only public HTTP(S) URLs without credentials are supported.")
    if port not in {80, 443}:
        raise UnsafeSource("Research fetches only support ports 80 and 443.")
    if "%" in host or "\\" in url or host == "localhost" or host.endswith(".localhost"):
        raise UnsafeSource("Invalid or local source hostname.")
    if any(host == blocked or host.endswith("." + blocked) for blocked in RESTRICTED_HOSTS):
        raise UnsafeSource("Use an authorized connector or export for restricted social sources.")
    return parsed.scheme, host, port


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int
    content_type: str
    body: bytes
    retrieved_at: str

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def evidence(self) -> dict:
        return {
            "url": self.url,
            "status_code": self.status_code,
            "content_type": self.content_type,
            "retrieved_at": self.retrieved_at,
            "sha256": hashlib.sha256(self.body).hexdigest(),
        }


class SafeFetcher:
    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolver: Resolver | None = None,
        max_bytes: int = 2_000_000,
        timeout: float = 20.0,
        max_redirects: int = 3,
    ):
        self.transport = transport
        self.resolver = resolver or resolve_public
        self.max_bytes = max_bytes
        self.timeout = timeout
        self.max_redirects = max_redirects

    async def fetch(self, url: str, *, allow_missing: bool = False) -> FetchResult:
        try:
            async with asyncio.timeout(self.timeout):
                return await self._fetch(url, allow_missing=allow_missing)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise SourceUnavailable("Source request timed out.", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise SourceUnavailable("Source request failed.", retryable=True) from exc

    async def _fetch(self, url: str, *, allow_missing: bool) -> FetchResult:
        async with httpx.AsyncClient(
            transport=self.transport, trust_env=False, follow_redirects=False, timeout=self.timeout
        ) as client:
            current = url
            for hop in range(self.max_redirects + 1):
                scheme, host, port = validate_url(current)
                try:
                    literal = str(ipaddress.ip_address(host))
                except ValueError:
                    addresses = await self.resolver(host, port)
                else:
                    addresses = [literal]
                if not addresses:
                    raise SourceUnavailable("Source has no usable DNS addresses.")
                for address in addresses:
                    validate_ip(address)
                address = addresses[0]
                authority = f"[{address}]" if ":" in address else address
                default_port = 443 if scheme == "https" else 80
                if port != default_port:
                    authority += f":{port}"
                parsed = urlsplit(current)
                pinned = urlunsplit((scheme, authority, parsed.path or "/", parsed.query, ""))
                hostname_header = f"[{host}]" if ":" in host else host
                if port != default_port:
                    hostname_header += f":{port}"
                client.cookies.clear()
                async with client.stream(
                    "GET",
                    pinned,
                    headers={
                        "Host": hostname_header,
                        "User-Agent": USER_AGENT,
                        "Accept": "text/html, application/rss+xml, application/atom+xml, application/xml, text/plain;q=0.8",
                        "Accept-Encoding": "gzip, deflate",
                    },
                    extensions={"sni_hostname": host},
                ) as response:
                    if response.status_code in {301, 302, 303, 307, 308}:
                        if hop == self.max_redirects or not response.headers.get("location"):
                            raise SourceUnavailable("Source exceeded the redirect limit.")
                        current = urljoin(current, response.headers["location"])
                        continue
                    if response.status_code >= 400 and not (
                        allow_missing and response.status_code in {404, 410}
                    ):
                        raise SourceUnavailable(
                            f"Source returned HTTP {response.status_code}.",
                            retryable=response.status_code >= 500,
                        )
                    length = response.headers.get("content-length", "0")
                    if length.isdigit() and int(length) > self.max_bytes:
                        raise UnsafeSource("Source exceeds the configured response limit.")
                    mime = response.headers.get("content-type", "text/plain").split(";")[0].strip().lower()
                    allowed = {
                        "text/html",
                        "text/plain",
                        "application/xhtml+xml",
                        "application/rss+xml",
                        "application/atom+xml",
                        "application/xml",
                        "text/xml",
                        "application/json",
                    }
                    if mime not in allowed:
                        raise UnsafeSource("Source is not a supported text document.")
                    chunks, size = [], 0
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > self.max_bytes:
                            raise UnsafeSource("Decompressed source exceeds the response limit.")
                        chunks.append(chunk)
                    return FetchResult(
                        current, response.status_code, mime, b"".join(chunks), datetime.now(UTC).isoformat()
                    )
        raise SourceUnavailable("Source could not be retrieved.")

    async def check_robots(self, url: str) -> None:
        validate_url(url)
        parsed = urlsplit(url)
        robots_url = urlunsplit((parsed.scheme, parsed.netloc, "/robots.txt", "", ""))
        result = await self.fetch(robots_url, allow_missing=True)
        if result.status_code in {404, 410}:
            return
        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(result.text.splitlines())
        if not parser.can_fetch(USER_AGENT, url):
            raise UnsafeSource("The source disallows this research crawler in robots.txt.")
