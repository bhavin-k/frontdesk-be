import re
from collections.abc import Mapping

from recruitment.modules.document_processing.schemas.documents import (
    DocumentFacts,
    Employment,
    Evidence,
)

MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
MONTH_NAME = "|".join(dict.fromkeys(name for month in MONTHS for name in (month, month[:3])))
MONTH_DATE = rf"(?:\d{{4}}-(?:0[1-9]|1[0-2])|(?:{MONTH_NAME})\.?[ \t]+\d{{4}})"
CURRENT_DATE = r"(?:present|current|ongoing)"


def _month(value: str) -> str:
    if value[0].isdigit():
        return value
    name, year = value.casefold().split()
    month = next(number for number, label in enumerate(MONTHS, 1) if label.startswith(name[:3]))
    return f"{year}-{month:02d}"


def _recover_entry(entry: Employment, page: str) -> Employment:
    has_dates = entry.start_month and (entry.end_month or entry.current)
    if not page or not entry.role.strip() or has_dates:
        return entry
    role = r"[ \t]+".join(map(re.escape, entry.role.split()))
    header = re.compile(
        rf"^[ \t]*{role}(?:[ \t]+|[ \t]*\r?\n[ \t]*)"
        rf"(?P<start>{MONTH_DATE})[ \t]*(?:[-–—]|to)[ \t]*"
        rf"(?P<end>{MONTH_DATE}|{CURRENT_DATE})[ \t]*\r?$",
        re.MULTILINE | re.IGNORECASE,
    )
    matches = list(header.finditer(page))
    if len(matches) != 1:
        return entry
    match = matches[0]
    start = _month(match["start"])
    end = None if re.fullmatch(CURRENT_DATE, match["end"], re.IGNORECASE) else _month(match["end"])
    if (
        (entry.start_month and entry.start_month != start)
        or (entry.end_month and entry.end_month != end)
        or (entry.current and end is not None)
        or (end and start > end)
    ):
        return entry
    quote = match[0].strip()
    if len(quote) > 1500:
        return entry
    return entry.model_copy(
        update={
            "start_month": start,
            "end_month": end,
            "current": end is None,
            "evidence": Evidence(page=entry.evidence.page, quote=quote),
        }
    )


def recover_employment_dates(facts: DocumentFacts, pages: Mapping[int, str]) -> DocumentFacts:
    """Fill missing dates only from a unique, exact role heading on the cited page."""
    employment = [
        _recover_entry(entry, pages.get(entry.evidence.page, "")) for entry in facts.employment
    ]
    if employment == facts.employment:
        return facts
    return facts.model_copy(update={"employment": employment})
