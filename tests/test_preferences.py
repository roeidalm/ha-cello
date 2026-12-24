"""Private local storage, spending checks and account favorites using a temporary HA directory."""

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.cello.api import ISRAEL, AuthError, CelloClient, CelloError, Parking
from custom_components.cello.coordinator import CelloCoordinator
from custom_components.cello.preferences import Preferences

CAR, OTHER = "sample-car", "other-car"
PLACE = {"city_id": 3, "zone_id": 0}
LABELS = {"city": "Example", "zone": "Center"}
CAPS = {"daily": 20.15, "monthly": 400, "confirm": True}
EMPTY = {"daily": 0, "monthly": 0, "favorites": []}


def action(service="preferences", vehicle=CAR, **data):
    return SimpleNamespace(service=service, data={"vehicle": vehicle, **data})


@pytest.fixture
async def coordinator(tmp_path):
    hass = HomeAssistant(str(tmp_path))
    obj = SimpleNamespace(
        hass=hass,
        entry=SimpleNamespace(entry_id="sample"),
        client=Mock(spec=CelloClient),
        journal=Mock(),
        vehicle_choices=[CAR, OTHER],
        locations={3: ("Example", {0: "Center", 1: "Market"})},
        _lock=asyncio.Lock(),
    )
    try:
        yield obj
    finally:
        await hass.async_stop(force=True)
        obj.client.change.assert_not_called()


@pytest.fixture
async def prefs(coordinator):
    obj = Preferences(coordinator)
    await obj.load()
    return obj


@pytest.fixture
def path(tmp_path):
    return tmp_path / ".storage" / "cello.preferences.sample"


async def test_default_disabled_no_files_or_requests(prefs, coordinator, path):
    assert await prefs.action(action()) == EMPTY
    await prefs.enforce(CAR, [], 3, 0)
    coordinator.client._request.assert_not_called()
    coordinator.client.tariffs.assert_not_called()
    coordinator.journal.record.assert_not_called()
    assert not path.exists()


async def test_per_vehicle_limits_and_account_favorites_survive_reload(coordinator, prefs, path):
    result = await prefs.action(action("set_limits", **CAPS))
    assert result == {"daily": 20.15, "monthly": 400, "favorites": []}
    assert await prefs.action(action(vehicle=OTHER)) == EMPTY
    saved = await prefs.action(action("save_favorite", **PLACE))
    assert saved == {**result, "favorites": [{**PLACE, **LABELS}]}
    assert path.stat().st_mode & 0o077 == 0
    stored = json.loads(path.read_text())["data"]
    assert stored == {"limits": {CAR: {"daily": 20.15, "monthly": 400}}, "favorites": [[3, 0]]}
    fresh = Preferences(coordinator)
    await fresh.load()
    assert await fresh.action(action()) == saved
    assert await fresh.action(action(vehicle=OTHER)) == {**EMPTY, "favorites": saved["favorites"]}
    # Both repeated saves are idempotent.
    assert await fresh.action(action("save_favorite", vehicle=OTHER, **PLACE)) == {
        **EMPTY,
        "favorites": saved["favorites"],
    }
    await fresh.action(action("set_limits", **CAPS))
    coordinator.journal.record.assert_called_once_with("limits_changed")
    assert await fresh.action(action("remove_favorite", **PLACE)) == result
    assert await fresh.action(action("remove_favorite", **PLACE)) == result
    assert await fresh.action(action("set_limits", daily=0, monthly=0, confirm=True)) == EMPTY
    assert coordinator.journal.record.call_count == 2
    assert json.loads(path.read_text())["data"]["limits"] == {}


