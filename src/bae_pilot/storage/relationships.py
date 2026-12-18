"""Relationship memory SQL. Callers hold the Store gate or an enclosing transaction."""

import re
import unicodedata
from itertools import islice

from bae_pilot.agents.schemas import normalize_topic
from bae_pilot.domain import AppError
from bae_pilot.models.context import asks_for_recap
from bae_pilot.profile import BOUNDARY, TOPICS, clipped_negation, dimension, temporary

_STATUS = {
    "remember": "active",
    "progress": "active",
    "cancel": "cancelled",
    "complete": "completed",
    "retract": "retracted",
}
_COLUMNS = """
    m.memory_id, m.category, m.subject, m.topic, m.content, m.status, m.reported_by,
    m.recorded_by, m.source_event_id, m.quote, m.source_version, m.previous_id, m.is_current, m.created_at,
    m.happened_on::text, m.on_timeline,
    COALESCE((e.payload->>'occurred_at')::timestamptz, e.received_at) AS source_time
"""
ELIGIBLE_SOURCE = """
    payload->>'message_type'='text' AND payload->>'conversation_type'='direct'
    AND ((status IN ('queued','handled') AND direction='inbound' AND payload->>'origin'='peer')
      OR (status='handoff' AND direction='outbound' AND payload->>'origin'='human'))
"""


def terms(text):
    """Adjacent Han characters and whole words, with bounded work for a large turn."""

    def tokens():
        for match in re.finditer(
            r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+", unicodedata.normalize("NFKC", text).casefold()
        ):
            word = match[0]
            if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
                for i in range(len(word) - 1):
                    yield word[i : i + 2]
            else:
                yield word[:64]

    return sorted(set(islice(tokens(), 512)))


async def list_memories(store, scope, *, history, limit, before):
    rows = await store._all(
        f"""SELECT {_COLUMNS}
            FROM relationship_memories m JOIN events e ON e.record_id=m.source_event_id AND e.scope=m.scope
            WHERE m.scope=%s AND (m.is_current OR %s) AND m.memory_id<%s
            ORDER BY m.memory_id DESC LIMIT %s""",
        (scope, history, before or 2**63 - 1, limit),
    )
    return list(reversed(rows))


async def profile(store, scope, *, self_id, after):
    # Fetch current communication preferences independently of top-k recall.
    # The quote, not a generated interpretation, is the basis for personalization.
    entries = await store._all(
        """SELECT memory_id,subject,topic,quote,source_event_id,source_time
           FROM relationship_timeline
           WHERE scope=%s AND is_current AND category='preference' AND status='active'
             AND (topic=ANY(%s::text[]) OR starts_with(topic,%s))
           ORDER BY memory_id DESC""",
        (scope, list(TOPICS), BOUNDARY),
    )
    preferences = [
        {**row, "dimension": kind} for row in entries if (kind := dimension(row["topic"]))
    ]
    # Bound the scan even for a chat with no manual replies. Aggregate in SQL
    # so measuring habits doesn't pull private historical texts into a turn.
    observations = await store._all(
        f"""WITH recent AS (
                SELECT e.* FROM events e JOIN conversations c USING(scope)
                WHERE scope=%s AND record_id>c.relationship_start AND record_id<=c.memory_version
                ORDER BY record_id DESC LIMIT 120
            ), samples AS (
                SELECT CASE direction WHEN 'inbound' THEN 'peer' ELSE 'self' END AS subject,
                       char_length(btrim(text)) AS chars, text ~ '[🌀-🫿☀-➿]' AS emoji,
                       row_number() OVER(PARTITION BY direction ORDER BY record_id DESC) AS pos
                FROM recent WHERE status<>'queued' AND {ELIGIBLE_SOURCE}
                   AND (direction='inbound' OR
                        (record_id>%s AND payload->>'sender_id'=%s AND payload->>'client_send_id' IS NULL))
            )
            SELECT subject, count(*) AS sample_size,
                   percentile_disc(0.5) WITHIN GROUP(ORDER BY chars) AS median_chars,
                   count(*) FILTER(WHERE emoji) AS emoji_messages
            FROM samples WHERE pos<=30 GROUP BY subject HAVING count(*)>=8 ORDER BY subject""",
        (scope, after, self_id),
    )
    return {"preferences": preferences, "observations": observations}


async def timeline(store, scope, *, topic, limit, before, timezone="Asia/Shanghai"):
    topic = normalize_topic(topic) if topic is not None else None
    rows = await store._all(
        """WITH zoned AS (
               SELECT memory_id,category,subject,topic,content,status,reported_by,recorded_by,
                      source_event_id,quote,is_current,source_time,happened_on,
                      COALESCE(happened_on, (source_time AT TIME ZONE %s)::date) AS timeline_day
               FROM relationship_timeline
               WHERE scope=%s
           )
           SELECT memory_id,category,subject,topic,content,status,reported_by,recorded_by,
                  source_event_id,quote,is_current,source_time,happened_on::text,timeline_day::text
           FROM zoned t
           WHERE (%s::text IS NULL OR topic=%s)
             AND (%s::bigint IS NULL OR (t.timeline_day,source_time,memory_id) <
                (SELECT timeline_day,source_time,memory_id FROM zoned WHERE memory_id=%s))
           ORDER BY t.timeline_day DESC,source_time DESC,memory_id DESC LIMIT %s""",
        (timezone, scope, topic, topic, before, before, limit),
    )
    return list(reversed(rows))


