"""Compiled, side-effect-free generation graph. Dispatch is intentionally outside it."""

import re
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context

from bae_pilot.agents.schemas import (
    GraphResult,
    PlanningResult,
    ReviewResult,
    StrategyResult,
    TalkResult,
    UnderstandingResult,
)
from bae_pilot.domain import AppError
from bae_pilot.models.base import complete_role
from bae_pilot.models.context import prepare_context

_GREETING = re.compile(
    r"(?:你好|您好|嗨|哈喽|早安|早上好|晚安|晚上好|谢谢|感谢)[！!。~～]?|(?:在吗|在不在)[？?]?|"
    r"(?:hi|hello|hey|thanks|good morning|good night)[!.,?]?",
    re.IGNORECASE,
)
_CHANNEL_MAX_CHARS = {"instagram": 1000}
_CHANNEL_MAX_BYTES = {"wecom": 2048}


def _current_turn(context):
    """Select exactly the new inbound messages, in the same order as the model sees them."""
    inbound = [m for m in context["messages"] if m["direction"] == "inbound"]
    if "queued_event_ids" in context:
        queued = context["queued_event_ids"]
        ids = set(queued)
        inbound = [m for m in inbound if m["record_id"] in ids]
        if len(ids) != len(queued) or len(inbound) != len(queued):
            raise AppError("invalid_context_sources", 502)
    if not inbound:
        raise AppError("invalid_context_sources", 502)
    return inbound


class TurnState(TypedDict, total=False):
    context: dict
    current_turn_ids: list[int]
    required_ids: set[int]
    deep: bool
    rewrites: int
    trace: list[str]
    understanding: dict
    strategy: dict
    talk: dict
    review: dict
    result: dict


class ConversationGraph:
    def __init__(self, provider, settings):
        self.provider = provider
        self.settings = settings
        graph = StateGraph(TurnState)
        combined = settings.planning_mode == "combined" or (
            settings.planning_mode == "auto" and settings.provider == "anthropic"
        )
        self.first_step = "plan" if combined else "understanding"
        if combined:
            graph.add_node("plan", self._plan)
        else:
            graph.add_node("understanding", self._understanding)
            graph.add_node("strategy", self._strategy)
            graph.add_edge("strategy", "talk")
        graph.add_conditional_edges(START, lambda s: self.first_step if s["deep"] else "talk")
        graph.add_conditional_edges(
            self.first_step,
            lambda s: (
                "validate"
                if s["understanding"]["needs_handoff"]
                else ("talk" if combined else "strategy")
            ),
        )
        graph.add_node("talk", self._talk)
        graph.add_node("review", self._review)
        graph.add_node("rewrite", self._rewrite)
        graph.add_node("validate", self._validate)
        graph.add_conditional_edges("talk", self._after_talk)
        graph.add_conditional_edges(
            "review",
            lambda s: (
                "rewrite"
                if s["review"]["verdict"] == "revise" and s["rewrites"] < 1
                else "validate"
            ),
        )
        graph.add_edge("rewrite", "talk")
        graph.add_edge("validate", END)
        self.compiled = graph.compile()

    async def _call(self, role, state, schema):
        if len(state["trace"]) >= self.settings.model_max_calls:
            raise AppError("model_budget_exhausted", 502)
        prepared = prepare_context(
            state["context"],
            role=role,
            state=state,
            required_ids=state["required_ids"],
            max_chars=self.settings.max_context_chars,
        )
        validated = await complete_role(
            self.provider, self.settings, role, prepared.payload, schema
        )
        output = validated.model_dump()
        updates = output if role == "plan" else {role: output}
        understanding = updates.get("understanding")
        if understanding and any(
            not set(item["source_event_ids"]) <= prepared.visible_source_ids
            for item in understanding["facts"]
        ):
            raise AppError("invalid_fact_evidence", 502)
        return {**updates, "trace": [*state["trace"], role]}

    async def _plan(self, state):
        return {**await self._call("plan", state, PlanningResult), "deep": True}

    async def _understanding(self, state):
        return {**await self._call("understanding", state, UnderstandingResult), "deep": True}

    async def _strategy(self, state):
        return await self._call("strategy", state, StrategyResult)

    async def _talk(self, state):
        return await self._call("talk", state, TalkResult)

    async def _review(self, state):
        return await self._call("review", state, ReviewResult)

    async def _rewrite(self, state):
        return {"rewrites": state["rewrites"] + 1}

    def _after_talk(self, state):
        talk = state["talk"]
        if talk["action"] != "reply":
            return "validate"
        if talk["requires_deep"]:
            return "validate" if state["deep"] else self.first_step
        if not self._valid_length(talk["reply"], state["context"].get("channel")):
            return "validate"
        return "review" if state["deep"] else "validate"

    def _valid_length(self, reply, channel=None):
        text = reply.strip()
        if not text:
            return False
        char_limit = self.settings.max_reply_chars
        if channel in _CHANNEL_MAX_CHARS:
            char_limit = min(char_limit, _CHANNEL_MAX_CHARS[channel])
        if len(text) > char_limit:
            return False
        if (
            channel in _CHANNEL_MAX_BYTES
            and len(text.encode("utf-8")) > _CHANNEL_MAX_BYTES[channel]
        ):
            return False
        return True

    async def _validate(self, state):
        talk = state.get("talk", {})
        status = talk.get("action", "handoff")
        reason = ""
        if state.get("understanding", {}).get("needs_handoff") or talk.get("requires_deep"):
            status, reason = "handoff", "needs_human_context"
        reply = talk.get("reply", "").strip()
        if status == "reply" and not self._valid_length(reply, state["context"].get("channel")):
            status, reason = "handoff", "invalid_reply_length"
        # A revise verdict applies to the previous draft. A rewrite can choose
        # silence, but any deep-path reply still needs its own passing review.
        if status == "reply" and state["deep"] and state.get("review", {}).get("verdict") != "pass":
            status, reason = "handoff", "review_not_passed"
        result = GraphResult(
            status=status,
            reply=reply if status == "reply" else "",
            trace=[*state["trace"], "validate"],
            model_calls=len(state["trace"]),
            reason=reason,
        )
        return {"result": result.model_dump()}

    async def run(self, context: dict[str, Any]):
        if context.get("context_overflow"):
            raise AppError("context_too_large", 413)
        current = _current_turn(context)
        current_ids = [m["record_id"] for m in current]
        # Direct callers without a Store snapshot keep all history as well.
        required_ids = set(current_ids)
        if "queued_event_ids" not in context:
            required_ids.update(m["record_id"] for m in context["messages"])
        if context.get("outbound_anchor_id") is not None:
            required_ids.add(context["outbound_anchor_id"])
        deep = not all(
            m["message_type"] == "text" and _GREETING.fullmatch(m["text"].strip()) for m in current
        )
        # Never inherit LangSmith tracing from the shell: fake/offline runs must stay local.
        with tracing_context(enabled=False):
            state = await self.compiled.ainvoke(
                {
                    "context": context,
                    "current_turn_ids": current_ids,
                    "required_ids": required_ids,
                    "deep": deep,
                    "rewrites": 0,
                    "trace": [],
                },
                config={"recursion_limit": 20, "callbacks": []},
            )
        return GraphResult.model_validate(state["result"])
