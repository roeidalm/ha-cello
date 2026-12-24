"""Synthetic hourly schedules for a vehicle with no known discount eligibility."""

import json
from datetime import date, datetime, timedelta

import pytest

from custom_components.cello.api import ISRAEL
from custom_components.cello.plan_rates import quote

THURSDAY = date(2030, 2, 7)
FRIDAY = THURSDAY + timedelta(days=1)
WEEK = {
    "ID": 21,
    "CityID": 9,
    "ZoneID": 0,
    "CategoryTypeID": 1,
    "CategoryTypeName": "אורח",
    "TypeID": 1,
    "DaysOfWeek": 31,
    "BeginAt": "08:00",
    "EndAt": "18:00",
    "HourPrice": 6.5,
    "ParkingMaxTime": 180,
}
SHORT = {
    **WEEK,
    "ID": 22,
    "DaysOfWeek": 32,
    "BeginAt": "09:00:00",
    "EndAt": "15:00",
    "HourPrice": 5,
}
RESIDENT = {
    **WEEK,
    "ID": 23,
    "CategoryTypeID": 2,
    "CategoryTypeName": "תו תושב",
    "DaysOfWeek": 127,
    "HourPrice": 2,
}
ROWS = [RESIDENT, SHORT, WEEK]


def test_no_live_parking_needed_and_resident_discounts_are_not_assumed():
    plan = quote(THURSDAY, "09:30", 9, 0, ROWS)
    assert plan.at == datetime(2030, 2, 7, 9, 30, tzinfo=ISRAEL)
    assert json.loads(json.dumps(plan.as_dict())) == {
        "at": "2030-02-07T09:30:00+02:00",
        "opens": "2030-02-07T08:00:00+02:00",
        "closes": "2030-02-07T18:00:00+02:00",
        "tariff_id": 21,
        "price": 6.5,
        "category": "אורח",
        "category_id": 1,
        "max_minutes": 180,
    }
    assert quote(THURSDAY, "09:30", 9, 0, [RESIDENT]) is None


def test_occurrence_is_specific_to_the_day_and_never_slips_to_another_date():
    friday = quote(FRIDAY, "opening", 9, 0, ROWS)
    assert friday.at == friday.opens == datetime(2030, 2, 8, 9, tzinfo=ISRAEL)
    assert (friday.tariff_id, friday.price, friday.closes.hour) == (22, 5, 15)
    assert quote(FRIDAY, "09:00", 9, 0, ROWS) == friday
    assert quote(FRIDAY, "14:59", 9, 0, ROWS).at == friday.closes - timedelta(minutes=1)
    assert quote(FRIDAY, "15:00", 9, 0, ROWS) is None
    assert quote(FRIDAY, "08:59", 9, 0, ROWS) is None
    assert quote(FRIDAY, "opening", 9, 0, ROWS, excluded_dates={FRIDAY}) is None
    assert quote(FRIDAY + timedelta(days=1), "opening", 9, 0, ROWS) is None
    assert quote(FRIDAY + timedelta(days=2), "opening", 9, 0, ROWS).at.hour == 8


@pytest.mark.parametrize("clock", ["8:00", "08:00:00", "25:00", "", "10:60", "11:15 ", None])
def test_invalid_clock_is_not_treated_as_opening(clock):
    assert quote(THURSDAY, clock, 9, 0, ROWS) is None


@pytest.mark.parametrize("day,clock", [(date(2030, 3, 29), "02:30"), (date(2030, 10, 27), "01:30")])
def test_nonexistent_or_repeated_local_minutes_are_rejected(day, clock):
    rows = [{**WEEK, "DaysOfWeek": 127, "BeginAt": "00:00"}]
    assert quote(day, "08:00", 9, 0, rows)
    assert quote(day, clock, 9, 0, rows) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"ID": True},
        {"CityID": 10},
        {"ZoneID": 1},
        {"DaysOfWeek": 128},
        {"CategoryTypeID": -1},
        {"CategoryTypeName": []},
        {"ParkingMaxTime": -1},
        {"ParkingMaxTime": True},
        {"DailyCapPrice": 18},
        {"FreeTime": 15},
        {"TypeID": 2},
        {"ExtraText": "uncertain"},
        {"HourPrice": float("nan")},
        {"HourPrice": 0},
        {"BeginAt": "19:00"},
    ],
)
def test_malformed_or_complex_rates_are_not_approved(changes):
    assert quote(THURSDAY, "opening", 9, 0, [{**WEEK, **changes}]) is None


def test_unnamed_category_requires_one_unambiguous_general_schedule():
    unnamed = {**WEEK, "CategoryTypeName": None, "ParkingMaxTime": None}
    assert quote(THURSDAY, "10:00", 9, 0, [unnamed]).max_minutes is None
    assert quote(THURSDAY, "10:00", 9, 0, [unnamed, RESIDENT]) is None
    assert quote(THURSDAY, "10:00", 9, 0, [WEEK, WEEK]) is None
    assert quote(THURSDAY, "10:00", 9, 0, [WEEK, {**WEEK, "ID": 70}]) is None
    assert quote(THURSDAY, "10:00", 9, 0, []) is None


def test_multiple_ordinary_categories_require_agreement_on_hours_and_show_the_higher_rate():
    another = {**WEEK, "ID": 71, "CategoryTypeID": 9, "CategoryTypeName": "Guest", "HourPrice": 8}
    assert quote(THURSDAY, "opening", 9, 0, [another, *ROWS]).price == 8
    assert quote(THURSDAY, "opening", 9, 0, [*ROWS, another]).price == 8
    assert quote(THURSDAY, "opening", 9, 0, [*ROWS, {**another, "BeginAt": "09:00"}]) is None
