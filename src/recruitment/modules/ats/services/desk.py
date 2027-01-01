from uuid import UUID, uuid4

from recruitment.common.models.database import Connection, Row
from recruitment.common.services.database import SharedDatabase, lock
from recruitment.core.errors import AppError
from recruitment.modules.ats.schemas.pipeline import AlertDecision, ContactDecision
from recruitment.modules.audit.models.events import AuditEvent, append
from recruitment.modules.bulk_intake.services.identity import ActorIdentity, ensure_member
from recruitment.modules.screening.services.information import (
    MAX_INFORMATION_FOLLOW_UPS,
    indian_phone,
    open_information_handoff,
    save_answers,
)
from recruitment.modules.screening.services.outreach import candidate_thread, enqueue_message
from recruitment.modules.screening.services.reply_graph import withdraw_application


def inbox(database: SharedDatabase, tenant: UUID) -> Row:
    with database.transaction() as db:
        alerts = db.execute(
            """SELECT id,label,application_id,created_at,NULL::uuid AS revision_id,
                      action,screening_id,resolution,resolved_at,mailbox_id,voice_provider
               FROM frontdesk.hr_alerts WHERE tenant_id=%s
               UNION ALL
               SELECT r.id,CASE WHEN r.revision=1 THEN 'New candidate' ELSE 'New CV' END
                    || ' · ' || coalesce(c.full_name,'Candidate'),NULL,r.created_at,r.id,
                    NULL,NULL,NULL,NULL,NULL,NULL
               FROM frontdesk.resume_revisions r JOIN frontdesk.candidates c
                 ON (r.tenant_id,r.candidate_id)=(c.tenant_id,c.id)
               JOIN frontdesk.assets a ON (a.tenant_id,a.id)=(r.tenant_id,r.source_asset_id)
               WHERE r.tenant_id=%s AND a.metadata ? 'phase2_batch'
                 AND a.deleted_at IS NULL AND a.metadata->>'status'<>'archived'
                 AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
               ORDER BY created_at DESC,id DESC LIMIT 100""",
            (tenant, tenant),
        ).fetchall()
        reviews = db.execute(
            """WITH flagged AS (
            SELECT DISTINCT phone FROM frontdesk.phone_reviews WHERE tenant_id=%s AND
              status='pending'
            UNION SELECT r.phone FROM frontdesk.phone_reviews r
              JOIN frontdesk.candidates c ON (c.tenant_id,c.id)=(r.tenant_id,r.candidate_id)
              JOIN frontdesk.screenings s
                ON (s.tenant_id,s.candidate_id)=(r.tenant_id,r.candidate_id)
              WHERE r.tenant_id=%s AND r.status='allowed' AND c.phone_e164 IS NULL
                AND c.pending_phone IS NULL AND s.status='invited'
                AND 'phone'=ANY(s.information_pending) AND s.created_at<=r.updated_at
            UNION SELECT phone_e164 FROM frontdesk.candidates c WHERE tenant_id=%s AND
              phone_e164 IS NOT NULL
                AND (retention_expires_at IS NULL OR retention_expires_at>now())
                AND NOT EXISTS (SELECT 1 FROM frontdesk.phone_reviews v
                  WHERE (v.tenant_id,v.candidate_id,v.phone)=(c.tenant_id,c.id,c.phone_e164)
                    AND v.status='allowed')
                AND EXISTS (SELECT 1 FROM frontdesk.candidates d WHERE d.tenant_id=c.tenant_id
                  AND d.id<>c.id AND d.phone_e164=c.phone_e164
                  AND (d.retention_expires_at IS NULL OR d.retention_expires_at>now()))
        )
        SELECT f.phone,c.id,c.full_name AS name,c.email,c.phone_e164,c.pending_phone,r.status,
               a.application_id,a.title,a.resume_revision_id
        FROM flagged f JOIN frontdesk.candidates c ON c.tenant_id=%s
        LEFT JOIN frontdesk.phone_reviews r ON
          (r.tenant_id,r.candidate_id,r.phone)=(c.tenant_id,c.id,f.phone)
        LEFT JOIN LATERAL (
            SELECT ap.id AS application_id,ap.resume_revision_id,o.title
            FROM frontdesk.applications ap JOIN frontdesk.job_openings o
            ON (o.tenant_id,o.id)=(ap.tenant_id,ap.opening_id)
            WHERE ap.tenant_id=c.tenant_id AND ap.candidate_id=c.id ORDER BY ap.updated_at
              DESC LIMIT 1
        ) a ON true
        WHERE (c.phone_e164=f.phone OR r.status IN ('pending','allowed','confirming'))
         AND (c.retention_expires_at IS NULL OR c.retention_expires_at>now())
        ORDER BY f.phone,c.full_name,c.id""",
            (tenant, tenant, tenant, tenant),
        ).fetchall()
        reconnect = db.execute(
            """SELECT id,provider,mailbox_address AS address FROM frontdesk.mailbox_connections
               WHERE tenant_id=%s AND status='reconnect_required'
                 AND NOT starts_with(composio_connected_account_id,'fake:')
               ORDER BY provider,mailbox_address""",
            (tenant,),
        ).fetchall()
    return {"alerts": alerts, "reviews": reviews, "reconnect": reconnect}


