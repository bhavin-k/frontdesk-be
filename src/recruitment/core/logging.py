"""Keep third-party HTTP logs from leaking OAuth cursor or token-bearing URLs."""

import logging
import re


class PrivateLinkFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn access arguments contain the full path, including bearer links.
        if isinstance(record.args, tuple):
            record.args = tuple(
                re.sub(r"(/search)\?[^\s]+", r"\1?[private]", value)
                if isinstance(value, str)
                else value
                for value in record.args
            )
        return True


def configure_provider_logging() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, PrivateLinkFilter) for item in access.filters):
        access.addFilter(PrivateLinkFilter())
    for name in ("httpx", "httpcore", "google.auth", "google_auth_oauthlib", "msal", "oauthlib"):
        logging.getLogger(name).setLevel(logging.WARNING)