async def test_unknown_catalog_ids_remain_private_and_reappear_with_new_names(coordinator, prefs):
    await prefs.action(action("save_favorite", **PLACE))
    await prefs.action(action("set_limits", **CAPS))
    coordinator.locations = {}
    coordinator.vehicle_choices = [OTHER]
    reloaded = Preferences(coordinator)
    await reloaded.load()
    assert await reloaded.action(action(vehicle=OTHER)) == EMPTY
    await reloaded.action(action("set_limits", vehicle=OTHER, daily=0.01, monthly=99999.99, confirm=True))
    coordinator.vehicle_choices = [CAR, OTHER]
    coordinator.locations = {3: ("Renamed", {0: "Changed"})}
    restored = Preferences(coordinator)
    await restored.load()
    assert await restored.action(action()) == {
        "daily": 20.15,
        "monthly": 400,
        "favorites": [{**PLACE, "city": "Renamed", "zone": "Changed"}],
    }
    coordinator.locations = {}
    await restored.action(action("remove_favorite", **PLACE))
    coordinator.locations = {3: ("Renamed", {0: "Changed"})}
    assert not (await restored.action(action()))["favorites"]


@pytest.mark.parametrize(
    "data",
    [
        {"daily": 0.001},
        {"daily": True},
        {"daily": float("nan")},
        {"monthly": None},
        {"monthly": 100000},
        {"monthly": "23"},
        {"monthly": float("inf")},
        {"monthly": -1},
        {"confirm": 1},
        {"confirm": False},
        {"confirm": None},
    ],
)
async def test_invalid_or_unconfirmed_limits_never_replace_existing_ones(prefs, data):
    saved = await prefs.action(action("set_limits", **CAPS))
    with pytest.raises(ServiceValidationError):
        await prefs.action(action("set_limits", **{**CAPS, **data}))
    assert await prefs.action(action()) == saved


@pytest.mark.parametrize(
    "request_data",
    [
        action(vehicle="not-registered"),
        action("set_limits", vehicle="missing", **CAPS),
        action("unknown"),
        action("save_favorite", city_id=5, zone_id=0),
        action("save_favorite", city_id=3, zone_id=2),
        action("save_favorite", city_id=3, zone_id=False),
        action("save_favorite", city_id=3, zone_id="0"),
        action("remove_favorite", city_id=-1, zone_id=0),
        action("remove_favorite", city_id=3),
    ],
)
async def test_invalid_locations_or_vehicles_are_rejected_before_storage(prefs, request_data, path):
    with pytest.raises(ServiceValidationError):
        await prefs.action(request_data)
    assert not path.exists()


async def test_changes_share_the_parking_preflight_lock_and_enforce_never_reacquires(prefs, coordinator):
    async with asyncio.timeout(2):
        async with coordinator._lock:
            writes = [
                asyncio.create_task(prefs.action(action("set_limits", **CAPS))),
                asyncio.create_task(prefs.action(action("save_favorite", **PLACE))),
                asyncio.create_task(prefs.action(action("set_limits", vehicle=OTHER, **CAPS))),
            ]
            await asyncio.sleep(0)
            assert all(not task.done() for task in writes)
            await prefs.enforce(CAR, [], 3, 0)
        await asyncio.gather(*writes)
    fresh = Preferences(coordinator)
    await fresh.load()
    assert (await fresh.action(action()))["daily"] == 20.15
    assert (await fresh.action(action(vehicle=OTHER)))["favorites"] == [{**PLACE, **LABELS}]
    assert (await fresh.action(action(vehicle=OTHER)))["monthly"] == 400


@pytest.mark.parametrize("error", [CelloError, AuthError])
async def test_enforce_passes_active_sessions_preserves_auth_errors_and_records_blocks(
    prefs, coordinator, error
):
    await prefs.action(action("set_limits", daily=0, monthly=450.2, confirm=True))
    with patch("custom_components.cello.preferences.check_budget", new_callable=AsyncMock) as check:
        await prefs.enforce(OTHER, [], 3, 0)
        check.assert_not_called()
        await prefs.enforce(CAR, [], 3, 0)
        check.assert_awaited_once_with(coordinator.client, CAR, [], 3, 0, daily=None, monthly=450.2)
        check.side_effect = error("test")
        with pytest.raises(error):
            await prefs.enforce(CAR, [], 3, 0)
        await prefs.action(action("set_limits", daily=0, monthly=0, confirm=True))
        await prefs.enforce(CAR, [], 3, 0)
        assert check.await_count == 2
    assert coordinator.journal.record.call_args_list == [
        call("limits_changed"),
        call("cap_blocked"),
        call("limits_changed"),
    ]