def resolve_alert(
    database: SharedDatabase, identity: ActorIdentity, alert: UUID, payload: AlertDecision
) -> Row:
    """Apply or dismiss a withdrawal that only the sender address tied to the candidate."""
    tenant = identity.tenant_id
    with database.transaction() as db:
        member = ensure_member(db, identity)
        row = db.execute(
            """SELECT action,screening_id,application_id,resolution FROM frontdesk.hr_alerts
               WHERE tenant_id=%s AND id=%s AND action IS NOT NULL""",
            (tenant, alert),
        ).fetchone()
        if not row:
            raise AppError("MISSING", "Alert unavailable.", 404)
        if row["resolution"]:
            return {"status": row["resolution"]}
        resolution = "confirmed" if payload.decision == "confirm" else "dismissed"
        if resolution == "confirmed" and (
            thread := candidate_thread(db, tenant, row["screening_id"])
        ):
            withdraw_application(db, tenant, thread, opt_out=row["action"] == "confirm_opt_out")
        db.execute(
            """UPDATE frontdesk.hr_alerts SET resolution=%s,resolved_by_member_id=%s,
                      resolved_at=now()
               WHERE tenant_id=%s AND id=%s""",
            (resolution, member, tenant, alert),
        )
        append(
            db,
            AuditEvent(
                uuid4(),
                tenant,
                member,
                f"ats.withdrawal.{resolution}",
                "screening",
                row["screening_id"],
                {"alert_id": str(alert), "action": row["action"]},
            ),
        )
    return {"status": resolution}


