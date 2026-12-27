"""Drive the real scheduling, auto preference and coordinator paths with a synthetic client."""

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

from custom_components.cello import automatic, coordinator, planner
from custom_components.cello.api import ISRAEL, CelloClient, CelloError, Parking

USER = "owner"
CAR = "00000001"
NOW = datetime(2030, 2, 7, 12, tzinfo=ISRAEL)  # Thursday
START = NOW.replace(hour=14, minute=15)
LEAD = timedelta(minutes=15)
SESSION = Parking(88, CAR, 7, 5, "מרכז", START, START + 8 * LEAD, START, 12, 13)
WEEK = {
    "CityID": 7,
    "ZoneID": 5,
    "CategoryTypeID": 4,
    "TypeID": 1,
    "ID": 13,
    "DaysOfWeek": 31,
    "BeginAt": "08:00",
    "EndAt": "18:00",
    "HourPrice": 6,
    "ParkingMaxTime": 180,
}
FRIDAY = {**WEEK, "ID": 14, "DaysOfWeek": 32, "BeginAt": "09:00", "EndAt": "15:00", "HourPrice": 4}
FORM = dict(
    vehicle=CAR,
    city_id=7,
    zone_id=5,
    date="2030-02-07",
    time="14:15",
    weekdays=[],
    reminder_minutes=15,
    auto_extend=False,
)


class Simulation:
    def __init__(self, patch):
        self.now = NOW
        self.saved = {}
        self.writes = []
        self.timer = Mock()
        self.store = Mock(
            async_save=AsyncMock(side_effect=self.save),
            async_load=AsyncMock(side_effect=lambda: deepcopy(self.saved)),
        )
        patch.setattr(planner, "Store", Mock(return_value=self.store))
        patch.setattr(planner, "async_at_started", Mock())
        patch.setattr(planner, "async_track_point_in_utc_time", self.timer)
        patch.setattr(planner, "persistent_notification", Mock())
        patch.setattr(planner, "_now", lambda: self.now)
        patch.setattr(automatic, "async_track_point_in_utc_time", Mock())
        patch.setattr(automatic, "_now", lambda: self.now)
        patch.setattr(coordinator, "_now", lambda: self.now)
        self.client = Mock(spec=CelloClient)
        self.client.vehicles.return_value = [CAR]
        self.client.locations.return_value = {7: ("עיר", {5: "מרכז"})}
        self.client.tariffs.return_value = [WEEK, FRIDAY]
        self.client.active.return_value = []
        self.client.app_active.return_value = []
        self.client.change.side_effect = self.change
        self.phone = SimpleNamespace(
            entry_id="app",
            disabled_by=None,
            state=ConfigEntryState.LOADED,
            data={"user_id": USER, "device_name": "Synthetic", "os_name": "iOS", "model": "iPhone"},
        )
        self.c = coordinator.CelloCoordinator(Mock(), Mock(entry_id="mock", options={}), self.client)
        self.c.hass.auth.async_get_user = AsyncMock(
            return_value=SimpleNamespace(is_active=True, is_admin=True)
        )
        self.c.data = []
        self.c.vehicles, self.c.locations = [CAR], deepcopy(self.client.locations.return_value)
        self.c.vehicle = None  # No prior session or selected destination.
        self.c.hass.config_entries.async_entries.return_value = [self.phone]
        self.c.hass.services.has_service.return_value = True
        self.send = self.c.hass.services.async_call = AsyncMock()
        self.c.async_refresh = AsyncMock()
        self.c.stats.update = AsyncMock()
        self.c.auto._store = AsyncMock()
        self.c.auto._store.async_load.side_effect = lambda: deepcopy(
            self.c.auto._store.async_save.await_args.args[0]
        )
        self.c.auto._started = True
        self.c.auto._calendar = AsyncMock(return_value=frozenset())

    def save(self, state):
        self.saved = deepcopy(state)

    async def change(self, action, vehicle, city, zone, parking, code):
        assert (action, vehicle, city, zone, parking, code) == ("start_parking", CAR, 7, 5, None, None)
        assert any(p.get("claimed") for p in self.saved.values())
        self.writes.append(self.now)
        rate = FRIDAY if self.now.weekday() == 4 else WEEK
        row = replace(
            SESSION,
            start=self.now,
            end=self.now + timedelta(hours=2),
            server_time=self.now,
            amount=rate["HourPrice"] * 2,
            tariff_id=rate["ID"],
        )
        self.client.active.return_value = [row]
        self.client.app_active.return_value = [row]

    async def boot(self):
        self.c.planner.close()
        self.engine = self.c.planner = planner.Planner(self.c)
        await self.engine.load()
        self.engine.setup()
        self.engine._start(self.c.hass)

    async def preview(self, **fields):
        return await self.engine.preview(USER, {**FORM, **fields})

    async def schedule(self, **fields):
        p = await self.preview(**fields)
        result = await self.engine.save(USER, {"preview_id": p["preview_id"], "confirm": True})
        return next(v for v in result["plans"] if v["next_at"] == p["next_at"])

    async def run(self, when):
        self.now = when
        await self.engine._wake(when)

    async def press(self, action, owner=USER, parent=None, **fields):
        await self.engine.mobile(
            SimpleNamespace(
                data={"action": action, **fields},
                context=SimpleNamespace(user_id=owner, parent_id=parent),
                origin=EventOrigin.remote,
            )
        )


