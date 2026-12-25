"""Offline Cello request and response contracts. All values here are synthetic."""

from dataclasses import replace
from datetime import UTC, datetime

import aiohttp
import pytest
from aioresponses import aioresponses

from custom_components.cello.api import (
    AuthError,
    CelloClient,
    CelloError,
    ConfirmationNeeded,
    ExtensionIssue,
    Parking,
)
from custom_components.cello.const import APP_VERSION, BASE_URL

PHONE = "0500000000"
OTP = "000123"
REGISTRATION = "mock-registration"
ACCOUNT = {
    "customer_id": "142",
    "token": "mock-token",
    "app_key": "mock-app-key",
    "session_id": "mock-login-session",
}
SECRETS = (PHONE, OTP, REGISTRATION, ACCOUNT["token"], ACCOUNT["app_key"], ACCOUNT["session_id"])
PARKING = BASE_URL + "ParkingSession/"
PARKING_INFO = PARKING + "GetParkingInfo"
ACTIVE = PARKING + "GetActiveParkingSessions"
APP_STATUS = BASE_URL + "App/GetStatus"
PARKING_READS = [("active", ACTIVE, "ActiveParks"), ("app_active", APP_STATUS, "ActiveParkingSessions")]
TARIFFS = BASE_URL + "Info/GetTariffs?cityId=4&zoneId=9"
GEO = BASE_URL + "Location/GetLocationsByGeoLocation"
ROW = {
    "ID": 45678,
    "CustomerID": 142,
    "Close": False,
    "TransactionType": 1,
    "CarNumber": "00123456",
    "CityID": 4,
    "ZoneID": 9,
    "ZoneName": "אזור בדיקה",
    "DateIn": "01-07-2026 10:00",
    "DateOut": "01-07-2026 13:00:00",
    "ServerDateTimeNow": "01-07-2026 12:44:59",
    "Amount": 9.50,
    "TariffID": 73,
}


@pytest.fixture(autouse=True)
def http():
    """Intercept every request, including unexpected URLs and extra attempts."""
    with aioresponses() as mock:
        yield mock


@pytest.fixture
async def session(http):
    async with aiohttp.ClientSession() as session:
        yield session


@pytest.fixture
def client(session):
    return CelloClient(session, **ACCOUNT)


def requests(http):
    return [(method, str(url), r.kwargs) for (method, url), batch in http.requests.items() for r in batch]


async def test_registration_sms_login_and_authenticated_read(http, session):
    http.post(BASE_URL + "App/RegisterApp", payload={"Status": 200, "Key": ACCOUNT["app_key"]})
    http.get(BASE_URL + "Account/VerifyPhone?userName=" + PHONE, payload={"Status": 200})
    http.post(
        BASE_URL + "AccountV2/Login",
        payload={
            "Status": 200,
            "UserTokenList": [
                {"CustomerID": 142, "AuthorizationToken": ACCOUNT["token"], "Phone": PHONE},
                {"CustomerID": "143", "AuthorizationToken": "another-mock-token"},
            ],
        },
    )
    http.get(BASE_URL + "Car", payload={"Status": 200, "Cars": [{"Number": n} for n in ("2", "01", "2")]})
    login = CelloClient(session, registration=REGISTRATION, session_id=ACCOUNT["session_id"])
    await login.request_sms(PHONE)
    accounts = await login.login(PHONE, OTP)
    assert accounts == [ACCOUNT, {**ACCOUNT, "customer_id": "143", "token": "another-mock-token"}]
    authenticated = CelloClient(session, **accounts[0])
    assert await authenticated.vehicles() == ["01", "2"]
    assert not any(secret in repr((login, authenticated)) for secret in SECRETS)
    register, sms, verify, read = requests(http)
    assert register[2]["json"] == REGISTRATION
    assert sms[0] == "GET" and sms[2]["params"] == {"userName": PHONE}
    assert verify[2]["json"] == {"UserName": PHONE, "SecretCode": OTP, "Password": ""}
    assert "App-Key" not in register[2]["headers"]
    for _, _, kwargs in (register, sms, verify):
        assert "Authorization" not in kwargs["headers"]
    for _, _, kwargs in (sms, verify, read):
        assert kwargs["headers"]["App-Key"] == ACCOUNT["app_key"]
    assert read[2]["headers"]["Authorization"] == "Basic " + ACCOUNT["token"]
    for _, url, kwargs in requests(http):
        assert url.startswith("https://")
        assert kwargs["allow_redirects"] is False
        assert kwargs["headers"]["SessionID"] == ACCOUNT["session_id"]
        assert kwargs["headers"]["App-Version"] == APP_VERSION
        assert kwargs["timeout"].total > 0