def review_phone(
    database: SharedDatabase,
    identity: ActorIdentity,
    candidate: UUID,
    payload: ContactDecision,
) -> Row:
    tenant = identity.tenant_id
    phone = indian_phone(payload.phone)
    if not phone:
        raise AppError("INVALID_PHONE", "Enter a valid Indian mobile number.", 422)
    with database.transaction() as db:
        lock(db, f"phase2-tenant:{tenant}")
        member = ensure_member(db, identity)
        row = db.execute(
            """SELECT phone_e164,pending_phone FROM frontdesk.candidates
            WHERE tenant_id=%s AND id=%s AND (retention_expires_at IS NULL OR
              retention_expires_at>now())
            FOR UPDATE""",
            (tenant, candidate),
        ).fetchone()
        if not row:
            raise AppError("MISSING", "Candidate unavailable.", 404)
        if payload.action == "correct":
            if phone == row["pending_phone"]:
                return {"status": "confirming"}
            if phone == row["phone_e164"] and not row["pending_phone"]:
                raise AppError("UNCHANGED", "Enter a different number.", 409)
            if db.execute(
                """SELECT 1 FROM frontdesk.phone_reviews WHERE tenant_id=%s
                AND candidate_id=%s AND phone=%s AND status='rejected'""",
                (tenant, candidate, phone),
            ).fetchone():
                raise AppError("REJECTED_PHONE", "Choose a different number.", 409)
            db.execute(
                """INSERT INTO frontdesk.phone_reviews(tenant_id,candidate_id,phone,status)
                SELECT %s,%s,%s,'pending' WHERE EXISTS (
                  SELECT 1 FROM frontdesk.candidates WHERE tenant_id=%s AND id<>%s
                    AND phone_e164=%s AND (retention_expires_at IS NULL OR
                    retention_expires_at>now()))
                ON CONFLICT DO NOTHING""",
                (tenant, candidate, phone, tenant, candidate, phone),
            )
            request_confirmation(db, tenant, candidate, phone)
            return {"status": "confirming"}
        valid = db.execute(
            """SELECT 1 FROM frontdesk.phone_reviews WHERE tenant_id=%s AND phone=%s
             AND status='pending' AND (candidate_id=%s OR %s=phone)""",
            (tenant, phone, candidate, row["phone_e164"]),
        ).fetchone()
        if not valid and row["phone_e164"] == phone:
            valid = db.execute(
                """SELECT 1 FROM frontdesk.candidates WHERE tenant_id=%s AND id<>%s
                AND phone_e164=%s AND (retention_expires_at IS NULL OR
                  retention_expires_at>now())""",
                (tenant, candidate, phone),
            ).fetchone()
        if not valid and not row["phone_e164"] and not row["pending_phone"]:
            valid = db.execute(
                """SELECT 1 FROM frontdesk.phone_reviews r JOIN frontdesk.screenings s
                ON (s.tenant_id,s.candidate_id)=(r.tenant_id,r.candidate_id)
                WHERE r.tenant_id=%s AND r.candidate_id=%s AND r.phone=%s AND r.status='allowed'
                AND s.status='invited' AND 'phone'=ANY(s.information_pending)
                AND s.created_at<=r.updated_at""",
                (tenant, candidate, phone),
            ).fetchone()
        if not valid:
            raise AppError("STALE", "This review has changed. Refresh and try again.", 409)
        decision = "allowed" if payload.action == "allow" else "rejected"
        db.execute(
            """INSERT INTO frontdesk.phone_reviews(tenant_id,candidate_id,phone,status,reviewed_by)
            VALUES (%s,%s,%s,%s,%s) ON CONFLICT(tenant_id,candidate_id,phone) DO UPDATE
            SET status=excluded.status,reviewed_by=excluded.reviewed_by,updated_at=now()""",
            (tenant, candidate, phone, decision, member),
        )
        if decision == "rejected":
            if row["phone_e164"] == phone:
                hold_calls(db, tenant, candidate)
                db.execute(
                    """UPDATE frontdesk.screenings SET
                    information_answers=information_answers-'phone'
                    WHERE tenant_id=%s AND candidate_id=%s AND status IN
                    ('invited','booked','awaiting_rebooking')""",
                    (tenant, candidate),
                )
                db.execute(
                    """UPDATE frontdesk.candidates SET phone_e164=NULL,phone_confirmed_at=NULL
                    WHERE tenant_id=%s AND id=%s""",
                    (tenant, candidate),
                )
            if row["pending_phone"] == phone:
                db.execute(
                    """UPDATE frontdesk.candidates SET pending_phone=NULL WHERE tenant_id=%s
                    AND id=%s""",
                    (tenant, candidate),
                )
        elif not row["pending_phone"] and row["phone_e164"] in (None, phone):
            for item in db.execute(
                """SELECT id FROM frontdesk.screenings WHERE tenant_id=%s AND candidate_id=%s
                AND status='invited' AND 'phone'=ANY(information_pending)""",
                (tenant, candidate),
            ).fetchall():
                thread = candidate_thread(db, tenant, item["id"])
                if (
                    thread
                    and (
                        thread["handoff_status"] is None
                        or (
                            thread["handoff_status"] == "open"
                            and thread["handoff_reason"] == "other"
                        )
                    )
                    and "phone" in thread["information_pending"]
                ):
                    if not save_answers(db, tenant, thread, {"phone": phone}):
                        continue
                    db.execute(
                        """UPDATE frontdesk.screenings SET handoff_status=NULL,handoff_reason=NULL
                        WHERE tenant_id=%s AND id=%s""",
                        (tenant, item["id"]),
                    )
                    if not thread["information_pending"]:
                        enqueue_message(
                            db,
                            tenant,
                            thread,
                            f"details_complete:{uuid4()}",
                            "Thank you for confirming your phone number. Please choose a time "
                            "for your screening using the link below.",
                        )
                    elif thread["follow_up_count"] < MAX_INFORMATION_FOLLOW_UPS:
                        enqueue_message(db, tenant, thread, f"reply_details:{uuid4()}", "")
                    else:
                        open_information_handoff(db, tenant, item["id"])
        db.execute(
            """INSERT INTO frontdesk.hr_alerts(tenant_id,label,application_id)
              SELECT tenant_id,%s,id FROM frontdesk.applications
              WHERE tenant_id=%s AND candidate_id=%s ORDER BY updated_at DESC LIMIT 1""",
            (
                "Phone number rejected. Correction needed."
                if decision == "rejected"
                else "Phone verified by HR.",
                tenant,
                candidate,
            ),
        )
        return {"status": decision}


