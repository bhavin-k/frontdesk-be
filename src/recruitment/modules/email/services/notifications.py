from sqlalchemy import select

from recruitment.common.models.application import Application
from recruitment.common.models.candidate import Candidate
from recruitment.core.errors import ProviderError
from recruitment.core.time import utcnow
from recruitment.modules.company.models.offers import Offer
from recruitment.modules.email.adapters.smtp_sender import CompanyEmail, CompanySMTP
from recruitment.modules.email.models.communications import OutgoingNotification
from recruitment.modules.email.services.company_email import email_blocked
from recruitment.modules.workflow.models.queue import Lease, WorkerQueue


class NotificationJobs:
    def __init__(self, queue: WorkerQueue) -> None:
        self.queue = queue
        self.sender = CompanySMTP(queue.settings)

    def send(self, lease: Lease) -> None:
        with self.queue.owned(lease) as s:
            record = s.scalar(
                select(OutgoingNotification)
                .where(OutgoingNotification.id == lease.aggregate_id)
                .with_for_update()
            )
            if not record or record.state in {"sent", "uncertain", "cancelled"}:
                return
            if record.state == "sending":
                record.state, record.error_code = "uncertain", "SMTP_OUTCOME_UNCERTAIN"
                return
            if record.application_id:
                application = s.get(Application, record.application_id)
                person = s.get(Candidate, application.candidate_id) if application else None
                if not person or email_blocked(s, person.id):
                    record.state, record.error_code = "cancelled", "EMAIL_BLOCKED"
                    return
                if (
                    str(person.profile.get("email") or "").strip().casefold()
                    != record.recipient.casefold()
                ):
                    record.state, record.error_code = "cancelled", "CANDIDATE_EMAIL_CHANGED"
                    return
            # The offers module was removed; never send a queued private offer link.
            if s.scalar(select(Offer.id).where(Offer.notification_id == record.id)):
                record.state, record.error_code = "cancelled", "OFFER_INACTIVE"
                return
            record.state, record.error_code = "sending", None
            domain = (self.queue.settings.smtp_from_email or "frontdesk.invalid").rsplit("@", 1)[-1]
            message = CompanyEmail(
                record.recipient, record.subject, record.body, f"<{record.id}@{domain}>"
            )
        try:
            self.sender.send(message)
        except ProviderError as error:
            with self.queue.owned(lease) as s:
                record = s.get(OutgoingNotification, lease.aggregate_id)
                if record:
                    record.state = (
                        "uncertain"
                        if error.code == "SMTP_OUTCOME_UNCERTAIN"
                        else "retry_wait"
                        if error.retryable and lease.attempts < self.queue.settings.max_job_attempts
                        else "failed"
                    )
                    record.error_code = error.code
            raise
        with self.queue.owned(lease) as s:
            record = s.get(OutgoingNotification, lease.aggregate_id)
            if record:
                record.state, record.sent_at = "sent", utcnow()
