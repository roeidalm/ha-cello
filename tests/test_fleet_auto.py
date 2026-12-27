"""Synthetic two-vehicle account. Exercise real coordinators with no transport or mobile service."""

import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import EventOrigin
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.cello import automatic, coordinator, fleet_auto, manual_renewal, planner
from custom_components.cello.api import ISRAEL, CelloClient, CelloError, ConfirmationNeeded, Parking

A, B = "00001001", "00002001"
OWNER = "owner"
NOON = datetime(2030, 2, 7, 12, tzinfo=ISRAEL)
END = NOON.replace(hour=15)
ASK = END - timedelta(minutes=30)
DUE = END - timedelta(minutes=5)
CLOSE = NOON.replace(hour=18)
MORNING = NOON.replace(hour=9) + timedelta(days=1)
WEEK = dict(
    CityID=7,
    ZoneID=5,
    TypeID=1,
    CategoryTypeID=4,
    ID=13,
    DaysOfWeek=31,
    BeginAt="07:30",
    EndAt="18:00",
    HourPrice=6.0,
    ParkingMaxTime=180,
)
FRIDAY = {**WEEK, "ID": 14, "DaysOfWeek": 32, "BeginAt": "09:00", "EndAt": "15:30", "HourPrice": 4.5}
SESSIONS = [Parking(i, car, 7, 5, "מרכז", NOON, END, NOON, 18.0, 13) for i, car in enumerate((A, B), 1)]
FINAL = [replace(p, end=CLOSE) for p in SESSIONS]
FORM = dict(
    city_id=7,
    zone_id=5,
    date=MORNING.date().isoformat(),
    time="opening",
    weekdays=[],
    reminder_minutes=0,
    auto_extend=True,
)


