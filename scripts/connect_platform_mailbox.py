"""Show which Composio connected account sends account email for FRONTDESK_MAIN_EMAIL.

Connect the mailbox in the Composio dashboard first (Gmail or Outlook auth config, Connected
accounts, Connect account; any user id), then run inside the API container:

    docker compose run --rm frontdesk-api python scripts/connect_platform_mailbox.py check
"""

import argparse
import sys

from recruitment.common.services.sqlalchemy_database import Database
from recruitment.core.config import Settings
from recruitment.core.errors import AppError, ProviderError
from recruitment.modules.auth.services.platform_mail import PlatformMail, auth_tenant_accounts


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("check",))
    parser.parse_args()
    settings = Settings()
    db = Database(settings)
    try:
        mailbox = PlatformMail(settings, auth_tenant_accounts(db)).resolve()
    except (AppError, ProviderError) as exc:
        raise SystemExit(getattr(exc, "message", None) or f"Composio failed: {exc.code}") from None
    finally:
        db.dispose()
    sys.stdout.write(
        f"{mailbox['mailbox_address']} sends account email through {mailbox['provider']} "
        f"account {mailbox['composio_connected_account_id']} "
        f"(user id {mailbox['composio_user_id']}).\n"
    )


if __name__ == "__main__":
    main()
