from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from recruitment.modules.company.models.access import allowed
from recruitment.modules.company.models.workspace_rules import ScreeningHours
from recruitment.modules.screening.services.booking import conflicts
from recruitment.modules.screening.services.booking_tokens import IST, candidate_slots


def test_tenant_screening_hours():
    now = datetime(2026, 12, 29, 8, tzinfo=IST)
    expiry = now + timedelta(days=1)
    default = candidate_slots(now, expiry, ScreeningHours())
    assert len(default) == 18
    assert default[0].astimezone(IST).hour == 10
    assert default[-1].astimezone(IST) == now.replace(hour=18, minute=30)
    custom = ScreeningHours(start=570, end=630)
    assert candidate_slots(now, expiry, custom) == [
        now.replace(hour=9, minute=30).astimezone(UTC),
        now.replace(hour=10).astimezone(UTC),
    ]
    assert allowed("admin", "PATCH", "screening-hours")
    assert not allowed("recruiter", "PATCH", "screening-hours")
    assert not allowed("recruiter", "POST", "member-invites")
    assert allowed("recruiter", "GET", "ats/screenings/s/test-link")
    for start, end in [(600, 600), (630, 600), (601, 660), (0, 1470)]:
        with pytest.raises(ValidationError):
            ScreeningHours(start=start, end=end)


def test_companies_choose_their_screening_days():
    friday = datetime(2027, 1, 1, 8, tzinfo=IST)
    expiry = friday + timedelta(days=7)

    def days(hours: ScreeningHours) -> list[int]:
        slots = candidate_slots(friday, expiry, hours)
        return sorted({slot.astimezone(IST).weekday() for slot in slots})

    # Hours saved before days existed also open every day.
    assert days(ScreeningHours.model_validate({"start": 600, "end": 1140})) == [0, 1, 2, 3, 4, 5, 6]
    assert days(ScreeningHours(days=[5, 6])) == [5, 6]
    for chosen in ([], [7], [-1], [1, 1]):
        with pytest.raises(ValidationError):
            ScreeningHours(days=chosen)


def test_five_minute_gap_for_person_or_shared_phone_only():
    start = datetime(2030, 1, 1, 8, tzinfo=UTC)
    end = start + timedelta(minutes=30)
    call = {"starts_at": start, "ends_at": end, "same_contact": True}
    assert conflicts(end + timedelta(minutes=4), call)
    assert not conflicts(end + timedelta(minutes=5), call)
    assert conflicts(start - timedelta(minutes=34), call)
    assert not conflicts(start - timedelta(minutes=35), call)
    assert not conflicts(end, {**call, "same_contact": False})
