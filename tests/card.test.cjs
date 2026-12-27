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

function zoneDashboard() {
  const card = dashboard();
  const candidates = [
    { city_id: 4, zone_id: 1, city: "עיר", zone: "01 · דרום" },
    { city_id: 4, zone_id: 2, city: "עיר", zone: "02 · צפון <בדיקה>" },
  ];
  card.ha.states["switch.cello_parking_detection"] = { state: "on" };
  card.ha.states["select.cello_vehicle"].attributes = { options: [place.vehicle, "other"] };
  card.ha.states["sensor.cello_active_location"] = { attributes: { city_id: 4, zone_id: 1 } };
  card.geo = { candidates, location_token: "private", status: "ambiguous" };
  card.calls = [];
  card.read = async (service, data) => {
    card.calls.push([service, { ...data }]);
    if (service === "check_location") return card.geo;
    if (service === "remember_zone") {
      if (card.expired) throw Error("expired");
      card.geo.suggestion = candidates.find((z) => z.zone_id === data.zone_id);
      return { saved: true };
    }
    if (service === "get_locations")
      return {
        cities: [{ city_id: 4, name: "עיר" }],
        zones: candidates.map((z) => ({ zone_id: z.zone_id, name: z.zone })),
      };
    if (service === "get_tariffs") return { schedules: [] };
    if (service === "preferences") return { favorites: [candidates[0]] };
    if (service === "parking_availability") return { status: "open" };
    assert.fail("Unexpected service " + service);
  };
  return card;
}

