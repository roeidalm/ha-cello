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
  URL,
  Blob,
  atob,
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

test("history filters use Sunday and monthly Israel boundaries, escape locations and summarize settled charges", async () => {
  const card = dashboard();
  let calls = 0;
  const total = { count: 1, seconds: 3600, amount: 7.5 };
  card.read = async (service, data) => {
    assert.equal(service, "history_report");
    assert.equal(data.vehicle, place.vehicle);
    assert.equal(data.end, "2030-02-07");
    assert.equal(data.start, ["2030-02-01", "2030-02-03", "2030-01-01"][calls++]);
    return {
      total,
      days: [{ ...total, date: "2030-02-07" }],
      week: { amount: 19 },
      month: { amount: 123 },
      rows: [{ ...total, start: "2030-02-07T16:00:00+02:00", end: today, location: "בדיקת <אזור>" }],
    };
  };
  await card.action("reportMonth");
  assert.match(card.html, /השבוע.*19\.00.*החודש.*123\.00/s);
  assert.match(card.html, /7\.50 ₪.*1:00.*חיובים לפי יום.*בדיקת &lt;אזור&gt;.*16:00–17:00/s);
  assert.doesNotMatch(card.html, /data-do="pay/);
  await card.action("reportWeek");
  await card.action("reportFilter");
  assert.match(card.html, /name="reportFrom".*2030-02-03/);
  let from = "2029-10-01";
  card.sheet = { querySelector: (name) => ({ value: name.includes("From") ? from : "2030-02-07" }) };
  await assert.rejects(card.action("reportApply"), /93/);
  from = "2030-02-08";
  await assert.rejects(card.action("reportApply"), /תאריכים/);
  from = "2030-01-01";
  total.amount = null;
  await card.action("reportApply");
  assert.match(card.html, /חסר מידע/);
  assert.doesNotMatch(card.html, /class="bars"/);
  assert.equal(calls, 3);
});

test("a journal refresh reports loss of service even if the parking entity is offline", async () => {
  const card = dashboard();
  card.ha.states["binary_sensor.cello_parking_active"] = { state: "unavailable" };
  card.read = async (service) => {
    assert.equal(service, "get_journal");
    return {
      status: "offline",
      since: today,
      alerts: false,
      entries: [{ at: today, label: "<בדיקה>", status: "error" }],
    };
  };
  await card.action("journal");
  assert.match(card.html, /אין חיבור ל־Cello.*אין טלפון מקושר.*&lt;בדיקה&gt;/s);
  assert.doesNotMatch(card.html, /data-do="(pay|start|stop|extend)/);
});

test("limits require a separate review and are scoped to the selected car", async () => {
  const card = dashboard();
  const settings = { daily: 15, monthly: 0 };
  let updates = 0;
  card.read = async (service, data) => {
    assert.equal(data.vehicle, place.vehicle);
    if (service === "preferences") return settings;
    assert.equal(service, "set_limits");
    assert.equal(data.confirm, true);
    assert.equal(data.daily, 0);
    assert.equal(data.monthly, 123.45);
    updates++;
    return data;
  };
  await card.action("limits");
  assert.match(card.html, /reviewLimits/);
  assert.doesNotMatch(card.html, /saveLimits/);
  let monthly = "";
  card.sheet = { querySelector: (name) => ({ value: name.includes("daily") ? "0" : monthly }) };
  for (monthly of ["", "-4", "1e3", "100000", "2.998"])
    await assert.rejects(card.action("reviewLimits"), /סכום/);
  monthly = "123,45";
  await card.action("reviewLimits");
  assert.match(card.html, /ללא מגבלה.*123\.45.*saveLimits/s);
  card.ha.states["select.cello_vehicle"].state = "other";
  await assert.rejects(card.action("saveLimits"), /בחירת הרכב השתנתה/);
  assert.equal(updates, 0);
  card.ha.states["select.cello_vehicle"].state = place.vehicle;
  settings.daily = 2;
  await assert.rejects(card.action("saveLimits"), /המגבלות השתנו/);
  assert.equal(updates, 0);
  settings.daily = 15;
  card.dialog.close = () => {};
  card.notice = () => {};
  await card.action("saveLimits");
  await assert.rejects(card.action("saveLimits"), /בחירת הרכב השתנתה/);
  assert.equal(updates, 1);
});

test("favorite selection only fills a draft, and a removed zone never becomes another singleton", async () => {
  const card = dashboard();
  card.draft.kind = "rates";
  const sample = { ...place, city: "עיר", zone: "מרכז" };
  const calls = [];
  let zone = place.zone_id;
  card.cities = [{ city_id: place.city_id, name: sample.city }];
  card.drawForm = () => {
    card.html = card.favoriteBar();
  };
  card.read = async (service, data) => {
    calls.push(service);
    if (service === "get_locations") return { zones: [{ zone_id: zone }] };
    if (service === "get_tariffs") return { schedules: [] };
    assert.deepEqual({ ...data }, place);
    return { favorites: service === "remove_favorite" ? [] : [sample] };
  };
  await card.action("favorite");
  assert.match(card.html, /עיר · מרכז.*forgetFavorite/);
  await card.change({ name: "favorite", value: "0" });
  await card.action("forgetFavorite", "0");
  assert.match(card.html, /הסרה מהמועדפים.*removeFavorite/s);
  assert.equal(calls.length, 3);
  await card.action("removeFavorite");
  assert.deepEqual(calls, ["save_favorite", "get_locations", "get_tariffs", "remove_favorite"]);
  zone = 18;
  card.favorites = [sample];
  await assert.rejects(card.change({ name: "favorite", value: "0" }), /האזור השמור השתנה/);
  assert.equal(card.hasPlace(), false);
});

test("account history keeps unavailable data distinct from empty data and validates month filters", async () => {
  const card = dashboard();
  let calls = 0;
  card.read = async (service, data) => {
    assert.equal(service, "account_report");
    assert.equal(data.vehicle, place.vehicle);
    assert.equal(data.month, calls++ ? "2029-04" : "2030-02");
    return {
      lots: [],
      active_lots: null,
      tolls: [{ location: "<כביש>", start: today, amount: 8 }],
      invoices: null,
      toll_registered: true,
      roads: [{ name: "<מסלול>", status: "מוכר" }],
      pdf: false,
    };
  };
  await card.action("account");
  assert.match(card.html, /המידע אינו זמין.*לא נמצאו חיובים/s);
  await card.action("accountTab", "tolls");
  assert.match(card.html, /מופיע.*&lt;מסלול&gt;.*&lt;כביש&gt;.*8\.00/s);
  await card.action("accountTab", "docs");
  assert.match(card.html, /לכל החשבון.*אינה זמינה/s);
  assert.doesNotMatch(card.html, /data-do="getReport"/);
  await assert.rejects(card.action("getReport"), /אינו זמין/);
  let month = "2030-03";
  card.sheet = { querySelector: () => ({ value: month }) };
  await assert.rejects(card.action("accountMonth"), /בחרו חודש/);
  month = "2029-04";
  await card.action("accountMonth");
  assert.equal(calls, 2);
});

test("document downloads only expose local blob URLs for explicit, available PDF selections", async () => {
  const card = dashboard();
  card.isConnected = true;
  card.account = {
    tab: "docs",
    month: "2029-01",
    result: {
      pdf: true,
      invoices: [
        { index: 5, available: true },
        { index: 6, available: false },
      ],
    },
  };
  let calls = 0;
  card.read = async (service, data) => {
    assert.equal(service, "download_document");
    assert.equal(data.month, "2029-01");
    assert.equal(data.kind, calls ? "report" : "invoice");
    assert.equal(data.index, calls ? undefined : 5);
    calls++;
    return { pdf: calls === 1 ? btoa("%PDF-1.3") : btoa("<script>") };
  };
  await assert.rejects(card.action("getInvoice", "6"), /אינו זמין/);
  await card.action("getInvoice", "5");
  assert.match(card.html, /download="cello-invoice.pdf" href="blob:/);
  assert.doesNotMatch(card.html, /JVBERi/);
  await card.action("accountBack");
  assert.equal(card.pdfUrl, null);
  await assert.rejects(card.action("getReport"), /PDF תקין/);
  assert.equal(calls, 2);
});

test("lot search sends only the explicit query and escapes all returned labels", async () => {
  const card = dashboard();
  let query = "ר";
  card.sheet = { querySelector: () => ({ value: query }) };
  card.read = async (service, data) => {
    assert.equal(service, "search_lots");
    assert.deepEqual({ ...data }, { query: "מרכז" });
    return { lots: [{ name: "<מרכז>", address: "רחוב", status: "<פעיל>", subscriptions: true }], total: 27 };
  };
  await card.action("lotSearch");
  await assert.rejects(card.action("lotSubmit"), /2 עד 64/);
  query = "  מרכז  ";
  await card.action("lotSubmit");
  assert.match(card.html, /1 מתוך 27.*&lt;מרכז&gt;.*מנויים.*&lt;פעיל&gt;/s);
  assert.doesNotMatch(card.html, /data-do="(pay|start|stop|extend)/);
});