@pytest.fixture
async def sim(monkeypatch):
    s = Simulation(monkeypatch)
    await s.boot()
    yield s
    s.engine.close()


@pytest.mark.parametrize("renew", [True, False])
async def test_scheduled_from_idle_survives_restart_and_verifies_both_sources(sim, renew):
    p = await sim.schedule(auto_extend=renew)
    assert p["price"] == 6 and p["next_at"] == START.isoformat()
    assert p["rates"] == [{"weekday": 4, "price": 6, "opens": "08:00", "closes": "18:00", "max_minutes": 180}]
    assert "phone" not in p and "owner" not in p and "preview_id" not in p
    assert sim.timer.call_args.args[-1] == START - LEAD
    await sim.run(START - LEAD)
    sim.send.assert_awaited_once()
    assert sim.send.await_args.args[1] == "mobile_app_synthetic"
    assert sim.timer.call_args.args[-1] == START
    sim.client.change.assert_not_awaited()
    await sim.boot()
    await asyncio.gather(sim.run(START), sim.run(START))
    assert sim.writes == [START]
    assert sim.client.active.await_count == sim.client.app_active.await_count == 2
    assert sim.c.last_result["status"] == "verified"
    assert sim.c.auto.enabled == renew and sim.saved == {}
    assert "הופעלה" in sim.send.await_args.args[2]["title"]
    assert "16:15" in sim.send.await_args.args[2]["message"]
    assert sim.send.await_count == 2  # Advance reminder and a single start result.
    [event] = [c for c in sim.c.hass.bus.async_fire.call_args_list if c.args[0] == "cello_parking_result"]
    assert event.args[1]["notification_source"] == "plan"
    await sim.boot()
    await sim.run(START)
    sim.client.change.assert_awaited_once()


async def test_preview_is_read_only_owner_scoped_one_use_and_expires(sim, monkeypatch):
    p = await sim.preview()
    assert await sim.engine.list_plans(USER) == {"plans": []}
    assert sim.saved == {}
    sim.client.active.assert_not_awaited()
    sim.client.change.assert_not_awaited()
    args = {"confirm": True, "preview_id": p["preview_id"]}
    for owner, confirm in [("someone", True), (USER, False), (USER, 1), (None, True)]:
        with pytest.raises(ServiceValidationError):
            await sim.engine.save(owner, {**args, "confirm": confirm})
    clock = planner.monotonic()
    monkeypatch.setattr(planner, "monotonic", lambda: clock + 301)
    with pytest.raises(ServiceValidationError):
        await sim.engine.save(USER, args)
    plan = await sim.schedule()
    assert await sim.engine.list_plans("someone") == {"plans": []}
    for owner, change in [("someone", {}), (USER, {"revision": "old"}), (USER, {"confirm": False})]:
        with pytest.raises(ServiceValidationError):
            await sim.engine.cancel(owner, {**plan, "confirm": True, **change})
    assert len(sim.saved) == 1