class Simulation:
    def __init__(self, patch):
        self.now = NOON
        self.saved = {}
        self.saving = False
        self.tasks = []
        self.store = Mock(
            async_load=AsyncMock(side_effect=lambda: deepcopy(self.saved)),
            async_save=AsyncMock(side_effect=self.save),
        )
        for module in (automatic, planner, coordinator, fleet_auto):
            patch.setattr(module, "persistent_notification", Mock())
        for module in (automatic, planner):
            patch.setattr(module, "_now", lambda: self.now)
            patch.setattr(module, "async_track_point_in_utc_time", Mock())
        patch.setattr(automatic.AutoParking, "_calendar", AsyncMock(return_value=frozenset()))
        patch.setattr(coordinator, "_now", lambda: self.now)
        patch.setattr(coordinator, "async_call_later", Mock())
        patch.setattr(fleet_auto, "Store", Mock(return_value=self.store))
        patch.setattr(fleet_auto, "async_at_started", Mock())
        patch.setattr(manual_renewal, "_now", lambda: self.now)
        self.api = Mock(spec=CelloClient)
        self.api.extension_info.return_value = {"type": 0, "max_minutes": 180, "end_of_day": "18:00:00"}
        self.api.vehicles.return_value = [A, B]
        self.api.tariffs.return_value = [WEEK, FRIDAY]
        self.api.locations.return_value = {7: ("עיר", {5: "מרכז"})}
        self.api.change.side_effect = self.change
        self.c = c = coordinator.CelloCoordinator(Mock(), Mock(entry_id="entry", options={}), self.api)
        c.vehicle, c.vehicles, c.locations = A, [A, B], self.api.locations.return_value
        c.stats.rates = Mock(return_value=[WEEK, FRIDAY])
        c.stats.update = AsyncMock()
        c.fleet.check_owner = AsyncMock(return_value=None)
        c.entry.async_create_background_task.side_effect = self.queue
        c.hass.auth.async_get_user = AsyncMock(return_value=SimpleNamespace(is_active=True, is_admin=True))
        c.hass.config_entries.async_entries.return_value = [self.phone("first")]
        c.hass.services.has_service.return_value = True
        self.send = c.hass.services.async_call = AsyncMock()
        c.async_refresh = AsyncMock()
        c.planner._started = True
        c.planner._store = AsyncMock()
        c.planner._store.async_load.side_effect = lambda: deepcopy(
            c.planner._store.async_save.await_args.args[0]
        )
        self.set_time(NOON)

    def phone(self, name):
        return SimpleNamespace(
            entry_id=name,
            disabled_by=None,
            state=ConfigEntryState.LOADED,
            data={"user_id": OWNER, "device_name": name, "os_name": "iOS", "model": "iPhone"},
        )

    def queue(self, hass, coro, name):
        self.tasks.append(asyncio.create_task(coro))

    async def drain(self):
        while self.tasks:
            tasks, self.tasks = self.tasks, []
            await asyncio.gather(*tasks)

    async def save(self, snapshot):
        assert not self.saving
        self.saving = True
        await asyncio.sleep(0)
        self.saved = deepcopy(snapshot)
        self.saving = False

    def set_time(self, now, rows=()):
        self.now = now
        self.sessions([replace(p, server_time=now) for p in rows])
        self.c.data = self.api.active.return_value

    def sessions(self, rows):
        self.api.active.return_value = self.api.app_active.return_value = rows

    async def change(self, action, car, city, zone, before, code):
        assert action in ("stop_parking", "start_parking")
        assert self.c._changing == {car}
        await asyncio.sleep(0)
        if before:
            assert self.saved["profiles"][car]["status"] == "checking"
            assert action == "stop_parking" and before.vehicle == car
            self.sessions([p for p in self.c.data if p.vehicle != car])
            return
        if self.now.date() == DUE.date():
            assert action == "start_parking" and not any(p.vehicle == car for p in self.c.data)
            current = replace(
                SESSIONS[int(car == B)],
                id=101 + int(car == B),
                start=self.now,
                server_time=self.now,
                end=CLOSE,
            )
        else:
            current = Parking(
                31 + int(car == B),
                car,
                city,
                zone,
                "מרכז",
                MORNING,
                MORNING + timedelta(hours=3),
                MORNING,
                13.5,
                14,
            )
        self.sessions([p for p in self.c.data if p.vehicle != car] + [current])

    async def boot(self):
        self.c.auto.close()
        self.c.auto = self.fleet = fleet_auto.FleetAuto(self.c)
        await self.fleet.load()
        self.fleet.setup()
        self.a, self.b = self.fleet.for_vehicle(A), self.fleet.for_vehicle(B)
        self.fleet._start(self.c.hass)
        await self.drain()

    async def enable(self):
        await asyncio.gather(self.a.enable(OWNER), self.b.enable(OWNER))
        await self.drain()

    async def at(self, now, rows=()):
        self.set_time(now, rows)
        self.fleet.queue()
        self.fleet.queue()
        await self.drain()

    async def press(self, auto, choice, owner=OWNER):
        await self.fleet.mobile(
            SimpleNamespace(
                data={"action": f"CELLO_{auto.state['nonce']}_{choice}"},
                context=SimpleNamespace(user_id=owner, parent_id=None),
                origin=EventOrigin.remote,
            )
        )

    async def schedule(self, car, **changes):
        preview = await self.c.planner.preview(OWNER, {**FORM, "vehicle": car, **changes})
        await self.c.planner.save(OWNER, {"confirm": True, "preview_id": preview["preview_id"]})


@pytest.fixture
async def sim(monkeypatch):
    s = Simulation(monkeypatch)
    await s.boot()
    yield s
    await s.drain()
    s.fleet.close()
    s.c.planner.close()


async def test_legacy_preference_migrates_on_first_edit_without_reprompt_or_plan_changes(sim):
    await sim.a.enable(OWNER)
    await sim.drain()
    await sim.schedule(A)
    plan = deepcopy(sim.c.planner._plans)
    await sim.at(ASK, SESSIONS)
    legacy = sim.saved = deepcopy(sim.a.state)
    sim.c.vehicle = B
    sim.store.async_save.reset_mock()
    await sim.boot()
    sim.store.async_save.assert_not_awaited()
    assert not sim.fleet.enabled and sim.a.state == legacy and sim.a.status == "asking"
    sim.send.assert_awaited_once()
    await sim.b.enable(OWNER)
    await sim.drain()
    assert sim.saved["profiles"][A] == legacy
    await sim.boot()
    assert sim.fleet.enabled and sim.b.status == "asking" and sim.a.state == legacy
    await sim.press(sim.a, "skip")
    assert sim.a.status == "skipped" and sim.b.status == "asking"
    assert sim.c.planner._plans == plan
    sim.api.change.assert_not_awaited()


