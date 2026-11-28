"""Documented provider limits, deliberately separate from platform promises.

Verified 2026-11-28. Unknown limits are None, not invented exact limits.
Media size/duration validation is also required on the media worker.
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Capability:
    content_types: tuple[str, ...]
    oauth: bool
    caption_limit: int | None = None
    image_limit: int | None = None
    required_options: tuple[str, ...] = ()


POST_UPLOAD_CAPABILITIES: dict[str, Capability] = {
    "linkedin": Capability(("text", "image", "video"), True, 3000, 1),
    "facebook": Capability(("text", "image", "video"), True, 5000, 10),
    "instagram": Capability(("image", "video"), True, 2200, 10),
    "x": Capability(("text", "image", "video"), True, 5000, 1),
    "threads": Capability(("text", "image", "video"), True, 5000, 10),
    "youtube": Capability(("video",), True),
    "tiktok": Capability(("image", "video"), True, required_options=("privacy_level",)),
    "pinterest": Capability(
        ("image", "video"), True, image_limit=5, required_options=("pinterest_board_id",)
    ),
    "reddit": Capability(("text",), True, required_options=("reddit_subreddit",)),
    "bluesky": Capability(("text", "image", "video"), False, 5000, 4),
    "google_business": Capability(("text", "image"), True, 1500),
    "discord": Capability(("text", "image", "video"), False),
    "telegram": Capability(("text", "image", "video"), False),
    "slack": Capability(("text",), False),
    "mastodon": Capability(("text", "image", "video"), False, image_limit=4),
    "wordpress": Capability(("text", "image", "video"), False),
    "devto": Capability(("text",), False),
    "hashnode": Capability(("text", "image"), False, image_limit=1),
    "lemmy": Capability(("text", "image"), False, image_limit=1),
    "nostr": Capability(("text", "image"), False, image_limit=4),
    "whop": Capability(("text", "image", "video"), False, image_limit=4),
    "listmonk": Capability(("text", "image", "video"), False, image_limit=4),
}

POST_FOR_ME_CAPABILITIES: dict[str, Capability] = {
    "linkedin": Capability(("text", "image", "video"), True),
    "facebook": Capability(("text", "image", "video"), True),
    "instagram": Capability(("image", "video"), True),
    "x": Capability(("text", "image", "video"), True),
    "threads": Capability(("text", "image", "video"), True),
    "youtube": Capability(("video",), True),
    "tiktok": Capability(("image", "video"), True),
    "pinterest": Capability(("image", "video"), True),
    "bluesky": Capability(("text", "image", "video"), False),
}

CAPABILITIES = {"post_upload": POST_UPLOAD_CAPABILITIES, "post_for_me": POST_FOR_ME_CAPABILITIES}


def validate_capability(
    provider: str, platform: str, content_type: str, *, caption: str = "", images: int = 0
) -> Capability:
    """Shared preflight; adapters also validate provider-specific required fields."""
    from .base import ProviderError

    capability = CAPABILITIES.get(provider, {}).get(platform)
    if capability is None or content_type not in capability.content_types:
        raise ProviderError("UNSUPPORTED_CONTENT_TYPE")
    if capability.caption_limit is not None and len(caption) > capability.caption_limit:
        raise ProviderError("CAPTION_TOO_LONG")
    if capability.image_limit is not None and images > capability.image_limit:
        raise ProviderError("TOO_MANY_PHOTOS")
    return capability