async def test_android_only_bound_companion_can_skip_plan(sim):
    sim.phone.data.update(os_name="Android", model="Synthetic", device_id="registered-device")
    await sim.schedule()
    await sim.run(START - LEAD)
    data = sim.send.await_args.args[2]["data"]
    assert data["url"] == data["clickAction"] == automatic.DASHBOARD
    [button] = data["actions"]
    assert button["authenticationRequired"] is True
    await sim.press(button["action"])
    await sim.press(button["action"], device_id="other-device")
    assert len(sim.saved) == 1
    await sim.press(button["action"], device_id="registered-device")
    assert not sim.saved
    await sim.run(START)
    sim.client.change.assert_not_awaited()


async def test_edit_and_cancel_after_restart_invalidates_stale_mobile_and_form(sim):
    first = await sim.schedule()
    await sim.run(START - LEAD)
    action = sim.send.await_args.args[2]["data"]["actions"][0]["action"]
    await sim.boot()
    newer = await sim.schedule(**{**first, "time": "15:15"})
    assert newer["revision"] != first["revision"] and first["plan_id"] == newer["plan_id"]
    await sim.press(action)
    with pytest.raises(ServiceValidationError):
        await sim.engine.cancel(USER, {**first, "confirm": True})
    assert (await sim.engine.list_plans(USER))["plans"] == [newer]
    await sim.boot()
    assert await sim.engine.cancel(USER, {**newer, "confirm": True}) == {"plans": []}
    await sim.run(START + timedelta(hours=1))
    assert not sim.saved
    sim.client.change.assert_not_awaited()


async def test_weekly_sun_first_opening_skip_one_occurrence_and_only_owner(sim):
    tomorrow = NOW.replace(hour=9) + timedelta(days=1)
    sun = NOW.replace(hour=8) + timedelta(days=3)
    p = await sim.schedule(weekdays=[5, 0], time="opening")
    assert p["next_at"] == tomorrow.isoformat()
    assert p["price"] == 6 and len(p["rates"]) == 2
    assert sim.engine.conflicts(CAR, tomorrow.date()) and sim.engine.conflicts(CAR, sun.date())
    assert not sim.engine.conflicts(CAR, NOW.date())
    assert not sim.engine.conflicts(CAR, (tomorrow + timedelta(days=1)).date())
    await sim.run(tomorrow - LEAD)
    action = sim.send.await_args.args[2]["data"]["actions"][0]["action"]
    await sim.press(action, "other")
    await sim.press(action, parent="automation")
    assert (await sim.engine.list_plans(USER))["plans"] == [p]
    await sim.press(action)
    await sim.run(tomorrow)
    assert not sim.writes
    await sim.run(sun - LEAD)
    await sim.press(action)
    await sim.boot()
    assert sim.timer.call_args.args[-1] == sun
    await sim.run(sun)
    assert sim.writes == [sun]
    assert sim.timer.call_args.args[-1] == tomorrow + timedelta(days=7) - LEAD


@pytest.mark.parametrize(
    "bad",
    [
        {"date": "2030-02-06"},
        {"time": "12:03"},
        {"weekdays": [6]},
        {"weekdays": [-1]},
        {"weekdays": [2, 2]},
        {"weekdays": [True]},
        {"time": "18:00"},
        {"time": "14:00:00"},
        {"vehicle": "absent"},
        {"city_id": 99},
        {"zone_id": 7},
        {"auto_extend": 1},
        {"reminder_minutes": 4},
        {"time": "opening"},
        {"date": "2030-02-09"},
    ],
)
async def test_invalid_unpaid_stale_or_ambiguous_preview_never_arms(sim, bad):
    with pytest.raises(ServiceValidationError):
        await sim.preview(**bad)
    assert not sim.saved
    sim.client.change.assert_not_awaited()