@pytest.mark.parametrize("approve_first", [True, False])
async def test_two_parallel_prompts_and_one_verified_result_per_approval(sim, approve_first):
    await sim.enable()
    await sim.at(ASK, SESSIONS)
    assert sim.a.status == sim.b.status == "asking"
    assert sim.a.state["nonce"] != sim.b.state["nonce"]
    prompts = [call.args[2] for call in sim.send.await_args_list]
    assert len({p["data"]["tag"] for p in prompts}) == 2
    assert len({p["message"] for p in prompts}) == 2
    assert all(
        "nonce" not in p and "owner" not in p and "phone" not in p for p in sim.fleet.profiles.values()
    )
    await sim.press(sim.b, "skip", owner="stranger")
    await sim.press(sim.b, "restart")
    assert sim.fleet.status == "asking" and sim.b.status == "approved"
    await sim.press(sim.a, "yes")
    assert sim.a.status == "asking"
    if approve_first:
        await sim.press(sim.a, "restart")
    await sim.boot()
    assert sim.send.await_count == 2 and sim.b.status == "approved"
    await sim.at(DUE, SESSIONS)
    approved = {A, B} if approve_first else {B}
    ops = [c.args[:2] for c in sim.api.change.await_args_list]
    assert {car for op, car in ops} == approved
    assert all([op for op, car in ops if car == key] == ["stop_parking", "start_parking"] for key in approved)
    assert sim.api.app_active.await_count == sim.api.active.await_count == len(approved) * 3
    assert sim.b.status == "monitoring"
    assert sim.a.status == ("monitoring" if approve_first else "reminded")
    assert all(p.end == (CLOSE if p.vehicle in approved else END) for p in sim.c.data)
    terminal = [c.args[2] for c in sim.send.await_args_list[2:]]
    assert len(terminal) == 2
    assert sum(message["message"] == "החניה הוארכה" for message in terminal) == len(approved)
    if not approve_first:
        assert sum("תזכורת" in message["title"] for message in terminal) == 1
    assert {s["data"]["tag"] for s in terminal} == {p["data"]["tag"] for p in prompts}
    events = [
        c.args[1] for c in sim.c.hass.bus.async_fire.call_args_list if c.args[0] == "cello_parking_result"
    ]
    assert len(events) == len(approved) and {e["vehicle"] for e in events} == approved
    assert all(e["notification_source"] == "renewal" and e["action"] == "extend_parking" for e in events)
    await sim.boot()
    assert sim.api.change.await_count == len(ops)
    assert sim.send.await_count == 4


async def test_skip_disable_and_pending_stop_for_one_vehicle_leave_other_running(sim):
    await sim.enable()
    await sim.at(ASK, SESSIONS)
    await sim.press(sim.a, "skip")
    await sim.fleet.disable(OWNER)
    assert set(sim.saved["profiles"]) == {B}
    assert not sim.fleet.manages(A) and sim.fleet.manages(B)
    await sim.press(sim.b, "restart")
    sim.c.stop_request = SimpleNamespace(parking=SESSIONS[0])
    await sim.at(DUE, SESSIONS)
    assert [call.args[1] for call in sim.api.change.await_args_list] == [B, B]


async def test_confirmation_for_first_car_does_not_interrupt_second_car_renewal(sim):
    await sim.enable()
    await sim.at(ASK, SESSIONS)

    await sim.press(sim.a, "restart")
    await sim.press(sim.b, "restart")

    async def request(action, car, *args):
        if car == A:
            raise ConfirmationNeeded("synthetic terms", "synthetic reference")
        await sim.change(action, car, *args)

    sim.api.change.side_effect = request
    await sim.at(DUE, SESSIONS)
    assert not sim.c.has_offer(A) and not sim.c.has_offer(B)
    assert sim.a.status == "blocked" and sim.b.status == "monitoring"
    assert sim.api.change.await_count == 3
    assert {p.vehicle: p.end for p in sim.c.data} == {A: END, B: CLOSE}