async def _add_earlier(store, scope, rows, query, earliest):
    """Attach changes only to their own current anchor, never as standalone facts."""
    anchors = {row["memory_id"]: row for row in rows if row.pop("include_history", False)}
    if not anchors:
        return
    steps = await store._all(
        """SELECT a.memory_id AS anchor, h.quote, h.reported_by, h.status,
                  h.source_event_id, h.source_time, h.happened_on::text
           FROM relationship_memories a
           CROSS JOIN LATERAL (
               SELECT * FROM relationship_timeline t
               WHERE t.scope=a.scope AND t.category=a.category AND t.subject=a.subject
                 AND t.topic=a.topic AND NOT t.is_current
               ORDER BY CASE WHEN %s THEN t.memory_id END,
                        (SELECT count(*) FROM unnest(t.terms) term WHERE term=ANY(%s::text[])) DESC,
                        t.memory_id DESC LIMIT 3
           ) h
           WHERE a.scope=%s AND a.memory_id=ANY(%s) AND a.is_current AND a.on_timeline
           ORDER BY h.memory_id""",
        (earliest, query, scope, list(anchors)),
    )
    for step in steps:
        anchor = anchors[step.pop("anchor")]
        anchor.setdefault("earlier", []).append(step)


async def recall(store, scope, text, scores, *, timezone="Asia/Shanghai"):
    if asks_for_recap(text):
        # A story should cover both ends of the relationship. Avoid ranking
        # broad questions by the most common words in the most recent quotes.
        return await store._all(
            """WITH shared AS (
                   SELECT memory_id,category,subject,topic,content,status,reported_by,
                          source_event_id,quote,source_time,happened_on::text,
                          COALESCE(happened_on, (source_time AT TIME ZONE %s)::date) AS timeline_day
                   FROM relationship_timeline
                   WHERE scope=%s AND is_current AND subject='shared' AND category='experience'
               )
               (SELECT * FROM shared ORDER BY timeline_day,source_time,memory_id LIMIT 2)
               UNION
               (SELECT * FROM shared ORDER BY timeline_day DESC,source_time DESC,memory_id DESC LIMIT 6)
               ORDER BY timeline_day,source_time,memory_id""",
            (timezone, scope),
        )
    # Historical terms can identify the right topic, but only its latest
    # version can become a top-level result.
    retrospective = bool(
        re.search("以前|之前|曾经|最早|一开始|当初|当时|后来|过去|那次|那时|变化|变过|吵架后", text)
    )
    query = terms(text)
    rows = await store._all(
        f"""WITH matches AS (
                SELECT memory_id, (SELECT count(*) FROM unnest(terms) t WHERE t=ANY(%s::text[])) AS score
                FROM relationship_memories
                WHERE scope=%s AND is_current AND status<>'retracted' AND terms && %s::text[]
                UNION ALL
                SELECT a.memory_id, (SELECT count(*) FROM unnest(h.terms) t WHERE t=ANY(%s::text[]))
                FROM relationship_memories h
                JOIN relationship_memories a USING(scope,category,subject,topic)
                WHERE %s AND h.scope=%s AND h.on_timeline AND NOT h.is_current
                    AND h.terms && %s::text[] AND a.is_current AND a.on_timeline
            ), recent AS (
                SELECT r.memory_id, 0 AS score
                FROM (VALUES ('agreement'),('preference'),('experience')) kinds(name)
                CROSS JOIN LATERAL (
                    SELECT memory_id FROM relationship_memories
                    WHERE scope=%s AND category=kinds.name AND is_current AND status='active'
                    ORDER BY memory_id DESC LIMIT 2
                ) r
            ), semantic AS (
                SELECT * FROM unnest(%s::bigint[], %s::float8[]) AS hit(memory_id,similarity)
            ), ranked AS (
                SELECT memory_id, max(score) AS score FROM
                    (SELECT * FROM matches UNION ALL SELECT * FROM recent
                     UNION ALL SELECT memory_id, 0 FROM semantic) candidates
                GROUP BY memory_id
            )
            SELECT {_COLUMNS},
                (%s AND (ranked.score>0 OR coalesce(similarity,0)>=0.62)) AS include_history
            FROM ranked
            LEFT JOIN semantic USING(memory_id)
            JOIN relationship_memories m USING(memory_id)
            JOIN events e ON e.record_id=m.source_event_id AND e.scope=m.scope
            WHERE m.scope=%s AND m.is_current AND m.status<>'retracted'
              AND (m.category<>'feeling' OR strpos(%s, m.topic)>0)
            ORDER BY coalesce(similarity, 0.55) + 0.02 * least(ranked.score,4) DESC,
                     ranked.score DESC, m.memory_id DESC LIMIT 8""",
        (
            query,
            scope,
            query,
            query,
            retrospective,
            scope,
            query,
            scope,
            list(scores),
            list(scores.values()),
            retrospective,
            scope,
            normalize_topic(text),
        ),
    )
    await _add_earlier(store, scope, rows, query, earliest="最早" in text or "一开始" in text)
    if rows and scores:
        first = scores.get(rows[0]["memory_id"], 0)
        other = max(
            (score for mid, score in scores.items() if mid != rows[0]["memory_id"]), default=0
        )
        if first >= 0.62 and first - other >= 0.03:
            rows[0]["semantic_match"] = True
    return rows


