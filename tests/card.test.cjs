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
