from dataclasses import dataclass, field
from pathlib import Path
import math


@dataclass(frozen=True)
class EngineConfig:
    """Server-owned provider selection. Never populate URLs from untrusted input."""

    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    model: str | None = None
    image_model: str | None = None
    speech_model: str | None = None
    speech_voice: str = "alloy"
    image_unit_cost_usd: float | None = None
    speech_cost_per_million_chars: float | None = None
    require_cost_configuration: bool = True
    max_cost_usd: float | None = None
    asset_dir: Path = Path("var/assets")
    public_asset_base_url: str = "/assets"
    input_cost_per_million: float = 0.0
    output_cost_per_million: float = 0.0
    allow_private_inference: bool = False
    max_output_tokens: int = 2500
    max_input_chars: int = 50000
    max_response_bytes: int = 2_000_000
    request_timeout_seconds: float = 30.0
    ffmpeg_executable: str = "ffmpeg"
    max_research_sources: int = 12

    def __post_init__(self):
        for rate in (self.input_cost_per_million, self.output_cost_per_million):
            if not math.isfinite(rate) or rate < 0:
                raise ValueError("Inference cost rates must be finite and non-negative.")
        for rate in (self.image_unit_cost_usd, self.speech_cost_per_million_chars):
            if rate is not None and (not math.isfinite(rate) or rate < 0):
                raise ValueError("Media cost rates must be finite and non-negative.")
        if self.max_cost_usd is not None and (not math.isfinite(self.max_cost_usd) or self.max_cost_usd < 0):
            raise ValueError("max_cost_usd must be finite and non-negative.")
        if not 1 <= self.max_output_tokens <= 32000:
            raise ValueError("max_output_tokens must be 1–32000.")
        if not 1 <= self.request_timeout_seconds <= 120:
            raise ValueError("request_timeout_seconds must be 1–120.")
        if not 1 <= self.max_research_sources <= 50:
            raise ValueError("max_research_sources must be 1–50.")
