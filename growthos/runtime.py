from dataclasses import dataclass, field
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

from growthos.config import Settings
from growthos.db import make_database


@dataclass
class Runtime:
    settings: Settings
    session_factory: Any = None
    engine: Any = None
    providers: dict = field(default_factory=dict)
    intelligence: Any = None
    billing_transport: Any = None

    def __post_init__(self):
        if self.session_factory is None:
            if self.settings.database_url.startswith("sqlite:///./"):
                Path(self.settings.database_url.removeprefix("sqlite:///")).parent.mkdir(
                    parents=True, exist_ok=True
                )
            self.engine, self.session_factory = make_database(self.settings.database_url)
        self.settings.asset_dir.mkdir(parents=True, exist_ok=True)

    def provider(self, name=None):
        from growthos.errors import DomainError

        name = name or self.settings.publishing_provider
        if name in self.providers:
            return self.providers[name]
        from growthos.providers import ProviderConfig, PostUploadProvider, PostForMeProvider

        if name == "post-upload":
            key = self.settings.post_upload_api_key
            cls = PostUploadProvider
            url = self.settings.post_upload_base_url
            secret = self.settings.post_upload_webhook_secret
        elif name == "post-for-me":
            key = self.settings.post_for_me_api_key
            cls = PostForMeProvider
            url = self.settings.post_for_me_base_url
            secret = self.settings.post_for_me_webhook_secret
        else:
            raise DomainError("unknown_provider", "Unsupported publishing provider")
        if not key:
            raise DomainError(
                "configuration_required", "Publishing provider credentials are not configured", 503
            )
        provider = cls(
            ProviderConfig(
                api_key=key,
                base_url=url,
                webhook_secret=secret,
                callback_url=f"{self.settings.public_base_url}/connect/complete",
            )
        )
        self.providers[name] = provider
        return provider

    async def aclose(self):
        """Release clients in the event loop that used them, including on failure."""
        clients, self.providers = list(self.providers.values()), {}
        try:
            async with AsyncExitStack() as cleanup:
                for provider in clients:
                    if hasattr(provider, "aclose"):
                        cleanup.push_async_callback(provider.aclose)
        finally:
            if self.engine is not None:
                self.engine.dispose()