async def test_morning_consent_and_plans_only_conflict_on_their_own_vehicle(sim):
    await sim.enable()
    await sim.schedule(A, auto_extend=False)
    await sim.at(CLOSE - timedelta(minutes=30), FINAL)
    await sim.at(CLOSE)
    assert sim.a.status != "offer" and sim.b.status == "offer"
    await sim.press(sim.b, "tomorrow")
    assert sim.fleet.selected is sim.a and sim.b.status == "scheduled"
    with pytest.raises(ServiceValidationError):
        await sim.schedule(B)
    out = await sim.c.planner.availability(OWNER, dict(vehicle=B, city_id=7, zone_id=5))
    assert out["scheduled_morning"]
    await sim.boot()
    sim.set_time(MORNING)
    await asyncio.gather(sim.c.planner._wake(MORNING), sim.at(MORNING))
    assert {c.args[1] for c in sim.api.change.await_args_list} == {A, B}
    assert sim.api.change.await_count == 2 and not sim.c.planner._plans
    assert sim.a.status == "skipped" and sim.b.status == "monitoring"


@pytest.mark.parametrize("result", ["quoted", "resident", "old_friday_rate", "price_after_start"])
async def test_weekend_start_verifies_the_approved_sunday_rate_without_replay(sim, result):
    friday_end = MORNING.replace(hour=15, minute=30)
    sunday = MORNING.replace(hour=7, minute=30) + timedelta(days=2)
    friday = replace(
        SESSIONS[0], start=friday_end - timedelta(hours=3), end=friday_end, tariff_id=FRIDAY["ID"]
    )
    if result == "resident":
        rates = [{**row, "CategoryTypeName": "תושב"} for row in (WEEK, FRIDAY)]
        rates.append({**WEEK, "CategoryTypeName": "אורח", "CategoryTypeID": 5, "ID": 32, "HourPrice": 9})
        sim.api.tariffs.return_value = sim.c.stats.rates.return_value = rates
    await sim.a.enable(OWNER)
    await sim.drain()
    await sim.at(friday_end - timedelta(minutes=30), [friday])
    await sim.at(friday_end)
    assert sim.a.status == "offer"
    assert sim.a.state["tomorrow_id"] == WEEK["ID"] and sim.a.state["tomorrow_price"] == WEEK["HourPrice"]
    await sim.press(sim.a, "tomorrow")
    await sim.boot()
    await sim.at(sunday - timedelta(days=1))
    sim.api.change.assert_not_awaited()
    sim.send.reset_mock()

    async def start(action, car, city, zone, before, code):
        assert (action, car, city, zone, before, code) == ("start_parking", A, 7, 5, None, None)
        assert sim.saved["profiles"][A]["status"] == "checking"
        if result == "price_after_start":
            sim.api.tariffs.return_value = [{**WEEK, "HourPrice": 8}, FRIDAY]
        row = replace(
            SESSIONS[0],
            id=481,
            start=sunday,
            end=sunday + timedelta(hours=3),
            server_time=sunday,
            tariff_id=FRIDAY["ID"] if result == "old_friday_rate" else WEEK["ID"],
        )
        sim.sessions([row])

    sim.api.change.side_effect = start
    await sim.at(sunday)
    success = result in ("quoted", "resident")
    [event] = [
        c.args[1] for c in sim.c.hass.bus.async_fire.call_args_list if c.args[0] == "cello_parking_result"
    ]
    assert event["action"] == "start_parking" and event["notification_source"] == "renewal"
    assert event["status"] == ("verified" if success else "unverified")
    sim.send.assert_awaited_once()
    assert ("החניה הופעלה" in sim.send.await_args.args[2]["title"]) is success
    await sim.boot()
    await sim.at(sunday + timedelta(seconds=30), sim.api.active.return_value)
    sim.api.change.assert_awaited_once()


