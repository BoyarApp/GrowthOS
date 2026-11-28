import base64
import hashlib
import json
from dataclasses import asdict, is_dataclass
from datetime import datetime
from enum import Enum
from urllib.parse import urlparse

from cryptography.fernet import Fernet

from growthos.errors import DomainError


def jsonable(value):
    if is_dataclass(value):
        return jsonable(asdict(value))
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in value]
    return value


def digest(value):
    return hashlib.sha256(
        json.dumps(jsonable(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def serialize(row):
    from sqlalchemy import inspect

    hidden = {"ciphertext", "unsubscribe_token", "payload_digest", "worker_id"}
    return {c.key: jsonable(getattr(row, c.key)) for c in inspect(row).mapper.columns if c.key not in hidden}


def cipher(settings):
    key = settings.encryption_key or base64.urlsafe_b64encode(
        hashlib.sha256(settings.auth_secret.encode()).digest()
    )
    return Fernet(key)


def check_url(url):
    import ipaddress

    p = urlparse(url)
    if p.scheme not in ("https", "http") or not p.hostname or p.username or p.password:
        raise DomainError("invalid_url", "A public HTTP(S) URL without credentials is required")
    if p.hostname.lower() in ("localhost", "metadata.google.internal") or p.hostname.endswith(".local"):
        raise DomainError("invalid_url", "Private hosts are not allowed")
    try:
        if not ipaddress.ip_address(p.hostname).is_global:
            raise DomainError("invalid_url", "Private network destinations are not allowed")
    except ValueError:
        pass
    return url


def post_digest(post, asset):
    from datetime import timezone
    from growthos.db import aware

    return digest(
        {
            "asset": asset.digest,
            "account": post.account_id,
            "scheduled_at": aware(post.scheduled_at).astimezone(timezone.utc).isoformat(),
            "options": post.options,
        }
    )
