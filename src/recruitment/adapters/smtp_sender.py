"""TLS-only company SMTP delivery with explicit uncertain-send handling."""

import smtplib
import ssl
from contextlib import suppress
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, formatdate

from email_validator import EmailNotValidError, validate_email

from recruitment.core.config import Settings
from recruitment.core.errors import ProviderError


@dataclass(frozen=True)
class CompanyEmail:
    recipient: str
    subject: str
    text: str
    message_id: str


class CompanySMTP:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def send(self, message: CompanyEmail) -> None:
        cfg = self.settings
        if not cfg.smtp_configured():
            raise ProviderError("SMTP_NOT_CONFIGURED")
        try:
            recipient = validate_email(message.recipient, check_deliverability=False).normalized
            sender = validate_email(
                cfg.smtp_from_email or "", check_deliverability=False
            ).normalized
        except EmailNotValidError:
            raise ProviderError("INVALID_EMAIL_ADDRESS") from None
        if any(
            "\n" in value or "\r" in value
            for value in (message.subject, message.message_id, cfg.smtp_from_name)
        ):
            raise ProviderError("INVALID_EMAIL_HEADER")
        mail = EmailMessage()
        mail["From"] = formataddr((cfg.smtp_from_name, sender))
        mail["To"], mail["Subject"], mail["Message-ID"] = (
            recipient,
            message.subject,
            message.message_id,
        )
        mail["Date"] = formatdate(localtime=False)
        mail.set_content(message.text)
        transport: smtplib.SMTP | None = None
        submitting = False
        try:
            if cfg.smtp_security == "tls":
                transport = smtplib.SMTP_SSL(
                    cfg.smtp_host or "",
                    cfg.smtp_port,
                    timeout=cfg.smtp_timeout_seconds,
                    context=ssl.create_default_context(),
                )
            else:
                transport = smtplib.SMTP(
                    cfg.smtp_host or "", cfg.smtp_port, timeout=cfg.smtp_timeout_seconds
                )
                transport.ehlo()
                transport.starttls(context=ssl.create_default_context())
                transport.ehlo()
            assert cfg.smtp_password is not None
            transport.login(cfg.smtp_username or "", cfg.smtp_password.get_secret_value())
            code, _ = transport.mail(sender)
            if code != 250:
                raise ProviderError("SMTP_SENDER_REJECTED", retryable=400 <= code < 500)
            code, _ = transport.rcpt(recipient)
            if code not in {250, 251}:
                raise ProviderError("SMTP_RECIPIENT_REJECTED", retryable=400 <= code < 500)
            submitting = True
            code, _ = transport.data(mail.as_bytes())
            if code != 250:
                raise ProviderError("SMTP_MESSAGE_REJECTED", retryable=400 <= code < 500)
        except smtplib.SMTPAuthenticationError:
            raise ProviderError("SMTP_AUTHENTICATION_FAILED") from None
        except smtplib.SMTPDataError as error:
            raise ProviderError(
                "SMTP_MESSAGE_REJECTED", retryable=400 <= error.smtp_code < 500
            ) from None
        except (smtplib.SMTPException, OSError):
            raise ProviderError(
                "SMTP_OUTCOME_UNCERTAIN" if submitting else "SMTP_CONNECTION_FAILED",
                retryable=not submitting,
            ) from None
        finally:
            if transport:
                # Delivery is accepted before QUIT; a failed QUIT must never trigger a duplicate.
                with suppress(OSError):
                    transport.close()
