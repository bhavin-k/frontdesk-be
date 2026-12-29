from recruitment.modules.hr_review.services.review import MATCHES

PIPELINE = f"""
    SELECT a.id,a.stage,c.email,c.phone_e164,a.candidate_id,a.opening_id,
      a.resume_revision_id,a.job_revision_id,
           coalesce(c.full_name,'Candidate details needed') AS name,o.title,
           m.score AS match_score,s.id AS screening_id,s.overall_score AS screening_score,
           a.updated_at, s.status AS screening_status, s.invite_status, a.automation_paused_at,
           round(m.depth_points * 100 / 30,2) AS cv_depth_score,
           CASE WHEN s.status='completed' AND s.grading_status='ready'
                THEN round((s.overall_score+round(m.depth_points * 100 / 30,2))/2,2)
           END AS interview_score,
           coalesce(s.information_pending,ARRAY[]::text[]) AS information_pending,
           CASE
               WHEN a.stage IN ('rejected','withdrawn','archived') THEN 'closed'
               WHEN a.stage='interview' THEN 'interview'
               WHEN a.stage='screened' OR s.status='completed' THEN 'screening_review'
               WHEN s.status IN ('booked','in_progress') THEN 'scheduled'
               WHEN s.status IN ('awaiting_rebooking','needs_recruiter','expired')
                    OR s.status='invited' AND s.invite_status IN ('sent','captured')
                   THEN 'waiting'
               WHEN a.stage='review' THEN 'review'
               ELSE 'shortlisted'
           END AS step,
           CASE
               WHEN c.email IS NULL THEN 'Contact details needed'
               WHEN a.automation_paused_at IS NOT NULL THEN 'Automation paused'
               WHEN s.id IS NOT NULL AND s.question_set_id IS NULL
                    AND cardinality(s.information_pending)=0 THEN 'Publish the question bank'
               WHEN a.stage='shortlisted' AND s.id IS NULL AND o.screening_question_set_id IS NULL
                    THEN 'Publish the question bank'
               WHEN s.invite_status IN ('queued','sending') THEN 'Invite queued'
               WHEN s.invite_status='failed' THEN 'Email failed'
               WHEN s.invite_status='unknown' THEN 'Check email delivery'
               WHEN s.handoff_status='open' THEN 'Needs recruiter'
               WHEN s.status='needs_recruiter' THEN 'Needs recruiter'
               WHEN s.status='awaiting_rebooking' THEN 'Call missed'
               WHEN s.status='expired' THEN 'Invite expired'
               WHEN s.status='invited' AND s.invite_status='captured'
                    THEN 'Test invite captured'
               WHEN cardinality(s.information_pending)>0 AND s.invite_status='sent'
                    THEN 'Waiting for candidate details'
           END AS attention,
           true AS application
    FROM frontdesk.applications a
    JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(a.tenant_id,a.candidate_id)
    JOIN frontdesk.job_openings o ON (o.tenant_id,o.id)=(a.tenant_id,a.opening_id)
    LEFT JOIN frontdesk.cv_matches m
      ON (m.tenant_id,m.resume_revision_id,m.job_revision_id)=
         (a.tenant_id,a.resume_revision_id,a.job_revision_id)
    LEFT JOIN LATERAL (
        SELECT s.id,s.status,s.overall_score,s.handoff_status,s.information_pending,
               s.grading_status,s.question_set_id,
               m.delivery_status AS invite_status
        FROM frontdesk.screenings s
        LEFT JOIN LATERAL (
            SELECT CASE WHEN delivery_status='sent' AND starts_with(provider_message_id,'fake:')
                        THEN 'captured' ELSE delivery_status END AS delivery_status
            FROM frontdesk.email_messages
            WHERE tenant_id=s.tenant_id AND thread_id=s.email_thread_id AND kind='invite'
            ORDER BY created_at DESC,id DESC LIMIT 1
        ) m ON true
        WHERE s.tenant_id=a.tenant_id AND s.application_id=a.id
        ORDER BY s.created_at DESC,s.id DESC LIMIT 1
    ) s ON true
    WHERE a.tenant_id=%s AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
    UNION ALL
    SELECT m.id,NULL::text,NULL::text,NULL::text,m.candidate_id,m.opening_id,
      m.resume_revision_id,m.job_revision_id,
           coalesce(m.full_name,'Candidate details needed'),m.title,m.score,NULL,NULL,
           coalesce(m.scored_at,m.created_at),NULL,NULL,NULL,NULL,NULL,
           ARRAY[]::text[],'review',NULL,false
    FROM ({MATCHES}) AS m
    WHERE m.status='scored' AND m.active AND NOT m.decided AND m.score>%s
      AND NOT EXISTS (
          SELECT FROM frontdesk.applications a WHERE a.tenant_id=%s
          AND a.candidate_id=m.candidate_id AND a.opening_id=m.opening_id
          AND a.stage NOT IN ('rejected','withdrawn','archived')
      )
"""

PIPELINE_FILTERS = """
    SELECT * FROM ({pipeline}) applications
    WHERE (%s::uuid IS NULL OR opening_id=%s)
      AND (%s::uuid IS NULL OR candidate_id=%s)
      AND strpos(lower(concat_ws(' ',name,title)),lower(%s))>0
      AND (NOT %s OR interview_score>%s)
"""
