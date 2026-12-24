"""Read ordinary parking hours at a supplied instant without starting a session."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.cello.api import ISRAEL
from custom_components.cello.availability import availability

THU = datetime(2030, 2, 7, 19, tzinfo=ISRAEL)
FRI = THU + timedelta(days=1)
SAT = THU + timedelta(days=2)
SUN = THU + timedelta(days=3)
WEEK = {
    "ID": 11,
    "CityID": 8,
    "ZoneID": 0,
    "CategoryTypeID": 1,
    "CategoryTypeName": "אורח",
    "TypeID": 1,
    "DaysOfWeek": 31,
    "BeginAt": "08:00",
    "EndAt": "19:00",
    "HourPrice": 6.5,
    "ParkingMaxTime": 180,
}
SHORT = {**WEEK, "ID": 12, "DaysOfWeek": 32, "EndAt": "17:00", "HourPrice": 5}
RESIDENT = {
    **WEEK,
    "ID": 13,
    "CategoryTypeID": 2,
    "CategoryTypeName": "תו תושב",
    "DaysOfWeek": 127,
    "EndAt": "22:00",
    "HourPrice": 3,
}
ROWS = [RESIDENT, WEEK, SHORT]
UNKNOWN = {
    "status": "unknown",
    "opens_at": None,
    "closes_at": None,
    "price": None,
    "tariff_id": None,
    "next_at": None,
    "next_price": None,
}


def test_after_close_offers_tomorrow_at_its_own_guest_rate():
    expected = {
        "status": "after",
        "opens_at": "2030-02-07T08:00:00+02:00",
        "closes_at": "2030-02-07T19:00:00+02:00",
        "price": 6.5,
        "tariff_id": 11,
        "next_at": "2030-02-08T08:00:00+02:00",
        "next_price": 5,
    }
    assert json.loads(json.dumps(availability(THU, 8, 0, ROWS))) == expected
    assert availability(THU.astimezone(UTC), 8, 0, ROWS) == expected
    assert availability(THU + timedelta(seconds=5), 8, 0, ROWS) == expected


def test_before_and_during_the_paid_interval_use_local_inclusive_start_and_exclusive_end():
    opening = FRI.replace(hour=8)
    before = availability(opening - timedelta(seconds=1), 8, 0, ROWS)
    assert before["status"] == "before"
    assert before["opens_at"] == before["next_at"] == opening.isoformat()
    assert before["price"] == before["next_price"] == 5
    assert before["tariff_id"] == 12
    # The local date can differ from that of the device.
    assert availability(FRI.replace(hour=0).astimezone(UTC), 8, 0, ROWS) == before
    closing = FRI.replace(hour=17)
    for when in (opening, closing - timedelta(microseconds=1)):
        current = availability(when, 8, 0, ROWS)
        assert current["status"] == "open" and current["closes_at"] == closing.isoformat()
        assert current["next_at"] == SUN.replace(hour=8).isoformat()
    assert availability(closing, 8, 0, ROWS)["status"] == "after"


def test_saturday_with_only_a_resident_discount_is_not_a_guest_window():
    for label in ("תו תושב", "SpecialResident99"):
        result = availability(SAT, 8, 0, [WEEK, SHORT, {**RESIDENT, "CategoryTypeName": label}])
        assert result == {
            **UNKNOWN,
            "status": "closed",
            "next_at": SUN.replace(hour=8).isoformat(),
            "next_price": 6.5,
        }


def test_calendar_exceptions_are_uncertain_and_skipped_when_finding_the_next_opening():
    excluded = {FRI.date(), SAT.date(), SUN.date()}
    monday = (SUN + timedelta(days=1)).replace(hour=8).isoformat()
    for now in (THU, FRI.replace(hour=12), SAT, SUN):
        current = availability(now, 8, 0, ROWS, excluded_dates=excluded)
        assert current["next_at"] == monday
        assert current["status"] == ("after" if now == THU else "unknown")
        if now != THU:
            assert current["opens_at"] is current["closes_at"] is current["price"] is None


def test_next_eligible_week_when_only_one_weekday_is_chargeable():
    rows = [{**SHORT, "CategoryTypeName": None}]
    blocked = {(FRI + timedelta(days=7)).date()}
    next_open = (FRI + timedelta(days=14)).replace(hour=8)
    assert availability(FRI, 8, 0, rows, excluded_dates=blocked)["next_at"] == next_open.isoformat()


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [None],
        [RESIDENT],
        [WEEK, WEEK],
        [WEEK, {**WEEK, "ID": 14}],
        [WEEK, {**WEEK, "ID": 14, "CategoryTypeID": 4, "EndAt": "17:00"}],
        [{**WEEK, "CategoryTypeName": []}],
        [{**WEEK, "DaysOfWeek": 0}],
        [{**WEEK, "DaysOfWeek": True}],
        [{**WEEK, "ZoneID": 2}],
        [{**WEEK, "CityID": 7}],
        [{**WEEK, "BeginAt": "22:00"}],
        [{**WEEK, "HourPrice": float("nan")}],
        [{**WEEK, "FreeTime": 60}],
    ],
)
def test_no_claim_of_free_hours_on_ambiguous_or_inapplicable_tariffs(rows):
    assert availability(THU, 8, 0, rows) == UNKNOWN
    assert availability(SAT, 8, 0, rows) == UNKNOWN


def test_unclear_next_day_does_not_imply_a_later_opening():
    ambiguous = [*ROWS, {**SHORT, "ID": 15, "HourPrice": 9}]
    today = availability(THU, 8, 0, ambiguous)
    assert today["status"] == "after" and today["price"] == 6.5
    assert today["next_at"] is today["next_price"] is None
    assert availability(FRI, 8, 0, ambiguous) == UNKNOWN
    assert availability(SAT, 8, 0, [WEEK, SHORT, {**RESIDENT, "CategoryTypeName": "unclear"}]) == UNKNOWN


def test_israel_dst_uses_the_actual_date_for_the_next_opening_not_a_fixed_day_offset():
    eve = datetime(2030, 3, 28, 19, tzinfo=ISRAEL)
    assert availability(eve, 8, 0, ROWS)["next_at"] == "2030-03-29T08:00:00+03:00"
    assert availability(eve, 8, 0, [WEEK, {**SHORT, "BeginAt": "02:30"}])["next_at"] is None
    for moment in (
        eve.replace(tzinfo=None),
        datetime(2030, 3, 29, 2, 30, tzinfo=ISRAEL),
        datetime(2030, 10, 27, 1, 30, tzinfo=ISRAEL),
        datetime(2030, 10, 27, 1, 30, tzinfo=ISRAEL, fold=1),
    ):
        assert availability(moment, 8, 0, ROWS) == UNKNOWN
