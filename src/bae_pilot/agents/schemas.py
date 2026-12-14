"""Role-specific structured outputs. None can name recipients or grant permissions."""

import re
import unicodedata
from datetime import date
from typing import Literal

from pydantic import Field, model_validator

from bae_pilot.domain import Contract


class Evidence(Contract):
    statement: str = Field(min_length=1, max_length=1000)
    source_event_ids: list[int] = Field(min_length=1, max_length=40)


class UnderstandingResult(Contract):
    facts: list[Evidence] = Field(default_factory=list, max_length=40)
    interpretations: list[str] = Field(default_factory=list, max_length=10)
    unknowns: list[str] = Field(default_factory=list, max_length=10)
    needs_handoff: bool = False


class StrategyResult(Contract):
    goal: str = Field(min_length=1, max_length=1000)
    tone: str = Field(default="真诚自然", max_length=300)
    avoid: list[str] = Field(default_factory=list, max_length=10)


class PlanningResult(Contract):
    understanding: UnderstandingResult
    strategy: StrategyResult | None = None

    @model_validator(mode="after")
    def require_strategy(self):
        if not self.understanding.needs_handoff and self.strategy is None:
            raise ValueError("a plan must include a strategy unless handing off")
        return self


class TalkResult(Contract):
    action: Literal["reply", "no_reply", "handoff"] = "reply"
    reply: str = Field(default="", max_length=1200)
    requires_deep: bool = False

    @model_validator(mode="after")
    def valid_reply(self):
        if self.action == "reply" and not self.requires_deep and not self.reply.strip():
            raise ValueError("reply action requires nonempty text")
        return self


class ReviewResult(Contract):
    verdict: Literal["pass", "revise", "handoff"]
    reason: str = Field(default="", max_length=1000)


class MemoryItem(Contract):
    kind: Literal["statement", "summary", "inference"]
    content: str = Field(min_length=1, max_length=2000)
    source_event_ids: list[int] = Field(min_length=1, max_length=40)


def normalize_topic(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def explicit_date(quote):
    """Only accept one unambiguous full calendar date in the literal evidence."""
    matches = re.findall(
        r"(?<!\d)(\d{4})(?:年(\d{1,2})月(\d{1,2})[日号]|-(\d{2})-(\d{2}))(?!\d)", quote
    )
    if len(matches) != 1:
        return None
    year, month, day, iso_month, iso_day = matches[0]
    try:
        return date(int(year), int(month or iso_month), int(day or iso_day)).isoformat()
    except ValueError:
        return None


class RelationshipChange(Contract):
    category: Literal["experience", "preference", "agreement", "feeling"]
    subject: Literal["peer", "self", "shared"]
    topic: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=300)
    action: Literal["remember", "progress", "cancel", "complete", "retract"]
    source_event_id: int = Field(strict=True, gt=0, le=2**63 - 1)
    quote: str = Field(min_length=1, max_length=240)
    happened_on: str | None = None

    @model_validator(mode="after")
    def valid_change(self):
        if (
            not self.topic_key
            or len(self.topic_key) > 80
            or not self.content.strip()
            or not self.quote.strip()
        ):
            raise ValueError("relationship memory needs a topic, statement and literal evidence")
        if self.category != "agreement" and self.action in ("cancel", "complete"):
            raise ValueError("only agreements can be cancelled or completed")
        if self.category in ("preference", "feeling") and self.subject == "shared":
            raise ValueError("preferences and feelings must belong to their speaker")
        if self.category == "feeling" and self.content != self.quote:
            raise ValueError("a feeling must preserve the speaker's words")
        if self.happened_on is not None and (
            self.category not in ("experience", "feeling")
            or self.action == "retract"
            or explicit_date(self.quote) != self.happened_on
        ):
            raise ValueError("event dates require literal evidence")
        return self

    @property
    def topic_key(self):
        return normalize_topic(self.topic)


class MemoryUpdate(Contract):
    items: list[MemoryItem] = Field(default_factory=list, max_length=20)
    changes: list[RelationshipChange] = Field(default_factory=list, max_length=10)


class GraphResult(Contract):
    status: Literal["reply", "no_reply", "handoff"]
    reply: str = ""
    trace: list[str]
    model_calls: int
    reason: str = ""
