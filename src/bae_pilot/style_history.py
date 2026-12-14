"""Read an operator-selected direct conversation locally. No event replay or free text cache."""

from dataclasses import dataclass
from itertools import islice, pairwise
from typing import Literal

from pydantic import AwareDatetime, Field

from bae_pilot import response_patterns, writing_style
from bae_pilot.domain import AppError, Contract, ConversationKey, Identifier

MAX_BYTES = 4 * 1024 * 1024


class _Message(Contract):
    speaker: Literal["peer", "self", "other"]
    text: str = Field(max_length=4000)
    occurred_at: AwareDatetime


class _Export(ConversationKey):
    self_id: Identifier
    messages: list[_Message] = Field(min_length=1, max_length=30000)


@dataclass(frozen=True)
class History:
    voice: tuple[writing_style.Sample, ...] = ()
    patterns: tuple[response_patterns.Example, ...] = ()

    @classmethod
    def from_rows(cls, rows):
        samples = (
            sample
            for speaker, text, _ in reversed(rows)
            if speaker == "self" and (sample := writing_style.extract(text))
        )
        return cls(tuple(islice(samples, writing_style.WINDOW)), response_patterns.exchanges(rows))

    def learn(self, rows=(), live=()):
        return {
            **writing_style.learn(rows, self.voice),
            "response_patterns": response_patterns.learn(live, self.patterns),
        }


def read(path, *, binding=None):
    """Unbound reads are for isolated offline preview only."""
    try:
        if not path.is_file():
            raise ValueError
        with path.open("rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError
        export = _Export.model_validate_json(raw)
        if binding is not None and (export.scope, export.self_id) != binding:
            raise ValueError
        messages = export.messages
        if any(a.occurred_at > b.occurred_at for a, b in pairwise(messages)):
            raise ValueError
        return History.from_rows([(m.speaker, m.text, m.occurred_at.timestamp()) for m in messages])
    except (ValueError, OSError, OverflowError):
        # A validation exception can contain the full rejected message.
        pass
    raise AppError("invalid_style_history", 422)


def load(settings):
    return {
        rule.scope: read(
            rule.style_history_file, binding=(rule.scope, settings.account_for(rule).self_id)
        )
        for rule in settings.conversations
        if rule.style_learning and not rule.style_learning_after and rule.style_history_file
    }