async def test_missing_credentials_make_no_request(http, session):
    empty = CelloClient(session)
    with pytest.raises(CelloError):
        await empty.request_sms(PHONE)
    with pytest.raises(AuthError):
        await empty.active()
    with pytest.raises(AuthError):
        await empty.app_active()
    assert not http.requests


async def test_invalid_otp_never_reports_sensitive_details(http, client, caplog):
    http.post(BASE_URL + "AccountV2/Login", payload={"Status": 400, "Message": str(SECRETS)})
    with pytest.raises(AuthError) as exc:
        await client.login(PHONE, OTP)
    assert not any(secret in repr(exc.value) + caplog.text for secret in SECRETS)
    assert len(requests(http)) == 1


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"status": 401, "body": str(SECRETS)}, AuthError),
        ({"payload": {"Status": 403, "Message": str(SECRETS)}}, AuthError),
        ({"status": 307, "headers": {"Location": "https://other.invalid/"}}, CelloError),
        ({"status": 503, "body": str(SECRETS)}, CelloError),
        ({"payload": {"Status": str(SECRETS)}}, CelloError),
        ({"payload": []}, CelloError),
        ({"body": str(SECRETS)}, CelloError),
        ({"exception": aiohttp.ClientConnectionError(str(SECRETS))}, CelloError),
        ({"exception": TimeoutError(str(SECRETS))}, CelloError),
    ],
)
@pytest.mark.parametrize(("method", "url"), [(name, url) for name, url, _ in PARKING_READS])
async def test_failure_is_not_reported_as_empty_parking_or_leaked(
    http, client, method, url, reply, expected, caplog
):
    http.get(url, **reply)
    with pytest.raises(expected) as exc:
        await getattr(client, method)()
    assert type(exc.value) is expected
    assert not any(secret in repr(exc.value) + caplog.text for secret in SECRETS)
    assert len(requests(http)) == 1


async def test_three_hour_session_uses_server_clock_and_jerusalem_offset(http, client):
    rows = [{"Close": True}, {"TransactionType": 2}, ROW]
    http.get(ACTIVE, payload={"Status": 200, "ActiveParks": rows})
    (parking,) = await client.active()
    assert parking.summary() == {
        "session_id": 45678,
        "vehicle": "00123456",
        "city_id": 4,
        "zone_id": 9,
        "zone": "אזור בדיקה",
        "starts": "2026-07-01T10:00:00+03:00",
        "ends": "2026-07-01T13:00:00+03:00",
        "minutes_remaining": 16,
        "amount": 9.50,
        "tariff_id": 73,
    }
    assert parking.end.timestamp() - parking.start.timestamp() == 3 * 3600
    assert Parking.parse({**ROW, "ServerDateTimeNow": "01-07-2026 12:45:00"}).minutes == 15
    assert Parking.parse({**ROW, "ServerDateTimeNow": "01-07-2026 13:01:00"}).minutes == 0
    assert Parking.parse({**ROW, "Amount": None}).amount is None
    http.get(ACTIVE, payload={"Status": 200, "ActiveParks": []})
    assert await client.active() == []


async def test_independent_fresh_reads_expose_only_their_own_parking_rows(http, client, caplog):
    other = {**ROW, "ID": 55555, "CarNumber": "00005555"}
    http.get(ACTIVE, payload={"Status": 200, "ActiveParks": [ROW]})
    http.get(
        APP_STATUS,
        payload={
            "Status": 200,
            "ActiveParkingSessions": [{"Close": True}, {"TransactionType": 2}, ROW, other],
            "ActiveParks": [],
            "AccountDetails": {"private": str(SECRETS)},
        },
    )
    http.get(APP_STATUS, payload={"Status": 200, "ActiveParkingSessions": []})
    assert await client.active() == [Parking.parse(ROW)]
    from_app = await client.app_active()
    assert from_app == [Parking.parse(ROW), Parking.parse(other)]
    assert await client.app_active() == []
    assert not any(secret in repr((client, from_app)) + caplog.text for secret in SECRETS)
    reads = requests(http)
    assert [url for _, url, _ in reads] == [ACTIVE, APP_STATUS, APP_STATUS]
    for method, _, kwargs in reads:
        assert method == "GET" and not kwargs["params"] and kwargs["json"] is None
        assert kwargs["allow_redirects"] is False
        assert kwargs["headers"]["Cache-Control"] == "no-cache"
        assert kwargs["headers"]["Authorization"] == "Basic " + ACCOUNT["token"]
        assert kwargs["headers"]["App-Key"] == ACCOUNT["app_key"]
        assert kwargs["headers"]["SessionID"] == ACCOUNT["session_id"]