async def test_skip_holidays_and_conflicting_schedules(sim):
    tomorrow = NOW.replace(hour=9) + timedelta(days=1)
    sim.c.auto._calendar.return_value = {tomorrow.date()}
    with pytest.raises(ServiceValidationError):
        await sim.preview(time="opening", date=tomorrow.date().isoformat())
    weekly = await sim.schedule(weekdays=[5], time="opening")
    assert weekly["next_at"] == (tomorrow + timedelta(days=7)).isoformat()
    with pytest.raises(ServiceValidationError):
        await sim.preview(weekdays=[4, 5], time="09:00")
    with pytest.raises(ServiceValidationError):
        await sim.preview(date=(tomorrow + timedelta(days=7)).date().isoformat(), time="09:00")
    assert len(sim.saved) == 1


@pytest.mark.parametrize(
    "problem",
    [
        "reminder",
        "missed",
        "late",
        "interrupted",
        "phone",
        "active",
        "price",
        "hours",
        "maximum",
        "holiday",
        "vehicle",
        "location",
        "api",
        "app",
        "stop",
        "offline",
        "late_reminder",
    ],
)
async def test_preflight_and_failure_skip_without_posting(sim, problem):
    await sim.schedule()
    if problem == "reminder":
        sim.send.side_effect = HomeAssistantError("not sent")
    if problem != "missed":
        await sim.run(START - LEAD if problem != "late_reminder" else START - timedelta(seconds=30))
    if problem == "phone":
        sim.phone.disabled_by = "user"
    elif problem == "active":
        sim.c.data = [SESSION]
    elif problem in ("price", "hours", "maximum"):
        changes = {"price": {"HourPrice": 8}, "hours": {"EndAt": "17:00"}, "maximum": {"ParkingMaxTime": 200}}
        sim.client.tariffs.return_value = [{**WEEK, **changes[problem]}]
    elif problem == "holiday":
        sim.c.auto._calendar.return_value = {START.date()}
    elif problem == "vehicle":
        sim.client.vehicles.return_value = []
    elif problem == "location":
        sim.client.locations.return_value = {7: ("עיר", {5: "אזור אחר"})}
    elif problem == "api":
        sim.client.active.side_effect = CelloError("offline")
    elif problem == "app":
        sim.client.app_active.return_value = [SESSION]
    elif problem == "stop":
        sim.c.stop_request = object()
    elif problem == "offline":
        sim.c.last_update_success = False
    elif problem == "interrupted":
        next(iter(sim.saved.values()))["claimed"] = True
        await sim.boot()
    await sim.run(START + (planner.GRACE if problem == "late" else timedelta()))
    assert not sim.saved
    sim.client.change.assert_not_awaited()


async def test_uncertain_result_no_retry_after_reboot(sim):
    await sim.schedule(reminder_minutes=0)
    sim.client.change.side_effect = CelloError("timeout")
    await sim.run(START)
    assert sim.c.last_result["status"] == "unverified"
    assert "נדרשת בדיקה" in sim.send.await_args.args[2]["title"]
    sim.send.assert_awaited_once()
    [event] = [c for c in sim.c.hass.bus.async_fire.call_args_list if c.args[0] == "cello_parking_result"]
    assert event.args[1]["notification_source"] == "plan"
    await sim.boot()
    await sim.run(START)
    sim.client.change.assert_awaited_once()


@pytest.mark.parametrize("mismatch", ["wrong_id", "app_only", "price_after_start"])
async def test_planned_start_never_reports_success_or_retries_after_tariff_mismatch(sim, mismatch):
    await sim.schedule(reminder_minutes=0, auto_extend=True)

    async def start(*args):
        await sim.change(*args)
        if mismatch == "price_after_start":
            sim.client.tariffs.return_value = [{**WEEK, "HourPrice": 9}, FRIDAY]
        else:
            wrong = replace(sim.client.active.return_value[0], tariff_id=FRIDAY["ID"])
            sim.client.app_active.return_value = [wrong]
            if mismatch == "wrong_id":
                sim.client.active.return_value = [wrong]

    sim.client.change.side_effect = start
    await sim.run(START)
    assert sim.writes == [START] and not sim.saved
    assert sim.c.last_result["status"] == "unverified"
    assert not sim.c.auto.enabled
    assert sim.c.journal._rows[0][1] == "plan_check"
    sim.send.assert_awaited_once()
    assert "נדרשת בדיקה" in sim.send.await_args.args[2]["title"]
    [event] = [c for c in sim.c.hass.bus.async_fire.call_args_list if c.args[0] == "cello_parking_result"]
    assert event.args[1]["status"] == "unverified" and event.args[1]["notification_source"] == "plan"
    await sim.boot()
    await sim.run(START + timedelta(seconds=30))
    sim.client.change.assert_awaited_once()