@pytest.mark.parametrize(
    "contents",
    [
        None,
        {},
        [],
        {"favorites": []},
        {"limits": []},
        {"limits": {CAR: {"daily": 5}}},
        {"limits": {CAR: {"daily": True, "monthly": 0}}},
        {"limits": {CAR: {"daily": 0, "monthly": -1}}},
        {"limits": {CAR: {"daily": "5", "monthly": 300}}},
        {"limits": {" ": {"daily": 30, "monthly": 200}}},
    ],
)
async def test_corrupt_storage_cannot_disable_active_limits(coordinator, path, contents):
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"version": 1, "minor_version": 1, "key": path.name, "data": contents}))
    obj = Preferences(coordinator)
    await obj.load()
    with pytest.raises(CelloError):
        await obj.enforce(CAR, [], 3, 0)
    coordinator.journal.record.assert_called_once_with("cap_blocked")
    with pytest.raises(HomeAssistantError):
        await obj.action(action("set_limits", daily=0, monthly=0, confirm=True))
    assert json.loads(path.read_text())["data"] == contents


async def test_quarantined_ha_file_not_treated_as_no_limits(coordinator, path):
    path.parent.mkdir(exist_ok=True)
    path.with_name(path.name + ".corrupt.sample").write_text("{")
    obj = Preferences(coordinator)
    await obj.load()
    with pytest.raises(CelloError):
        await obj.enforce(CAR, [], 3, 0)
    coordinator.client._request.assert_not_called()


async def test_swallowed_storage_write_failure_does_not_report_success(coordinator, prefs):
    await prefs.action(action("set_limits", **CAPS))
    with patch("custom_components.cello.preferences.Store.async_save", new_callable=AsyncMock):
        with pytest.raises(HomeAssistantError):
            await prefs.action(action("set_limits", daily=0, monthly=0, confirm=True))
    with pytest.raises(CelloError):
        await prefs.enforce(CAR, [], 3, 0)
    await prefs.load()
    assert (await prefs.action(action()))["daily"] == 20.15
    assert coordinator.journal.record.call_args_list == [call("limits_changed"), call("cap_blocked")]


async def test_cap_protects_manual_and_scheduled_writes_but_never_prevents_approved_stop(coordinator):
    now = datetime(2030, 2, 4, 12, tzinfo=ISRAEL)
    active = Parking(8, CAR, 3, 0, "Center", now.replace(hour=11), now.replace(hour=14), now, 18, 1)
    client = Mock(spec=CelloClient)
    client._request.return_value = {"List": []}
    client.tariffs.return_value = [
        {
            "ID": 1,
            "CityID": 3,
            "ZoneID": 0,
            "CategoryTypeID": 1,
            "TypeID": 1,
            "DaysOfWeek": 127,
            "BeginAt": "08:00",
            "EndAt": "18:00",
            "HourPrice": 6,
            "ParkingMaxTime": 180,
        }
    ]
    entry = Mock(entry_id="test-coordinator", options={})
    obj = CelloCoordinator(coordinator.hass, entry, client)
    obj.vehicles, obj.locations = [CAR], coordinator.locations
    obj.vehicle, obj.city_id, obj.zone_id = CAR, 3, 0
    await obj.preferences.load()
    await obj.preferences.action(action("set_limits", daily=1, monthly=0, confirm=True))
    with patch("custom_components.cello.history_report._local", return_value=now):
        for command, rows in (("start_parking", []), ("extend_parking", [active])):
            obj.data = client.active.return_value = client.app_active.return_value = rows
            for guard in (None, Mock(return_value=True)):
                with pytest.raises(HomeAssistantError, match="יומית"):
                    await obj.change(command, {"confirm": True}, guard=guard)
                assert not obj._changing
    client.change.assert_not_called()
    assert client.tariffs.await_count == 4
    # This request/approval goes only to the in-process fake client.
    client.active.side_effect = [[active], []]
    client.app_active.return_value = []
    obj.request_stop({"confirm": True}, "test-user")
    result = await obj.confirm_stop("test-user")
    assert result["verified"] and result["app_verified"]
    client.change.assert_awaited_once_with("stop_parking", CAR, 3, 0, active, None)
    assert client.tariffs.await_count == 4