async def test_missing_app_list_cannot_be_treated_as_an_empty_or_primary_list(http, client, caplog):
    http.get(APP_STATUS, payload={"Status": 200, "ActiveParks": [ROW], "Private": str(SECRETS)})
    with pytest.raises(CelloError) as exc:
        await client.app_active()
    assert not any(secret in repr(exc.value) + caplog.text for secret in SECRETS)
    assert len(requests(http)) == 1


@pytest.mark.parametrize(("method", "url", "key"), PARKING_READS)
@pytest.mark.parametrize(
    "rows",
    [
        None,
        {},
        [None],
        [{**ROW, "CustomerID": 143}],
        [{**ROW, "CustomerID": None}],
        [{**ROW, "TransactionType": True}],
        [{**ROW, "TransactionType": 99}],
        [{**ROW, "Close": None}],
        [{**ROW, "DateOut": "not a timestamp"}],
        [{**ROW, "ID": True}],
    ],
)
async def test_unusable_or_wrong_account_parking_fails_closed(http, client, method, url, key, rows):
    http.get(url, payload={"Status": 200, key: rows})
    with pytest.raises(CelloError):
        await getattr(client, method)()


async def test_location_selection_and_tariff_scope(http, client):
    http.get(
        BASE_URL + "Location/GetLocations",
        payload={
            "Status": 200,
            "Cities": [
                {"ID": "4", "Name": "עיר", "Zones": [{"ID": 9, "Name": "מרכז", "Code": "09"}]},
                {"ID": 5, "Name": "ללא אזורים", "Zones": []},
            ],
        },
    )
    assert await client.locations() == {4: ("עיר", {9: "09 · מרכז"})}
    tariff = {"CityID": 4, "ZoneID": 9, "DaysOfWeek": 31, "Price": 6.5}
    http.get(TARIFFS, payload={"Status": 200, "List": [tariff]})
    assert await client.tariffs(4, 9) == [{**tariff, "days": "א׳–ה׳"}]
    assert requests(http)[-1][2]["headers"]["Cache-Control"] == "no-cache"
    http.get(TARIFFS, payload={"Status": 200, "List": [{**tariff, "ZoneID": 10}]})
    with pytest.raises(CelloError):
        await client.tariffs(4, 9)


async def test_geo_candidates_use_one_fresh_authenticated_get_and_preserve_all_hits(http, client):
    doc = {"Status": 200, "Cities": [{"ID": 4, "Zones": [{"ID": 9}, {"ID": 0}, {"ID": 9}]}]}
    http.get(GEO + "?lat=-0.123457&lng=0.250000", payload=doc)
    assert await client.geo_locations(-0.1234568, 0.25) == doc
    ((method, _, kwargs),) = requests(http)
    assert method == "GET" and kwargs["json"] is None
    assert kwargs["params"] == {"lat": "-0.123457", "lng": "0.250000"}
    assert kwargs["headers"]["Cache-Control"] == "no-cache"
    assert kwargs["headers"]["Authorization"] == "Basic " + ACCOUNT["token"]
    assert kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    ("lat", "lng"),
    [
        (0, 0),
        (-0.0000001, 0.0000002),
        (True, 1),
        (1, False),
        (None, 1),
        (1, "0.25"),
        (90.000001, 1),
        (-91, 1),
        (1, 181),
        (1, -180.000001),
        (float("nan"), 1),
        (1, float("nan")),
        (float("inf"), 1),
        (1, -float("inf")),
    ],
)
async def test_invalid_geo_queries_never_leave_the_client(http, client, lat, lng, caplog):
    with pytest.raises(CelloError) as exc:
        await client.geo_locations(lat, lng)
    assert str(exc.value) == "Invalid geographic coordinates"
    assert not http.requests
    assert not caplog.records


async def test_geo_read_errors_hide_query_and_credentials(http, client, caplog):
    url = GEO + "?lat=0.000000&lng=-0.875000"
    http.get(url, exception=aiohttp.ClientConnectionError(url))
    with pytest.raises(CelloError) as exc:
        await client.geo_locations(0, -0.875)
    assert not any(s in repr(exc.value) + caplog.text for s in ("0.000000", "-0.875", GEO, *SECRETS))
    assert len(requests(http)) == 1