async def test_two_one_use_plan_overrides_expire_separately(sim):
    for car in (A, B):
        await sim.schedule(car)
    sim.set_time(MORNING)
    await sim.c.planner._wake(MORNING)
    assert sim.api.change.await_count == 2
    assert all(sim.fleet.profiles[car]["plan_auto_extend"] for car in (A, B))
    await sim.at(MORNING + timedelta(minutes=1), [p for p in sim.c.data if p.vehicle == B])
    assert not sim.a.enabled and sim.b.enabled


async def test_multiple_phones_honor_assignment_and_reject_retargeted_approvals(sim):
    sim.c.hass.config_entries.async_entries.return_value.append(sim.phone("second"))
    with pytest.raises(ServiceValidationError):
        await sim.a.enable(OWNER)

    def binding(car, owner):
        name = "first" if car == A else "second"
        return {"user_id": owner, "phone_id": name, "service": "mobile_app_" + name}

    sim.c.fleet.check_owner.side_effect = binding
    await sim.enable()
    await sim.at(ASK, SESSIONS)
    assert {call.args[1] for call in sim.send.await_args_list} == {"mobile_app_first", "mobile_app_second"}
    await sim.press(sim.a, "restart")
    await sim.press(sim.b, "restart")
    sim.c.fleet.check_owner.side_effect = lambda car, owner: binding(A, owner)
    await sim.at(DUE, SESSIONS)
    assert sim.b.status == "blocked"
    assert [call.args[1] for call in sim.api.change.await_args_list] == [A, A]


async def test_profile_identity_must_match_before_restoring_or_saving(sim):
    await sim.enable()
    with pytest.raises(HomeAssistantError):
        await sim.fleet.save(A, sim.b.state)
    sim.saved["profiles"][A]["vehicle"] = B
    with pytest.raises(HomeAssistantError):
        await sim.boot()
    sim.api.change.assert_not_awaited()


async def test_cross_owner_slug_collision_invalidates_renewal_and_plans(sim):
    await sim.enable()
    await sim.at(ASK, SESSIONS)
    await sim.press(sim.a, "restart")
    await sim.press(sim.b, "restart")
    collision = sim.phone("FIRST")
    collision.data["user_id"] = "other"
    sim.c.hass.config_entries.async_entries.return_value.append(collision)
    with pytest.raises(ServiceValidationError):
        await sim.schedule(B)
    await sim.at(DUE, SESSIONS)
    assert sim.a.status == sim.b.status == "blocked"
    assert sim.send.await_count == 2
    sim.api.change.assert_not_awaited()


async def test_admin_revoked_blocks_legacy_extension_but_retains_veto_and_disable(sim):
    await sim.enable()
    await sim.at(ASK, SESSIONS)
    sim.saved = deepcopy(sim.a.state)
    await sim.boot()
    sim.c.hass.auth.async_get_user.return_value.is_admin = False
    with pytest.raises(ServiceValidationError):
        await sim.b.enable(OWNER)
    await sim.press(sim.a, "restart")
    assert sim.a.status == "asking"
    await sim.at(DUE, SESSIONS)
    assert sim.a.status == "reminded"
    await sim.a.disable(OWNER)
    assert not sim.a.enabled
    sim.api.change.assert_not_awaited()


@pytest.mark.parametrize("damage", ["drop_write", "missing", "corrupt"])
async def test_failed_renewal_readback_suspends_both_controllers_before_dispatch(sim, damage):
    await sim.enable()
    await sim.at(ASK, SESSIONS)
    await sim.press(sim.a, "restart")
    await sim.press(sim.b, "restart")
    if damage == "drop_write":
        sim.store.async_save.side_effect = None
    elif damage == "missing":
        sim.saved = None
    else:
        sim.saved["profiles"][A]["nonce"] = "altered"
    snapshot = deepcopy(sim.saved)
    await sim.at(DUE, SESSIONS)
    assert sim.saved == snapshot
    assert not sim.fleet._started and not sim.fleet.manages(A)
    assert sim.a.status == sim.b.status == "blocked"
    fleet_auto.persistent_notification.async_create.assert_called_once()
    sim.api.change.assert_not_awaited()


