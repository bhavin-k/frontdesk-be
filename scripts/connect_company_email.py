"""Save the locally configured Gmail account as the company's encrypted inbox."""

import argparse
import json
from pathlib import Path
from uuid import UUID, uuid4

from dotenv import dotenv_values
from sqlalchemy import select

from recruitment.common.services.sqlalchemy_database import Database
from recruitment.core.config import Settings
from recruitment.modules.auth.services.auth import Principal
from recruitment.modules.company.services.tenancy import TenancyService
from recruitment.modules.email.adapters.mail_runtime import MailboxRuntime
from recruitment.modules.email.models.phase2 import Mailbox
from recruitment.modules.email.services.mailboxes import MailboxService


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument(
        "--user", type=UUID, required=True, help="Existing company admin or manager"
    )
    parser.add_argument(
        "--activate", action="store_true", help="Collect only new Inbox mail from now"
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    values = dotenv_values(root / ".env")
    settings = Settings(_env_file=root / ".env")
    if settings.mailbox_provider_mode != "real":
        raise RuntimeError("Select real mailbox mode before connecting the company account.")
    if values.get("IMAP_HOST") != "imap.gmail.com" or values.get("IMAP_PORT") != "993":
        raise RuntimeError("This connector requires Gmail IMAP with TLS on port 993.")
    email, password = values.get("IMAP_USER"), values.get("IMAP_PASSWORD")
    if not email or not password:
        raise RuntimeError("Configure IMAP_USER and IMAP_PASSWORD locally first.")
    if settings.smtp_from_email and settings.smtp_from_email.casefold() != email.casefold():
        raise RuntimeError("Use the same company address for the SMTP sender and IMAP inbox.")
    db = Database(settings)
    try:
        tenants = TenancyService(db)
        actor = Principal(args.user, uuid4())
        if tenants.role(actor, args.tenant) not in {"admin", "manager"}:
            raise RuntimeError("The selected user must be an existing company admin or manager.")
        service = MailboxService(tenants, MailboxRuntime(settings))
        with tenants.scope(actor, args.tenant) as session:
            current = session.scalar(select(Mailbox).where(Mailbox.status != "disconnected"))
            existing = (current.id, current.email, current.connection_method) if current else None
        if existing:
            if existing[1] != email or existing[2] != "imap":
                raise RuntimeError(
                    "A different company email connection exists; replace it through Integrations."
                )
            result = service.get(actor, args.tenant, existing[0])
        else:
            result = service.connect_imap(actor, args.tenant, email, password)
        if args.activate and result["status"] == "needs_configuration":
            result = service.configure(
                actor,
                args.tenant,
                result["id"],
                {
                    "expected_generation": result["generation"],
                    "folder_id": "INBOX",
                    "activate": True,
                },
            )
        print(
            json.dumps(
                {
                    "scope": "company",
                    "status": result["status"],
                    "all_jobs": True,
                    "email_sent": False,
                }
            )
        )
    finally:
        db.dispose()


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # Credentials and provider/database response bodies must not enter terminal logs.
        print(json.dumps({"connected": False, "error_type": type(error).__name__}))
        raise SystemExit(1) from None
