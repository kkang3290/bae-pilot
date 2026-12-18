"""Evidence-bearing memory derived only from persisted messages, never draft text."""

from datetime import UTC, datetime

from bae_pilot.agents.schemas import MemoryUpdate
from bae_pilot.domain import AppError
from bae_pilot.models.base import complete_role
from bae_pilot.models.context import add_relationship_memories, context_chars, model_messages


def _page(rows, new_ids, end, budget, *, continuing):
    messages = model_messages([{**row["payload"], "record_id": row["record_id"]} for row in rows])
    for msg, row in zip(messages, rows, strict=True):
        msg["source_time"] = (
            row["payload"].get("occurred_at")
            or datetime.fromtimestamp(row["received_at"], UTC).isoformat()
        )
    context = {"messages": messages, "new_message_ids": new_ids}
    if (len(new_ids) > 1 or continuing) and context_chars(context) > budget:
        # Split a backlog on source boundaries, never split a message or advance
        # past unseen sources. A single oversized source still fails normally.
        by_id = {m["record_id"]: m for m in messages}
        selected = []
        size = context_chars({"messages": [], "new_message_ids": []})
        if new_ids:
            for source in new_ids:
                item = by_id[source]
                added = context_chars(item) + len(str(source)) + (4 if selected else 0)
                if selected and size + added > budget:
                    end = selected[-1]["record_id"]
                    break
                selected.append(item)
                size += added
            kept_new_ids = new_ids[: len(selected)]
        else:
            kept_new_ids = []
        chosen_ids = {m["record_id"] for m in selected}
        for item in reversed(messages):
            if item["record_id"] in chosen_ids or item["record_id"] > end:
                continue
            added = context_chars(item) + (2 if chosen_ids else 0)
            if chosen_ids and size + added > budget:
                break
            chosen_ids.add(item["record_id"])
            size += added
        selected = [m for m in messages if m["record_id"] in chosen_ids]
        context = {"messages": selected, "new_message_ids": kept_new_ids}
    return end, context


class MemoryService:
    def __init__(self, runtime):
        self.runtime = runtime

    async def update(self, key, version):
        r = self.runtime
        budget = r.settings.max_context_chars
        continuing = False
        while batch := await r.store.memory_batch(key, version, r.settings.context_message_limit):
            end, rows, new_ids = batch
            end, context = _page(rows, new_ids, end, budget, continuing=continuing)
            messages = context["messages"]
            fresh = set(context["new_message_ids"])
            query = "\n".join(m["text"] for m in reversed(messages) if m["record_id"] in fresh)
            candidates = await r.recall(key, query)
            add_relationship_memories(
                context, candidates, available=budget - context_chars(context), max_chars=budget
            )
            visible_ids = {m["record_id"] for m in messages}
            output = await complete_role(r.provider, r.settings, "memory", context, MemoryUpdate)
            if any(not set(item.source_event_ids) <= visible_ids for item in output.items):
                raise AppError("invalid_memory_evidence", 502)
            if any(item.source_event_id not in fresh for item in output.changes):
                raise AppError("invalid_relationship_evidence", 502)
            await r.store.save_memories(key, end, output.items, r.clock(), changes=output.changes)
            if end == version:
                return
            continuing = True