@pytest.mark.parametrize("kind", [-3, -2, -1, 0, 1])
async def test_extension_info_uses_session_end_and_only_returns_eligibility(http, client, kind):
    parking = replace(Parking.parse(ROW), end=datetime(2026, 7, 1, 10, 0, 7, tzinfo=UTC))
    http.post(
        PARKING_INFO,
        payload={
            "Status": 200,
            "ExtentionType": kind,
            "MaxTime": 180,
            "EndOfDay": "18:30:00",
            "Message": str(SECRETS),
            "ConfirmCode": OTP,
        },
    )
    assert await client.extension_info(parking) == {
        "type": kind,
        "max_minutes": 180,
        "end_of_day": "18:30:00",
    }
    ((method, url, kwargs),) = requests(http)
    assert (method, url) == ("POST", PARKING_INFO)
    assert kwargs["json"] == {
        "CarNumber": ROW["CarNumber"],
        "CityID": 4,
        "ZoneID": 9,
        "CheckTime": "01-07-2026 13:00:07",
    }
    assert kwargs["headers"]["Cache-Control"] == "no-cache"
    assert kwargs["headers"]["Authorization"] == "Basic " + ACCOUNT["token"]
    assert kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    "override",
    [
        {"Status": 500},
        {"ExtentionType": None, "ExtensionType": 0},
        {"ExtentionType": True},
        {"ExtentionType": "0"},
        {"ExtentionType": -4},
        {"ExtentionType": 2},
        {"MaxTime": False},
        {"MaxTime": 0},
        {"MaxTime": -1},
        {"MaxTime": 180.0},
        {"EndOfDay": None},
        {"EndOfDay": "8:00:00"},
        {"EndOfDay": "24:00:00"},
        {"EndOfDay": "17:60:00"},
        {"EndOfDay": "17:00:60"},
        {"EndOfDay": str(SECRETS)},
    ],
)
async def test_bad_extension_info_never_leaks_or_triggers_a_write(http, client, caplog, override):
    info = {"Status": 200, "ExtentionType": 0, "MaxTime": 180, "EndOfDay": "18:30:00"}
    http.post(PARKING_INFO, payload={**info, "Message": str(SECRETS), **override})
    with pytest.raises(CelloError) as exc:
        await client.extension_info(Parking.parse(ROW))
    assert not any(secret in repr(exc.value) + caplog.text for secret in SECRETS)
    assert len(requests(http)) == 1


async def test_extension_info_requires_an_unambiguous_end(http, client):
    parking = Parking.parse(ROW)
    with pytest.raises(CelloError):
        await client.extension_info(replace(parking, end=parking.end.replace(tzinfo=None)))
    assert not http.requests


@pytest.mark.parametrize(
    ("action", "route", "payload"),
    [
        ("start_parking", "StartParking", {"CarNumber": "00123456", "CityID": 4, "ZoneID": 9, "Source": 3}),
        ("extend_parking", "ExtendParking", {"CarNumber": "00123456", "CityID": 4, "ZoneID": 9, "Source": 3}),
        ("stop_parking", "StopParking", {"TransactionID": 45678, "MethodClose": 1, "Source": 3}),
    ],
)
async def test_each_parking_command_sends_one_expected_post(http, client, action, route, payload):
    http.post(PARKING + route, payload={"Status": 200, "Session": ROW})
    parking = None if action == "start_parking" else Parking.parse(ROW)
    await client.change(action, ROW["CarNumber"], 4, 9, parking)
    ((method, url, kwargs),) = requests(http)
    assert (method, url) == ("POST", PARKING + route)
    assert kwargs["json"] == payload
    assert kwargs["allow_redirects"] is False


async def test_confirmation_is_returned_without_automatic_resubmission(http, client):
    message = "בדיקת אישור נוסף"
    http.post(
        PARKING + "StartParking",
        payload={"Status": 200, "StatusPark": 5, "ConfirmCode": "00007", "Message": message},
    )
    with pytest.raises(ConfirmationNeeded) as exc:
        await client.change("start_parking", ROW["CarNumber"], 4, 9, None)
    assert exc.value.code == "00007"
    assert "00007" not in str(exc.value)
    assert message in str(exc.value)
    assert len(requests(http)) == 1
    assert "ConfirmationCode" not in requests(http)[0][2]["json"]
    http.post(PARKING + "StartParking", payload={"Status": 200, "Session": ROW})
    await client.change("start_parking", ROW["CarNumber"], 4, 9, None, confirmation=exc.value.code)
    assert requests(http)[1][2]["json"]["ConfirmationCode"] == "00007"


