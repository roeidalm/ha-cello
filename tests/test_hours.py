"""Synthetic schedules for end-of-day and explicitly authorized restart decisions."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.cello.api import ISRAEL, Parking
from custom_components.cello.hours import Window, opening_after_close, valid_start, window

THURSDAY = datetime(2030, 2, 7, 13, tzinfo=ISRAEL)
OPENING = THURSDAY.replace(hour=9) + timedelta(days=1)
CLOSING = THURSDAY.replace(hour=18)
PARKED = Parking(
    100,
    "00010001",
    7,
    5,
    "אזור בדיקה",
    THURSDAY,
    THURSDAY.replace(hour=16),
    THURSDAY.replace(hour=15),
    18,
    41,
)
WEEK = {
    "ID": 41,
    "CityID": 7,
    "ZoneID": 5,
    "CategoryTypeID": 4,
    "TypeID": 1,
    "BeginAt": "07:30",
    "EndAt": "18:00",
    "DaysOfWeek": 31,
    "ParkingMaxTime": 180,
    "HourPrice": 6.0,
    "DailyCapPrice": None,
}
FRIDAY = {
    **WEEK,
    "ID": 42,
    "DaysOfWeek": 32,
    "BeginAt": "09:00:00",
    "EndAt": "15:30",
    "HourPrice": 4.5,
}
SCHEDULE = [
    {**FRIDAY, "ID": 901, "CategoryTypeID": 6, "BeginAt": "06:00", "HourPrice": 1},
    {**WEEK, "ID": 902, "CategoryTypeID": 6, "EndAt": "13:00"},
    WEEK,
    FRIDAY,
]


def test_session_limit_does_not_mean_end_of_day():
    decision = window(PARKED, SCHEDULE)
    assert decision.extendable
    assert not decision.final
    assert decision.closes == CLOSING
    assert decision.tomorrow == OPENING
    assert decision.tomorrow_price == 4.5
    assert decision.tomorrow_id == 42


@pytest.mark.parametrize("end", [CLOSING, CLOSING + timedelta(seconds=29)])
def test_terminal_session_never_extends(end):
    decision = window(replace(PARKED, end=end), SCHEDULE)
    assert decision.final and not decision.extendable
    assert decision.tomorrow == OPENING
    assert not window(replace(PARKED, server_time=PARKED.end), SCHEDULE).extendable


def test_no_saturday_is_not_an_implicit_permission_for_sunday():
    friday = replace(
        PARKED, start=OPENING, end=OPENING.replace(hour=15, minute=30), server_time=OPENING, tariff_id=42
    )
    decision = window(friday, SCHEDULE)
    assert decision.final and decision.tomorrow is None
    assert decision.tomorrow_id is decision.tomorrow_price is None


def test_friday_offer_uses_the_next_opening_in_the_original_category():
    close = OPENING.replace(hour=15, minute=30)
    sunday = opening_after_close(close, 7, 5, 42, SCHEDULE)
    assert sunday and sunday.opens == OPENING.replace(hour=7, minute=30) + timedelta(days=2)
    assert (sunday.tariff_id, sunday.price) == (41, 6.0)
    saturday = {**FRIDAY, "ID": 45, "DaysOfWeek": 64}
    paid = opening_after_close(close, 7, 5, 42, [*SCHEDULE, saturday])
    assert paid and paid.tariff_id == 45 and paid.opens == OPENING + timedelta(days=1)
    other = {**saturday, "CategoryTypeID": 6}
    assert opening_after_close(close, 7, 5, 42, [*SCHEDULE, other]) == sunday
    assert not opening_after_close(close - timedelta(minutes=1), 7, 5, 42, SCHEDULE)
    for offset in (0, 1, 2):
        excluded = {close.date() + timedelta(days=offset)}
        assert not opening_after_close(close, 7, 5, 42, SCHEDULE, excluded_dates=excluded)


@pytest.mark.parametrize(
    "changes",
    [{"HourPrice": 0}, {"EndAt": "unknown"}, {"DaysOfWeek": 128}, {"TypeID": 2}, {"DaysOfWeek": 1}],
)
def test_saturday_or_sunday_ambiguity_never_implies_a_free_day(changes):
    close = OPENING.replace(hour=15, minute=30)
    extra = {**FRIDAY, "ID": 45, "DaysOfWeek": 64, **changes}
    assert not opening_after_close(close, 7, 5, 42, [*SCHEDULE, extra])


def test_holiday_exceptions_block_automatic_actions():
    assert window(PARKED, SCHEDULE, excluded_dates={THURSDAY.date()}) == Window()
    day_off = {OPENING.date()}
    decision = window(replace(PARKED, end=CLOSING), SCHEDULE, excluded_dates=day_off)
    assert decision.final and decision.tomorrow is None
    assert not valid_start(OPENING, 7, 5, 42, 4.5, SCHEDULE, excluded_dates=day_off)


def test_confirmed_rate_and_jerusalem_day_are_rechecked_at_opening():
    assert valid_start(OPENING.astimezone(UTC), 7, 5, 42, 4.5, SCHEDULE)
    assert valid_start(OPENING + timedelta(seconds=179), 7, 5, 42, 4.5, SCHEDULE)
    for now in (
        OPENING - timedelta(seconds=1),
        OPENING + timedelta(minutes=3),
        OPENING.replace(tzinfo=None),
        OPENING + timedelta(days=1),
    ):
        assert not valid_start(now, 7, 5, 42, 4.5, SCHEDULE)
    for changed in ({"HourPrice": 5}, {"ID": 45}, {"BeginAt": "10:00"}, {"DaysOfWeek": 64}):
        assert not valid_start(OPENING, 7, 5, 42, 4.5, [WEEK, {**FRIDAY, **changed}])
    assert not valid_start(OPENING, 7, 6, 42, 4.5, SCHEDULE)
    assert not valid_start(OPENING, 8, 5, 42, 4.5, SCHEDULE)
    assert not valid_start(OPENING, 7, 5, 42, float("nan"), SCHEDULE)


@pytest.mark.parametrize(
    "change",
    [
        {"ID": 9},
        {"CityID": 8},
        {"ZoneID": 6},
        {"CategoryTypeID": None},
        {"TypeID": 2},
        {"DaysOfWeek": 32},
        {"DaysOfWeek": 0},
        {"DaysOfWeek": 128},
        {"DaysOfWeek": True},
        {"BeginAt": ""},
        {"BeginAt": "14:00"},
        {"BeginAt": "17:00", "EndAt": "08:00"},
        {"EndAt": "25:30"},
        {"EndAt": None},
        {"EndAt": "12:00"},
        {"HourPrice": 0},
        {"HourPrice": float("inf")},
        {"HourPrice": "6"},
        {"FirstHourPrice": 2.5},
        {"FreeTime": 15},
        {"DailyCapPrice": 7},
        {"ExtraText": "special hours"},
    ],
)
def test_inconsistent_or_unknown_rate_never_authorizes_payment(change):
    assert window(PARKED, [{**WEEK, **change}, FRIDAY]) == Window()


def test_multiple_rates_do_not_cause_a_guess():
    assert window(PARKED, [*SCHEDULE, {**WEEK, "ID": 55}]) == Window()
    assert window(PARKED, [*SCHEDULE, WEEK]) == Window()
    conflict = [*SCHEDULE, {**FRIDAY, "ID": 56, "HourPrice": 2.5}]
    assert window(PARKED, conflict).tomorrow is None
    assert not valid_start(OPENING, 7, 5, 42, 4.5, conflict)


def test_no_guesstimates_from_an_unmatched_session():
    assert window(PARKED, []) == Window()
    assert window(replace(PARKED, tariff_id=None), SCHEDULE) == Window()
    assert window(replace(PARKED, start=THURSDAY.replace(tzinfo=None)), SCHEDULE) == Window()
    assert window(replace(PARKED, end=OPENING), SCHEDULE) == Window()
    assert window(replace(PARKED, server_time=THURSDAY.replace(hour=9)), SCHEDULE) == Window()
