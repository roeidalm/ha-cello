"""Synthetic report, rate and elapsed-time tests. Never contact Cello."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from custom_components.cello.api import ISRAEL, CelloClient, CelloError, Parking
from custom_components.cello.history import ClosedParking, DailyStats, Totals, history, totals

NOW = datetime(2026, 2, 8, 12, tzinfo=ISRAEL)
CAR = "00000001"
PARKING = Parking(
    930, CAR, 7, 6, "Test", NOW - timedelta(minutes=45), NOW + timedelta(minutes=75), NOW, 13.0, 11
)
RATE = {"ID": 11, "CityID": 7, "ZoneID": 6, "HourPrice": 6.5}
CLOSED = ClosedParking(1, CAR, NOW - timedelta(hours=3), NOW - timedelta(hours=2), 5.25)
RECORD = {
    "ID": 1,
    "Type": 1,
    "CarNumber": CAR,
    "Price": 5.25,
    "DateIn": "08-02-2026 09:00:00",
    "DateOut": "08-02-2026 10:00:00",
    "Comment": "private-comment",
    "DriverName": "private-name",
}


@pytest.fixture
def client():
    remote = Mock(spec=CelloClient)
    remote._request.return_value = {"List": [RECORD]}
    remote.tariffs.return_value = [RATE]
    return remote


async def test_report_queries_one_calendar_month_and_keeps_only_todays_completed_street_rows(client):
    client._request.return_value = {
        "PDF": "private-link",
        "List": [
            RECORD,
            {**RECORD, "ID": "1", "Type": "1"},
            {"Type": 2},
            {"Type": 3},
            {"Type": 1, "DateOut": "07-02-2026 09:00"},
        ],
    }
    assert await history(client, NOW.date()) == [CLOSED]
    client._request.assert_awaited_once_with(
        "Info/GetTransactionReport", params={"year": 2026, "month": 2, "byBill": "false"}, fresh=True
    )
    client.change.assert_not_awaited()


@pytest.mark.parametrize(
    "report",
    [
        None,
        {},
        {"List": None},
        {"List": [None]},
        {"List": [RECORD, {**RECORD, "Price": 4.75}]},
        {"List": [{**RECORD, "DateIn": "08-02-2026 10:00:01"}]},
        {"List": [{**RECORD, "Type": True}]},
        {"List": [{**RECORD, "DateOut": "broken"}]},
        {"List": [{**RECORD, "CarNumber": ""}]},
    ],
)
async def test_bad_report_is_never_interpreted_as_zero_or_leaked(client, report):
    client._request.return_value = report
    with pytest.raises(CelloError) as exc:
        await history(client, NOW.date())
    assert "private-" not in str(exc.value)


@pytest.mark.parametrize("price", [None, True, float("nan"), float("inf"), "free"])
async def test_unknown_price_preserves_duration_and_does_not_mean_free(client, price):
    client._request.return_value = {"List": [{**RECORD, "Price": price}]}
    closed = await history(client, NOW.date())
    assert totals(closed, [], NOW) == Totals(0, 0, 3600, None, None, 3600, 1)


def test_current_is_prorated_and_rounded_once_and_reported_price_is_separate():
    assert totals([CLOSED], [PARKING], NOW, CAR, [RATE]) == Totals(2700, 4.88, 6300, 10.13, 5.25, 3600, 1)
    assert totals([], [], NOW) == Totals(0, 0, 0, 0, 0, 0, 0)
    assert totals(None, [PARKING], NOW, CAR, [RATE]) == Totals(2700, 4.88, None, None, None, None, None)


def test_filter_vehicle_dedupe_and_never_double_count_pending_closure():
    other = replace(CLOSED, id=3, vehicle="00000002")
    same_id = replace(CLOSED, id=PARKING.id)
    same_start = replace(CLOSED, id=4, start=PARKING.start, end=NOW)
    future = replace(CLOSED, id=5, end=NOW + timedelta(seconds=1))
    rows = [CLOSED, CLOSED, other, same_id, same_start, future]
    assert totals(rows, [PARKING], NOW, CAR, [RATE]) == Totals(2700, 4.88, 6300, 10.13, 5.25, 3600, 1)
    assert totals(rows, [PARKING], NOW, rates=[RATE]) == Totals(2700, 4.88, 9900, 15.38, 10.5, 7200, 2)


@pytest.mark.parametrize(
    "modifiers",
    [
        {"FreeTime": 15},
        {"FirstHourPrice": 0},
        {"SecondHourPrice": 5},
        {"ThirdHourPrice": 2},
        {"DailyCapPrice": 15},
        {"TotalDaysForPeriodPark": 2},
        {"HourPrice": float("nan")},
        {"HourPrice": -2},
        {"HourPrice": 9},
        {"ZoneID": 8},
        {"ID": 55},
    ],
)
def test_complex_or_unreconciled_tariff_does_not_fabricate_payment(modifiers):
    result = totals([CLOSED], [PARKING], NOW, CAR, [{**RATE, **modifiers}])
    assert result == Totals(2700, None, 6300, None, 5.25, 3600, 1)


def test_elapsed_clamped_and_midnight_is_israel_local_time():
    midnight = NOW.replace(hour=0)
    end = midnight + timedelta(hours=1)
    p = replace(PARKING, start=midnight - timedelta(hours=1), end=end)
    report = replace(CLOSED, start=midnight - timedelta(minutes=60), end=midnight + timedelta(minutes=15))
    now = (midnight + timedelta(minutes=30)).astimezone(UTC)
    assert totals([], [p], now, CAR, [RATE]) == Totals(5400, 9.75, 1800, 3.25, 0, 0, 0)
    assert totals([], [p], NOW, CAR, [RATE]) == Totals(7200, 13, 3600, 6.5, 0, 0, 0)
    assert totals([], [PARKING], now, CAR, [RATE]) == Totals(0, 0, 0, 0, 0, 0, 0)
    assert totals([report], [], now, CAR) == Totals(0, 0, 900, 5.25, 5.25, 900, 1)


def test_seconds_follow_real_elapsed_time_across_dst_jump():
    start = datetime(2026, 3, 27, 1, 30, tzinfo=ISRAEL)
    end = start.replace(hour=3)
    assert totals([replace(CLOSED, start=start, end=end)], [], end).today_seconds == 3600


async def test_daily_stats_keep_today_only_and_reuse_rates_when_browsing_elsewhere(client, monkeypatch):
    clock = 1.0
    monkeypatch.setattr("custom_components.cello.history.monotonic", lambda: clock)
    stats = DailyStats()
    await stats.update(client, [PARKING], 7, 6, [RATE])
    client.tariffs.assert_not_awaited()
    assert stats.rates(PARKING) == [RATE]
    assert stats.summary([PARKING], CAR) == Totals(2700, 4.88, 6300, 10.13, 5.25, 3600, 1)
    assert "private-" not in repr(vars(stats))
    clock += 599
    next_poll = replace(PARKING, server_time=NOW + timedelta(minutes=5))
    await stats.update(client, [next_poll], 3, 4, [{**RATE, "ZoneID": 4, "CityID": 3}])
    client._request.assert_awaited_once()
    client.tariffs.assert_not_awaited()
    assert stats.summary([next_poll], CAR).active_seconds == 3000
    assert stats.rates(PARKING) == [RATE]
    clock += 1
    await stats.update(client, [next_poll], 3, 4, [])
    assert client._request.await_count == 2
    client.tariffs.assert_not_awaited()
    clock += 3000
    await stats.update(client, [next_poll], 3, 4, [])
    client.tariffs.assert_awaited_once_with(7, 6)
    assert client._request.await_count == 3
    await stats.update(client, [next_poll], 3, 4, [], force=True)
    assert client.tariffs.await_count == 2
    assert client._request.await_count == 4
    client.change.assert_not_awaited()


async def test_daily_stats_invalidate_history_on_day_or_session_change(client):
    stats = DailyStats()
    await stats.update(client, [PARKING], 7, 6, [RATE])
    tomorrow = replace(PARKING, server_time=NOW + timedelta(days=1))
    assert stats.summary([tomorrow], CAR).settled_amount is None
    await stats.update(client, [tomorrow], 7, 6, [RATE])
    assert stats.summary([tomorrow], CAR).settled_amount == 0
    assert client._request.await_count == 2
    new = replace(PARKING, id=555)
    assert stats.summary([new], CAR).settled_amount is None
    await stats.update(client, [new], 7, 6, [RATE])
    assert client._request.await_count == 3
    await stats.update(client, [], 7, 6, [RATE])
    assert stats.rates(PARKING) == []
    assert client._request.await_count == 4


async def test_daily_stats_recover_after_optional_data_outage_without_fabricating_zero(client):
    stats = DailyStats()
    client._request.side_effect = CelloError("offline")
    client.tariffs.side_effect = CelloError("offline")
    await stats.update(client, [PARKING], None, None, None)
    assert stats.rates(PARKING) == []
    assert stats.summary([PARKING], CAR) == Totals(2700, None, None, None, None, None, None)
    client._request.side_effect = None
    client.tariffs.side_effect = None
    await stats.update(client, [PARKING], None, None, None)
    assert stats.summary([PARKING], CAR).today_estimate == 10.13
    await stats.update(client, [PARKING], 7, 6, None)
    assert not stats.rates(PARKING)
    assert stats.summary([PARKING], CAR).settled_amount == 5.25
    assert stats.summary([PARKING], CAR).today_estimate is None
    client.change.assert_not_awaited()


async def test_daily_stats_multiple_locations_and_selected_vehicle(client):
    stats = DailyStats()
    other = replace(PARKING, id=44, vehicle="00000002", zone_id=2)
    client.tariffs.return_value = [{**RATE, "ZoneID": 2}]
    sessions = [PARKING, other]
    await stats.update(client, sessions, 7, 6, [RATE])
    client.tariffs.assert_awaited_once_with(7, 2)
    assert stats.summary(sessions, CAR).settled_count == 1
    assert stats.summary(sessions, other.vehicle).settled_count == 0
    assert stats.summary(sessions, None).today_estimate == 15
    assert stats.summary(sessions, None).today_seconds == 9000