async def test_failed_durable_claim_never_starts(sim):
    await sim.schedule(reminder_minutes=0)
    sim.store.async_save.side_effect = OSError("disk unavailable")
    await sim.run(START)
    assert not sim.engine._started
    sim.client.change.assert_not_awaited()


@pytest.mark.parametrize("method", ["phone", "dashboard"])
async def test_veto_while_waiting_for_last_app_check(sim, method):
    p = await sim.schedule()
    await sim.run(START - LEAD)
    action = sim.send.await_args.args[2]["data"]["actions"][0]["action"]
    reached, resume = asyncio.Event(), asyncio.Event()

    async def wait():
        reached.set()
        await resume.wait()
        return []

    sim.client.app_active.side_effect = wait
    async with asyncio.timeout(3):
        run = asyncio.create_task(sim.run(START))
        await reached.wait()
        cancel = asyncio.create_task(
            sim.press(action) if method == "phone" else sim.engine.cancel(USER, {**p, "confirm": True})
        )
        await asyncio.sleep(0)
        resume.set()
        await asyncio.gather(cancel, run)
    sim.client.change.assert_not_awaited()
    assert not sim.saved


@pytest.mark.parametrize(
    ("day", "invalid", "clock"),
    [("2030-03-29", "02:15", "03:15"), ("2030-10-27", "01:45", "02:15")],
)
async def test_elapsed_reminder_interval_across_dst(sim, day, invalid, clock):
    sim.client.tariffs.return_value = [{**WEEK, "BeginAt": "00:00", "DaysOfWeek": 127}]
    with pytest.raises(ServiceValidationError):
        await sim.preview(date=day, time=invalid)
    p = await sim.schedule(date=day, time=clock, reminder_minutes=30)
    expected = datetime.fromisoformat(p["next_at"])
    reminder = sim.timer.call_args.args[-1]
    assert expected.timestamp() - reminder.timestamp() == 1800
    await sim.run(reminder.astimezone(ISRAEL))
    assert sim.timer.call_args.args[-1].timestamp() == expected.timestamp()
    sim.send.assert_awaited_once()
    sim.client.change.assert_not_awaited()


async def test_preview_response_isolated_from_authorized_days_and_prices(sim):
    p = await sim.preview(weekdays=[0, 4])
    p["weekdays"].append(1)
    p["rates"][0]["price"] = 100
    args = {"preview_id": p["preview_id"], "confirm": True}
    (first,) = (await sim.engine.save(USER, args))["plans"]
    assert first["weekdays"] == [0, 4]
    assert first["rates"][0]["price"] == 6
    with pytest.raises(ServiceValidationError):
        await sim.engine.save(USER, args)


async def test_cancel_replaces_the_delivered_reminder_and_never_stops(sim):
    sim.c.data = [SESSION]  # Authorization does not depend on direction or presence of a live session.
    p = await sim.schedule()
    await sim.run(START - LEAD)
    reminder = sim.send.await_args.args[2]["data"]
    assert reminder["actions"]
    await sim.engine.cancel(USER, {**p, "confirm": True})
    replacement = sim.send.await_args.args[2]["data"]
    assert reminder["tag"] == replacement["tag"] and "actions" not in replacement
    await sim.run(START)
    sim.client.change.assert_not_awaited()


async def test_confirmed_tomorrow_cannot_be_double_scheduled(sim):
    tomorrow = NOW.replace(hour=9) + timedelta(days=1)
    sim.c.auto.state = {
        "status": "scheduled",
        "owner": USER,
        "vehicle": CAR,
        "phone": "app",
        "tomorrow_at": tomorrow.isoformat(),
    }
    with pytest.raises(ServiceValidationError):
        await sim.preview(date=tomorrow.date().isoformat(), time="opening")
    with pytest.raises(ServiceValidationError):
        await sim.preview(weekdays=[5, 4])
    sim.client.change.assert_not_awaited()


