"""No live provider, mobile service or host storage. Exercise the real single-write coordinator."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, CoreState, EventOrigin
from homeassistant.exceptions import ServiceValidationError

from custom_components.cello import car_links, coordinator, fleet
from custom_components.cello import return_to_car as rc
from custom_components.cello.api import ISRAEL, CelloClient, CelloError, Parking

NOW = datetime(2026, 1, 12, 10, 12, tzinfo=ISRAEL)
OWNER, PHONE, CAR, OTHER = "owner", "demo", "00000011", "00000022"
P = Parking(55, CAR, 8, 3, "חוף", NOW - timedelta(minutes=132), NOW + timedelta(hours=1), NOW, 1.0, 3)
Q = replace(P, vehicle=OTHER, id=33)
BT = "AA:BB:CC:11:22:33 (Demo)"
HEADSET = "AA:BB:CC:11:22:44 (Headset)"
SENSOR = "sensor.demo_connection"
BINDING = {"owner": OWNER, "phone": PHONE, "person": "person.driver", "source": "ios"}


def call(owner=OWNER, car=CAR, parent=None):
    return SimpleNamespace(data={"vehicle": car}, context=Context(user_id=owner, parent_id=parent))


def event(action, owner=OWNER, origin=EventOrigin.remote, parent=None, **attrs):
    return SimpleNamespace(
        data={"action": action, **attrs}, context=Context(user_id=owner, parent_id=parent), origin=origin
    )


def pushes(c):
    return [m.args[2] for m in c.hass.services.async_call.await_args_list]


def button(c, key):
    return next(a["action"] for a in pushes(c)[-1]["data"]["actions"] if a["action"].endswith("_" + key))


@pytest.fixture
def c(monkeypatch):
    times = [1000]
    monkeypatch.setattr(rc, "_now", lambda: NOW)
    monkeypatch.setattr(coordinator, "_now", lambda: NOW)
    monkeypatch.setattr(rc, "monotonic", lambda: times[0])
    monkeypatch.setattr(coordinator, "monotonic", lambda: times[0])
    monkeypatch.setattr(coordinator, "persistent_notification", Mock())
    timer = Mock()
    monkeypatch.setattr(rc, "async_call_later", timer)
    monkeypatch.setattr(rc, "async_track_state_change_event", Mock())
    client = Mock(spec=CelloClient)
    client.active.return_value = [P]
    client.app_active.return_value = [P]
    obj = coordinator.CelloCoordinator(Mock(), Mock(entry_id="test", options={}), client)
    obj.vehicles = [CAR, OTHER]
    obj.data = [P]
    obj.locations = {8: ("עיר", {3: "חוף"})}
    obj.vehicle = CAR
    obj.timer = timer
    obj.times = times
    obj.stats.update = AsyncMock()
    obj.journal.record = Mock()
    obj.journal.connected = AsyncMock()
    obj.hass.state = CoreState.running
    obj.hass.services.async_call = AsyncMock()
    obj.hass.services.has_service.return_value = True
    obj.hass.auth.async_get_user = AsyncMock(return_value=Mock(is_active=True, is_admin=True))
    obj.phone = SimpleNamespace(
        entry_id=PHONE,
        state=ConfigEntryState.LOADED,
        disabled_by=None,
        data={
            "user_id": OWNER,
            "device_id": "mobile",
            "os_name": "iOS",
            "model": "iPhone",
            "device_name": "demo",
        },
    )
    obj.hass.config_entries.async_entries.return_value = [obj.phone]
    obj.fleet.bindings = {CAR: dict(BINDING)}
    obj.person = Mock(return_value=True)
    monkeypatch.setattr(car_links, "person_matches", obj.person)
    monkeypatch.setattr(fleet, "person_matches", obj.person)
    monkeypatch.setattr(car_links, "_registry_id", lambda *a: "device")
    monkeypatch.setattr(car_links, "_sensors", lambda *a: {"bluetooth": SENSOR, "android_auto": SENSOR})
    return obj


async def confirm_step(c, **data):
    flow = c.car_return
    await flow.signal(call())
    first = button(c, "stop")
    await flow.mobile(event(first, **data))
    c.client.change.assert_not_awaited()
    return button(c, "confirm")


def ending(c, other=False, incomplete=False):
    async def submit(*args):
        c.client.active.return_value = [Q] if other else []
        c.client.app_active.return_value = [P] if incomplete else c.client.active.return_value

    c.client.change.side_effect = submit


async def test_iphone_shortcuts_then_two_personal_steps_never_selects_another_car(c):
    flow = c.car_return
    c.vehicle = OTHER
    c.data = [P, Q]
    c.client.active.return_value = c.client.app_active.return_value = [P, Q]
    await asyncio.gather(flow.signal(call()), flow.signal(call()))
    assert len(pushes(c)) == 1
    ask = pushes(c)[0]
    assert "2:12" in ask["message"] and "חוף" in ask["message"] and CAR not in ask["message"]
    assert [a["title"] for a in ask["data"]["actions"]] == ["סיום חניה", "עדיין חונה", "הזכר בעוד 5 דקות"]
    assert all(a["authenticationRequired"] for a in ask["data"]["actions"])
    assert ask["data"]["url"] == ask["data"]["clickAction"]
    first = button(c, "stop")
    await flow.mobile(event(first[:-4] + "confirm"))
    await asyncio.gather(flow.mobile(event(first)), flow.mobile(event(first)))
    assert len(pushes(c)) == 2 and not c.stop_request
    assert "לחיוב" in pushes(c)[1]["message"]
    assert c.timer.call_args.args[1] == 60
    confirm = button(c, "confirm")
    assert confirm.split("_")[-2] != first.split("_")[-2]
    await flow.mobile(event(first))
    c.client.change.assert_not_awaited()
    ending(c, other=True)
    await asyncio.gather(flow.mobile(event(confirm)), flow.mobile(event(confirm)))
    c.client.change.assert_awaited_once_with("stop_parking", CAR, 8, 3, P, None)
    assert c.vehicle == OTHER and c.data == [Q]
    assert len(pushes(c)) == 3 and "החניה הסתיימה" in pushes(c)[-1]["title"]
    assert "actions" not in pushes(c)[-1]["data"]
    assert c.last_result["status"] == "verified"
    assert c.client.app_active.await_count == c.client.active.await_count == 4
    assert not flow._pending
    await flow.mobile(event(confirm))
    assert c.client.change.await_count == 1


@pytest.mark.parametrize(
    "owner,parent,car",
    [(None, None, CAR), ("wrong", None, CAR), (OWNER, "indirect", CAR), (OWNER, None, OTHER)],
)
async def test_reject_untrusted_shortcuts(c, owner, parent, car):
    with pytest.raises(ServiceValidationError):
        await c.car_return.signal(call(owner, car, parent))
    assert not pushes(c)
    c.client.active.assert_not_awaited()
    c.client.change.assert_not_awaited()


@pytest.mark.parametrize(
    "rows", [[], [P, P], [Q], [replace(P, end=NOW)], [replace(P, start=NOW + timedelta(minutes=1))]]
)
async def test_no_active_visit_no_phone_or_write(c, rows):
    c.data = rows
    await c.car_return.signal(call())
    assert not pushes(c)
    c.client.change.assert_not_awaited()
    c.client.active.assert_not_awaited()


@pytest.mark.parametrize(
    "change",
    [
        "renewal",
        "checking",
        "disabled",
        "changed_person",
        "changed_admin",
        "missing_device",
        "unloading",
        "other_stop",
        "offer",
        "expired",
        "new_plate",
    ],
)
async def test_revocation_between_question_and_confirmation(c, change):
    token = await confirm_step(c)
    if change in ("renewal", "checking"):
        c.auto.for_vehicle(CAR).state = {
            "status": "approved" if change == "renewal" else "checking",
            "vehicle": CAR,
        }
    elif change == "disabled":
        c.phone.disabled_by = "user"
    elif change == "changed_person":
        c.person.return_value = False
    elif change == "changed_admin":
        c.hass.auth.async_get_user.return_value.is_active = False
    elif change == "missing_device":
        c.phone.data["device_id"] = "new"
    elif change == "unloading":
        c.car_return.close()
    elif change == "other_stop":
        c.stop_request = Mock(parking=P)
    elif change == "offer":
        c.has_offer = lambda _: True
    elif change == "expired":
        c.times[0] += 60
    elif change == "new_plate":
        c.fleet.bindings[CAR] = {"owner": "other", "phone": PHONE}
    await c.car_return.mobile(event(token))
    c.client.change.assert_not_awaited()


@pytest.mark.parametrize(
    "data",
    [
        {"owner": "other"},
        {"owner": None},
        {"origin": EventOrigin.local},
        {"parent": "indirect"},
        {"device_id": "other"},
        {"device_id": None},
    ],
)
async def test_wrong_origin_owner_or_device_cannot_approve(c, data):
    token = await confirm_step(c)
    await c.car_return.mobile(event(token, **data))
    c.client.change.assert_not_awaited()
    assert CAR in c.car_return._pending


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [P, P],
        [Q],
        [replace(P, id=800)],
        [replace(P, start=P.start + timedelta(seconds=1))],
        [replace(P, end=P.end + timedelta(minutes=1))],
        [replace(P, zone_id=5)],
        [replace(P, tariff_id=55)],
        [replace(P, city_id=59)],
        [replace(P, server_time=P.end)],
        [replace(P, server_time=NOW - timedelta(seconds=95))],
    ],
)
@pytest.mark.parametrize("view", ["active", "app_active"])
async def test_no_write_on_changed_final_read(c, view, rows):
    token = await confirm_step(c)
    getattr(c.client, view).return_value = rows
    await c.car_return.mobile(event(token))
    await c.car_return.mobile(event(token))
    c.client.change.assert_not_awaited()
    assert not c.car_return._pending


async def test_expiry_during_app_preflight_blocks_dispatch(c):
    token = await confirm_step(c)

    async def delayed():
        c.times[0] += 65
        return [P]

    c.client.app_active.side_effect = delayed
    await c.car_return.mobile(event(token))
    c.client.change.assert_not_awaited()


async def test_unverified_postflight_not_retried(c):
    token = await confirm_step(c)
    ending(c, incomplete=True)
    await c.car_return.mobile(event(token))
    await c.car_return.mobile(event(token))
    assert c.last_result["status"] == "unverified"
    assert c.client.change.await_count == 1
    assert "לא ניתן לאמת" in pushes(c)[-1]["title"]


async def test_reporting_failure_keeps_verified_state(c):
    token = await confirm_step(c)
    ending(c)
    c.stats.update.side_effect = CelloError("stale history")
    await c.car_return.mobile(event(token))
    assert c.last_result["status"] == "verified"
    assert len(pushes(c)) == 3 and "החניה הסתיימה" in pushes(c)[-1]["title"]


@pytest.mark.parametrize("action", ["ignore", "stay", "cancel", "expire"])
async def test_silence_and_negative_choices_never_stop(c, action):
    await c.car_return.signal(call())
    if action in ("cancel", "expire"):
        await c.car_return.mobile(event(button(c, "stop")))
    if action in ("stay", "cancel"):
        await c.car_return.mobile(event(button(c, action)))
    else:
        await c.timer.call_args.args[2](NOW)
    await c.car_return.mobile(event(button(c, "confirm" if action in ("cancel", "expire") else "stop")))
    c.client.change.assert_not_awaited()
    assert not c.car_return._pending


@pytest.mark.parametrize(
    "condition", ["same", "new_id", "changed_link", "offline", "closed", "lost_person", "late"]
)
async def test_snooze_rechecks_and_never_approves(c, condition):
    flow = c.car_return
    await flow.signal(call())
    old = button(c, "stop")
    await flow.mobile(event(button(c, "later")))
    delay, callback = c.timer.call_args.args[1:3]
    assert delay == 300
    c.times[0] += 300
    if condition == "new_id":
        c.client.app_active.return_value = [replace(P, id=666)]
    elif condition == "changed_link":
        c.fleet.bindings[CAR]["phone"] = "different"
    elif condition == "offline":
        c.client.active.side_effect = CelloError("offline")
    elif condition == "closed":
        flow.close()
    elif condition == "lost_person":
        c.person.return_value = False
    elif condition == "late":
        c.times[0] += 120
    await callback(NOW)
    await callback(NOW)
    await flow.mobile(event(old))
    assert len(pushes(c)) == (2 if condition == "same" else 1)
    assert not c.stop_request
    c.client.change.assert_not_awaited()


def install_android(c, source):
    c.phone.data.update(os_name="Android", model="phone")
    b = c.fleet.bindings[CAR]
    b["source"] = source
    if source == "bluetooth":
        b["bluetooth"] = next(iter(car_links._devices([BT], PHONE)))


def state(source, mode):
    attrs = {
        "paired_devices": [BT, HEADSET],
        "connected_paired_devices": [HEADSET, BT] if mode == "on" else [HEADSET],
    }
    if source == "bluetooth" and mode in ("on", "off"):
        mode = str(len(attrs["connected_paired_devices"]))
    return SimpleNamespace(state=mode, attributes=attrs, last_updated=NOW)


def edge(c, source, old="off", new="on"):
    new_state = state(source, new)
    c.hass.states.get.return_value = new_state
    return SimpleNamespace(
        data={"entity_id": SENSOR, "old_state": state(source, old), "new_state": new_state}
    )


@pytest.mark.parametrize("source", ["bluetooth", "android_auto"])
async def test_android_real_edge_and_device_required_at_both_steps(c, source):
    install_android(c, source)
    flow = c.car_return
    await flow._sync_android()
    assert flow._watch == {CAR: SENSOR}
    with pytest.raises(ServiceValidationError):
        await flow.signal(call())
    await flow.android(edge(c, source))
    await flow.android(edge(c, source))
    assert len(pushes(c)) == 1
    for key in ("stop", "confirm"):
        token = button(c, key)
        await flow.mobile(event(token))
        await flow.mobile(event(token, device_id="other"))
        c.client.change.assert_not_awaited()
        ending(c)
        await flow.mobile(event(token, device_id="mobile"))
    c.client.change.assert_awaited_once_with("stop_parking", CAR, 8, 3, P, None)
    assert c.last_result["status"] == "verified"


@pytest.mark.parametrize("source", ["bluetooth", "android_auto"])
@pytest.mark.parametrize(
    "condition",
    ["startup", "restored", "unknown", "unchanged", "stale", "other", "dropped", "different_device"],
)
async def test_android_no_false_edge(c, source, condition):
    install_android(c, source)
    flow = c.car_return
    await flow._sync_android()
    e = edge(c, source)
    if condition == "startup":
        e.data["old_state"] = None
    elif condition == "restored":
        e.data["old_state"].attributes["restored"] = True
    elif condition == "unknown":
        e.data["old_state"].state = "unavailable"
    elif condition == "unchanged":
        e = edge(c, source, old="on")
    elif condition == "stale":
        e.data["new_state"].last_updated = NOW - timedelta(seconds=61)
    elif condition == "other":
        e.data["entity_id"] = "sensor.other"
    elif condition == "dropped":
        c.hass.states.get.return_value = state(source, "off")
    elif condition == "different_device":
        c.phone.disabled_by = "user"
    await flow.android(e)
    assert not pushes(c)
    c.client.change.assert_not_awaited()


async def test_push_failure_revokes_token(c):
    c.hass.services.async_call.side_effect = TimeoutError
    await c.car_return.signal(call())
    await c.car_return.mobile(event(button(c, "stop")))
    assert not c.car_return._pending
    assert len(pushes(c)) == 1
    c.client.change.assert_not_awaited()


@pytest.mark.parametrize("kind", ["active", "expired", "replacement", "cooldown"])
async def test_only_a_live_competing_request_suppresses_the_prompt(c, kind):
    if kind == "cooldown":
        c._cooldown[CAR] = c.times[0] + 5
    else:
        c.renewal.pending = Mock(
            parking=replace(P, id=123) if kind == "replacement" else P,
            deadline=c.times[0] - 1 if kind == "expired" else c.times[0] + 5,
        )
    await c.car_return.signal(call())
    assert bool(pushes(c)) == (kind in ("expired", "replacement"))
    c.client.change.assert_not_awaited()


async def test_fast_first_response_while_notification_call_still_running(c):
    async def delivered(*args, **kwargs):
        if len(pushes(c)) == 1:
            await c.car_return.mobile(event(button(c, "stop")))

    c.hass.services.async_call.side_effect = delivered
    await c.car_return.signal(call())
    assert len(pushes(c)) == 2
    assert c.car_return._pending[CAR].stage == "confirm"
    c.client.change.assert_not_awaited()