async def test_invalid_actions_are_not_sent_and_timed_out_writes_are_not_retried(http, client):
    for action in ("stop_parking", "extend_parking", "unknown"):
        with pytest.raises(CelloError):
            await client.change(action, ROW["CarNumber"], 4, 9, None)
    assert not http.requests
    http.post(PARKING + "ExtendParking", exception=TimeoutError(str(SECRETS)))
    with pytest.raises(CelloError) as exc:
        await client.change("extend_parking", ROW["CarNumber"], 4, 9, Parking.parse(ROW))
    assert not any(secret in repr(exc.value) for secret in SECRETS)
    assert len(requests(http)) == 1


@pytest.mark.parametrize(
    ("action", "vehicle", "zone"),
    [
        ("start_parking", ROW["CarNumber"], 9),
        ("stop_parking", "99999999", 9),
        ("extend_parking", "99999999", 9),
        ("extend_parking", ROW["CarNumber"], 10),
    ],
)
async def test_existing_parking_must_match_command_context(http, client, action, vehicle, zone):
    with pytest.raises(CelloError):
        await client.change(action, vehicle, 4, zone, Parking.parse(ROW))
    assert not http.requests


@pytest.mark.parametrize(
    ("code", "message"),
    [
        (None, "Confirm"),
        ("", "Confirm"),
        ("   ", "Confirm"),
        (True, "Confirm"),
        ({"field": "bad"}, "Confirm"),
        (1, None),
        (1, "   "),
    ],
)
async def test_unusable_confirmation_is_neither_success_nor_a_prompt(http, client, code, message):
    http.post(
        PARKING + "StartParking",
        payload={"Status": 200, "StatusPark": 5, "ConfirmCode": code, "Message": message},
    )
    with pytest.raises(CelloError) as exc:
        await client.change("start_parking", ROW["CarNumber"], 4, 9, None)
    assert not isinstance(exc.value, ConfirmationNeeded)
    assert len(requests(http)) == 1


@pytest.mark.parametrize("confirmation", [True, False])
async def test_parking_replies_cannot_echo_credentials(http, client, caplog, confirmation):
    secret_values = (ACCOUNT["token"], ACCOUNT["app_key"], ACCOUNT["session_id"])
    payload = {"Status": 200, "Message": " ".join(secret_values)}
    if confirmation:
        payload.update(StatusPark=5, ConfirmCode="75319", Message=payload["Message"] + " 75319")
    http.post(PARKING + "ExtendParking", payload=payload)
    with pytest.raises(CelloError) as exc:
        await client.change("extend_parking", ROW["CarNumber"], 4, 9, Parking.parse(ROW))
    assert isinstance(exc.value, ConfirmationNeeded) is confirmation
    assert not any(secret in repr(exc.value) + caplog.text for secret in (*secret_values, "75319"))
    assert len(requests(http)) == 1


@pytest.mark.parametrize(
    "http_status,data,kind,code",
    [
        (503, {}, "http", 503),
        (200, {"Status": 500}, "provider", 500),
        (200, {"Status": 200, "StatusPark": -1}, "park", -1),
        (200, {"Status": 200, "StatusPark": 11}, "free", 11),
        (200, {"Status": 200, "StatusPark": 123456}, "park", None),
        (200, {"Status": 200}, "no_session", None),
    ],
)
async def test_provider_diagnostics_exclude_private_message_and_confirmation(
    http, client, http_status, data, kind, code
):
    data.update(Message="private" + str(SECRETS), ConfirmCode="654321")
    http.post(PARKING + "ExtendParking", status=http_status, payload=data)
    with pytest.raises(ExtensionIssue) as exc:
        await client.change("extend_parking", ROW["CarNumber"], 4, 9, Parking.parse(ROW))
    assert (exc.value.reason, exc.value.code) == (kind, code)
    assert "private" not in repr(exc.value) and "654321" not in repr(vars(exc.value))
    assert len(requests(http)) == 1


@pytest.mark.parametrize("status", [1, 10])
async def test_extension_reply_is_diagnostic_not_a_verified_result(http, client, status):
    http.post(PARKING + "ExtendParking", payload={"Status": 200, "StatusPark": status, "Message": "private"})
    result = await client.change("extend_parking", ROW["CarNumber"], 4, 9, Parking.parse(ROW))
    assert result == status and len(requests(http)) == 1