@pytest.mark.parametrize("active,admin", [(False, True), (True, False)])
async def test_permission_removed_after_approval(sim, active, admin):
    await sim.schedule(reminder_minutes=0)
    sim.c.hass.auth.async_get_user.return_value = SimpleNamespace(is_active=active, is_admin=admin)
    await sim.run(START)
    sim.client.change.assert_not_awaited()
    assert not sim.saved


TARGET = {"vehicle": CAR, "city_id": 7, "zone_id": 5}
FRIDAY_OPENING = NOW.replace(hour=9) + timedelta(days=1)


async def test_availability_current_and_future_are_read_only(sim):
    sim.client.active.return_value = [SESSION]
    sim.c.city_id, sim.c.zone_id, sim.c.schedules = 7, 5, [{**WEEK, "HourPrice": 99}]
    current = await sim.engine.availability(USER, TARGET)
    sim.client.active.assert_awaited_once()
    sim.client.tariffs.assert_awaited_once_with(7, 5)
    assert current["as_of"] == NOW.isoformat()
    assert current["location"] == "עיר · מרכז"
    assert current["status"] == "open" and current["price"] == 6
    assert current["active"] and not current["covered"] and not current["scheduled_morning"]
    assert current["existing"] is None
    before = await sim.engine.availability(USER, {**TARGET, "date": "2030-02-08", "time": "06:45"})
    assert before["as_of"] == "2030-02-08T06:45:00+02:00"
    assert before["next_at"] == FRIDAY_OPENING.isoformat() and before["status"] == "before"
    assert before["active"]  # A hypothetical date does not project future parking sessions.
    assert not sim.engine._previews and not sim.writes and not sim.saved
    sim.store.async_save.assert_not_awaited()
    sim.c.async_refresh.assert_not_awaited()
    sim.client.change.assert_not_awaited()
    sim.send.assert_not_awaited()


@pytest.mark.parametrize(
    "override",
    [
        {"vehicle": "absent"},
        {"city_id": 3},
        {"zone_id": 9},
        {"zone_id": True},
        {"date": "2030-02-08"},
        {"time": "07:30"},
        {"date": "20300208", "time": "07:30"},
        {"date": "2030-02-08", "time": "07:30:00"},
        {"date": "2030-02-08", "time": "24:00"},
        {"date": "2030-02-08", "time": "opening"},
        {"date": "2030-03-29", "time": "02:30"},
        {"date": "2030-10-27", "time": "01:30"},
    ],
)
async def test_availability_requires_valid_target_and_strict_israeli_wall_time(sim, override):
    with pytest.raises(ServiceValidationError):
        await sim.engine.availability(USER, {**TARGET, **override})
    sim.client.tariffs.assert_not_awaited()
    sim.client.change.assert_not_awaited()


async def test_availability_rejects_missing_owner_no_preview_or_notifications(sim):
    with pytest.raises(ServiceValidationError):
        await sim.engine.availability(None, TARGET)
    assert not sim.engine._previews
    sim.send.assert_not_awaited()
    sim.client.change.assert_not_awaited()


async def test_availability_uses_projected_weekly_time_and_prioritizes_same_opening(sim):
    chosen = await sim.schedule(weekdays=[4, 5], time="14:15")
    assert chosen["next_at"] == START.isoformat()
    result = await sim.engine.availability(USER, TARGET)
    assert result["covered"] and not result["exact_match"]
    assert result["existing"] == chosen
    assert result["existing_at"] == (START + timedelta(days=1)).isoformat()
    preferred = await sim.schedule(time="opening", date="2030-02-08")
    result = await sim.engine.availability(USER, TARGET)
    assert result["covered"] and result["exact_match"]
    assert result["existing"] == preferred
    assert result["existing_at"] == result["next_at"] == FRIDAY_OPENING.isoformat()
    assert not result["scheduled_morning"]
    # A different account sees only the boolean needed to prevent duplicate starts.
    other = await sim.engine.availability("other", TARGET)
    assert other["covered"] and not other["exact_match"]
    assert other["existing"] is other["existing_at"] is None
    assert preferred["plan_id"] not in repr(other)
    # The next selected weekday may be earlier than the recurrence start.
    past = await sim.engine.availability(USER, {**TARGET, "date": "2030-02-01", "time": "08:00"})
    assert not past["covered"] and past["existing"] is None
    sim.client.change.assert_not_awaited()