async def apply_changes(
    store, scope, after, version, changes, created_at, *, operator=False, expected_id=None
):
    if not changes:
        return []
    evidence = await store._all(
        f"""SELECT record_id, text, payload->>'origin' AS origin FROM events
           WHERE scope=%s AND record_id>%s AND record_id<=%s AND record_id=ANY(%s)
             AND {ELIGIBLE_SOURCE}""",
        (scope, after, version, [item.source_event_id for item in changes]),
    )
    by_id = {row["record_id"]: row for row in evidence}
    seen = {}
    written = []
    error_status = 422 if operator else 502
    for item in changes:
        source = by_id.get(item.source_event_id)
        if not source or item.quote not in source["text"]:
            raise AppError("invalid_relationship_evidence", error_status)
        speaker = "peer" if source["origin"] == "peer" else "self"
        if item.subject not in (speaker, "shared"):
            raise AppError("invalid_relationship_subject", error_status)
        if item.category == "preference" and dimension(item.topic_key):
            if temporary(source["text"]):
                if not operator:
                    continue
                if item.action != "retract":
                    raise AppError("temporary_profile_preference", 422)
            if item.action != "retract":
                missing_topic = item.topic_key.startswith(BOUNDARY) and (
                    item.topic_key[len(BOUNDARY) :] not in normalize_topic(item.quote)
                )
                if missing_topic or clipped_negation(source["text"], item.quote):
                    raise AppError("invalid_relationship_evidence", error_status)
        key = (scope, item.category, item.subject, item.topic_key)
        transition = item.action in ("progress", "cancel", "complete")
        if key in seen and (not transition or item.source_event_id <= seen[key]):
            raise AppError("invalid_relationship_duplicate", 502)
        seen[key] = item.source_event_id
        prior = await store._one(
            """SELECT memory_id, status, content, quote, reported_by, source_event_id, happened_on::text
               FROM relationship_memories
               WHERE scope=%s AND category=%s AND subject=%s AND topic=%s AND is_current
               FOR UPDATE""",
            key,
        )
        previous_id = prior["memory_id"] if prior else None
        if operator and expected_id != previous_id:
            raise AppError("relationship_revision_conflict", 409)
        if prior and item.source_event_id <= prior["source_event_id"]:
            # An extraction started before an operator edit may still finish later.
            if not operator:
                continue
            if item.source_event_id < prior["source_event_id"]:
                raise AppError("relationship_revision_conflict", 409)
        status = _STATUS[item.action]
        if (
            prior
            and prior["status"] == status
            and prior["content"] == item.content
            and prior["quote"] == item.quote
            and prior["reported_by"] == speaker
            and prior["happened_on"] == item.happened_on
        ):
            written.append(previous_id)
            continue
        # A self-contained cancellation/completion can be the first record,
        # including when the plan was made and closed in the same batch.
        if item.action == "retract" and not prior:
            raise AppError("invalid_relationship_transition", error_status)
        if item.action == "retract":
            # A later re-add must never resurrect any step before the withdrawal.
            await store._execute(
                """UPDATE relationship_memories SET is_current=false, on_timeline=false
                   WHERE scope=%s AND category=%s AND subject=%s AND topic=%s
                   AND (on_timeline OR is_current)""",
                key,
            )
        elif prior:
            preserve = transition and item.source_event_id > prior["source_event_id"]
            await store._execute(
                """UPDATE relationship_memories SET is_current=false, on_timeline=on_timeline AND %s
                   WHERE memory_id=%s""",
                (preserve, prior["memory_id"]),
            )
        inserted = await store._one(
            """INSERT INTO relationship_memories
               (scope,category,subject,topic,content,status,reported_by,source_event_id,
                quote,source_version,previous_id,terms,created_at,recorded_by,happened_on,on_timeline)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::date,%s) RETURNING memory_id""",
            (
                *key,
                item.content,
                status,
                speaker,
                item.source_event_id,
                item.quote,
                version,
                previous_id,
                terms(item.topic_key + " " + item.content + " " + item.quote),
                created_at,
                "operator" if operator else "model",
                item.happened_on,
                status != "retracted",
            ),
        )
        written.append(inserted["memory_id"])
    return written
