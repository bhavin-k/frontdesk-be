"""Describe how each screening call ended in the terms HR uses."""

from uuid import UUID

from psycopg import sql

from recruitment.modules.screening.schemas.catalog import CallFilters

# The carrier reports the candidate's side as "Callee"; its guide also calls it "Call recipient".
# A phone that loses signal can be reported the same way, so this is not proof of hanging up.
CALLS = sql.SQL("""
    SELECT a.id,a.screening_id,s.opening_id,o.title,
           coalesce(a.ended_at,a.created_at) AS called_at,
           extract(epoch FROM a.ended_at-a.answered_at) AS seconds,
           CASE
               WHEN a.outcome='completed' THEN 'completed'
               WHEN a.outcome='callback_requested' THEN 'another_time'
               WHEN a.outcome IN ('declined','consent_withdrawn') THEN 'declined'
               WHEN a.outcome='human_requested' THEN 'asked_hr'
               WHEN a.outcome='wrong_person' THEN 'wrong_person'
               WHEN a.outcome='voicemail' THEN 'voicemail'
               WHEN a.outcome IN ('no_answer','busy') THEN 'no_answer'
               WHEN a.outcome='timeout' AND a.trace->'closure'->>'reason'='inactivity'
                    THEN 'silent'
               WHEN a.outcome='timeout' THEN 'time_up'
               WHEN a.answered_at IS NULL THEN 'failed'
               WHEN a.trace->'closure'->>'reason' IN ('off_topic_limit','language_unavailable')
                    THEN 'ended_early'
               WHEN a.outcome='disconnected'
                    AND lower(a.trace->'carrier'->>'hangup_source') IN ('callee','call recipient')
                    THEN 'candidate_side'
               ELSE 'cut_off'
           END AS result
    FROM frontdesk.call_attempts a
    JOIN frontdesk.screenings s ON (s.tenant_id,s.id)=(a.tenant_id,a.screening_id)
    JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(s.tenant_id,s.candidate_id)
    JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(s.tenant_id,s.opening_id)
    WHERE a.tenant_id=%s AND (a.outcome IS NOT NULL OR a.status='failed')
      AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
""")
# One call per candidate and job, unless every call is asked for.
FINISHED_CALLS = sql.SQL("""
    SELECT * FROM (
        SELECT calls.*,row_number() OVER (
            PARTITION BY screening_id ORDER BY called_at DESC,id) AS recency
        FROM ({}) calls
        WHERE %s::int IS NULL OR called_at>=now()-make_interval(days=>%s)
    ) ranked WHERE %s OR recency=1
""").format(CALLS)


def finished_calls(tenant: UUID, filters: CallFilters) -> tuple[object, ...]:
    """Return the parameters of FINISHED_CALLS."""
    return (tenant, filters.days, filters.days, filters.every_call)