test("location check saves only the tapped zone and lists it first on return without changing the permit", async () => {
  const card = zoneDashboard();
  card.dialog.close = () => {};
  card.notice = (text) => assert.match(text, /החניה לא השתנתה/);
  const draft = { ...card.draft };
  await card.action("detectLocation");
  assert.equal(card.html.match(/data-do="rememberZone"/g).length, 2);
  assert.doesNotMatch(card.html, /private|payStart|checkStart/);
  await card.action("rememberZone", "1");
  assert.deepEqual(card.calls, [
    ["check_location", {}],
    ["remember_zone", { location_token: "private", city_id: 4, zone_id: 2 }],
  ]);
  await card.action("detectLocation");
  assert.match(card.html, /צפון &lt;בדיקה&gt;.*הבחירה הקודמת.*דרום.*rememberZone" data-id="0"/s);
  assert.deepEqual(card.draft, draft);
  card.ha.states["switch.cello_parking_detection"].state = "off";
  await assert.rejects(card.action("rememberZone", "0"), /מחדש/);
  assert.equal(card.calls.length, 3);
});

test("manual start choices and favorites are remembered, suggestions are never applied or paid automatically", async () => {
  const card = zoneDashboard();
  await card.action("start");
  const calls = (name) => card.calls.filter(([key]) => key === name).map(([, data]) => data);
  assert.deepEqual(calls("check_location"), [{ vehicle: place.vehicle, passive: true }]);
  assert.deepEqual(calls("remember_zone"), []);
  await card.change({ name: "zone_id", value: "2" });
  assert.deepEqual(calls("remember_zone"), [{ location_token: "private", city_id: 4, zone_id: 2 }]);
  await card.action("start");
  assert.equal(card.draft.zone_id, 1);
  assert.match(card.html, /הבחירה הקודמת.*צפון &lt;בדיקה&gt;.*השלט.*data-do="useZone"/s);
  assert.doesNotMatch(card.html, /private|payStart/);
  await card.action("useZone");
  assert.equal(card.draft.zone_id, 2);
  assert.match(card.html, /האזור ששמרת כאן/);
  assert.equal(calls("remember_zone").length, 1);
  await card.change({ name: "favorite", value: "0" });
  assert.deepEqual(calls("remember_zone")[1], { location_token: "private", city_id: 4, zone_id: 1 });
  assert.ok(card.calls.every(([key]) => !/parking$|save_plan|pay/.test(key)));
});

test("missing, moved or expired fixes cannot overwrite a draft or block manual parking", async () => {
  const card = zoneDashboard();
  card.geo.suggestion = card.geo.candidates[1];
  await card.action("start");
  card.geo = { candidates: [card.geo.candidates[0]], status: "matched", suggestion: card.geo.suggestion };
  await assert.rejects(card.action("useZone"), /השתנתה/);
  assert.equal(card.draft.zone_id, 1);
  assert.doesNotMatch(card.html, /useZone|הבחירה הקודמת/);
  await card.change({ name: "zone_id", value: "2" });
  assert.equal(
    card.calls.some(([k]) => k === "remember_zone"),
    false,
  );
  card.geo = { ...card.geo, location_token: "old" };
  card.expired = true;
  await card.action("start");
  await card.change({ name: "zone_id", value: "2" });
  assert.equal(
    card.calls.some(([k]) => k === "remember_zone"),
    false,
  );
  await card.change({ name: "zone_id", value: "1" });
  assert.match(card.html, /השמירה למיקום הזה לא הצליחה.*checkStart/s);
  assert.equal(card.draft.zone_id, "1");
  assert.equal(card.calls.filter(([k]) => k === "remember_zone").length, 1);
});

test("location hints cannot carry across vehicles, schedules or disabled detection", async () => {
  const card = zoneDashboard();
  card.geo.suggestion = card.geo.candidates[1];
  await card.action("start");
  assert.match(card.html, /useZone/);
  card.geo = { status: "unavailable" };
  await card.change({ name: "vehicle", value: "other" });
  assert.doesNotMatch(card.html, /useZone|הבחירה הקודמת/);
  await card.change({ name: "zone_id", value: "2" });
  card.sheet = { querySelector: () => ({}) };
  await card.action("schedule");
  await card.change({ name: "zone_id", value: "1" });
  card.ha.states["switch.cello_parking_detection"].state = "off";
  await card.action("start");
  assert.deepEqual(
    card.calls.filter(([k]) => k === "check_location" || k === "remember_zone"),
    [
      ["check_location", { vehicle: place.vehicle, passive: true }],
      ["check_location", { vehicle: "other", passive: true }],
    ],
  );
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

function checkoutDashboard(section = "payment") {
  const card = dashboard();
  const vehicle = place.vehicle;
  card.ha.user = { id: "driver" };
  card.account = {
    tab: section === "tolls" ? "tolls" : "lots",
    month: "2029-12",
    vehicle,
    owner: card.ha.user.id,
    result: { lots: [], active_lots: [], tolls: [] },
  };
  card.offer = {
    title: "מקום <בדיקה>",
    label: section === "payment" ? "תשלום בחניון" : "אישור המנוי",
    amount: section === "payment" ? 12.3 : null,
    recurring: section === "payment" ? "" : "לפי שימוש",
    terms: 'אישור <אישי> "בלבד"',
    terms_url: "https://www.cellopark.co.il/terms?type=lot&lang=he",
  };
  card.calls = [];
  card.read = async (service, data) => {
    card.calls.push([service, { ...data }]);
    switch (service) {
      case "checkout_options":
        return { items: card.items || [{
          title: "<חניון>",
          detail: "<רחוב>",
          offers: [{ ...card.offer, option_id: "private-option" }],
        }] };
      case "account_report":
        return { lots: [], active_lots: [], tolls: [] };
      case "request_checkout":
        return { ...card.offer, vehicle, section, expires_in: 90, checkout_id: "private-preview", ...card.override };
      case "cancel_checkout":
        return { cancelled: true };
      case "confirm_checkout":
        if (card.fail) throw Error("private-error");
        return { verified: true, message: "<תוצאה>", ...card.outcome };
      default:
        assert.fail("Unexpected service " + service);
    }
  };
  card.accept = { name: "acceptCheckout", checked: false };
  card.renew = { name: "acceptRenewal", checked: false };
  card.pay = { dataset: { ready: "true" }, disabled: true };
  card.sheet = {
    querySelector: (selector) =>
      selector === "[name=acceptCheckout]" ? card.accept :
      selector === "[name=acceptRenewal]" ? card.renew :
      selector === "[name=checkoutQuery]" ? { value: card.query } : card.pay,
  };
  card.dialog.close = () => { card.dialog.open = false; };
  card.drawAccount();
  return card;
}

test("payment is bound to the current vehicle, visible exact price and reviewed terms, not the history month", async () => {
  const card = checkoutDashboard();
  assert.match(card.html, /data-id="payment".*תשלום בחניון.*data-id="subscriptions".*מנויי חניונים.*חודש חיוב/s);
  await card.action("checkoutOptions", "payment");
  assert.match(card.html, /&lt;חניון&gt;.*&lt;רחוב&gt;.*data-do="reviewCheckout".*12\.30 ₪/s);
  assert.doesNotMatch(card.html, /private-|payCheckout|<רחוב>/);
  await assert.rejects(card.action("payCheckout"));
  await assert.rejects(card.action("reviewCheckout", "1"));
  await card.action("reviewCheckout", "0");
  assert.match(card.html, /demo001.*מקום &lt;בדיקה&gt;.*12\.30 ₪.*&lt;אישי&gt;.*&amp;lang=he.*noopener noreferrer/s);
  assert.match(card.html, /acceptCheckout.*cancelCheckout.*payCheckout.*disabled.*תשלום בחניון.*12\.30 ₪/s);
  assert.doesNotMatch(card.html, /private-|<אישי>/);
  await assert.rejects(card.action("payCheckout"), /יש לאשר/);
  assert.deepEqual(card.calls, [
    ["checkout_options", { vehicle: place.vehicle, section: "payment" }],
    ["request_checkout", { vehicle: place.vehicle, option_id: "private-option" }],
  ]);
  card.accept.checked = true;
  card.pay.dataset.ready = "";
  await card.change(card.accept);
  assert.equal(card.pay.disabled, true);
  card.pay.dataset.ready = "true";
  await card.change(card.accept);
  assert.equal(card.pay.disabled, false);
  await card.action("payCheckout");
  assert.deepEqual(card.calls.at(-1), ["confirm_checkout", {
    vehicle: place.vehicle, checkout_id: "private-preview", accept_terms: true, confirm: true,
  }]);
  assert.match(card.html, /אומתה מול Cello.*12\.30 ₪.*&lt;תוצאה&gt;.*refreshAccount/s);
  assert.doesNotMatch(card.html, /payCheckout|private-|<תוצאה>/);
  await assert.rejects(card.action("payCheckout"));
  assert.equal(card.calls.length, 3);
  await card.action("refreshAccount");
  assert.deepEqual(card.calls.at(-1), ["account_report", { vehicle: place.vehicle, month: "2029-12" }]);
});

test("subscription lookup, optional variable costs and cancellation never commit a change", async () => {
  for (const section of ["subscriptions", "tolls"]) {
    const card = checkoutDashboard(section);
    await card.action("checkoutOptions", section);
    assert.equal(card.calls[0][1].section, section);
    if (section === "subscriptions") {
      assert.match(card.html, /name="checkoutQuery"/);
      card.query = "x";
      await assert.rejects(card.action("searchCheckout"), /2 עד 64/);
      card.query = "   מרכז  ";
      await card.action("searchCheckout");
      assert.deepEqual(card.calls.at(-1), ["checkout_options", { vehicle: place.vehicle, section, query: "מרכז" }]);
    } else {
      assert.doesNotMatch(card.html, /checkoutQuery/);
      await assert.rejects(card.action("searchCheckout"));
    }
    await card.action("reviewCheckout", "0");
    assert.match(card.html, /לא נמסר סכום קבוע.*לפי שימוש/s);
    assert.doesNotMatch(card.html, /0\.00 ₪|חינם|ללא חיוב/);
    await card.action(section === "tolls" ? "close" : "cancelCheckout");
    assert.deepEqual(card.calls.at(-1), ["cancel_checkout", { vehicle: place.vehicle, checkout_id: "private-preview" }]);
    await assert.rejects(card.action("payCheckout"));
    assert.ok(!card.calls.some(([service]) => service === "confirm_checkout"));
  }
});

test("plate-based parking search discloses the variable exit charge before any approval", async () => {
  const card = checkoutDashboard();
  Object.assign(card.offer, {
    label: "אישור תשלום בחניון",
    amount: null,
    recurring: "חיוב חד־פעמי לפי תעריף החניון ביציאה",
    terms: "ייתכן חיוב בעמלה לפי מסלול החשבון.",
    terms_url: "https://www.cello-app.com/parks/",
  });
  card.items = [];
  await card.action("checkoutOptions", "payment");
  assert.match(card.html, /מספר הרכב.*checkoutQuery.*אין כרגע חניה/s);
  assert.doesNotMatch(card.html, /reviewCheckout|payCheckout/);
  card.query = "   אזור לדוגמה  ";
  card.items = null;
  await card.action("searchCheckout");
  assert.deepEqual(card.calls.at(-1), ["checkout_options", {
    vehicle: place.vehicle, section: "payment", query: "אזור לדוגמה",
  }]);
  assert.match(card.html, /reviewCheckout.*חיוב חד־פעמי/s);
  await card.action("reviewCheckout", "0");
  assert.match(card.html, /ייקבע ביציאה מהחניון.*תעריף החניון.*בעמלה.*www\.cello-app\.com\/parks\/.*payCheckout/s);
  assert.doesNotMatch(card.html, /0\.00 ₪|חינם|ללא חיוב/);
  assert.equal(card.calls.length, 3);
});

async function ticketDashboard(type = "qr") {
  const card = checkoutDashboard("payment");
  const previous = card.sheet.querySelector;
  card.photo = { name: "ticketPhoto", value: "local", files: [{ name: "capture.jpg" }] };
  card.camera = { name: "ticketCamera", value: "local", files: [{ name: "camera.jpg" }] };
  card.code = { name: "ticketCode", value: "" };
  const fields = {
    "[name=ticketPhoto]": card.photo,
    "[name=ticketCamera]": card.camera,
    "[name=ticketCode]": card.code,
    ".ticket-status": {},
  };
  card.sheet.querySelector = (key) => fields[key] || previous(key);
  card.offer = {
    ...card.offer,
    ticket_type: type,
    title: "חניון לדוגמה",
    amount: null,
    recurring: "לפי התעריף ביציאה",
  };
  card.items = [
    { title: "חניון שאינו נתמך", detail: "אין אפשרות תשלום", offers: [] },
    { title: card.offer.title, detail: "כרטיס כניסה", offers: [{ ...card.offer, option_id: "private-lot" }] },
  ];
  card.requests = [];
  card.ha.callWS = async (msg) => {
    card.requests.push({ ...msg });
    return {
      ...card.offer,
      vehicle: place.vehicle,
      section: "payment",
      expires_in: 90,
      checkout_id: "private-ticket",
      ticket_suffix: msg.code.slice(msg.code.length >= 8 ? -4 : -2),
      ...card.override,
    };
  };
  await card.checkoutOptions("payment", "מרכז");
  return card;
}

test("scan and gallery send only a decoded ticket for the chosen lot over a dedicated websocket", async () => {
  for (const [type, source, code] of [
    ["barcode", "camera", "00003219"],
    ["qr", "photo", "https://example.invalid/never-open?ticket=abc%203<&>"],
  ]) {
    const card = await ticketDashboard(type);
    assert.equal(card.html.match(/data-do="reviewCheckout"/g).length, 1);
    assert.match(card.html, /חניון לדוגמה.*סריקת/s);
    assert.doesNotMatch(card.html, /private-lot/);
    await card.action("reviewCheckout", "0");
    assert.match(card.html, /capture="environment".*ticketPhoto.*ticketCode/s);
    assert.doesNotMatch(card.html, /payCheckout/);
    const input = card[source];
    card.decodeTicketImage = async (file, kind) => {
      assert.equal(file, input.files[0]);
      assert.equal(kind, type);
      return code;
    };
    await card.change(input);
    assert.equal(input.value, "");
    assert.equal(card.calls.length, 1);
    assert.deepEqual(card.requests, [{
      type: "cello/review_ticket", vehicle: place.vehicle, option_id: "private-lot", code,
    }]);
    assert.match(card.html, /••••.*payCheckout/s);
    assert.ok(!card.html.includes(code));
    assert.doesNotMatch(card.html, /example.invalid|private-|capture.jpg|camera.jpg/);
    if (type === "qr") assert.match(card.html, /••••3&lt;&amp;&gt;/);
    await assert.rejects(card.action("payCheckout"), /לאשר/);
    card.accept.checked = true;
    await card.action("payCheckout");
    assert.deepEqual(card.calls[1], ["confirm_checkout", {
      vehicle: place.vehicle, checkout_id: "private-ticket", accept_terms: true, confirm: true,
    }]);
    await assert.rejects(card.action("payCheckout"));
    assert.ok(!JSON.stringify(card.calls).includes(code));
  }
});

test("manual input preserves leading zeroes and hides even short codes while refusing unsafe text", async () => {
  const card = await ticketDashboard("barcode");
  await card.action("reviewCheckout", "0");
  for (const code of ["", "123", "1234 ", "123\n4", "12ב34", "1".repeat(513)]) {
    card.code.value = code;
    await assert.rejects(card.action("enterTicket"));
    assert.equal(card.code.value, "");
  }
  assert.equal(card.requests.length, 0);
  card.code.value = "0021";
  await card.action("enterTicket");
  assert.equal(card.requests[0].code, "0021");
  assert.equal(card.code.value, "");
  assert.match(card.html, /••••21/);
  assert.doesNotMatch(card.html, /0021/);
  await card.action("cancelCheckout");
  assert.equal(card.calls.at(-1)[0], "cancel_checkout");
  await assert.rejects(card.action("enterTicket"));
  assert.equal(card.requests.length, 1);
});

test("unreadable scans, changed vehicle and stale or mismatched ticket responses fail safely", async () => {
  const card = await ticketDashboard();
  await card.action("reviewCheckout", "0");
  card.decodeTicketImage = async () => { throw Error("private-code"); };
  await assert.rejects(card.change(card.photo), /לא ניתן לקרוא/);
  card.decodeTicketImage = async () => {
    card.ha.states["select.cello_vehicle"].state = "other";
    return "private-code";
  };
  await assert.rejects(card.change(card.camera), /השתנו/);
  assert.equal(card.requests.length, 0);
  for (const override of [{ ticket_suffix: "xxxx" }, { ticket_type: "barcode" }, { ticket_type: null }, { title: "אחר" }]) {
    const other = await ticketDashboard();
    await other.action("reviewCheckout", "0");
    other.override = override;
    other.code.value = "private-code";
    await assert.rejects(other.action("enterTicket"), /השתנו/);
    await assert.rejects(other.action("payCheckout"));
    assert.doesNotMatch(other.html, /payCheckout|private-code/);
    assert.deepEqual(other.calls.map(([service]) => service), ["checkout_options", "cancel_checkout"]);
  }
  const offline = await ticketDashboard();
  await offline.action("reviewCheckout", "0");
  offline.code.value = "private-code";
  offline.ha.callWS = async () => { throw Error("private-code"); };
  await assert.rejects(offline.action("enterTicket"), (err) => !err.message.includes("private-code"));
  assert.equal(offline.code.value, "");
  await offline.action("ticketBack");
  await assert.rejects(offline.action("enterTicket"));
});

test("literal QR paste, short alphanumeric barcode and late responses never reopen or leak codes", async () => {
  for (const [type, code] of [["qr", "https://example.invalid/never-open?ticket=007"], ["barcode", "04BZ7"]]) {
    const card = await ticketDashboard(type);
    await card.action("reviewCheckout", "0");
    card.code.value = code;
    await card.action("enterTicket");
    assert.equal(card.requests[0].code, code);
    assert.doesNotMatch(card.html, /example.invalid|04BZ7/);
    await card.action("cancelCheckout");
  }
  const card = await ticketDashboard();
  const review = card.ha.callWS;
  card.ha.callWS = async (msg) => {
    card.dialog.open = false;
    card.checkout = null;
    return review(msg);
  };
  await card.action("reviewCheckout", "0");
  card.code.value = "late-ticket";
  await card.action("enterTicket");
  assert.deepEqual(card.calls[1], ["cancel_checkout", { vehicle: place.vehicle, checkout_id: "private-ticket" }]);
  assert.doesNotMatch(card.html, /late-ticket|payCheckout/);
});

test("automatic renewal is separately approved with future charges and cannot be substituted on preview", async () => {
  for (const enable of [true, false]) {
    const card = checkoutDashboard("subscriptions");
    card.offer = { ...card.offer, auto_renewal: enable, recurring: "חידוש ב־50 ₪ לחודש" };
    card.override = { auto_renewal: !enable };
    await card.action("checkoutOptions", "subscriptions");
    await assert.rejects(card.action("reviewCheckout", "0"), /השתנו/);
    await assert.rejects(card.action("payCheckout"));
    assert.equal(card.calls.length, 2);
  }
  const card = checkoutDashboard("subscriptions");
  card.offer = { ...card.offer, auto_renewal: true, recurring: "חידוש ב־50 ₪ לחודש" };
  await card.action("checkoutOptions", "subscriptions");
  await card.action("reviewCheckout", "0");
  assert.match(card.html, /חיובים בחידוש.*50 ₪ לחודש.*acceptRenewal.*חיובים חוזרים.*acceptCheckout/s);
  assert.doesNotMatch(card.html, /אישור חד־פעמי|סכום החיוב/);
  card.accept.checked = true;
  await card.change(card.accept);
  assert.equal(card.pay.disabled, true);
  await assert.rejects(card.action("payCheckout"), /החידוש האוטומטי/);
  card.renew.checked = true;
  await card.change(card.renew);
  assert.equal(card.pay.disabled, false);
  card.renew.checked = false;
  await card.change(card.renew);
  assert.equal(card.pay.disabled, true);
  card.renew.checked = true;
  await card.action("payCheckout");
  assert.deepEqual(card.calls[2], ["confirm_checkout", {
    vehicle: place.vehicle, checkout_id: "private-preview", confirm: true, accept_terms: true, accept_renewal: true,
  }]);
});

test("checkout rejects unsafe terms links, incomplete prices and untrusted previews", async () => {
  for (const patch of [
    { amount: null }, { amount: -1 }, { amount: 1.005 }, { amount: "12" }, { amount: NaN },
    { terms_url: "https://cellopark.co.il.example.org/terms" },
    { terms_url: "http://cellopark.co.il/" },
    { terms_url: "https://x" + "@" + "cellopark.co.il/" },
    { terms_url: "javascript:void(0)" },
    { terms_url: "https://notcello.co.il/" },
    { terms_url: "https://test.cello-app.com/" },
    { terms_url: "https://www.cellopark-il.com:8443/" },
  ]) {
    const card = checkoutDashboard();
    Object.assign(card.offer, patch);
    await card.action("checkoutOptions", "payment");
    assert.doesNotMatch(card.html, /reviewCheckout|payCheckout|href=/);
    await assert.rejects(card.action("reviewCheckout", "0"));
    assert.equal(card.calls.length, 1);
  }
  for (const patch of [
    { amount: 13 }, { title: "שונה" }, { vehicle: "another" }, { section: "tolls" }, { label: "ביטול" },
    { terms: "שינוי" }, { terms_url: "" }, { recurring: "חודשי" }, { expires_in: 0 }, { checkout_id: "" },
  ]) {
    const card = checkoutDashboard();
    card.override = patch;
    await card.action("checkoutOptions", "payment");
    await assert.rejects(card.action("reviewCheckout", "0"), /השתנו/);
    assert.doesNotMatch(card.html, /payCheckout/);
    await assert.rejects(card.action("payCheckout"));
    assert.equal(card.calls.length, 2);
  }
});

test("stale selections, owner, tab, expired approvals and cross-vehicle responses are refused", async () => {
  for (const mutate of [
    (c) => { c.ha.user.id = "other"; },
    (c) => { c.ha.states["select.cello_vehicle"].state = "another"; },
    (c) => { c.checkout.expires = Date.now() - 1; },
    (c) => { c.account.tab = "tolls"; },
    (c) => { c.account = { ...c.account }; },
    (c) => { c.dialog.open = false; },
  ]) {
    const card = checkoutDashboard();
    await card.action("checkoutOptions", "payment");
    await card.action("reviewCheckout", "0");
    card.accept.checked = true;
    mutate(card);
    await assert.rejects(card.action("payCheckout"));
    assert.equal(card.calls.length, 2);
  }
  const card = checkoutDashboard();
  await assert.rejects(card.action("checkoutOptions", "tolls"));
  await assert.rejects(card.action("checkoutOptions", "__proto__"));
  card.fleetData = { user_id: "driver", cars: [{ vehicle: place.vehicle, assigned_user: "other" }] };
  card.drawAccount();
  assert.doesNotMatch(card.html, /checkoutOptions/);
  await assert.rejects(card.action("checkoutOptions", "payment"));
  assert.equal(card.calls.length, 0);
});

test("an uncertain checkout is never reported as success, resubmitted or leaked", async () => {
  for (const outcome of [null, { verified: false }, { verified: "true" }, { vehicle: "another" }]) {
    const card = checkoutDashboard("tolls");
    card.fail = !outcome;
    card.outcome = outcome;
    await card.action("checkoutOptions", "tolls");
    await card.action("reviewCheckout", "0");
    card.accept.checked = true;
    await card.action("payCheckout");
    assert.match(card.html, /לא אומתה.*לפני כל פעולה נוספת/s);
    assert.doesNotMatch(card.html, /אומתה מול Cello|payCheckout|private-/);
    await assert.rejects(card.action("payCheckout"));
    assert.equal(card.calls.length, 3);
  }
});

// Synthetic cars share their last three digits so a suffix can never stand in for a vehicle ID.
const firstCar = "000001";
const secondCar = "010001";
const end = "2030-02-07T17:42:00+02:00";
function garage() {
  const card = dashboard([
    { ...plan, vehicle: firstCar, location: "מרכז", rates: [], price: 3 },
    { ...plan, vehicle: secondCar, location: "מערב", rates: [], price: 5, plan_id: "other" },
  ]);
  const sessions = [firstCar, secondCar].map((vehicle, i) => ({
    vehicle,
    session_id: 10 + i,
    starts: today,
    ends: end,
    location: i ? "עיר <מערב>" : "מרכז",
    minutes_remaining: i ? 7 : 42,
    hourly_rate: i ? 5 : 3,
  }));
  const profiles = {
    [firstCar]: { enabled: false, status: "off", can_skip: false },
    [secondCar]: {
      enabled: true,
      status: "monitoring",
      vehicle_suffix: "001",
      can_skip: true,
      extends_at: end,
    },
  };
  const data = {
    cars: [
      { vehicle: firstCar, nickname: "מכונית <א>", removable: true },
      { vehicle: secondCar, nickname: "שנייה", removable: false, reason: "רכב בשימוש" },
    ],
    user_id: "admin",
    default_vehicle: secondCar,
    pending: [{ vehicle: "020001", nickname: "ממתין <חדש>" }],
    phones: [{ phone_id: "phone", user_id: "admin", phone_name: "אייפון", user_name: "<מנהל>" }],
  };
  Object.assign(card.ha.states, {
    "select.cello_vehicle": { state: firstCar, attributes: { options: [firstCar, secondCar] } },
    "sensor.cello_active_sessions": { state: "2", attributes: { sessions } },
    "binary_sensor.cello_parking_active": { state: "on", attributes: { vehicle: firstCar, session_id: 10 } },
    "sensor.cello_parking_starts": { state: today },
    "sensor.cello_parking_ends": { state: end },
    "sensor.cello_auto_status": { state: "off", attributes: { profiles } },
    "switch.cello_auto_extend": { state: "off" },
  });
  card.draft = null;
  card.fleetData = data;
  card.notice = () => {};
  card.paint = () => {};
  card.dialog.close = () => {
    card.dialog.open = false;
  };
  const inputs = {};
  card.sheet = { querySelector: (key) => (inputs[key] ??= {}) };
  const calls = [];
  card.read = async (service, args) => {
    if (service === "fleet") return data;
    calls.push([service, { ...args }]);
    return { verified: true, vehicle: args.vehicle, message: "אומת" };
  };
  return { card, inputs, sessions, profiles, data, calls, states: card.ha.states };
}

test("parallel sessions, costs, plans and renewal are shown for the right vehicle even with identical suffixes", async () => {
  const { card, states, calls } = garage();
  assert.match(card.activeCars(), /000001.*מרכז.*010001.*&lt;מערב&gt;.*soon/s);
  assert.match(card.live(), /3\.00 ₪.*data-do="extend".*data-do="stop"/s);
  assert.match(card.costs(), /מכונית &lt;א&gt;.*000001/);
  assert.match(card.scheduleList(), /מרכז/);
  assert.doesNotMatch(card.scheduleList(), /מערב/);
  assert.match(card.renewal(), /aria-checked="false"/);
  assert.doesNotMatch(card.renewal(), /data-do="skip"/);
  card.service = async (key, args, domain) => {
    assert.equal(domain, "select");
    assert.equal(key, "select_option");
    assert.equal(args.entity_id, "select.cello_vehicle");
    states[args.entity_id].state = args.option;
  };
  await card.action("chooseCar", secondCar);
  // Selector and sensors arrive over separate state events. Stale controls stay hidden.
  assert.doesNotMatch(card.live(), /data-do="(start|stop|extend)"/);
  states["binary_sensor.cello_parking_active"].attributes = { vehicle: secondCar, session_id: 11 };
  assert.match(card.live(), /5\.00 ₪/);
  assert.match(card.scheduleList(), /מערב/);
  assert.doesNotMatch(card.scheduleList(), /מרכז/);
  assert.match(card.renewal(), /aria-checked="true".*data-do="skip"/s);
  assert.deepEqual(calls, []);
});

test("renewal prompts, one-time consent and reminders are distinct for the selected vehicle", () => {
  const { card, states, profiles, calls } = garage();
  states["select.cello_vehicle"].state = secondCar;
  const profile = profiles[secondCar];
  profile.prompt_at = "2030-02-07T17:12:00+02:00";
  profile.extends_at = "2030-02-07T17:37:00+02:00";
  assert.match(card.renewal(), /בקשת אישור ב־17:12.*רק באישור חד־פעמי בטלפון.*17:37.*תזכורת בלבד/s);
  profile.status = "asking";
  assert.match(card.renewal(), /ממתינה לאישור בטלפון.*ללא תשובה.*ללא חיוב נוסף.*data-do="skip"/s);
  profile.status = "approved";
  assert.match(card.renewal(), /התקבל אישור חד־פעמי.*17:37.*לחיוב.*בתשלום.*ביטול ההארכה שאושרה/s);
  assert.doesNotMatch(card.renewal(), /ללא תשובה/);
  profile.status = "reminded";
  profile.reminder_sent = true;
  profile.extends_at = null;
  assert.match(card.renewal(), /נשלחה תזכורת 5 דקות.*לא הוארכה.*״הארכה״ לאישור ידני/s);
  assert.doesNotMatch(card.renewal(), /data-do="skip"|נסגור את החניה/);
  profile.reminder_sent = false;
  assert.doesNotMatch(card.renewal() + card.activeCars(), /נשלחה תזכורת/);
  profile.status = "skipped";
  assert.match(card.renewal(), /לא תתבצע הארכה.*שעת הסיום המקורית/s);
  assert.doesNotMatch(card.renewal(), /data-do="skip"|נסגור את החניה/);
  profile.plan_auto_extend = false;
  assert.match(card.renewal(), /בקשות הארכה כבויות/);
  assert.deepEqual(calls, []);
});

test("a recurring plan enables prompts only, requiring a separate phone approval for each restart", async () => {
  const { card } = garage();
  card.draft = { ...place, vehicle: secondCar, weekly: true, weekdays: [5], time: "opening",
    date: "2030-02-08", auto_extend: true, reminder_minutes: 0 };
  card.cities = card.zones = card.tariffs = [];
  card.drawForm();
  assert.match(card.html, /name="auto_extend" checked.*לבקש בטלפון אישור לכל הארכה/s);
  card.read = async (service, args) => {
    assert.equal(service, "preview_plan");
    return { ...args, next_at: next, rates: [], location: "מערב" };
  };
  await card.reviewSchedule();
  assert.match(card.html, /בקשות הארכה בטלפון.*30 דקות.*אישור חד־פעמי.*5 דקות.*תזכורת בלבד.*ללא חיוב נוסף/s);
  card.draft.auto_extend = false;
  await card.reviewSchedule();
  assert.doesNotMatch(card.html, /אישור חד־פעמי|תזכורת בלבד/);
});

test("renewal settings and decisions use explicit vehicles and reject stale requests", async () => {
  const { card, states, calls, profiles } = garage();
  await card.action("switch", firstCar);
  assert.match(card.html, /000001.*30 דקות.*טלפון.*5 דקות.*תזכורת בלבד.*הפעלת בקשות אישור/s);
  states["select.cello_vehicle"].state = secondCar;
  await assert.rejects(card.action("enable"), /השתנו/);
  await assert.rejects(card.action("skip", firstCar), /השתנתה/);
  assert.deepEqual(calls, []);
  await card.action("switch", secondCar);
  await card.action("disable");
  await assert.rejects(card.action("disable"), /השתנו/);
  await card.action("skip", secondCar);
  profiles[secondCar] = { ...profiles[secondCar], status: "offer", tomorrow_at: next, tomorrow_price: 3 };
  await card.action("approveTomorrow", secondCar);
  states["select.cello_vehicle"].state = firstCar;
  await assert.rejects(card.action("payTomorrow"), /השתנו/);
  await card.action("switch", firstCar);
  await card.action("enable");
  assert.deepEqual(calls, [
    ["set_renewal", { vehicle: secondCar, enabled: false, confirm: true }],
    ["renewal_action", { vehicle: secondCar, action: "skip", expected_at: end, confirm: true }],
    ["set_renewal", { vehicle: firstCar, enabled: true, confirm: true }],
  ]);
});

test("morning approval is bound to the visible car and the exact start time", async () => {
  const { card, states, profiles, calls } = garage();
  states["select.cello_vehicle"].state = secondCar;
  profiles[secondCar] = { enabled: true, status: "offer", tomorrow_at: next, tomorrow_price: 3 };
  await card.action("approveTomorrow", secondCar);
  profiles[secondCar].tomorrow_price = 5;
  await assert.rejects(card.action("payTomorrow"), /השתנו/);
  assert.deepEqual(calls, []);
  await card.action("approveTomorrow", secondCar);
  await card.action("payTomorrow");
  await assert.rejects(card.action("payTomorrow"), /השתנו/);
  assert.deepEqual(calls, [
    ["renewal_action", { vehicle: secondCar, action: "tomorrow", expected_at: next, confirm: true }],
  ]);
});

test("an opening after a weekend shows the approved date through confirmation", async () => {
  const { card, states, profiles, calls } = garage();
  const sunday = "2030-02-10T08:00:00+02:00";
  card.plans = [];
  states["select.cello_vehicle"].state = secondCar;
  profiles[secondCar] = { enabled: true, status: "offer", tomorrow_at: sunday, tomorrow_price: 3 };
  const offer = card.renewal();
  assert.match(offer, /data-do="approveTomorrow"/);
  await card.action("approveTomorrow", secondCar);
  assert.deepEqual(calls, []);
  const review = card.html;
  let notice;
  card.notice = (message) => { notice = message; };
  await card.action("payTomorrow");
  profiles[secondCar].status = "scheduled";
  for (const text of [offer, review, notice, card.renewal(), card.scheduleList()]) {
    assert.match(text, /10\.2.*08:00/s);
    assert.doesNotMatch(text, /מחר/);
  }
  assert.deepEqual(calls, [
    ["renewal_action", { vehicle: secondCar, action: "tomorrow", expected_at: sunday, confirm: true }],
  ]);
});

test("a Cello offer for another vehicle never exposes a paid approval", async () => {
  const { card, states } = garage();
  states["button.cello_review_offer"] = { state: "unknown" };
  states["sensor.cello_last_verification"] = { attributes: { vehicle: secondCar } };
  assert.doesNotMatch(card.live(), /data-do="offer"/);
  states["sensor.cello_last_verification"].attributes.vehicle = firstCar;
  card.press = async (key) => {
    assert.equal(key, "review_offer");
    throw Error("הודעה");
  };
  await card.action("offer");
  states["select.cello_vehicle"].state = secondCar;
  await assert.rejects(card.action("payOffer"), /השתנו/);
});

function renewalPreview(overrides = {}) {
  return {
    vehicle: firstCar,
    session_id: 10,
    renewal_id: "demo-renewal",
    pending: true,
    expires_at: "2030-02-07T17:01:00+02:00",
    ends: new Date(end).toISOString(),
    price: 3,
    max_minutes: 180,
    closes_at: night.closes_at,
    ...overrides,
  };
}

test("a one-time renewal previews the stop and restart, then confirms once with one success notice", async () => {
  const { card, sessions, calls } = garage();
  sessions[0].location = "עיר <מרכז>";
  const notices = [];
  card.notice = (message) => notices.push(message);
  card.read = Card.prototype.read;
  card.service = Card.prototype.service;
  card.ha.callWS = async (msg) => {
    assert.equal(msg.domain, "cello");
    calls.push([msg.service, { ...msg.service_data }]);
    if (msg.service === "request_renewal") {
      assert.equal(msg.return_response, true);
      return { response: renewalPreview() };
    }
    assert.equal(msg.service, "confirm_renewal");
  };
  const target = { vehicle: firstCar, session_id: 10, confirm: true };
  await card.action("extend");
  assert.deepEqual(calls, [["request_renewal", target]]);
  assert.deepEqual(notices, []);
  assert.match(card.html, /000001.*עיר &lt;מרכז&gt;.*17:42.*3\.00 ₪.*180 דקות.*19:00/s);
  assert.match(card.html, /תיסגר לחיוב.*חניה חדשה בתשלום.*פער ללא כיסוי.*אישור סיום והפעלה מחדש/s);
  assert.doesNotMatch(card.html, /demo-renewal|data-do="payStop"/);
  await card.action("payExtend");
  assert.equal(card.dialog.open, false);
  await assert.rejects(card.action("payExtend"), /האישור פג/);
  assert.deepEqual(calls, [
    ["request_renewal", target],
    ["confirm_renewal", { ...target, renewal_id: "demo-renewal" }],
  ]);
  assert.deepEqual(notices, ["החניה הוארכה"]);
});

test("a missing, expired or mismatched preview cannot authorize a stop", async () => {
  for (const bad of [
    { pending: false },
    { vehicle: secondCar },
    { session_id: 11 },
    { ends: next },
    { renewal_id: "" },
    { expires_at: today },
    { expires_at: null },
    { price: 0 },
    { price: 5 },
    { max_minutes: null },
    { closes_at: end },
  ]) {
    const { card } = garage();
    card.read = async () => renewalPreview(bad);
    await assert.rejects(card.action("extend"), /הארכה/);
    assert.equal(card.html, undefined);
    await assert.rejects(card.action("payExtend"), /האישור פג/);
  }
});

test("stale renewal details during review and after opening prevent payment", async () => {
  for (const change of [
    ({ states }) => (states["select.cello_vehicle"].state = secondCar),
    ({ states }) => (states["binary_sensor.cello_parking_active"].state = "unavailable"),
    ({ states }) => (states["sensor.cello_parking_ends"].state = next),
    ({ states }) => (states["binary_sensor.cello_stop_pending"] = { state: "on" }),
    ({ sessions }) => (sessions[0].session_id = 99),
    ({ sessions }) => (sessions[0].ends = next),
    ({ sessions }) => (sessions[0].hourly_rate = 5),
    ({ sessions }) => (sessions[0].location = "מקום אחר"),
    ({ sessions }) => sessions.push({ ...sessions[0] }),
  ]) {
    const setup = garage();
    setup.card.read = async () => renewalPreview();
    await setup.card.action("extend");
    change(setup);
    await assert.rejects(setup.card.action("payExtend"), /החניה השתנתה/);
  }
  const { card, states } = garage();
  card.read = async () => {
    states["select.cello_vehicle"].state = secondCar;
    return renewalPreview();
  };
  await assert.rejects(card.action("extend"), /החניה השתנתה/);
  assert.equal(card.html, undefined);
});

test("an expired or failed renewal cannot be retried with the same confirmation", async () => {
  const { card, calls, inputs } = garage();
  card.read = async () => renewalPreview();
  card.notice = () => assert.fail("Unexpected success");
  card.service = async (service) => {
    calls.push(service);
    throw Error("ההפעלה נכשלה");
  };
  await card.action("extend");
  card.extension.expires_at = today;
  await assert.rejects(card.action("payExtend"), /האישור פג/);
  assert.deepEqual(calls, []);
  await card.action("extend");
  await assert.rejects(card.action("payExtend"), /ההפעלה נכשלה/);
  assert.equal(inputs['[data-do="payExtend"]'].disabled, true);
  await assert.rejects(card.action("payExtend"), /האישור פג/);
  assert.deepEqual(calls, ["confirm_renewal"]);
});

test("stop approval cannot cross a vehicle change and a pending stop blocks selection", async () => {
  const { card, states } = garage();
  const pending = { vehicle: firstCar, session_id: 10, expires_at: "2030-02-07T17:01:00+02:00" };
  card.read = async (service, data) => {
    if (service === "request_renewal") return renewalPreview();
    assert.equal(service, "request_stop");
    assert.equal(data.vehicle, firstCar);
    states["binary_sensor.cello_stop_pending"] = { state: "on", attributes: pending };
    return { pending: true, ...pending };
  };
  await card.action("extend");
  await card.action("stop");
  assert.match(card.html, /אישור סיום חניה.*000001.*לסיים עכשיו/s);
  await assert.rejects(card.action("chooseCar", secondCar), /בקשת האישור/);
  states["select.cello_vehicle"].state = secondCar;
  await assert.rejects(card.action("payStop"), /האישור פג/);
  await assert.rejects(card.action("payExtend"), /החניה השתנתה/);
});

test("pending fleet rows are display-only and an active or assigned vehicle cannot be removed", async () => {
  const { card, data, inputs, calls } = garage();
  await card.action("fleet");
  assert.match(card.html, /ממתין &lt;חדש&gt;.*ממתין לאישור Cello/s);
  assert.doesNotMatch(card.html, /data-id="020001"/);
  await card.action("manageCar", firstCar);
  assert.match(card.html, /לא ניתן להסיר/);
  assert.doesNotMatch(card.html, /data-do="deleteCar"/);
  assert.equal(inputs["[name=phone]"].disabled, true);
  await assert.rejects(card.action("deleteCar", firstCar), /לא ניתן להסיר/);
  data.cars[0].assigned_user = "another";
  assert.doesNotMatch(card.live(), /data-do="(stop|extend)"/);
  assert.match(card.renewal(), /disabled/);
  assert.deepEqual(calls, []);
});

test("adding a car submits only the reviewed preview once and never treats pending as verified", async () => {
  const { card, inputs, calls, data } = garage();
  card.read = async (service, args) => {
    if (service === "fleet") return data;
    calls.push([service, { ...args }]);
    if (service === "vehicle_preview") return { ...args, preview_id: "sample", message: "בדיקה" };
    return { pending: true, vehicle: "030001", message: "<ממתין>" };
  };
  await card.action("addCar");
  inputs["[name=plate]"] = { value: "000" };
  inputs["[name=nickname]"] = { value: " <כינוי> " };
  await assert.rejects(card.action("reviewCar"), /מספר רישוי/);
  inputs["[name=plate]"].value = "02-0001";
  await assert.rejects(card.action("reviewCar"), /ממתין/);
  inputs["[name=plate]"].value = "03-0001";
  await card.action("reviewCar");
  assert.match(card.html, /030001.*&lt;כינוי&gt;.*saveCar/s);
  assert.deepEqual(calls, [
    ["vehicle_preview", { operation: "add", vehicle: "030001", nickname: "<כינוי>" }],
  ]);
  await card.action("saveCar");
  assert.match(card.html, /ממתינה לאישור.*&lt;ממתין&gt;/s);
  assert.doesNotMatch(card.html, /השינוי אומת/);
  await assert.rejects(card.action("saveCar"), /בחירת הרכב/);
  assert.equal(calls.length, 2);
  assert.deepEqual(calls[1], ["vehicle_commit", { preview_id: "sample", confirm: true }]);
});

test("rename confirms before saving and removal requires retyping the exact number and an inactive car", async () => {
  const { card, inputs, calls, sessions, states, data } = garage();
  const session = sessions.shift();
  states["binary_sensor.cello_parking_active"].state = "off";
  card.read = async (service, args) => {
    if (service === "fleet") return data;
    calls.push([service, { ...args }]);
    if (service === "vehicle_preview") return { ...args, preview_id: args.operation };
    return { verified: true, vehicle: firstCar, message: "אומת" };
  };
  await card.action("manageCar", firstCar);
  await card.action("renameCar", firstCar);
  inputs["[name=nickname]"] = { value: "כינוי חדש" };
  await card.action("reviewCar");
  assert.match(card.html, /כינוי נוכחי.*מכונית &lt;א&gt;.*כינוי חדש.*שמירת כינוי/s);
  assert.equal(calls.length, 1);
  await card.action("saveCar");
  await card.action("manageCar", firstCar);
  await card.action("deleteCar", firstCar);
  assert.match(card.html, /מכונית &lt;א&gt;.*אימות מספר רישוי/s);
  inputs["[name=verifyPlate]"] = { value: secondCar };
  await assert.rejects(card.action("saveCar"), /אינו תואם/);
  inputs["[name=verifyPlate]"].value = firstCar;
  sessions.push(session);
  await assert.rejects(card.action("saveCar"), /מצב הרכב השתנה/);
  assert.equal(calls.length, 3);
  sessions.pop();
  await card.action("saveCar");
  assert.deepEqual(calls[3], ["vehicle_commit", { preview_id: "delete", confirm: true }]);
});

test("default and notification phone review preserves existing renewal and rejects concurrent edits", async () => {
  const { card, sessions, data, calls, inputs } = garage();
  sessions.pop();
  data.default_vehicle = null;
  await card.action("manageCar", secondCar);
  assert.match(card.html, /&lt;מנהל&gt; · אייפון/);
  inputs["[name=phone]"] = { value: "phone" };
  inputs["[name=preferred]"] = { checked: true };
  await card.action("reviewSettings");
  assert.match(card.html, /010001.*הרכב הקבוע.*אייפון.*שמירת הגדרות/s);
  data.default_vehicle = firstCar;
  await assert.rejects(card.action("saveSettings"), /הגדרות הרכב השתנו/);
  assert.equal(calls.length, 0);
  await card.action("manageCar", secondCar);
  await card.action("reviewSettings");
  await card.action("saveSettings");
  assert.deepEqual(calls, [
    ["vehicle_settings", {
      vehicle: secondCar, phone_id: "phone", person_id: "", return_source: "off", bluetooth_id: "",
      default_vehicle: true, confirm: true,
    }],
  ]);
});

test("no cars and expired login stay visible without automatic selections or parking actions", async () => {
  const { card, states, data, calls } = garage();
  states["select.cello_vehicle"] = { state: "unknown", attributes: { options: [] } };
  data.cars = [];
  states["sensor.cello_auto_status"].attributes.auth_issue = true;
  assert.match(card.activeCars(), /SMS/);
  assert.match(card.live(), /בחירת רכב/);
  await card.action("fleet");
  assert.match(card.html, /אין רכבים.*הוספת רכב/s);
  assert.deepEqual(calls, []);
});

async function returnGarage(link = {}) {
  const scene = garage();
  const { card, inputs, data, sessions, states } = scene;
  sessions.shift();
  states["binary_sensor.cello_parking_active"].state = "off";
  states["switch.cello_parking_detection"] = { state: "off" };
  Object.assign(data.cars[0], link);
  data.people = [
    { person_id: "person.demo", user_id: "admin", name: "נהג <בדיקה>" },
    { person_id: "person.other", user_id: "other", name: "נהגת נוספת" },
  ];
  data.phones[0].platform = "ios";
  data.phones.push({
    user_id: "admin", phone_id: "android", platform: "android", phone_name: "דגם <א>", user_name: "מנהל",
    bluetooth_available: true, android_auto_available: true,
    bluetooth_devices: [{ id: "one", name: "יחידה <א>" }, { id: "two", name: "יחידה ב" }],
  }, { user_id: "other", phone_id: "other", platform: "ios", phone_name: "טלפון אחר" });
  await card.action("manageCar", firstCar);
  inputs["[name=preferred]"] = { checked: false };
  async function choose(name, value) {
    await card.change({ name, value });
    for (const [key, selected] of Object.entries(card.vehicleDraft.values)) {
      const field = key === "phone_id" ? "phone" : key;
      inputs["[name=" + field + "]"].value = selected;
    }
  }
  return { ...scene, choose };
}

test("iOS return signal needs explicit opt-in, explains Shortcuts and copies only the linked car data", async () => {
  const { card, choose, inputs, calls } = await returnGarage({ phone_id: "phone", assigned_user: "admin" });
  assert.equal(inputs["[name=return_source]"].disabled, true);
  assert.match(card.html, /name="person_id".*נהג &lt;בדיקה&gt;.*value="off" selected/s);
  assert.doesNotMatch(card.html, /cello\.car_connected/);
  await choose("person_id", "person.demo");
  assert.equal(inputs["[name=return_source]"].disabled, false);
  assert.doesNotMatch(card.html, /טלפון אחר|Android Auto/);
  await choose("return_source", "ios");
  assert.match(card.html, /CarPlay.*רכב אחד בלבד.*לכמה רכבים.*Bluetooth.*לפי שמו.*Run Immediately.*Perform Action.*cello\.car_connected/s);
  assert.match(card.html, /\{&quot;vehicle&quot;:&quot;000001&quot;\}/);
  assert.match(card.html, /סיום חניה.*עדיין חונה.*הזכר בעוד 5 דקות.*אישור סיום החניה.*בלי תשובה אין שינוי/s);
  let selected = false;
  inputs["[name=connectionData]"] = { focus() {}, select() { selected = true; } };
  await card.action("copyConnection", "connectionData");
  assert.equal(selected, true);
  assert.deepEqual(calls, []);
  await card.action("reviewSettings");
  assert.match(card.html, /נהג &lt;בדיקה&gt;.*קיצורי דרך באייפון.*שמירת הגדרות/s);
  await card.action("settingsBack");
  assert.match(card.html, /value="ios" selected/);
  await assert.rejects(card.action("saveSettings"));
  await card.action("reviewSettings");
  assert.deepEqual(calls, []);
  await card.action("saveSettings");
  await assert.rejects(card.action("saveSettings"));
  assert.deepEqual(calls, [["vehicle_settings", {
    vehicle: firstCar, phone_id: "phone", person_id: "person.demo", return_source: "ios",
    bluetooth_id: "", confirm: true,
  }]]);
});

test("Android picks exactly one Bluetooth device, keeps Android Auto distinct and leaves location simulation on iOS", async () => {
  const { card, choose, calls, data } = await returnGarage({ person_id: "person.demo", phone_id: "android" });
  assert.match(card.html, /value="off" selected.*Bluetooth.*Android Auto/s);
  assert.doesNotMatch(card.html, /קיצורי דרך/);
  assert.match(card.detectionPanel(), /באייפון בלבד.*Android Auto/s);
  assert.doesNotMatch(card.detectionPanel(), /data-do="detectSwitch"/);
  await assert.rejects(card.action("detectSwitch"), /באייפון בלבד/);
  await choose("return_source", "bluetooth");
  assert.match(card.html, /name="bluetooth_id".*יחידה &lt;א&gt;.*יחידה ב/s);
  await assert.rejects(card.action("reviewSettings"), /יש לבחור את מכשיר/);
  await choose("bluetooth_id", "two");
  await card.action("reviewSettings");
  assert.match(card.html, /מכשיר Bluetooth.*יחידה ב/s);
  await card.action("settingsBack");
  await choose("return_source", "android_auto");
  assert.equal(card.vehicleDraft.values.bluetooth_id, "");
  assert.match(card.html, /רק אם הטלפון מתחבר.*לרכב הזה בלבד/);
  assert.doesNotMatch(card.html, /name="bluetooth_id"/);
  await card.action("reviewSettings");
  data.phones[1].android_auto_available = false;
  await assert.rejects(card.action("saveSettings"), /אינו זמין/);
  assert.deepEqual(calls, []);
  await card.action("manageCar", firstCar);
  await choose("return_source", "bluetooth");
  await choose("bluetooth_id", "one");
  await card.action("reviewSettings");
  await card.action("saveSettings");
  assert.deepEqual(calls, [["vehicle_settings", {
    vehicle: firstCar, phone_id: "android", person_id: "person.demo",
    return_source: "bluetooth", bluetooth_id: "one", confirm: true,
  }]]);
});

test("a shared Android phone can use distinct Bluetooth devices but never combine them with Android Auto", async () => {
  for (const [existing, proposed] of [
    ["android_auto", "bluetooth"], ["bluetooth", "android_auto"],
    ["android_auto", "android_auto"], ["bluetooth", "bluetooth"],
  ]) {
    const { data, card, choose, calls } = await returnGarage({ phone_id: "android", person_id: "person.demo" });
    Object.assign(data.cars[1], {
      phone_id: "android", return_source: existing, bluetooth_id: existing === "bluetooth" ? "two" : null,
    });
    await choose("return_source", proposed);
    if (proposed === "bluetooth") await choose("bluetooth_id", "one");
    if (existing === "bluetooth" && proposed === "bluetooth") {
      await card.action("reviewSettings");
      await card.action("saveSettings");
      assert.equal(calls[0][1].bluetooth_id, "one");
    } else {
      await assert.rejects(card.action("reviewSettings"), /מכשיר Bluetooth שונה/);
      assert.deepEqual(calls, []);
    }
  }
});

test("missing mobile sensors and people cannot hijack return alerts or silently enable a source", async () => {
  const { data, card, choose, calls } = await returnGarage();
  data.phones[1].bluetooth_available = data.phones[1].android_auto_available = false;
  await choose("person_id", "person.demo");
  await choose("phone", "other");
  await assert.rejects(card.action("reviewSettings"), /אותו משתמש/);
  await choose("phone", "android");
  for (const source of ["bluetooth", "android_auto", "ios", "bad"]) {
    await choose("return_source", source);
    if (source === "bluetooth") assert.match(card.html, /Bluetooth Connection/);
    if (source === "android_auto") assert.match(card.html, /הפעילו את חיישן Android Auto/);
    await assert.rejects(card.action("reviewSettings"), /אינו זמין/);
  }
  await choose("phone", "phone");
  assert.equal(card.vehicleDraft.values.return_source, "off");
  await choose("person_id", "person.other");
  assert.equal(card.vehicleDraft.values.phone_id, "");
  await assert.rejects(card.action("reviewSettings"), /אותו משתמש/);
  assert.deepEqual(calls, []);
});

test("binding review rejects a changed recipient, Bluetooth identity, owner, settings or new active session", async () => {
  for (const mutate of [
    ({ data }) => { data.people[0].user_id = "other"; },
    ({ data }) => { data.phones[1].bluetooth_devices.pop(); },
    ({ data }) => { data.phones[1].bluetooth_devices[1].name = "אחר"; },
    ({ data }) => { data.phones[1].phone_name = "טלפון שונה"; },
    ({ data }) => { Object.assign(data.cars[1], { phone_id: "android", return_source: "bluetooth", bluetooth_id: "two" }); },
    ({ data }) => { data.user_id = "other"; },
    ({ data }) => { data.cars[0].assigned_user = "other"; },
    ({ data }) => { data.cars[0].return_source = "android_auto"; },
    ({ sessions }) => { sessions.push({ vehicle: firstCar }); },
  ]) {
    const scene = await returnGarage({ person_id: "person.demo", phone_id: "android" });
    const { card, choose, calls } = scene;
    await choose("return_source", "bluetooth");
    await choose("bluetooth_id", "two");
    await card.action("reviewSettings");
    mutate(scene);
    await assert.rejects(card.action("saveSettings"));
    assert.deepEqual(calls, []);
  }
});

test("default-only changes leave the whole binding untouched, opting out keeps the linked phone", async () => {
  const link = { person_id: "person.demo", phone_id: "android", return_source: "bluetooth", bluetooth_id: "two" };
  const { card, choose, inputs, calls } = await returnGarage(link);
  inputs["[name=preferred]"].checked = true;
  await card.action("reviewSettings");
  await card.action("saveSettings");
  assert.deepEqual(calls, [["vehicle_settings", { vehicle: firstCar, default_vehicle: true, confirm: true }]]);
  inputs["[name=preferred]"].checked = false;
  await card.action("manageCar", firstCar);
  await choose("return_source", "off");
  await card.action("reviewSettings");
  await card.action("saveSettings");
  assert.deepEqual(calls[1], ["vehicle_settings", {
    vehicle: firstCar, phone_id: "android", person_id: "person.demo", return_source: "off",
    bluetooth_id: "", confirm: true,
  }]);
});

test("personal default fills an empty form without changing the household selection", async () => {
  const { card, states } = garage();
  states["select.cello_vehicle"].state = "unknown";
  card.read = async (name) => {
    assert.equal(name, "get_locations");
    return { cities: [] };
  };
  card.loadZones = card.readFavorites = card.drawForm = () => {};
  await card.form("weekly");
  assert.equal(card.draft.vehicle, secondCar);
  assert.equal(card.draft.auto_extend, true);
  assert.equal(card.vehicle, "unknown");
  states["select.cello_vehicle"].state = firstCar;
  await card.form("weekly");
  assert.equal(card.draft.vehicle, firstCar);
  assert.equal(card.draft.auto_extend, false);
});

test("a subsequent permit has neutral wording and cannot verify a failed renewal", () => {
  const card = dashboard();
  const attrs = { vehicle: place.vehicle, detail: "בדיקה <נכשלה>" };
  card.ha.states["sensor.cello_last_verification"] = { state: "unverified", attributes: attrs };
  assert.match(card.verificationMessage(), /בדיקה &lt;נכשלה&gt;/);
  Object.assign(attrs, { covered_until: next, covered_session: 38, same_session: false });
  card.ha.states["binary_sensor.cello_parking_active"] = { state: "on" };
  const permit = { vehicle: place.vehicle, session_id: 38, ends: next };
  card.ha.states["sensor.cello_active_sessions"] = { attributes: { sessions: [permit] } };
  assert.match(card.verificationMessage(), /נמצאה חניה חדשה.*08:00/);
  assert.doesNotMatch(card.verificationMessage(), /הוארכה|נכשלה/);
  attrs.same_session = true;
  assert.match(card.verificationMessage(), /שעת הסיום עודכנה/);
  permit.session_id++;
  assert.equal(card.verificationMessage(), "");
});