def hold_calls(db: Connection, tenant: UUID, candidate: UUID) -> None:
    if db.execute(
        """SELECT 1 FROM frontdesk.call_attempts ca JOIN frontdesk.screenings s
          ON (s.tenant_id,s.id)=(ca.tenant_id,ca.screening_id)
          WHERE ca.tenant_id=%s AND s.candidate_id=%s
          AND ca.status IN ('dial_unknown','ringing','active')""",
        (tenant, candidate),
    ).fetchone():
        raise AppError("ACTIVE_CALL", "Wait for the current call to finish first.", 409)
    db.execute(
        """UPDATE frontdesk.call_attempts ca SET status='cancelled',phone_hold=true
        FROM frontdesk.screenings s WHERE (ca.tenant_id,ca.screening_id)=(s.tenant_id,s.id)
        AND s.tenant_id=%s AND s.candidate_id=%s AND ca.status='queued'""",
        (tenant, candidate),
    )


def request_confirmation(db: Connection, tenant: UUID, candidate: UUID, phone: str) -> None:
    rows = db.execute(
        """SELECT s.id FROM frontdesk.screenings s JOIN frontdesk.applications a
        ON (a.tenant_id,a.id)=(s.tenant_id,s.application_id)
        WHERE s.tenant_id=%s AND s.candidate_id=%s AND s.status IN
          ('invited','booked','awaiting_rebooking')
        AND a.stage IN ('shortlisted','screening') AND a.automation_paused_at IS NULL
        AND s.booking_token_expires_at IS NOT NULL ORDER BY s.created_at DESC FOR UPDATE OF s""",
        (tenant, candidate),
    ).fetchall()
    if not rows:
        raise AppError("NO_LINK", "Send an active screening invitation first.", 409)
    if db.execute(
        """SELECT 1 FROM frontdesk.screenings s JOIN frontdesk.screening_bookings b
            ON (s.tenant_id,s.id)=(b.tenant_id,b.screening_id)
            WHERE s.tenant_id=%s AND s.candidate_id=%s AND b.status='booked'
              AND b.starts_at>now() AND NOT s.id=ANY(%s)""",
        (tenant, candidate, [item["id"] for item in rows]),
    ).fetchone():
        raise AppError(
            "PHONE_LOCKED", "Check all active openings before correcting this number.", 409
        )
    hold_calls(db, tenant, candidate)
    db.execute(
        """UPDATE frontdesk.phone_reviews SET status='rejected',updated_at=now()
                    WHERE tenant_id=%s AND candidate_id=%s AND status='pending' AND phone<>%s""",
        (tenant, candidate, phone),
    )
    db.execute(
        "UPDATE frontdesk.candidates SET pending_phone=%s WHERE tenant_id=%s AND id=%s",
        (phone, tenant, candidate),
    )
    for item in rows:
        thread = candidate_thread(db, tenant, item["id"])
        if (
            not thread
            or thread["email_opt_out_at"]
            or thread["mailbox_status"] != "active"
            or thread["opening_status"] != "open"
        ):
            raise AppError("NO_MAIL", "Check contact permissions and mailbox connection.", 409)
        db.execute(
            """UPDATE frontdesk.screenings SET
              information_pending=array_remove(information_pending,'phone'),information_prepared=true
            WHERE tenant_id=%s AND id=%s""",
            (tenant, item["id"]),
        )
        enqueue_message(
            db,
            tenant,
            thread,
            f"phone_change:{uuid4()}",
            f"Please confirm your corrected phone ending in {phone[-4:]} using your booking page. "
            "If your slot has passed, choose another time.",
        )