async def test_failed_planner_claim_readback_cannot_dispatch(sim):
    await sim.schedule(B)
    store = sim.c.planner._store
    store.async_load.side_effect = None
    store.async_load.return_value = deepcopy(sim.c.planner._plans)
    sim.set_time(MORNING)
    await sim.c.planner._wake(MORNING)
    assert not sim.c.planner._started and sim.c.planner.conflicts(B, MORNING.date())
    sim.api.change.assert_not_awaited()


@pytest.mark.parametrize("quarantined", [False, True])
async def test_empty_renewal_store_only_valid_without_quarantined_file(sim, quarantined):
    sim.saved = None
    sim.c.hass.async_add_executor_job = AsyncMock(return_value=quarantined)
    if quarantined:
        with pytest.raises(HomeAssistantError):
            await sim.boot()
    else:
        await sim.boot()
    sim.store.async_save.assert_not_awaited()
    sim.api.change.assert_not_awaited()


async def test_plan_notifications_disambiguate_matching_suffixes(sim):
    await sim.schedule(A, reminder_minutes=15)
    await sim.schedule(B, reminder_minutes=15)
    sim.set_time(MORNING - timedelta(minutes=15))
    await sim.c.planner._wake(sim.now)
    messages = [call.args[2]["message"] for call in sim.send.await_args_list]
    assert len(set(messages)) == 2
    assert all(any(car[-4:] in msg for msg in messages) for car in (A, B))
    sim.api.change.assert_not_awaited()


@pytest.mark.parametrize("phone_error", [False, True])
async def test_only_failed_safety_notification_triggers_fallback_for_the_same_session(sim, phone_error):
    await sim.a.enable(OWNER)
    await sim.drain()
    await sim.at(ASK, [SESSIONS[0]])
    await sim.press(sim.a, "restart")
    sim.api.change.side_effect = CelloError("private details")
    if phone_error:
        sim.send.side_effect = HomeAssistantError("mobile service error")
    await sim.at(DUE, [SESSIONS[0]])
    assert sim.a.status == "blocked"
    sim.c.update_warnings(sim.c.data)
    sim.c.update_warnings(sim.c.data)
    assert sim.send.await_count == 2
    assert "private details" not in repr(sim.send.await_args)
    events = [
        c.args
        for c in sim.c.hass.bus.async_fire.call_args_list
        if c.args[0] in ("cello_parking_result", "cello_expiring_soon")
    ]
    results = [d for name, d in events if name == "cello_parking_result"]
    warnings = [d for name, d in events if name == "cello_expiring_soon"]
    assert len(results) == 1 and results[0]["notification_source"] == "renewal"
    assert len(warnings) == int(phone_error)
    assert sim.fleet.manages(A, sim.c.data[0]) is not phone_error
    assert not sim.fleet.manages(B, SESSIONS[1])
    assert not sim.fleet.manages(A, replace(SESSIONS[0], id=88))
    sim.api.change.assert_awaited_once()


async def test_confirmed_follow_on_updates_status_without_a_second_parking_result(sim):
    await sim.a.enable(OWNER)
    await sim.drain()
    await sim.at(ASK, [SESSIONS[0]])
    await sim.press(sim.a, "restart")
    sim.api.change.side_effect = CelloError("private details")
    await sim.at(DUE, [SESSIONS[0]])
    await sim.at(END)
    updated = replace(FINAL[0], id=71, start=END + timedelta(seconds=3))
    await sim.at(END, [updated])
    assert sim.send.await_count == 2
    await sim.at(END + timedelta(minutes=1), [updated])
    await sim.at(END + timedelta(minutes=2), [updated])
    assert sim.send.await_count == 3
    assert sim.send.await_args.args[2]["title"] == "Cello · נמצאה חניה חדשה"
    results = [
        c.args[1] for c in sim.c.hass.bus.async_fire.call_args_list if c.args[0] == "cello_parking_result"
    ]
    assert len(results) == 1 and results[0]["status"] == "unverified"
    assert sim.a.status == "monitoring"
    sim.api.change.assert_awaited_once()
