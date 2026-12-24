// Exercise the packaged card with a fixed Israeli clock and only mocked HA responses.
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");
const { readFileSync } = require("node:fs");

const today = "2030-02-07T17:00:00+02:00";
const next = "2030-02-08T08:00:00+02:00";
const place = { vehicle: "demo001", city_id: 4, zone_id: 2 };
const plan = { ...place, next_at: next, weekdays: [], plan_id: "sample", time: "opening" };
const night = { status: "after", closes_at: "2030-02-07T19:00:00+02:00", next_at: next, next_price: 6 };
let Card;
runInNewContext(readFileSync(require.resolve("../custom_components/cello/cello-card.js"), "utf8"), {
  HTMLElement: class {},
  customElements: {
    get() {},
    define(name, type) {
      Card = type;
    },
  },
  Date: class extends Date {
    static now() {
      return Date.parse(today);
    }
  },
});

function dashboard(plans = []) {
  const card = Object.create(Card.prototype);
  card.plansReady = true;
  card.plans = plans;
  card.ha = {
    states: {
      "select.cello_vehicle": { state: place.vehicle },
      "sensor.cello_auto_status": {
        state: "monitoring",
        attributes: { vehicle_suffix: "001", tomorrow_at: next },
      },
    },
  };
  card.dialog = { open: true };
  card.draft = { ...place, kind: "start" };
  card.show = (...parts) => {
    card.html = parts.join(" ");
  };
  card.preview = false; // Lovelace supplies this property even on a live dashboard.
  card.read = async (service) => {
    assert.equal(service, "parking_availability");
    return night;
  };
  card.service = () => assert.fail("Unexpected mutation");
  return card;
}

test("only an uncovered morning offers scheduling, never while loading", () => {
  const card = dashboard([plan]);
  assert.match(card.nextControl(true, false), /data-do="edit".*08:00/);
  assert.match(card.nextControl(true, true), /data-do="extend"/);
  card.plans = [];
  assert.match(card.nextControl(true, false), /data-do="tomorrow"/);
  card.plansReady = false;
  assert.equal(card.nextControl(true, false), "");
  card.plansReady = true;
  card.ha.states["sensor.cello_auto_status"].state = "scheduled";
  assert.doesNotMatch(card.nextControl(true, false), /data-do="tomorrow"/);
});

test("weekly plan includes tomorrow despite a start today, scoped to the selected vehicle", () => {
  const series = { ...plan, next_at: today, weekdays: [4, 5], rates: [{ weekday: 5, opens: "09:00" }] };
  const card = dashboard([{ ...plan, vehicle: "other" }, series]);
  assert.match(card.nextControl(true, false), /data-do="edit".*09:00/);
  card.plans.pop();
  assert.match(card.nextControl(true, false), /data-do="tomorrow"/);
});

test("off-hours start asks first, then directs to an existing plan if one is found", async () => {
  const card = dashboard();
  await card.checkLocation();
  assert.match(card.html, /19:00.*08:00/s);
  assert.match(card.html, /data-do="nextOpening"/);
  assert.doesNotMatch(card.html, /data-do="(save|payStart)"/);
  card.read = async () => ({ ...night, covered: true, existing: plan, existing_at: next, exact_match: true });
  await card.action("checkStart");
  assert.match(card.html, /data-do="existing"/);
  assert.doesNotMatch(card.html, /data-do="(save|payStart|nextOpening)"/);
});

test("closing during approval or unknown hours cannot start parking", async () => {
  const card = dashboard();
  card.startData = { ...place, expected_close: night.closes_at };
  await card.action("payStart");
  assert.match(card.html, /data-do="nextOpening"/);
  card.read = async () => ({ status: "unknown" });
  await card.checkLocation();
  assert.doesNotMatch(card.html, /אין צורך|data-do="(nextOpening|payStart)"/);
});

test("location check separates a verified permit from missing street location", async () => {
  const card = dashboard();
  card.ha.states["switch.cello_parking_detection"] = { state: "on" };
  for (const registered of [null, { city: "עיר", zone: "מרכז <בדיקה>" }]) {
    card.read = async (service) => {
      assert.equal(service, "check_location");
      return { status: "unavailable", reason: "אין מיקום <עדכני>", registered };
    };
    await card.action("detectLocation");
    assert.match(card.html, /אין מיקום &lt;עדכני&gt;/);
    if (registered) {
      assert.match(card.html, /האזור הרשום ב־Cello.*עיר · מרכז &lt;בדיקה&gt;/s);
      assert.match(card.html, /אומת מול שני מקורות ב־Cello. אין בכך אימות של המיקום ברחוב/);
    } else assert.doesNotMatch(card.html, /האזור הרשום|אומת מול/);
    assert.deepEqual(card.html.match(/data-do="[^"]+"/g), ['data-do="close"']);
  }
});

test("simulation never selects a candidate or changes parking and labels both demo prompts", async () => {
  const card = dashboard();
  card.ha.states["switch.cello_parking_detection"] = { state: "on" };
  card.read = async (service) => {
    assert.equal(service, "check_location");
    return {
      status: "ambiguous",
      active_candidate: true,
      candidates: [
        { city: "עיר", zone: "מרכז" },
        { city: "עיר", zone: "צפון" },
      ],
    };
  };
  await card.action("detectLocation");
  assert.match(card.html, /אזור החניה הפעילה נמצא בין האפשרויות.*מרכז.*צפון/s);
  assert.deepEqual(card.html.match(/data-do="[^"]+"/g), ['data-do="close"']);
  card.dialog.close = () => {};
  card.notice = (message) => assert.match(message, /החניה לא השתנתה/);
  for (const [key, kind, label] of [
    ["detectArrival", "arrival", "הגעה"],
    ["detectDeparture", "departure", "יציאה"],
  ]) {
    card.read = async (service, data) => {
      assert.equal(service, "test_detection");
      assert.equal(data.kind, kind);
      return { sent: true };
    };
    await card.action(key);
    card.ha.states["sensor.cello_detection_status"] = { state: "demo_" + kind };
    assert.match(card.detectionPanel(), new RegExp("ממתין לתשובה להתראת בדיקה על " + label));
  }
});

test("detector consent expires on selection change and disabled checks do not read location", async () => {
  const card = dashboard();
  card.ha.states["switch.cello_parking_detection"] = { state: "off" };
  card.read = () => assert.fail("Unexpected location or notification request");
  await card.action("detectSwitch");
  assert.match(card.html, /demo001.*יישלח ל־Cello.*משוב בלבד/s);
  card.ha.states["select.cello_vehicle"].state = "demo002";
  await assert.rejects(card.action("detectOn"), /הבחירה השתנתה/);
  await assert.rejects(card.action("detectLocation"), /ההדמיה/);
  await assert.rejects(card.action("detectDeparture"), /ההדמיה/);
});
