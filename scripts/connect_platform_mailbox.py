"""Connect the one platform-owned mailbox that sends account email (signup codes, resets).

Run once per environment, inside the API container so it uses the configured Composio key:

    docker compose run --rm frontdesk-api python scripts/connect_platform_mailbox.py link
    # open the printed link, authorize the mailbox, then:
    docker compose run --rm frontdesk-api python scripts/connect_platform_mailbox.py \
        verify --account ca_...

Then set the printed FRONTDESK_PLATFORM_COMPOSIO_* values in .env.docker and recreate the API.
"""

import argparse
import os
import sys

from recruitment.modules.email.adapters.composio import ComposioMailbox

DEFAULT_USER = "frontdesk-platform"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("link", "verify"))
    parser.add_argument("--provider", choices=("gmail", "outlook"), default="gmail")
    parser.add_argument("--user-id", default=DEFAULT_USER, help="Composio user id to connect as.")
    parser.add_argument("--account", help="Connected account id printed by the link step.")
    args = parser.parse_args()
    key = os.environ.get("RECRUITMENT_COMPOSIO_API_KEY") or os.environ.get("COMPOSIO_API_KEY")
    if not key:
        raise SystemExit("Set RECRUITMENT_COMPOSIO_API_KEY (or COMPOSIO_API_KEY) first.")
    composio = ComposioMailbox(key, fake=False)
    if args.action == "link":
        callback = os.environ.get("RECRUITMENT_PUBLIC_APP_URL", "http://localhost:3100")
        auth_config = (
            os.environ.get("RECRUITMENT_COMPOSIO_OUTLOOK_AUTH_CONFIG_ID", "")
            if args.provider == "outlook"
            else ""
        )
        account, url = composio.connect_link(
            args.user_id, callback.rstrip("/") + "/login", args.provider, auth_config
        )
        sys.stdout.write(f"Open this link and authorize the mailbox:\n{url}\n\n")
        sys.stdout.write(f"Then run: verify --account {account} --provider {args.provider}\n")
        return
    if not args.account:
        raise SystemExit("Pass --account with the id printed by the link step.")
    address = composio.verified_address(args.account, args.user_id, args.provider)
    sys.stdout.write(
        f"Connected {address}. Add to .env.docker:\n"
        f"FRONTDESK_PLATFORM_COMPOSIO_ACCOUNT_ID={args.account}\n"
        f"FRONTDESK_PLATFORM_COMPOSIO_USER_ID={args.user_id}\n"
        f"FRONTDESK_PLATFORM_COMPOSIO_PROVIDER={args.provider}\n"
    )


if __name__ == "__main__":
    main()
