from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContentOutput(StrictModel):
    title: str = Field(max_length=200)
    body: str = Field(min_length=1, max_length=20000)
    channel: str = Field(min_length=1, max_length=40)
    cta: str = Field(default="", max_length=400)
    evidence_urls: list[str] = Field(default_factory=list, max_length=20)
    review_notes: list[str] = Field(default_factory=list, max_length=20)


class CalendarItem(StrictModel):
    day: int = Field(ge=1, le=30)
    channel: str = Field(max_length=40)
    topic: str = Field(max_length=400)
    cta: str = Field(default="", max_length=400)


class Hypothesis(StrictModel):
    channel: str = Field(max_length=40)
    action: str = Field(max_length=1000)
    metric: str = Field(max_length=200)
    target: str = Field(max_length=200)
    evidence_urls: list[str] = Field(default_factory=list, max_length=20)


class StrategyOutput(StrictModel):
    positioning: str = Field(max_length=2000)
    audience: list[str] = Field(min_length=1, max_length=12)
    hypotheses: list[Hypothesis] = Field(min_length=1, max_length=15)
    calendar: list[CalendarItem] = Field(min_length=1, max_length=60)
    assumptions: list[str] = Field(min_length=1, max_length=20)
    risks: list[str] = Field(default_factory=list, max_length=20)
    advertising_budget: Literal[0] = 0


class PreviewOutput(StrictModel):
    summary: str = Field(max_length=2000)
    findings: list[str] = Field(max_length=12)
    posts: list[ContentOutput] = Field(min_length=1, max_length=3)
    seven_day_plan: list[CalendarItem] = Field(min_length=1, max_length=7)
    assumptions: list[str] = Field(min_length=1, max_length=12)


class QualificationOutput(StrictModel):
    score: int = Field(ge=0, le=100)
    rationale: str = Field(max_length=2000)
    next_action: Literal[
        "reply_to_enquiry", "request_details", "book_demo", "nurture_with_consent", "decline"
    ]
    confidence: Literal["low", "medium", "high"]
    evidence_urls: list[str] = Field(default_factory=list, max_length=20)


class ScriptScene(StrictModel):
    text: str = Field(min_length=1, max_length=500)
    narration: str = Field(default="", max_length=1000)
    seconds: int = Field(default=5, ge=2, le=15)


class VideoScript(StrictModel):
    title: str = Field(max_length=200)
    scenes: list[ScriptScene] = Field(min_length=1, max_length=8)
    evidence_urls: list[str] = Field(default_factory=list, max_length=20)


class PartnerOutput(StrictModel):
    fit_score: int = Field(ge=0, le=100)
    rationale: str = Field(max_length=2000)
    collaboration: str = Field(max_length=2000)
    draft_message: str = Field(max_length=5000)
    evidence_urls: list[str] = Field(default_factory=list, max_length=20)


class ReviewOutput(StrictModel):
    approved: bool
    evidence_supported: bool
    issues: list[str] = Field(default_factory=list, max_length=20)
    explanation: str = Field(max_length=2000)


TASK_SCHEMAS: dict[str, type[BaseModel]] = {
    "content": ContentOutput,
    "article": ContentOutput,
    "reply": ContentOutput,
    "strategy": StrategyOutput,
    "optimize_strategy": StrategyOutput,
    "preview": PreviewOutput,
    "qualify_lead": QualificationOutput,
    "video_script": VideoScript,
    "partnership": PartnerOutput,
    "review_content": ReviewOutput,
}