@pytest.mark.parametrize(
    "status,owner,expected,owned",
    [
        ("offer", USER, False, False),
        ("scheduled", USER, True, True),
        ("scheduled", "other", True, False),
        ("monitoring", USER, False, False),
    ],
)
async def test_availability_only_approved_automatic_starts_count(sim, status, owner, expected, owned):
    sim.c.auto.state = {
        "status": status,
        "owner": owner,
        "vehicle": CAR,
        "phone": "app",
        "tomorrow_at": FRIDAY_OPENING.isoformat(),
        "city": 7,
        "zone": 5,
    }
    result = await sim.engine.availability(USER, TARGET)
    assert result["covered"] == expected and result["scheduled_morning"] == owned
    assert result["existing"] is None and result["exact_match"] == owned
    assert result["existing_at"] == (FRIDAY_OPENING.isoformat() if owned else None)
    sim.c.auto.state["vehicle"] = "other"
    assert not (await sim.engine.availability(USER, TARGET))["covered"]
    sim.client.change.assert_not_awaited()


async def test_availability_after_hours_reports_holiday_deferral_and_hides_unrelated_plan(sim):
    await sim.schedule(time="opening", date="2030-02-08")
    sim.c.auto._calendar.return_value = {FRIDAY_OPENING.date()}
    result = await sim.engine.availability(USER, {**TARGET, "date": "2030-02-07", "time": "19:00"})
    assert result["status"] == "after"
    assert result["next_at"] == (NOW.replace(hour=8) + timedelta(days=3)).isoformat()
    assert result["existing"] is None and not result["covered"]
    sim.client.change.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ["active", "tariffs"])
async def test_availability_does_not_fall_back_to_stale_data_after_error(sim, endpoint):
    sim.c.city_id, sim.c.zone_id, sim.c.schedules = 7, 5, [WEEK, FRIDAY]
    getattr(sim.client, endpoint).side_effect = CelloError("offline")
    with pytest.raises(ServiceValidationError):
        await sim.engine.availability(USER, TARGET)
    assert not sim.engine._previews and not sim.writes
    sim.client.change.assert_not_awaited()
    sim.c.async_refresh.assert_not_awaited()


async def test_availability_different_zone_on_same_day_hides_duplicate_shortcut(sim):
    p = await sim.schedule(date="2030-02-08", time="10:15")
    sim.c.locations[7][1][6] = "החוף"
    sim.client.tariffs.return_value = [{**row, "ZoneID": 6} for row in (WEEK, FRIDAY)]
    info = await sim.engine.availability(USER, {**TARGET, "zone_id": 6})
    assert info["location"] == "עיר · החוף"
    assert info["covered"] and not info["exact_match"]
    assert info["existing"] == p and info["existing_at"] == p["next_at"]
    assert info["next_at"] == FRIDAY_OPENING.isoformat()
    sim.client.tariffs.assert_awaited_with(7, 6)
    assert sim.c.city_id is None and sim.c.zone_id is None
    sim.client.change.assert_not_awaited()


async def test_availability_without_an_opening_returns_unknown_and_does_not_claim_coverage(sim):
    await sim.schedule(date="2030-02-08", time="opening")
    sim.client.tariffs.return_value = []
    info = await sim.engine.availability(USER, TARGET)
    assert info["status"] == "unknown" and info["next_at"] is None
    assert not info["covered"] and info["existing"] is None
    sim.client.change.assert_not_awaited()


async def test_limits_prevent_due_plan_and_notify_owner_of_reason(sim):
    await sim.schedule()
    await sim.run(START - LEAD)
    sim.c.preferences.enforce = AsyncMock(side_effect=CelloError("מגבלה יומית"))
    await sim.run(START)
    assert not sim.writes and not sim.saved
    assert "מגבלה יומית" in sim.send.await_args.args[2]["message"]
    assert sim.c.journal._rows[0][1] == "plan_blocked"
    await sim.run(START + LEAD)
    assert not sim.writes
