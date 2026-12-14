"""Claim jobs and choose dispatch candidates in one atomic scheduler round.

Only the lock owner runs this statement. A send stays pending until Dispatch
rechecks authorization and reserves the platform interval in its transaction.
"""

POLL = """
WITH ready AS (
    (SELECT job_id FROM jobs j
     WHERE status='pending' AND kind='process' AND due_at<=%(now)s
       AND scope<>ALL(%(busy)s::text[])
       AND NOT EXISTS (SELECT FROM outbox o
           WHERE o.scope=j.scope AND o.status IN ('sending','unknown'))
     ORDER BY due_at,job_id LIMIT %(generation_slots)s)
    UNION ALL
    (SELECT job_id FROM jobs
     WHERE status='pending' AND kind='memory' AND due_at<=%(now)s
       AND scope<>ALL(%(memory_busy)s::text[])
     ORDER BY due_at,job_id LIMIT %(memory_slots)s)
), claimed AS (
    UPDATE jobs SET status='running', attempts=attempts+1
    WHERE status='pending' AND job_id IN (SELECT job_id FROM ready)
    RETURNING job_id,kind,scope,payload,attempts,due_at
), budget AS (
    SELECT * FROM unnest(%(channels)s::text[], %(remaining)s::int[]) AS b(channel,room)
), candidates AS (
    SELECT DISTINCT ON (o.scope) o.send_id,o.scope,c.channel,o.cursor,
           least(o.expires_at,greatest(o.not_before,t.next_start)) AS due_at,
           coalesce(b.room,1) AS room
    FROM outbox o JOIN conversations c USING(scope)
    LEFT JOIN budget b ON b.channel=c.channel
    LEFT JOIN channel_throttles t ON t.channel=c.channel
    WHERE o.status='pending' AND o.scope<>ALL(%(busy)s::text[])
      AND coalesce(b.room,1)>0 AND %(send_slots)s>0
      AND NOT EXISTS (SELECT FROM claimed j WHERE j.scope=o.scope AND j.kind='process')
      AND NOT EXISTS (SELECT FROM outbox x
          WHERE x.scope=o.scope AND x.status IN ('sending','unknown'))
    ORDER BY o.scope,o.cursor
), ranked AS (
    SELECT *,row_number() OVER(PARTITION BY channel ORDER BY due_at,cursor) AS priority
    FROM candidates WHERE due_at<=%(now)s
), selected AS (
    SELECT send_id,scope,channel,priority,due_at,cursor FROM ranked
    WHERE priority<=room ORDER BY priority,due_at,cursor LIMIT %(send_slots)s
)
SELECT
    (SELECT jsonb_agg(to_jsonb(j) - 'due_at' ORDER BY (kind='process') DESC,due_at,job_id)
     FROM claimed j) AS jobs,
    (SELECT jsonb_agg(jsonb_build_object('send_id',send_id,'scope',scope,'channel',channel)
                      ORDER BY priority,due_at,cursor) FROM selected) AS deliveries,
    least((SELECT min(due_at) FROM jobs WHERE status='pending' AND due_at>%(now)s),
          (SELECT min(due_at) FROM candidates WHERE due_at>%(now)s)) AS next_due
"""
