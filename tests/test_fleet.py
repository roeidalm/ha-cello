"""Exercise vehicle management against a mutable, synthetic Cello account."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.cello import coordinator, fleet
from custom_components.cello.api import ISRAEL, CelloClient, ConfirmationNeeded, Parking
from custom_components.cello.dashboard_services import handle_dashboard
from custom_components.cello.vehicles_api import parse_vehicles

FIRST, SECOND, THIRD = "00001001", "00002001", "00003001"
NOW = datetime(2030, 2, 7, 12, tzinfo=ISRAEL)
OPEN = Parking(10, FIRST, 1, 2, "test", NOW, NOW + timedelta(hours=1), NOW, 6.0, 4)
ALSO = replace(OPEN, vehicle=SECOND, id=11)


def mobile(user):
    return SimpleNamespace(
        entry_id="phone-" + user,
        disabled_by=None,
        state=ConfigEntryState.LOADED,
        data={"user_id": user, "device_name": "mobile " + user, "model": "iPhone", "os_name": "iOS"},
    )


class Account:
    def __init__(self, patch):
        patch.setattr(coordinator, "_now", lambda: NOW)
        patch.setattr(coordinator, "async_call_later", Mock())
        patch.setattr(coordinator, "persistent_notification", Mock())
        self.cars = {FIRST: "first", SECOND: "second"}
        self.app = {"ActiveParkingSessions": [], "ActiveParkingLotSessions": []}
        self.writes = []
        self.stored = {}
        hass = Mock()
        hass.states.async_all.return_value = []
        self.phones = [mobile("one"), mobile("two")]
        hass.config_entries.async_entries.return_value = self.phones
        hass.services.has_service.return_value = True
        hass.services.async_call = AsyncMock()
        hass.auth.async_get_user = AsyncMock(
            side_effect=lambda user: SimpleNamespace(name=user, is_admin=True, is_active=True)
        )
        api = self.api = CelloClient(None)
        api._request = AsyncMock(side_effect=self.handle)
        api.tariffs = AsyncMock(return_value=[])
        api.active = AsyncMock(return_value=[])
        api.app_active = AsyncMock(return_value=[])
        api.change = AsyncMock()
        api.catalog = parse_vehicles(self.doc())
        self.c = c = coordinator.CelloCoordinator(hass, Mock(entry_id="fixture", options={}), api)
        c.vehicles = list(self.cars)
        c.vehicle = FIRST
        c.locations = {1: ("town", {2: "test"})}
        c.data = []
        c.stats.update = AsyncMock()
        c.fleet._store = Mock(
            async_save=AsyncMock(side_effect=self.save),
            async_load=AsyncMock(side_effect=lambda: deepcopy(self.stored)),
        )

    def save(self, data):
        self.stored = deepcopy(data)

    def doc(self):
        return {
            "Cars": [
                {"Number": plate, "Nickname": name, "RowNumber": index}
                for index, (plate, name) in enumerate(self.cars.items())
            ],
            "PendingCars": [],
        }

    def handle(self, route, *, method=None, body=None, params=None, fresh=False):
        if route == "App/GetStatus":
            assert not method and fresh
            return self.app
        assert route == "Car"
        if method is None:
            assert fresh
            return self.doc()
        self.writes.append(method)
        if method == "DELETE":
            del self.cars[params["carNumber"]]
        else:
            self.cars[body["Number"]] = body["Nickname"]
        return {}

    async def call(self, service, owner="one", **data):
        ctx = SimpleNamespace(user_id=owner, parent_id=None)
        return await handle_dashboard(self.c, SimpleNamespace(context=ctx, data=data, service=service))

    async def preview(self, vehicle=FIRST, operation="delete", **kw):
        row = await self.call("vehicle_preview", vehicle=vehicle, operation=operation, **kw)
        assert row["vehicle"] == vehicle
        return row["preview_id"]

    async def commit(self, key, owner="one"):
        return await self.call("vehicle_commit", owner, preview_id=key, confirm=True)

    async def assign(self, vehicle=FIRST, owner="one", phone="phone-one"):
        return await self.call("vehicle_settings", owner, vehicle=vehicle, phone_id=phone, confirm=True)


@pytest.fixture
def account(monkeypatch):
    return Account(monkeypatch)


async def test_actions_one_use_per_user_and_default_local_only(account):
    a = account
    key = await a.preview(THIRD, "add", nickname="demo")
    with pytest.raises(ServiceValidationError):
        await a.commit(key, "two")
    assert not a.writes
    assert (await a.commit(key))["verified"]
    with pytest.raises(ServiceValidationError):
        await a.commit(key)
    assert (await a.commit(await a.preview(THIRD, "rename", nickname="new")))["verified"]
    assert a.cars[THIRD] == "new"
    await a.call("vehicle_settings", vehicle=THIRD, default_vehicle=True, confirm=True)
    assert (await a.call("fleet"))["default_vehicle"] == THIRD
    assert not (await a.call("fleet", "two"))["default_vehicle"]
    await a.assign(THIRD)
    await a.commit(await a.preview(THIRD))
    assert a.c.vehicles == [FIRST, SECOND] and a.c.vehicle == FIRST
    assert not a.c.fleet.defaults and not a.c.fleet.bindings
    assert a.writes == ["POST", "PUT", "DELETE"]
    a.api.change.assert_not_awaited()


async def test_no_car_to_first_car_and_back(account):
    a = account
    for car in [SECOND, FIRST]:
        await a.commit(await a.preview(car))
    assert a.c.vehicle is None and not (await a.call("fleet"))["cars"]
    await a.commit(await a.preview(THIRD, "add"))
    assert a.c.vehicle == THIRD and not a.c.auto.enabled


@pytest.mark.parametrize(
    "why",
    [
        "provider",
        "display",
        "app",
        "lot",
        "unknown_lot",
        "plan",
        "renewal",
        "detection",
        "changed",
        "expired",
        "plan_saving",
        "auto_saving",
        "phone_saving",
        "other_edit",
    ],
)
async def test_new_activity_between_preview_and_delete_fails_closed(account, why, monkeypatch):
    a, c = account, account.c
    key = await a.preview()
    if why == "display":
        c.data = [OPEN]
    elif why == "provider":
        a.api.active.return_value = [OPEN]
    elif why == "app":
        a.app["ActiveParkingSessions"] = [{"Close": False, "TransactionType": 1}]
        a.api._parse_active = Mock(return_value=[OPEN])
    elif why == "lot":
        a.app["ActiveParkingLotSessions"] = [{"CarNumber": FIRST}]
    elif why == "unknown_lot":
        a.app["ActiveParkingLotSessions"] = [{}]
    elif why == "plan":
        c.planner._plans["new"] = {"vehicle": FIRST}
    elif why == "renewal":
        c.auto.state = {"vehicle": FIRST, "status": "skipped"}
    elif why == "detection":
        c.simulation.profile = {"vehicle": FIRST}
    elif why == "changed":
        a.cars[SECOND] = "changed"
    elif why == "expired":
        monkeypatch.setattr(fleet, "monotonic", lambda: float("inf"))
    elif why == "plan_saving":
        await c.planner._lock.acquire()
    elif why == "auto_saving":
        await c.auto.for_vehicle(FIRST)._lock.acquire()
    elif why == "phone_saving":
        await c.simulation._lock.acquire()
    elif why == "other_edit":
        await a.preview(SECOND)
    with pytest.raises(HomeAssistantError):
        await a.commit(key)
    assert not a.writes and not c.fleet.mutating
    a.api.change.assert_not_awaited()


async def test_delete_while_another_vehicle_is_parked(account):
    account.c.data = account.api.active.return_value = [ALSO]
    account.c.planner._plans["other"] = {"vehicle": SECOND}
    await account.commit(await account.preview())
    assert account.c.vehicle == SECOND and account.c.selected == ALSO
    assert account.writes == ["DELETE"]
    account.api.change.assert_not_awaited()


async def test_assignment_claims_exact_admin_device_and_rejects_takeover_and_stale_device(account):
    a, c = account, account.c
    await a.assign()
    assert (await c.fleet.check_owner(FIRST, "one"))["phone_id"] == "phone-one"
    assert await c.fleet.check_owner(SECOND, "two") is None
    with pytest.raises(ServiceValidationError):
        await a.assign(owner="two", phone="phone-two")
    with pytest.raises(ServiceValidationError):
        await a.preview(owner="two")
    with pytest.raises(ServiceValidationError):
        await c.change("start_parking", {"vehicle": FIRST, "confirm": True}, user_id="two")
    c.data = [OPEN]
    with pytest.raises(ServiceValidationError):
        c.request_stop({"confirm": True}, "two")
    with pytest.raises(ServiceValidationError):
        await a.assign(phone="phone-two")
    a.phones[0].data["user_id"] = "two"
    with pytest.raises(ServiceValidationError):
        await c.fleet.check_owner(FIRST, "one")
    assert not a.writes
    a.api.change.assert_not_awaited()


async def test_dependencies_allow_only_matching_iphone_and_no_ambiguous_device(account):
    a = account
    a.c.planner._plans["plan"] = {"vehicle": FIRST, "phone": "phone-one", "owner": "one"}
    with pytest.raises(ServiceValidationError):
        await a.assign(phone="phone-two")
    await a.assign()
    assert len((await a.call("fleet"))["phones"]) == 2
    a.phones[1].data["device_name"] = a.phones[0].data["device_name"]
    assert not (await a.call("fleet"))["phones"]
    with pytest.raises(ServiceValidationError):
        await a.c.fleet.check_owner(FIRST, "one")


async def test_corrupt_storage_cannot_drop_owner_and_enable_unrestricted_payments(account):
    c = account.c
    c.fleet._store.async_load.side_effect = lambda: {}
    with pytest.raises(HomeAssistantError):
        await account.assign()
    with pytest.raises(ServiceValidationError):
        await c.change("start_parking", {"vehicle": FIRST, "confirm": True}, user_id="two")
    account.api.change.assert_not_awaited()


async def test_same_time_distinct_offers_have_independent_timers_and_approvals(account):
    a, c = account, account.c
    c.data = a.api.active.return_value = a.api.app_active.return_value = [OPEN, ALSO]
    a.api.change.side_effect = [ConfirmationNeeded("first", "one"), ConfirmationNeeded("second", "two")]

    async def extend(car):
        with pytest.raises(ServiceValidationError):
            await c.change("extend_parking", {"vehicle": car, "confirm": True}, user_id="one")

    await asyncio.gather(extend(FIRST), extend(SECOND))
    assert c.has_offer(FIRST) and c.has_offer(SECOND)
    assert c.visible_result["vehicle"] == FIRST
    assert c._pending.vehicle == FIRST
    c.enter_reference("one", c._pending.reference)
    assert c.offer_ready
    c.cancel_offer("one")
    assert not c.offer_ready and c.has_offer(SECOND)
    await c.choose("vehicle", SECOND)
    assert not c.offer_ready and c._pending.vehicle == SECOND
    with pytest.raises(ServiceValidationError):
        await c.confirm_offer("one")
    assert a.api.change.await_count == 2


async def test_other_vehicle_confirmed_while_first_waits_for_approval(account):
    a, c = account, account.c
    c.data = [OPEN, ALSO]
    extended = [OPEN, replace(ALSO, end=ALSO.end + timedelta(hours=1))]
    a.api.change.side_effect = [ConfirmationNeeded("first", "one"), None]
    a.api.active.side_effect = [c.data, c.data, c.data, extended]
    a.api.app_active.side_effect = [c.data, extended]
    with pytest.raises(ServiceValidationError):
        await c.change("extend_parking", {"vehicle": FIRST, "confirm": True}, user_id="one")
    result = await c.change("extend_parking", {"vehicle": SECOND, "confirm": True}, user_id="two")
    assert result["verified"] and c.has_offer(FIRST) and not c.has_offer(SECOND)
    assert c.visible_result["vehicle"] == FIRST


async def test_idle_auth_expiry_notifies_bound_phones_once_without_vehicle_details(account):
    a, c = account, account.c
    await a.assign()
    await a.assign(SECOND)
    await c.journal.connected([])
    await c.journal.failed(auth=True)
    await c.journal.failed(auth=True)
    assert (await a.call("fleet"))["auth_issue"]
    send = c.hass.services.async_call
    send.assert_awaited_once()
    assert "כניסה" in send.await_args.args[2]["title"] and FIRST not in str(send.await_args)
    await c.journal.connected([])
    assert not c.journal.auth_issue and send.await_count == 2
    assert not a.writes
    a.api.change.assert_not_awaited()


async def test_stale_approval_cannot_schedule_a_different_morning(account):
    c = account.c
    c.auto.state = {"vehicle": FIRST, "owner": "one", "status": "offer", "tomorrow_at": "new"}
    with pytest.raises(ServiceValidationError):
        await account.call(
            "renewal_action", vehicle=FIRST, confirm=True, action="tomorrow", expected_at="old"
        )
    assert c.auto.status == "offer"
    account.api.change.assert_not_awaited()
