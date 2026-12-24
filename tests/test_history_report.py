"""Synthetic, read-only statements and spending limits. No network or customer data."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock, call

import pytest

from custom_components.cello.api import ISRAEL, AuthError, CelloClient, CelloError, Parking
from custom_components.cello.history_report import check_budget, report

CAR = "sample-car"
OTHER = "other-car"
NOW = datetime(2030, 2, 4, 12, tzinfo=ISRAEL)
SESSION = Parking(100, CAR, 9, 0, "test", NOW.replace(hour=11), NOW.replace(hour=14), NOW, 19.5, 12)
RATE = {
    "ID": 12,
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
RESIDENT = {
    **RATE,
    "ID": 13,
    "CategoryTypeID": 2,
    "CategoryTypeName": "תו תושב",
    "HourPrice": 4.0,
    "FreeTime": 120,
}


def row(key=1, day="04-02-2030", amount=5.25, **changes):
    return {
        "ID": key,
        "Type": 1,
        "DateIn": day + " 09:00:00",
        "DateOut": day + " 10:00:00",
        "CarNumber": CAR,
        "Price": amount,
        "Location": "Example",
        "Source": 1,
        "Comment": "private-note",
        **changes,
    }


def request(year, month):
    return call(
        "Info/GetTransactionReport", params={"year": year, "month": month, "byBill": "false"}, fresh=True
    )


@pytest.fixture
def client():
    api = Mock(spec=CelloClient)
    api._request.return_value = {"List": [row()], "PDF": "private-link"}
    api.tariffs.return_value = [RATE, RESIDENT]
    yield api
    api.change.assert_not_called()


async def test_filters_and_period_summaries_independent_and_vehicle_scoped(client):
    client._request.return_value["List"] = [
        row(3, "02-02-2030", 9.5),
        row(2, "03-02-2030", 6.5, Location="   Yesterday   "),
        row(),
        row("1", Type="1"),
        row(4, CarNumber=OTHER),
        {"Type": 2},
        {"Type": 3},
        row(5, DateOut="04-02-2030 12:01:00"),
        row(SESSION.id),
        row(6, DateIn="04-02-2030 11:00", DateOut="04-02-2030 11:30"),
    ]
    data = await report(client, CAR, [SESSION], "2030-02-03", "2030-02-04", now=NOW.astimezone(UTC))
    assert data["start"] == "2030-02-03" and data["end"] == "2030-02-04"
    assert data["today"] == {"count": 1, "amount": 5.25, "seconds": 3600}
    assert data["week"] == data["total"] == {"count": 2, "amount": 11.75, "seconds": 7200}
    assert data["month"] == {"count": 3, "amount": 21.25, "seconds": 10800}
    assert data["days"] == [
        {"date": "2030-02-03", "count": 1, "amount": 6.5, "seconds": 3600},
        {"date": "2030-02-04", **data["today"]},
    ]
    assert data["rows"][0] == {
        "start": "2030-02-04T09:00:00+02:00",
        "end": "2030-02-04T10:00:00+02:00",
        "amount": 5.25,
        "location": "Example",
        "seconds": 3600,
    }
    assert data["rows"][1]["location"] == "Yesterday"
    serialized = json.dumps(data, allow_nan=False)
    assert CAR not in serialized and OTHER not in serialized and "private-" not in serialized
    assert client._request.await_args_list == [request(2030, 2)]
    client.tariffs.assert_not_called()


async def test_week_starts_sunday_even_if_sunday_was_last_month(client):
    client._request.side_effect = [
        {"List": [row(3, "26-01-2030", 3), row(4, "27-01-2030", 4)]},
        {"List": [row(5, "01-02-2030", 5)]},
    ]
    data = await report(client, CAR, [], now=NOW.replace(day=1))
    assert data["start"] == data["end"] == "2030-02-01"
    assert data["week"] == {"count": 2, "seconds": 7200, "amount": 9}
    assert data["month"] == data["total"] == data["today"] == {"count": 1, "seconds": 3600, "amount": 5}
    assert client._request.await_args_list == [request(2030, 1), request(2030, 2)]


async def test_disjoint_historical_selection_never_fetches_intermediate_months(client):
    client._request.side_effect = [
        {"List": [row(3, "31-12-2028", 12)]},
        {"List": [row(4, "02-01-2029", 4)]},
        {"List": [row()]},
    ]
    data = await report(client, CAR, [], date(2028, 12, 31), date(2029, 1, 2), now=NOW)
    assert data["month"] == data["today"]
    assert data["today"]["amount"] == 5.25
    assert data["total"]["amount"] == 16
    assert data["days"][1] == {"date": "2029-01-01", "seconds": 0, "amount": 0, "count": 0}
    assert len(data["rows"]) == 2
    assert client._request.await_args_list == [request(2028, 12), request(2029, 1), request(2030, 2)]


async def test_midnight_uses_close_date_full_duration_and_one_copy_across_two_monthly_exports(client):
    overnight = row(DateIn="31-01-2030 23:30", DateOut="01-02-2030 00:30")
    client._request.return_value = {"List": [overnight]}
    data = await report(client, CAR, [], "2030-01-31", "2030-02-01", now=NOW)
    assert data["days"][0]["amount"] == 0
    assert data["days"][1]["amount"] == 5.25
    assert data["month"] == data["total"] == {"count": 1, "seconds": 3600, "amount": 5.25}


async def test_no_price_does_not_falsely_imply_a_free_stay(client):
    client._request.return_value = {
        "List": [row(1, amount=float("nan"), Location=None), row(2, "03-02-2030", 1.005)]
    }
    data = await report(client, CAR, [], now=NOW)
    assert data["rows"][0]["amount"] is None
    assert data["rows"][0]["location"] == ""
    assert data["rows"][1]["amount"] == 1.01
    assert data["month"] == data["week"] == {"count": 2, "seconds": 7200, "amount": None}
    assert data["days"][0]["amount"] == 0
    assert data["days"][-1]["amount"] is None


async def test_inclusive_max_range_and_israel_date_boundary(client):
    client._request.return_value = {"List": []}
    now = datetime(2030, 2, 3, 23, tzinfo=UTC)
    data = await report(client, CAR, [], NOW.date() - timedelta(days=92), now=now)
    assert data["end"] == "2030-02-04"
    assert len(data["days"]) == 93
    assert data["total"] == data["today"] == {"count": 0, "seconds": 0, "amount": 0}


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2030-02-05", None),
        ("2030-02-01", "2030-02-05"),
        ("2030-02-04", "2030-02-03"),
        ("2030-02-30", None),
        ("2030-2-01", None),
        ("20300201", None),
        (NOW.date() - timedelta(days=93), None),
        ("", None),
        (NOW, None),
        (False, None),
    ],
)
async def test_bad_range_rejected_locally(client, start, end):
    with pytest.raises(CelloError):
        await report(client, CAR, [], start, end, now=NOW)
    client._request.assert_not_called()


@pytest.mark.parametrize(
    "doc",
    [
        None,
        {"Status": 500, "List": []},
        {},
        {"List": [None]},
        {"List": [row(1), row(1, amount=10)]},
        {"List": [row(DateIn="bad")]},
        {"List": [row(DateOut="04-02-2030 08:59")]},
        {"List": [row(Type=False)]},
    ],
)
async def test_bad_or_failed_month_never_looks_like_a_zero_balance(client, doc):
    client._request.return_value = doc
    with pytest.raises(CelloError) as exc:
        await report(client, CAR, [], now=NOW)
    assert "private-" not in str(exc.value)
    with pytest.raises(CelloError):
        await check_budget(client, CAR, [], 9, 0, monthly=100, now=NOW)


async def test_disabled_limits_do_not_fetch_any_data(client):
    await check_budget(client, CAR, [], 9, 0)
    client._request.assert_not_called()
    client.tariffs.assert_not_called()


async def test_maximum_new_session_fits_exactly_and_uses_fresh_vehicle_only_statement(client):
    client._request.return_value["List"] += [row(2, CarNumber=OTHER, amount=100), {"Type": 2}]
    await check_budget(client, CAR, [replace(SESSION, vehicle=OTHER)], 9, 0, daily=24.75, now=NOW)
    assert client._request.await_args_list == [request(2030, 2)]
    client.tariffs.assert_awaited_once_with(9, 0)
    with pytest.raises(CelloError, match="יומית"):
        await check_budget(client, CAR, [], 9, 0, daily=24.74, now=NOW)
    assert client._request.await_count == 2


async def test_monthly_limit_counts_prior_days_and_new_cost_even_when_daily_is_ok(client):
    client._request.return_value["List"].append(row(2, "02-02-2030", 4.25))
    await check_budget(client, CAR, [], 9, 0, daily=24.75, monthly=29, now=NOW)
    with pytest.raises(CelloError, match="חודשית"):
        await check_budget(client, CAR, [], 9, 0, daily=24.75, monthly=28.99, now=NOW)


async def test_extension_reserves_whole_open_session_and_next_period_even_if_report_duplicates_active(client):
    client._request.return_value["List"].append(row(SESSION.id, amount=19.5))
    await check_budget(client, CAR, [SESSION], 9, 0, monthly=44.25, now=NOW)
    with pytest.raises(CelloError, match="חודשית"):
        await check_budget(client, CAR, [SESSION], 9, 0, monthly=44.24, now=NOW)
    with pytest.raises(CelloError, match="יומית"):
        await check_budget(client, CAR, [replace(SESSION, amount=20)], 9, 0, daily=44.25, now=NOW)


async def test_projection_respects_closing_and_rounds_minutes_up(client):
    now = NOW.replace(hour=17, minute=59, second=59)
    await check_budget(client, CAR, [], 9, 0, daily=5.36, now=now)
    with pytest.raises(CelloError, match="יומית"):
        await check_budget(client, CAR, [], 9, 0, daily=5.35, now=now)


async def test_no_maximum_means_price_to_close_and_higher_alternative_categories_are_not_ignored(client):
    client.tariffs.return_value = [RATE, {**RESIDENT, "HourPrice": 8, "ParkingMaxTime": None}]
    await check_budget(client, CAR, [], 9, 0, daily=53.25, now=NOW)
    with pytest.raises(CelloError, match="יומית"):
        await check_budget(client, CAR, [], 9, 0, daily=53.24, now=NOW)


@pytest.mark.parametrize("price", [None, True, "free", float("nan"), -5.0])
async def test_budget_blocks_unknown_charges_only_in_the_relevant_period(client, price):
    client._request.return_value["List"].append(row(5, "03-02-2030", price))
    await check_budget(client, CAR, [], 9, 0, daily=100, now=NOW)
    with pytest.raises(CelloError):
        await check_budget(client, CAR, [], 9, 0, monthly=100, now=NOW)


@pytest.mark.parametrize("bad", [0, -1, float("inf"), "10", False, 1.001])
async def test_budget_rejects_invalid_configuration_before_reading_client(client, bad):
    with pytest.raises(CelloError):
        await check_budget(client, CAR, [], 9, 0, daily=bad, now=NOW)
    client._request.assert_not_called()


@pytest.mark.parametrize(
    "rates",
    [
        [],
        None,
        [None],
        [RATE, RATE],
        [RESIDENT],
        [{**RATE, "DailyCapPrice": 20}],
        [{**RATE, "FreeTime": -1}],
        [{**RATE, "ParkingMaxTime": True}],
        [{**RATE, "BeginAt": "13:00"}],
        [{**RATE, "CityID": 8}],
        [{**RATE, "DaysOfWeek": 0}],
        [RATE, {**RESIDENT, "FirstHourPrice": 40}],
    ],
)
async def test_budget_rejects_missing_or_complex_tariffs(client, rates):
    client.tariffs.return_value = rates
    with pytest.raises(CelloError):
        await check_budget(client, CAR, [], 9, 0, daily=100, now=NOW)


@pytest.mark.parametrize(
    "active",
    [
        None,
        [SESSION, SESSION],
        [replace(SESSION, city_id=3)],
        [replace(SESSION, tariff_id=90)],
        [replace(SESSION, end=NOW)],
        [replace(SESSION, end=NOW.replace(hour=18))],
        [replace(SESSION, amount=None)],
    ],
)
async def test_budget_blocks_uncertain_extensions(client, active):
    with pytest.raises(CelloError):
        await check_budget(client, CAR, active, 9, 0, daily=100, now=NOW)


async def test_budget_never_swallows_auth_failure(client):
    client._request.side_effect = AuthError("offline")
    with pytest.raises(AuthError):
        await check_budget(client, CAR, [], 9, 0, daily=100, now=NOW)
