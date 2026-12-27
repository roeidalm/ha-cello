// Scoped to the separate parking dashboard. No document-wide styles or listeners.
const zone = "Asia/Jerusalem";
const days = ["א׳", "ב׳", "ג׳", "ד׳", "ה׳", "ו׳", "ש׳"];
const esc = (value) =>
  String(value ?? "").replace(
    /[&<>"']/g,
    (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c],
  );
const icon = (name) => `<ha-icon aria-hidden="true" icon="mdi:${name}"></ha-icon>`;
const ok = (x) => x != null && !["unknown", "unavailable", ""].includes(x);
const fmt = (date, options, lang = "he-IL") =>
  new Intl.DateTimeFormat(lang, { timeZone: zone, ...options }).format(new Date(date));
const dateAt = (d) => fmt(d, { year: "numeric", month: "2-digit", day: "2-digit" }, "sv-SE");
const clock = (d) =>
  d && Number.isFinite(+new Date(d))
    ? fmt(d, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }, "en-GB")
    : "—";
const when = (d) =>
  d && Number.isFinite(+new Date(d))
    ? fmt(d, { weekday: "short", day: "numeric", month: "numeric" }) + " · " + clock(d)
    : "—";
const tomorrow = () => dateAt(Date.parse(dateAt(Date.now()) + "T12:00:00Z") + 86400000);
const relative = (at) =>
  dateAt(at) === tomorrow()
    ? "מחר"
    : dateAt(at) === dateAt(Date.now())
      ? "היום"
      : fmt(at, { weekday: "short", day: "numeric", month: "numeric" });
const momentLabel = (at) => `${relative(at)} ב־${clock(at)}`;
// A weekly plan may still have a start today as well as one tomorrow.
function plannedTime(p, date) {
  const next = dateAt(p.next_at);
  if (next === date) return clock(p.next_at);
  const weekday = new Date(date + "T12:00:00Z").getUTCDay();
  if (next > date || !p.weekdays.includes(weekday)) return null;
  return p.time === "opening" ? p.rates.find((r) => r.weekday === weekday)?.opens : p.time;
}
const amount = (n) => (ok(n) && Number.isFinite(+n) ? `<bdi>${(+n).toFixed(2)} ₪</bdi>` : "—");
const duration = (seconds) =>
  !ok(seconds)
    ? "—"
    : `<bdi>${Math.floor(seconds / 3600)}:${String(Math.floor((seconds % 3600) / 60)).padStart(2, "0")} שע׳</bdi>`;
const options = (items, value) =>
  items
    .map(
      ([k, name]) =>
        `<option value="${esc(k)}" ${String(k) === String(value) ? "selected" : ""}>${esc(name)}</option>`,
    )
    .join("");
const place = (name) => (name || "").split(/\s+[–—]\s+/)[0];
const dayNames = (list) =>
  list.length === 7 ? "כל יום" : list.length ? "בכל יום " + list.map((i) => days[i]).join(", ") : "חד־פעמי";
const btn = (action, label, symbol = "", cls = "", extra = "") =>
  `<button type="button" class="${cls}" data-do="${action}" ${extra}>${symbol ? icon(symbol) : ""}${label}</button>`;
const heading = (sym, title, subtitle = "", end = "") =>
  `<div class="head"><span class="tile">${icon(sym)}</span><div class="grow"><h2>${title}</h2>${subtitle ? `<p>${subtitle}</p>` : ""}</div>${end}</div>`;
const field = (name, title, items, value) =>
  `<label>${title}<select name="${name}">${options(items, value)}</select></label>`;
const summaryRow = (label, value) => `<div class="pair"><span>${label}</span><b>${value}</b></div>`;
const locationId = (value) => value?.match(/\[(\d+)\]$/)?.[1] ?? "";
const plate = (vehicle) => `<bdi class="plate" dir="ltr">${esc(vehicle)}</bdi>`;
const carId = (vehicle) => `data-id="${esc(vehicle)}"`;
function nextRate(p) {
  const weekday = new Date(dateAt(p.next_at) + "T12:00:00Z").getUTCDay();
  return p.rates.find((r) => r.weekday === weekday)?.price ?? p.price;
}
const isoTime = (val) => (val?.includes("T") ? clock(val) : val?.slice(0, 5) || "—");
const renewalTerms =
  "30 דקות לפני סיום החניה נבקש בטלפון המקושר אישור חד־פעמי. רק אם תאשרו בטלפון, 5 דקות לפני הסיום נסגור את החניה לחיוב ונבקש להפעיל חניה חדשה בתשלום באותו אזור. אם לא תענו, נשלח תזכורת בלבד, ללא חיוב נוסף.";
const detectionSwitch = "switch.cello_parking_detection";
const returnSources = {
  off: "כבוי",
  ios: "קיצורי דרך באייפון",
  bluetooth: "Bluetooth ברכב",
  android_auto: "Android Auto",
};
const returnPrompt =
  "בחיבור לרכב בזמן חניה פעילה תתקבל התראה עם ״סיום חניה״, ״עדיין חונה״ או ״הזכר בעוד 5 דקות״. " +
  "החניה תסתיים רק לאחר לחיצה נוספת על ״אישור סיום החניה״ לאותה חניה. בלי תשובה אין שינוי.";
const carBinding = (car) => ({
  phone_id: car.phone_id || "",
  person_id: car.person_id || "",
  return_source: car.return_source || "off",
  bluetooth_id: car.bluetooth_id || "",
});
function bindingDetails(fleet, selection) {
  const { phone_id, person_id, return_source, bluetooth_id } = selection;
  const phone = fleet.phones.find((p) => p.phone_id === phone_id);
  const person = fleet.people?.find((p) => p.person_id === person_id);
  if (phone_id && !phone) throw Error("הטלפון אינו זמין. יש לרענן את הרשימה.");
  if (person_id && (!person?.user_id || person.user_id !== phone?.user_id))
    throw Error("יש לבחור אדם וטלפון שמקושרים לאותו משתמש.");
  let device;
  if (return_source !== "off") {
    if (!phone || !person) throw Error("לזיהוי חזרה לרכב יש לבחור אדם וטלפון.");
    if (
      (return_source === "ios" && phone.platform !== "ios") ||
      (return_source === "bluetooth" && (phone.platform !== "android" || !phone.bluetooth_available)) ||
      (return_source === "android_auto" && (phone.platform !== "android" || !phone.android_auto_available)) ||
      !Object.hasOwn(returnSources, return_source)
    ) throw Error("החיבור שנבחר אינו זמין בטלפון. בדקו את הגדרות החיישנים ורעננו את הרשימה.");
    if (return_source === "bluetooth") {
      device = phone.bluetooth_devices?.find((d) => d.id === bluetooth_id);
      if (!device || !bluetooth_id) throw Error("יש לבחור את מכשיר ה־Bluetooth של הרכב.");
    }
    if (phone.platform === "android" && fleet.cars.some((car) =>
      car.vehicle !== selection.vehicle && car.phone_id === phone_id &&
      ["android_auto", "bluetooth"].includes(car.return_source) &&
      (car.return_source === "android_auto" || return_source === "android_auto" || car.bluetooth_id === bluetooth_id)
    )) throw Error("הטלפון כבר משויך לזיהוי רכב אחר. לכמה רכבים בחרו מכשיר Bluetooth שונה לכל רכב.");
  }
  if (bluetooth_id && !device) throw Error("חיבור ה־Bluetooth השתנה. יש לבחור אותו מחדש.");
  return {
    phone: phone ? [phone.user_name, phone.phone_name].filter(Boolean).join(" · ") : "",
    user: phone?.user_id,
    platform: phone?.platform,
    person: person?.name,
    device: device?.name,
  };
}
const sameZone = (choice, candidate) =>
  ok(choice?.city_id) &&
  ok(choice.zone_id) &&
  +choice.city_id === candidate?.city_id &&
  +choice.zone_id === candidate.zone_id;
function zoneChoices(result) {
  if (!["matched", "ambiguous"].includes(result?.status) || !result.candidates?.length) return null;
  const { candidates, location_token } = result;
  const suggestion = candidates.find((c) => sameZone(result.suggestion, c));
  return { candidates, location_token, suggestion };
}
const detectionText = {
  off: "כבוי",
  phone_missing: "אין חיבור לאייפון המקושר",
  permission: "יש לבדוק את הרשאת המיקום באייפון",
  waiting_gps: "ממתין למיקום עדכני",
  poor_accuracy: "המיקום אינו מדויק מספיק",
  waiting_activity: "ממתין לעדכון תנועה",
  monitoring: "ממתין לזיהוי הגעה או יציאה",
  arrival: "הגעה אפשרית לחניה",
  departure: "יציאה אפשרית מהחניה",
  demo_arrival: "ממתין לתשובה להתראת בדיקה על הגעה",
  demo_departure: "ממתין לתשובה להתראת בדיקה על יציאה",
  ambiguous: "נמצאו כמה אזורים אפשריים",
  unknown: "לא ניתן לזהות אזור בוודאות",
  accepted_arrival: "התקבל משוב חיובי על הגעה",
  accepted_departure: "התקבל משוב חיובי על יציאה",
  dismissed: "התקבל משוב שלילי",
  expired: "זמן התגובה חלף",
  error: "בדיקת הזיהוי נכשלה",
  checking: "בודק את האזור מול Cello…",
};
const accuracy = (m) => (Number.isFinite(m) && m > 0 ? `כ־${Math.round(m)} מ׳` : "—");

const dayLength = 86400000;
const shortDate = (date) => fmt(date, { day: "numeric", month: "numeric" });
const calendarStamp = (date) =>
  date && Number.isFinite(Date.parse(date))
    ? fmt(date, { day: "numeric", month: "long", year: "numeric" })
    : "";
const enrollment = (flag) => (flag === true ? "פעיל" : flag === false ? "לא פעיל" : "לא ידוע");
const accountTabs = { lots: "חניונים", tolls: "אגרות", docs: "מסמכים" };
const checkoutSections = {
  payment: { tab: "lots", title: "תשלום בחניון", icon: "credit-card-outline" },
  subscriptions: { tab: "lots", title: "מנויי חניונים", icon: "card-account-details-outline" },
  tolls: { tab: "tolls", title: "ניהול מנויי אגרה", icon: "road-variant" },
};
const checkoutStale = "הרכב או פרטי הפעולה השתנו. יש לחזור לשירותי Cello ולבדוק מחדש.";
const ticketKinds = { qr: "קוד QR", barcode: "ברקוד" };
const hasText = (s) => typeof s === "string" && s.trim().length > 0;
function validTermsLink(link) {
  if (link == null || link === "") return true;
  if (!hasText(link) || !/^https:\/\//i.test(link) || /[\\@\s]/.test(link)) return false;
  try {
    const url = new URL(link);
    return !url.port && (
      url.hostname === "www.cello-app.com" ||
      /(^|\.)(cellopark\.co\.il|cellopark-il\.com|cello\.co\.il)$/i.test(url.hostname)
    );
  } catch {
    return false;
  }
}
function validCheckout(offer, section) {
  const n = offer?.amount;
  return (
    hasText(offer?.label) && hasText(offer.title) && hasText(offer.terms) &&
    (offer.ticket_type == null ||
      (section === "payment" && ["qr", "barcode"].includes(offer.ticket_type))) &&
    (offer.auto_renewal == null || offer.auto_renewal === false ||
      (offer.auto_renewal === true && section === "subscriptions" && n === null && hasText(offer.recurring))) &&
    (offer.recurring == null || typeof offer.recurring === "string") &&
    validTermsLink(offer.terms_url) &&
    ((n === null && (section !== "payment" || hasText(offer.recurring))) ||
      (Number.isFinite(n) && n >= 0 && Number(n.toFixed(2)) === n && Number.isSafeInteger(Math.round(n * 100))))
  );
}
const monthAt = () => dateAt(Date.now()).slice(0, 7);
function periodDates(period) {
  const end = dateAt(Date.now());
  // Use the calendar date, independent of the browser timezone and DST.
  const today = new Date(end + "T12:00:00Z");
  const start = period === "week" ? dateAt(+today - today.getUTCDay() * dayLength) : end.slice(0, 8) + "01";
  return { start, end };
}
function limitValue(value) {
  const text = value.trim().replace(",", ".");
  if (!/^\d{1,5}(?:\.\d{1,2})?$/.test(text))
    throw Error("יש לציין סכום בין 0 ל־99,999.99 ₪, עד שתי ספרות אחרי הנקודה. להסרת מגבלה הזינו 0.");
  return Number(text);
}
function expenseChart(samples) {
  if (!samples.length || samples.some((d) => !Number.isFinite(d.amount) || d.amount < 0)) return "";
  const peak = samples.reduce((a, b) => (b.amount > a.amount ? b : a));
  if (peak.amount <= 0) return "";
  const showDays = samples.length <= 7;
  const bars = samples.map((d, i) => {
    const day = new Date(d.date + "T12:00:00Z");
    const label = showDays ? days[day.getUTCDay()] : day.getUTCDate();
    const tick =
      showDays ||
      i === 0 ||
      i === samples.length - 1 ||
      (day.getUTCDay() === 0 && i >= 4 && i <= samples.length - 5 && samples.length <= 36);
    const h = Math.max(0, Math.min(100, (d.amount * 100) / peak.amount));
    return `<div title="${shortDate(d.date)} · ${d.amount.toFixed(2)} ₪"><div><i style="height:${h}%" class="${d === peak ? "peak" : ""}"></i></div><small>${tick ? label : ""}</small></div>`;
  });
  return `<figure class="expense-figure">
    <figcaption>חיובים לפי יום<span>שיא ב־${shortDate(peak.date)} · ${amount(peak.amount)}</span></figcaption>
    <div class="bars" aria-hidden="true">${bars.join("")}</div>
  </figure>`;
}

class CelloParkingCard extends HTMLElement {
  constructor() {
    super();
    this.root = this.attachShadow({ mode: "open" });
    this.root.innerHTML = `<style>${styles}</style><main dir="rtl"><div class="page"></div>
      <div class="toast" role="status" hidden></div>
      <dialog aria-labelledby="sheet-title"><div class="sheet"></div></dialog></main>`;
    this.page = this.root.querySelector(".page");
    this.dialog = this.root.querySelector("dialog");
    this.sheet = this.root.querySelector(".sheet");
    this.toast = this.root.querySelector(".toast");
    this.plans = [];
    this.plansReady = false;
    this.epoch = 0;
    this.root.addEventListener("click", (event) => {
      const b = event.target.closest("[data-do]");
      if (b && !b.disabled) this.run(() => this.action(b.dataset.do, b.dataset.id));
    });
    this.root.addEventListener("change", (event) => this.run(() => this.change(event.target)));
    this.root.addEventListener("keydown", (event) => {
      if (["lotQuery", "checkoutQuery"].includes(event.target.name) && !event.isComposing && event.key === "Enter") {
        event.preventDefault();
        this.run(() => event.target.name === "lotQuery" ? this.searchLots(true) : this.searchCheckout());
      }
    });
    this.dialog.addEventListener("cancel", (e) => {
      if (this.busy) e.preventDefault();
      else if (this.checkout?.review) {
        e.preventDefault();
        this.run(() => this.cancelCheckout(true));
      }
    });
    this.dialog.addEventListener("close", () => {
      clearTimeout(this.checkoutTimer);
      this.draft = null;
      this.unavailablePlace = null;
      this.review = null;
      this.startData = null;
      this.startSelection = this.offerCar = null;
      this.suggestion = null;
      this.extension = null;
      this.stopId = this.stopCar = this.stopExpiry = null;
      this.vehicleDraft = this.vehicleReview = this.renewalReview = this.morning = null;
      this.detectionCar = null;
      this.locationCheck = this.nearby = null;
      this.report = this.limits = this.favorites = this.pendingLimits = this.removingFavorite = null;
      this.checkout = this.account = null;
      this.releaseDocument();
      this.sheet.replaceChildren();
      this.paint();
    });
  }
  setConfig(config) {
    this.config = config;
  }
  getCardSize() {
    return 11;
  }
  connectedCallback() {
    this.timer = setInterval(() => {
      this.paint();
      this.loadPlans();
      if (!this.busy && !this.dialog.open) this.loadFleet(true);
    }, 60000);
    if (this.ha) this.loadPlans();
  }
  disconnectedCallback() {
    clearInterval(this.timer);
    clearTimeout(this.toastTimer);
    clearTimeout(this.checkoutTimer);
    if (this.checkout?.review) void this.discardCheckout(this.checkout, this.checkout.review);
    if (this.checkout && this.dialog.open) {
      this.sheet.replaceChildren();
      this.dialog.close();
    }
    this.checkout = null;
    this.releaseDocument();
  }
  set hass(hass) {
    const first = !this.ha;
    this.ha = hass;
    this.root.querySelector("main").dataset.dark = String(!!hass.themes?.darkMode);
    const ids = Object.keys(hass.states).filter((id) => /^\w+\.cello_/.test(id));
    const change = ids.map((id) => hass.states[id].last_updated).join("|");
    if (first || change !== this.hash) {
      this.hash = change;
      this.paint();
    }
    if (first) {
      this.loadPlans();
      this.loadFleet(true);
    }
  }
  state(id) {
    return this.ha.states[id]?.state;
  }
  attrs(id) {
    return this.ha.states[id]?.attributes || {};
  }
  sensor(key) {
    return this.state("sensor.cello_" + key);
  }
  available(key) {
    return !!this.ha.states["button.cello_" + key] && this.state("button.cello_" + key) !== "unavailable";
  }
  get vehicle() {
    return this.state("select.cello_vehicle");
  }
  get vehicles() {
    return this.attrs("select.cello_vehicle").options || [];
  }
  get sessions() {
    return this.attrs("sensor.cello_active_sessions").sessions || [];
  }
  get selectedReady() {
    const current = this.attrs("binary_sensor.cello_parking_active");
    return (
      ok(this.vehicle) &&
      ok(this.state("binary_sensor.cello_parking_active")) &&
      current.vehicle === this.vehicle &&
      (this.active
        ? this.sessions.some((s) => s.vehicle === this.vehicle && s.session_id === this.session)
        : !this.sessions.some((s) => s.vehicle === this.vehicle))
    );
  }
  get active() {
    return this.state("binary_sensor.cello_parking_active") === "on";
  }
  get session() {
    return this.attrs("binary_sensor.cello_parking_active").session_id;
  }
  get autoOn() {
    return this.auto.enabled === true;
  }
  profile(vehicle) {
    const all = this.attrs("sensor.cello_auto_status");
    if (all.profiles) return all.profiles[vehicle] || { enabled: false, status: "off" };
    if (vehicle !== this.vehicle) return {};
    return {
      ...all,
      status: this.sensor("auto_status"),
      enabled: this.state("switch.cello_auto_extend") === "on",
    };
  }
  get auto() {
    return this.profile(this.vehicle);
  }
  get pendingAction() {
    return this.available("review_offer") || this.state("binary_sensor.cello_stop_pending") === "on";
  }
  async selectCar(vehicle) {
    if (!ok(vehicle) || !this.vehicles.includes(vehicle))
      throw Error("רשימת הרכבים השתנתה. יש לרענן את הלוח.");
    if (vehicle !== this.vehicle) {
      if (this.pendingAction) throw Error("יש להשלים או לבטל את בקשת האישור לפני מעבר לרכב אחר.");
      await this.service("select_option", { entity_id: "select.cello_vehicle", option: vehicle }, "select");
    }
  }
  async service(service, data = {}, domain = "cello", response = false) {
    const msg = { type: "call_service", domain, service, service_data: data };
    if (response) msg.return_response = true;
    const result = await this.ha.callWS(msg);
    return result?.response;
  }
  read(service, data = {}) {
    return this.service(service, data, "cello", true);
  }
  press(key) {
    return this.service("press", { entity_id: "button.cello_" + key }, "button");
  }
  async loadPlans() {
    if (!this.ha || this.loading || this.busy) return;
    this.loading = true;
    const epoch = this.epoch;
    try {
      const { plans } = await this.read("list_plans");
      if (this.epoch === epoch) {
        this.plans = plans;
        this.plansReady = true;
        this.listError = false;
      }
    } catch {
      if (this.epoch === epoch) this.listError = true;
    } finally {
      this.loading = false;
      this.paint();
    }
  }
  notice(message) {
    this.toast.textContent = message;
    this.toast.hidden = false;
    clearTimeout(this.toastTimer);
    this.toastTimer = setTimeout(() => (this.toast.hidden = true), 5500);
  }
  async run(fn) {
    if (this.busy) return;
    this.busy = true;
    this.root.querySelector("main").setAttribute("aria-busy", "true");
    try {
      await fn();
    } catch (err) {
      const message = err.message || String(err);
      if (this.dialog.open) {
        if (
          this.available("review_offer") &&
          this.sheet.querySelector('[data-do="payStart"], [data-do="payExtend"]')
        ) {
          this.show(
            "נדרש אישור נוסף",
            "יש לקרוא את הודעת Cello לפני אישור נוסף.",
            btn("offer", "קריאת ההודעה", "message-text-outline", "primary"),
          );
        }
        this.sheet.querySelector('[role="status"]')?.remove();
        const error = this.sheet.querySelector('.error[role="alert"]');
        error.textContent = message;
        error.hidden = false;
        error.scrollIntoView({ block: "nearest" });
      } else this.notice(message);
    } finally {
      this.busy = false;
      this.root.querySelector("main").removeAttribute("aria-busy");
      this.paint();
    }
  }
  verificationMessage() {
    const status = this.sensor("last_verification");
    const last = this.attrs("sensor.cello_last_verification");
    if (last.vehicle && last.vehicle !== this.vehicle) return "";
    if (status === "unverified" && last.covered_until) {
      const current = this.sessions.find((s) => s.vehicle === this.vehicle);
      if (!this.active || !current || current.session_id !== last.covered_session ||
          current.ends !== last.covered_until || Date.parse(current.ends) <= Date.now()) return "";
      const label = last.same_session ? "שעת הסיום עודכנה" : "נמצאה חניה חדשה";
      return `<p class="check">${icon("check-decagram-outline")}${label} · אומתה מול Cello עד ${clock(current.ends)}</p>`;
    }
    const verification = {
      verified: "אומת מול Cello",
      checking: "בודק מול Cello",
      unverified: last.detail ? esc(last.detail) : "הפעולה לא אומתה. יש לבדוק ב־Cello",
      confirmation_required: "נדרש אישור נוסף",
    }[status];
    return verification ? `<p class="check ${status === "unverified" ? "warn" : ""}">${icon(status === "verified" ? "check-decagram-outline" : "information-outline")}${verification}${last.checked_at ? " · " + clock(last.checked_at) : ""}</p>` : "";
  }
  paint() {
    if (!this.ha) return;
    const now = new Date();
    const vehicle = this.vehicle;
    const date = fmt(now, { weekday: "long", day: "numeric", month: "long" });
    const focus = this.root.activeElement;
    this.page.innerHTML = `<header><div><p class="date">${date}</p><h1>החניה שלי</h1></div>
      <div class="tools">${btn("fleet", `<span>${ok(vehicle) ? plate(vehicle) + "<small>ניהול רכבים</small>" : "הרכבים שלי"}</span>${icon("chevron-down")}`, "car-outline", "vehicle", 'aria-haspopup="dialog"')}
      ${btn("refresh", "", "refresh", "square", 'aria-label="רענון" title="רענון"')}</div></header>
      ${this.activeCars()}
      <div class="grid">
        <div class="column">
          <section class="live">${this.live()}
            ${this.verificationMessage()}
            ${btn("journal", "יומן פעולות וחיבור" + icon("chevron-left"), "history", "flat log-link")}
          </section>
          <section>${this.renewal()}</section>
          <section>${this.detectionPanel()}</section>
        </div>
        <div class="column">
          <section class="plans">${this.scheduleList()}</section>
          <section>${this.costs()}</section>
          <div class="links">
            ${btn("rates", "ערים, אזורים ותעריפים" + icon("chevron-left"), "map-marker-radius-outline", "rates")}
            ${btn("account", "חניונים, אגרות ומסמכים" + icon("chevron-left"), "receipt-text-outline", "rates")}
          </div>
        </div>
      </div>`;
    if (focus && !this.dialog.open && focus.dataset.do)
      Array.from(this.page.querySelectorAll("[data-do]"))
        .find((el) => el.dataset.do === focus.dataset.do && el.dataset.id === focus.dataset.id)
        ?.focus({ preventScroll: true });
  }
  planOn(date, vehicle = this.vehicle) {
    if (!this.plansReady || this.listError || !ok(vehicle)) return null;
    return this.plans
      .filter((p) => p.vehicle === vehicle)
      .map((plan) => ({ plan, time: plannedTime(plan, date) }))
      .filter((p) => p.time)
      .sort((a, b) => a.time.localeCompare(b.time))[0];
  }
  nextControl(active, canExtend) {
    if (canExtend) return btn("extend", "הארכה", "timer-plus-outline", "primary");
    if (!this.plansReady || this.listError) return "";
    const day = tomorrow();
    const today = !active && this.planOn(dateAt(Date.now()));
    const laterToday = today && today.time > clock(Date.now());
    const saved = laterToday ? today : this.planOn(day);
    const auto = this.auto;
    const sameVehicle = auto.vehicle_suffix === this.vehicle?.slice(-3);
    const morning = sameVehicle && auto.tomorrow_at && dateAt(auto.tomorrow_at) === day;
    if (saved)
      return btn(
        "edit",
        `<span>מתוזמן ל${laterToday ? "היום" : "מחר"}<small>${esc(saved.time)} · עריכה</small></span>`,
        "calendar-check-outline",
        "soft planned",
        `data-id="${esc(saved.plan.plan_id)}"`,
      );
    // A pending or approved end-of-day action already has its own controls below.
    if (morning && ["offer", "scheduled"].includes(auto.status)) return "";
    if (active && morning && Date.parse(auto.tomorrow_at) > Date.now())
      return btn(
        "tomorrow",
        `<span>תזמון למחר<small>ב־${clock(auto.tomorrow_at)}</small></span>`,
        "calendar-clock",
        "soft planned",
      );
    return btn("schedule", "תזמון חניה", "calendar-plus");
  }
  live() {
    const s = (k) => this.sensor(k);
    const end = s("parking_ends"),
      start = s("parking_starts");
    const active = this.active && ok(start) && ok(end);
    const ready = this.selectedReady && (!this.active || active);
    if (!ready)
      return (
        heading(
          "car-outline",
          ok(this.vehicle) ? "מצב החניה אינו זמין" : "בחירת רכב",
          ok(this.vehicle) ? "בדקו את החיבור ל־Cello." : "בחרו רכב כדי לצפות בחניות ולנהל תזמונים.",
        ) + btn("fleet", "הרכבים שלי", "car-multiple", "flat")
      );
    const session = this.sessions.find((s) => s.vehicle === this.vehicle);
    const placeName = place(session?.location || s("active_location"));
    const tariff = session?.hourly_rate ?? this.attrs("sensor.cello_tariff").active_rate?.HourPrice;
    const close =
      this.attrs("binary_sensor.cello_parking_active").paid_until ||
      (this.auto.vehicle_suffix === this.vehicle?.slice(-3) ? this.auto.closes_at : null);
    const canExtend = active && !(close && Date.parse(end) >= Date.parse(close) - 59000);
    const offer = this.available("review_offer");
    const pending = this.state("binary_sensor.cello_stop_pending") === "on";
    const progress = active
      ? Math.max(
          0,
          Math.min(100, (100 * (Date.now() - Date.parse(start))) / (Date.parse(end) - Date.parse(start))),
        )
      : 0;
    let main = heading(
      "parking",
      active ? "חניה פעילה" : this.sessions.length ? "אין חניה פעילה לרכב זה" : "אין חניה פעילה",
      active ? esc(placeName) : "בחרו מיקום לבדיקת שעות התשלום.",
      active ? `<span class="badge">${icon("clock-outline")} עד ${clock(end)}</span>` : "",
    );
    if (active) {
      const remaining = Math.max(0, Math.ceil((Date.parse(end) - Date.now()) / 60000));
      main += `<div class="metrics">
        <div><small>זמן שנותר</small><strong dir="ltr">${Math.floor(remaining / 60)}:${String(remaining % 60).padStart(2, "0")}</strong></div>
        <div><small>עלות עד עכשיו</small><strong>${amount(s("current_cost"))}</strong></div>
      </div><div class="track" role="progressbar" aria-label="זמן חניה שחלף" aria-valuenow="${Math.round(progress)}"><i style="width:${progress}%"></i></div>
      <div class="timeline"><span>${clock(start)}</span><span>${duration(s("current_duration"))} חלפו</span><span>${clock(end)}</span></div>
      <div class="note">${ok(tariff) ? `<span>${amount(tariff)} לשעה</span>` : ""}<span>צפי עד הסיום ${amount(s("parking_amount"))}</span></div>`;
    }
    if (this.otherOwner(this.vehicle))
      return main + '<p class="note">הרכב משויך למשתמש אחר. ניהול החניה זמין למשתמש המשויך.</p>';
    if (
      (offer && this.attrs("sensor.cello_last_verification").vehicle !== this.vehicle) ||
      (pending && this.attrs("binary_sensor.cello_stop_pending").vehicle !== this.vehicle)
    )
      return main + '<p class="notice">בקשה לרכב אחר ממתינה לאישור. יש לרענן את הלוח.</p>';
    if (offer)
      return (
        main +
        `<div class="notice">Cello מבקשת אישור נוסף. בדקו את ההודעה לפני המשך.</div><div class="actions">${btn("offer", "קריאת ההודעה", "message-text-outline", "primary")}${btn("cancelOffer", "ביטול")}</div>`
      );
    if (pending)
      return (
        main +
        `<div class="actions">${btn("reviewStop", "בדיקת בקשת הסיום", "shield-check-outline", "danger")}${btn("cancelStop", "ביטול הבקשה")}</div>`
      );
    const primary = active ? "" : btn("start", "הפעלת חניה", "play", "primary");
    const secondary = this.nextControl(active, canExtend);
    const stop = active ? btn("stop", "סיום חניה", "stop-circle-outline", "danger") : "";
    return main + `<div class="actions">${primary}${secondary}${stop}</div>`;
  }
  costs() {
    const s = (k) => this.sensor(k);
    const settled = this.attrs("sensor.cello_settled_today");
    if (!this.selectedReady) return heading("cash-clock", "היום עד כה", "אין נתונים זמינים לרכב.");
    return (
      heading(
        "cash-clock",
        "היום עד כה",
        this.vehicleTitle(this.vehicle) + (this.active ? " · כולל אומדן החניה הפעילה" : ""),
      ) +
      `<div class="totals"><b>${amount(s("today_cost"))}</b><span>${duration(s("today_duration"))}</span></div>` +
      summaryRow("חניה נוכחית", duration(s("current_duration")) + " · " + amount(s("current_cost"))) +
      summaryRow("חויב בפועל", duration(settled.seconds) + " · " + amount(s("settled_today"))) +
      `<div class="actions ledger">${btn("reportMonth", "הוצאות וחניות", "chart-bar", "soft")}${btn("limits", "מגבלות הוצאה", "wallet-outline")}</div>`
    );
  }
  car(vehicle) {
    return this.fleetData?.cars.find((c) => c.vehicle === vehicle);
  }
  otherOwner(vehicle) {
    const assigned = this.car(vehicle)?.assigned_user;
    return assigned && assigned !== this.fleetData.user_id;
  }
  vehicleTitle(vehicle) {
    const name = this.car(vehicle)?.nickname;
    return (name ? `<bdi>${esc(name)}</bdi> · ` : "") + plate(vehicle);
  }
  activeCars() {
    const selected = this.vehicle;
    const preferred = this.fleetData?.default_vehicle;
    const rows = this.sessions.filter((s) => this.vehicles.includes(s.vehicle));
    const extra = [];
    if (this.attrs("sensor.cello_auto_status").auth_issue ?? this.fleetData?.auth_issue)
      extra.push(
        '<p class="notice">יש להתחבר מחדש ל־Cello בהגדרות השילוב עם קוד SMS. עד לחידוש החיבור יש לבדוק את החניות באפליקציה.</p>',
      );
    if (rows.some((s) => s.vehicle !== selected) && ok(this.sensor("active_sessions"))) {
      const items = rows.map((s) => {
        const chosen = s.vehicle === selected;
        const auto = this.profile(s.vehicle);
        const warning =
          s.minutes_remaining <= +(this.attrs("binary_sensor.cello_expiring_soon").warning_minutes ?? 15);
        const location = place(s.location || s.zone);
        const renewal =
          {
            asking: "ממתינה לאישור",
            approved: "הארכה אושרה",
            reminded: auto.reminder_sent === false ? "ללא אישור" : "נשלחה תזכורת",
            skipped: "ללא הארכה",
            final: "סוף שעות התשלום",
            blocked: "נדרשת בדיקה",
          }[auto.status] || ((auto.plan_auto_extend ?? auto.enabled) ? "אישור בטלפון" : "ידני בלבד");
        return btn(
          "chooseCar",
          `<span>${this.vehicleTitle(s.vehicle)}<small>${esc(location)}</small></span>
          <span class="until${warning ? " soon" : ""}">עד ${clock(s.ends)}<small>${renewal}</small></span>`,
          chosen ? "check-circle" : "parking",
          "session",
          `${carId(s.vehicle)} aria-pressed="${chosen}"`,
        );
      });
      extra.push(`<nav aria-label="בחירת חניה פעילה">${items.join("")}</nav>`);
    }
    if (
      preferred &&
      preferred !== selected &&
      this.vehicles.includes(preferred) &&
      !this.pendingAction &&
      !rows.some((s) => s.vehicle === preferred)
    )
      extra.push(
        btn(
          "chooseCar",
          "מעבר לרכב הקבוע שלי · " + this.vehicleTitle(preferred),
          "star-outline",
          "flat",
          carId(preferred),
        ),
      );
    return extra.length ? `<div class="other-cars">${extra.join("")}</div>` : "";
  }
  async loadFleet(silent = false) {
    const request = (this.fleetRequest = {});
    if (!silent) this.show("הרכבים שלי", '<p role="status">בודק את רשימת הרכבים…</p>');
    try {
      const data = await this.read("fleet");
      if (request !== this.fleetRequest) return;
      this.fleetData = data;
    } catch (err) {
      if (request !== this.fleetRequest) return;
      this.fleetData = null;
      if (!silent)
        return this.drawFleet(err.message || "ניהול הרכבים אינו זמין. יש לבדוק את החיבור ואת הרשאות המנהל.");
    }
    if (silent) this.paint();
    else if (this.dialog.open) this.drawFleet();
  }
  drawFleet(error) {
    const fleet = this.fleetData;
    const rows = this.vehicles.map((vehicle) => {
      const car = this.car(vehicle);
      const selected = vehicle === this.vehicle;
      const session = this.sessions.find((s) => s.vehicle === vehicle);
      const auto = this.profile(vehicle);
      const plans = this.plans.filter((p) => p.vehicle === vehicle);
      const description = [
        session && "חניה עד " + clock(session.ends),
        (auto.plan_auto_extend ?? auto.enabled) && "בקשות הארכה בטלפון",
        car?.return_source && car.return_source !== "off" && "התראה בחזרה לרכב",
        this.plansReady &&
          !this.listError &&
          plans.length &&
          (plans.length === 1 ? "תזמון אחד" : plans.length + " תזמונים"),
        fleet?.default_vehicle === vehicle && "הרכב הקבוע שלי",
        this.otherOwner(vehicle) && "משויך למשתמש אחר",
        car?.totals?.today_seconds > 0 &&
          "היום " + duration(car.totals.today_seconds) + " · " + amount(car.totals.today_estimate),
      ].filter(Boolean);
      const select = btn(
        "chooseCar",
        `<span>${this.vehicleTitle(vehicle)}<small>${description.join(" · ") || (selected ? "מוצג בלוח" : "מעבר לרכב")}</small></span>`,
        selected ? "check-circle" : "car-outline",
        "flat",
        `${carId(vehicle)} aria-pressed="${selected}"`,
      );
      const manage = car
        ? btn(
            "manageCar",
            "",
            "cog-outline",
            "square",
            `${carId(vehicle)} aria-label="ניהול רכב ${esc(vehicle)}"`,
          )
        : "";
      return `<div class="car-row">${select}${manage}</div>`;
    });
    const pending = (fleet?.pending || []).map((car) =>
      summaryRow(plate(car.vehicle) + " " + esc(car.nickname), "ממתין לאישור Cello"),
    );
    this.show(
      "הרכבים שלי",
      (error ? `<p class="notice">${esc(error)}</p>` : "") +
        (fleet?.auth_issue ? '<p class="notice">נדרשת כניסה מחדש בהגדרות Cello עם קוד SMS.</p>' : "") +
        (rows.length
          ? "<p>בחירת רכב תעדכן את הלוח לכל המשתמשים בבית.</p>" + rows.join("")
          : "<p>אין רכבים זמינים לבחירה.</p>") +
        (pending.length ? "<h3>בקשות בהמתנה</h3>" + pending.join("") : ""),
      btn("refreshFleet", "רענון", "refresh") +
        (fleet && !fleet.auth_issue ? btn("addCar", "הוספת רכב", "plus", "primary") : ""),
    );
  }
  phoneLabel(phone) {
    return [phone.user_name, phone.phone_name].filter(Boolean).join(" · ");
  }
  manageCar(vehicle) {
    const car = this.car(vehicle);
    if (!car || !this.vehicles.includes(vehicle)) throw Error("הרכב אינו זמין. פתחו את רשימת הרכבים מחדש.");
    const { phones, default_vehicle, user_id } = this.fleetData;
    const unavailable = car.phone_id && !phones.some((phone) => phone.phone_id === car.phone_id);
    this.vehicleReview = null;
    this.vehicleDraft = {
      vehicle,
      selected: this.vehicle,
      owner: user_id,
      assigned: car.assigned_user,
      settings: carBinding(car),
      values: carBinding(car),
      preferred: default_vehicle,
      isDefault: default_vehicle === vehicle,
      locked: !!car.active || this.parked(vehicle) || (this.otherOwner(vehicle) && !unavailable),
    };
    this.drawCarSettings();
  }
  drawCarSettings(focus) {
    const draft = this.vehicleDraft;
    const { vehicle, values, locked } = draft;
    const car = this.car(vehicle);
    const { phones, people = [], auth_issue } = this.fleetData;
    const person = people.find((p) => p.person_id === values.person_id);
    const phone = phones.find((p) => p.phone_id === values.phone_id);
    const active = !!car.active || this.parked(vehicle);
    const enabled = this.profile(vehicle).enabled === true;
    const phoneOptions = [
      ["", "ללא שיוך"],
      ...(!phone && values.phone_id ? [[values.phone_id, "הטלפון המשויך אינו זמין"]] : []),
      ...phones.filter((p) => !person || person.user_id === p.user_id || values.phone_id === p.phone_id)
        .map((p) => [p.phone_id, this.phoneLabel(p)]),
    ];
    const personOptions = [
      ["", "ללא שיוך"],
      ...(!person && values.person_id ? [[values.person_id, "האדם המשויך אינו זמין"]] : []),
      ...people.map((p) => [p.person_id, p.name]),
    ];
    const mayDelete = car.removable && !active && !enabled && !auth_issue && !this.otherOwner(vehicle);
    const reason = active ? "הרכב בחניה פעילה." : enabled ? "בקשות הארכה בטלפון מופעלות לרכב." : car.reason;
    const scroll = focus && this.sheet.querySelector(".scroll")?.scrollTop;
    this.show(
      "ניהול רכב",
      `<div class="car-row"><span>${this.vehicleTitle(vehicle)}</span>${auth_issue || this.otherOwner(vehicle) ? "" : btn("renameCar", "עריכת כינוי", "pencil-outline", "flat", carId(vehicle))}</div>
      <label class="line"><input name="preferred" type="checkbox" ${draft.isDefault ? "checked" : ""}>הרכב הקבוע שלי</label>
      <h3>שיוך בבית החכם</h3>
      ${field("person_id", "אדם", personOptions, values.person_id)}
      ${field("phone", "טלפון להתראות", phoneOptions, values.phone_id)}
      ${active ? "<p>אפשר לשנות את השיוך בסיום החניה.</p>" : locked ? "<p>רק המשתמש המשויך לרכב יכול לשנות את השיוך.</p>" : ""}
      ${!phones.length || (person && !phones.some((p) => p.user_id === person.user_id))
        ? "<p>לא נמצא טלפון מתאים עם הרשאת התראות.</p>"
        : !active && !locked && (enabled || this.plans.some((p) => p.vehicle === vehicle))
          ? "<p>לרכב יש תזמון או בקשות הארכה. יש לבחור את הטלפון שכבר משמש אותם.</p>" : ""}
      ${this.returnControls(draft, person, phone)}
      <h3>בחשבון Cello</h3>
      ${mayDelete ? btn("deleteCar", "הסרה מהחשבון", "trash-can-outline", "flat danger", carId(vehicle)) : `<p>לא ניתן להסיר את הרכב כרגע. ${esc(reason)}</p>`}`,
      btn("fleetBack", "חזרה") + btn("reviewSettings", "בדיקת השינויים", "check", "primary"),
    );
    for (const key of ["phone", "person_id", "return_source", "bluetooth_id"]) {
      const control = this.sheet.querySelector(`[name=${key}]`);
      if (control) control.disabled = !!locked || (key === "return_source" && values.return_source === "off" &&
        (!person?.user_id || person.user_id !== phone?.user_id));
    }
    if (focus) {
      this.sheet.querySelector(".scroll").scrollTop = scroll || 0;
      this.sheet.querySelector(`[name=${focus}]`)?.focus?.({ preventScroll: true });
    }
  }
  returnControls(draft, person, phone) {
    const { vehicle, values } = draft;
    const source = values.return_source;
    const sources = ["off"];
    if (phone?.platform === "ios") sources.push("ios");
    if (phone?.platform === "android") sources.push("bluetooth", "android_auto");
    if (!sources.includes(source)) sources.push(source);
    let body = "<h3>חזרה לרכב</h3>" +
      field("return_source", "קבלת התראה בעת חיבור", sources.map((v) => [v, returnSources[v] || "לא זמין"]), source);
    if (!person?.user_id || person.user_id !== phone?.user_id)
      return body + "<p>להפעלת התראה בחרו אדם וטלפון של אותו משתמש. שיוך טלפון בלבד ממשיך לפעול להתראות הרגילות.</p>";
    if (source === "off") return body + "<p>אפשר לקבל הצעה לסיום חניה עם החיבור לרכב. החניה לא תסתיים אוטומטית.</p>";
    if (source === "ios") {
      const shortcut = (id, title, value) => `<div class="copy-row">
        <label>${title}<input readonly name="${id}" dir="ltr" value="${esc(value)}"></label>
        ${btn("copyConnection", "", "content-copy", "square", `data-id="${id}" aria-label="העתקת ${title}"`)}</div>`;
      body += `<details class="connect-guide" ${draft.settings.return_source !== "ios" ? "open" : ""}>
        <summary>הגדרת ״קיצורים״ באייפון</summary>
        <ol><li>באייפון המשויך צרו אוטומציה אישית באפליקציית ״קיצורים״. בחרו CarPlay רק אם האייפון מתחבר כך לרכב אחד בלבד. לכמה רכבים בחרו בכל אוטומציה את מכשיר ה־Bluetooth של הרכב המתאים לפי שמו.</li>
        <li>בחרו ״הפעלה מיידית״ (Run Immediately).</li>
        <li>הוסיפו את הפעולה Perform Action של Home Assistant בחשבון המשויך לרכב. בחרו את השרת של הבית והזינו את הפרטים הבאים.</li></ol>
        ${shortcut("connectionAction", "שם הפעולה", "cello.car_connected")}
        ${shortcut("connectionData", "נתוני הפעולה (JSON)", JSON.stringify({ vehicle }))}
        <p class="copy-status" aria-live="polite"></p></details>`;
    } else if (source === "bluetooth") {
      const devices = phone.bluetooth_devices || [];
      const choices = [["", "בחרו מכשיר"], ...devices.map((d) => [d.id, d.name])];
      if (values.bluetooth_id && !devices.some((d) => d.id === values.bluetooth_id))
        choices.push([values.bluetooth_id, "המכשיר המשויך אינו זמין"]);
      body += field("bluetooth_id", "מכשיר Bluetooth של הרכב", choices, values.bluetooth_id);
      body += phone.bluetooth_available && devices.length
        ? "<p>בחרו את המכשיר הקבוע ברכב הזה. חיבור לאוזניות או למכשיר אחר לא יפעיל את ההתראה.</p>"
        : '<p class="notice">ב־Android הפעילו את חיישן Bluetooth Connection באפליקציית Home Assistant, אפשרו גישה למכשירים בקרבת מקום וחברו את הטלפון לרכב. רעננו את רשימת הרכבים.</p>';
    } else if (source === "android_auto") {
      body += '<p class="notice">השתמשו ב־Android Auto רק אם הטלפון מתחבר כך לרכב הזה בלבד. אם הטלפון משמש כמה רכבים, בחרו מכשיר Bluetooth מסוים.</p>';
      if (!phone.android_auto_available)
        body += "<p>הפעילו את חיישן Android Auto באפליקציית Home Assistant ורעננו את רשימת הרכבים.</p>";
    }
    return body + `<p class="explain">${returnPrompt}</p>`;
  }
  async copyConnection(id) {
    const draft = this.vehicleDraft;
    if (draft?.values?.return_source !== "ios" || draft.selected !== this.vehicle ||
        !["connectionAction", "connectionData"].includes(id)) throw Error("יש לפתוח את הגדרות החיבור מחדש.");
    const input = this.sheet.querySelector(`[name=${id}]`);
    const status = this.sheet.querySelector(".copy-status");
    if (!input || !status) return;
    try {
      await navigator.clipboard.writeText(input.value);
      status.textContent = "הועתק ללוח.";
    } catch {
      input.focus();
      input.select();
      status.textContent = "הטקסט נבחר. בחרו ״העתקה״ בתפריט המכשיר.";
    }
  }
  changeBinding(el) {
    const draft = this.vehicleDraft;
    if (!draft?.values || this.vehicleReview || draft.locked || draft.selected !== this.vehicle)
      throw Error("השיוך אינו זמין לשינוי.");
    const { values } = draft;
    draft.isDefault = this.sheet.querySelector("[name=preferred]").checked;
    if (el.name === "person_id") {
      const person = this.fleetData.people?.find((p) => p.person_id === el.value);
      const phone = this.fleetData.phones.find((p) => p.phone_id === values.phone_id);
      if (person && person.user_id !== phone?.user_id) values.phone_id = "";
    }
    const key = el.name === "phone" ? "phone_id" : el.name;
    if (values[key] === el.value) return;
    values[key] = el.value;
    if (key === "phone_id" && !el.value) values.person_id = "";
    if (key === "person_id" || key === "phone_id") values.return_source = "off";
    if (key !== "bluetooth_id") values.bluetooth_id = "";
    this.drawCarSettings(el.name);
  }
  reviewSettings() {
    const draft = this.vehicleDraft;
    if (!draft?.values || draft.selected !== this.vehicle) throw Error("בחירת הרכב השתנתה. פתחו את ההגדרות מחדש.");
    const { vehicle, settings, values } = draft;
    const preferred = this.sheet.querySelector("[name=preferred]").checked;
    draft.isDefault = preferred;
    const data = { vehicle };
    let changes = "";
    if (preferred !== (draft.preferred === vehicle)) {
      data.default_vehicle = preferred;
      changes += summaryRow("הרכב הקבוע שלי", preferred ? plate(vehicle) : "ביטול הבחירה");
    }
    for (const key of Object.keys(settings)) {
      const name = key === "phone_id" ? "phone" : key;
      values[key] = this.sheet.querySelector(`[name=${name}]`)?.value ?? values[key];
    }
    let details;
    if (Object.keys(settings).some((key) => values[key] !== settings[key])) {
      if (draft.locked || this.parked(vehicle)) throw Error("אי אפשר לשנות כעת את שיוך הרכב.");
      Object.assign(data, values);
      details = bindingDetails(this.fleetData, data);
      changes += summaryRow("אדם", esc(details.person || "ללא שיוך")) +
        summaryRow("טלפון להתראות", esc(details.phone || "ללא שיוך")) +
        summaryRow("חזרה לרכב", returnSources[values.return_source]) +
        (details.device ? summaryRow("מכשיר Bluetooth", esc(details.device)) : "") +
        (values.return_source !== "off" ? `<p class="explain">${returnPrompt}</p>` : "");
      if (values.phone_id !== settings.phone_id)
        changes += details.phone
          ? "<p>רק המשתמש המשויך יוכל לנהל את החניה לרכב הזה.</p>"
          : "<p>הגבלת הניהול למשתמש המשויך תוסר.</p>";
    }
    if (!changes) throw Error("לא נעשו שינויים בהגדרות הרכב.");
    this.vehicleReview = { data, draft, details };
    this.confirm(
      "אישור הגדרות רכב",
      summaryRow("רכב", this.vehicleTitle(vehicle)) +
        changes +
        '<p class="explain">ההגדרות יישמרו בבית החכם. החניות הקיימות לא ישתנו.</p>',
      "saveSettings",
      "שמירת הגדרות",
      "primary",
      "settingsBack",
    );
  }
  async saveSettings() {
    const review = this.vehicleReview;
    this.vehicleReview = null;
    if (!review || review.draft.selected !== this.vehicle)
      throw Error("בחירת הרכב השתנתה. יש לבדוק את ההגדרות מחדש.");
    const { data, draft, details } = review;
    const current = await this.read("fleet");
    const car = current.cars.find((c) => c.vehicle === data.vehicle);
    if (
      !car || this.vehicleDraft !== draft ||
      this.vehicle !== draft.selected || current.user_id !== draft.owner || car.assigned_user !== draft.assigned ||
      current.default_vehicle !== draft.preferred ||
      Object.entries(carBinding(car)).some(([key, value]) => value !== draft.settings[key]) ||
      (details && (car.active || this.parked(data.vehicle) ||
        JSON.stringify(bindingDetails(current, data)) !== JSON.stringify(details))) ||
      !this.dialog.open
    )
      throw Error("הגדרות הרכב השתנו. יש לפתוח את הרשימה מחדש.");
    const result = await this.read("vehicle_settings", { ...data, confirm: true });
    if (!result?.verified || result.vehicle !== data.vehicle)
      throw Error("לא ניתן לאמת את שמירת ההגדרות. בדקו את פרטי הרכב.");
    await this.loadFleet();
  }
  editCar(vehicle) {
    const car = this.car(vehicle);
    if (vehicle && !car) throw Error("הרכב אינו זמין. יש לרענן את הרשימה.");
    this.vehicleDraft = { vehicle, selected: this.vehicle, nickname: car?.nickname || "" };
    this.drawCarForm();
  }
  drawCarForm() {
    const { vehicle, number, nickname } = this.vehicleDraft;
    const add = !vehicle;
    this.show(
      add ? "הוספת רכב ל־Cello" : "עריכת כינוי ב־Cello",
      (add
        ? `<label>מספר רישוי<input name="plate" dir="ltr" inputmode="numeric" autocomplete="off" maxlength="12" value="${esc(number)}" placeholder="5–8 ספרות" required></label>`
        : summaryRow("מספר רישוי", plate(vehicle))) +
        `<label>כינוי הרכב<input name="nickname" dir="auto" autocomplete="off" maxlength="32" value="${esc(nickname)}"></label>
      <p>בשלב הבא יוצגו הפרטים לאישור לפני שליחה ל־Cello.</p>`,
      btn(add ? "fleetBack" : "settingsBack", "חזרה") + btn("reviewCar", "בדיקת פרטים", "check", "primary"),
    );
  }
  async reviewCar(remove) {
    const draft = this.vehicleDraft;
    if (!draft || draft.selected !== this.vehicle) throw Error("בחירת הרכב השתנתה. יש לפתוח את הרשימה מחדש.");
    const operation = remove ? "delete" : draft.vehicle ? "rename" : "add";
    const vehicle = draft.vehicle || this.sheet.querySelector("[name=plate]").value.replace(/[- ]/g, "");
    const car = this.car(vehicle);
    const data = { operation, vehicle };
    if (operation === "add") {
      if (!/^\d{5,8}$/.test(vehicle)) throw Error("יש להזין מספר רישוי בן 5 עד 8 ספרות.");
      if (car || this.fleetData.pending?.some((p) => p.vehicle === vehicle))
        throw Error("הרכב כבר רשום בחשבון או ממתין לאישור.");
      draft.number = vehicle;
    } else if (!car) throw Error("הרכב לא נמצא בחשבון. יש לרענן את הרשימה.");
    if (remove) {
      if (!car.removable || this.parked(vehicle) || this.profile(vehicle).enabled)
        throw Error("לא ניתן להסיר את הרכב כרגע. יש לבדוק את החניות ואת הגדרות בקשות ההארכה.");
    } else {
      draft.nickname = data.nickname = this.sheet.querySelector("[name=nickname]").value.trim();
      if (data.nickname.length > 32) throw Error("הכינוי מוגבל ל־32 תווים.");
      if (car && data.nickname === (car.nickname || "")) throw Error("כינוי הרכב לא השתנה.");
    }
    const response = await this.read("vehicle_preview", data);
    if (!this.dialog.open || draft !== this.vehicleDraft) return;
    if (
      !response?.preview_id ||
      response.vehicle !== vehicle ||
      response.operation !== operation ||
      draft.selected !== this.vehicle
    )
      throw Error("פרטי הרכב השתנו. יש לרענן ולבדוק מחדש.");
    this.vehicleReview = { ...response, selected: draft.selected };
    this.confirm(
      { add: "אישור הוספת רכב", rename: "אישור שינוי כינוי", delete: "הסרת רכב מ־Cello" }[operation],
      summaryRow("מספר רישוי", plate(vehicle)) +
        (operation === "rename" ? summaryRow("כינוי נוכחי", esc(car.nickname || "ללא כינוי")) : "") +
        summaryRow(
          operation === "rename" ? "כינוי חדש" : "כינוי",
          esc((remove ? car.nickname : response.nickname) || "ללא כינוי"),
        ) +
        (remove
          ? '<p class="notice">הרכב יוסר מחשבון Cello לכל המשתמשים. להסרה יש להזין שוב את מספר הרישוי.</p><label>אימות מספר רישוי<input name="verifyPlate" dir="ltr" inputmode="numeric" autocomplete="off" maxlength="12" required></label>'
          : "") +
        (response.message ? `<p class="explain">${esc(response.message)}</p>` : ""),
      "saveCar",
      { add: "הוספה ל־Cello", rename: "שמירת כינוי ב־Cello", delete: "הסרה מ־Cello" }[operation],
      remove ? "danger" : "primary",
      remove ? "settingsBack" : "carBack",
    );
  }
  async saveCar() {
    const review = this.vehicleReview;
    if (!review?.preview_id || review.selected !== this.vehicle)
      throw Error("בחירת הרכב השתנתה. יש לפתוח את הרשימה מחדש.");
    if (review.operation === "delete") {
      if (this.parked(review.vehicle) || this.profile(review.vehicle).enabled)
        throw Error("מצב הרכב השתנה. יש לרענן את הרשימה.");
      if (this.sheet.querySelector("[name=verifyPlate]").value.replace(/[- ]/g, "") !== review.vehicle)
        throw Error("מספר הרישוי אינו תואם לרכב שמיועד להסרה.");
    }
    this.vehicleReview = null;
    const result = await this.read("vehicle_commit", { preview_id: review.preview_id, confirm: true });
    if (result?.vehicle !== review.vehicle || (!result?.verified && !result?.pending))
      throw Error(result?.message || "לא ניתן לאמת את הפעולה. בדקו את רשימת הרכבים ב־Cello.");
    this.show(
      result.pending ? "הבקשה ממתינה לאישור" : "השינוי אומת מול Cello",
      summaryRow("מספר רישוי", plate(review.vehicle)) + `<p class="explain">${esc(result.message)}</p>`,
      btn("fleet", "הרכבים שלי", "car-multiple", "primary"),
    );
    await this.loadFleet(true);
  }
  async journal() {
    const title = "יומן פעולות וחיבור";
    this.show(title, '<p role="status">טוען את היומן…</p>');
    const { status, last_ok, since, alerts, entries } = await this.read("get_journal");
    if (!this.dialog.open) return;
    const text =
      status === "online" ? "מחובר ל־Cello" : status === "offline" ? "אין חיבור ל־Cello" : "החיבור טרם אומת";
    const labels = {
      ok: ["check-circle-outline", "הצלחה"],
      warning: ["alert-outline", "לתשומת לב"],
      error: ["alert-circle-outline", "שגיאה"],
      info: ["information-outline", "עדכון"],
    };
    const log = entries.map((entry) => {
      const [sym, label] = Object.hasOwn(labels, entry.status) ? labels[entry.status] : labels.info;
      return `<li class="${esc(entry.status)}"><span role="img" aria-label="${label}">${icon(sym)}</span>
        <div>${esc(entry.label)}<small>${when(entry.at)}</small></div></li>`;
    });
    this.show(
      title,
      heading(
        status === "online" ? "cloud-check-outline" : "cloud-alert-outline",
        text,
        last_ok ? "בדיקה מוצלחת אחרונה " + when(last_ok) : "טרם התקבל עדכון",
      ) +
        (status === "offline"
          ? `<p class="notice">החיבור נותק${since ? " ב־" + when(since) : ""}. בדקו את החניה ישירות ב־Cello.</p>`
          : "") +
        `<p class="note">${alerts ? "התראות ניתוק בזמן חניה נשלחות לטלפון המקושר." : "אין טלפון מקושר להתראות ניתוק."}</p>
        <h3>פעולות ואימותים</h3>` +
        (log.length ? `<ol class="journal">${log.join("")}</ol>` : "<p>עדיין אין פעולות ביומן.</p>"),
      btn("journal", "רענון היומן", "refresh", "soft"),
    );
  }
  async loadReport(period) {
    const vehicle = this.dialog.open && this.report ? this.report.vehicle : this.vehicle;
    if (!ok(vehicle)) throw Error("יש לבחור רכב להצגת ההוצאות.");
    const custom = period === "custom";
    const { start, end } = custom
      ? {
          start: this.sheet.querySelector("[name=reportFrom]").value,
          end: this.sheet.querySelector("[name=reportTo]").value,
        }
      : periodDates(period);
    if (!start || !end || start > end || end > dateAt(Date.now()))
      throw Error("בחרו טווח תאריכים תקין עד היום.");
    if (Date.parse(end) - Date.parse(start) >= 93 * dayLength) throw Error("אפשר להציג עד 93 ימים בכל פעם.");
    this.report = { vehicle, period, start, end };
    this.drawReport(true);
    const result = await this.read("history_report", { vehicle, start, end });
    if (!this.dialog.open) return;
    this.report.result = result;
    this.drawReport();
  }
  drawReport(loading = false, filtering = false) {
    const { vehicle, period, start, end, result } = this.report;
    const selected = filtering ? "custom" : period;
    const tabs = [
      ["reportWeek", "השבוע", "week"],
      ["reportMonth", "החודש", "month"],
      ["reportFilter", "לפי תאריך", "custom"],
    ]
      .map(([key, label, name]) =>
        btn(
          key,
          result?.[name] ? `<span>${label}<small>${amount(result[name].amount)}</small></span>` : label,
          "",
          selected === name ? "chosen" : "",
          `aria-pressed="${selected === name}"`,
        ),
      )
      .join("");
    let body = `<div class="segmented periods">${tabs}</div>`;
    if (selected === "custom") {
      const dateInput = (name, label, value) =>
        `<label>${label}<input name="${name}" type="date" value="${esc(value)}" max="${dateAt(Date.now())}" required></label>`;
      body += `<div class="row">${dateInput("reportFrom", "מתאריך", start)}${dateInput("reportTo", "עד תאריך", end)}</div>
        <div class="range-filter"><small>עד 93 ימים בכל פעם</small>${btn("reportApply", "הצגה", "calendar-search", "soft")}</div>`;
    }
    if (loading) body += '<p class="note" role="status">בודק חיובים מול Cello…</p>';
    else if (!filtering && result) {
      const { total, rows } = result;
      body += `<div class="expense-summary">
        <p>${this.vehicleTitle(vehicle)} · <bdi>${shortDate(start)}–${shortDate(end)}</bdi> · לפי יום סיום החניה</p>
        <div class="totals"><b>${amount(total.amount)}</b><span>${duration(total.seconds)}</span></div>
        <p>חיובי כחול־לבן לפי הדוח של Cello. חניה פעילה אינה נכללת.</p>
      </div>`;
      if (total.amount == null)
        body += '<p class="notice">חסר מידע על אחד החיובים. הסכום הכולל אינו זמין.</p>';
      body += expenseChart(result.days);
      if (!rows.length)
        body += '<p class="explain">אין חניות שהסתיימו בטווח הזה. אפשר לבחור תאריכים אחרים.</p>';
      else {
        let lastDate = "";
        body += `<h3>חניות שהסתיימו (${esc(total.count)})</h3>`;
        for (const row of rows) {
          const day = dateAt(row.end);
          if (day !== lastDate) {
            lastDate = day;
            body += `<p class="expense-date">${fmt(day, { weekday: "short", day: "numeric", month: "long", year: "numeric" })}</p>`;
          }
          const time =
            dateAt(row.start) === day
              ? `<bdi>${clock(row.start)}–${clock(row.end)}</bdi>`
              : `מ־${shortDate(row.start)} ב־${clock(row.start)} עד ${clock(row.end)}`;
          body += `<div class="expense-line"><div><strong>${esc(row.location || "חניה ברחוב")}</strong>
            <small>${time} · ${duration(row.seconds)}</small></div><b>${amount(row.amount)}</b></div>`;
        }
      }
    }
    this.show("הוצאות וחניות", body);
  }
  async editLimits() {
    const vehicle = this.vehicle;
    if (!ok(vehicle)) throw Error("יש לבחור רכב לניהול המגבלות.");
    this.show("מגבלות הוצאה", '<p role="status">טוען מגבלות…</p>');
    const { daily, monthly } = await this.read("preferences", { vehicle });
    if (!this.dialog.open) return;
    this.limits = { vehicle, daily, monthly };
    this.drawLimits(this.limits);
  }
  drawLimits({ vehicle, daily, monthly }) {
    const input = (key, text, val) =>
      `<label>${text} (₪)<input type="text" dir="ltr" inputmode="decimal" autocomplete="off" name="${key}" value="${esc(val)}"></label>`;
    this.show(
      "מגבלות הוצאה",
      `<p>חניה בכחול־לבן · ${this.vehicleTitle(vehicle)}</p>
      <div class="row caps">${input("dailyCap", "ליום", daily)}${input("monthlyCap", "לחודש", monthly)}</div>
      <p>להסרת מגבלה הזינו 0 בשדה המתאים.</p>
      <p class="explain">לפני הפעלה או הארכה דרך הבית החכם נבדק הצפי למלוא החיוב. אם הוא יחרוג מהמגבלה או שלא ניתן לחשב אותו, הפעולה תיחסם. זה חל גם על תזמונים והארכות שאושרו בטלפון.</p>
      <p class="note">המגבלה אינה מסיימת חניה קיימת. פעולות ישירות ב־Cello אינן נחסמות. חיובים עשויים להתעדכן באיחור.</p>`,
      btn("reviewLimits", "בדיקת השינוי", "wallet-outline", "primary"),
    );
  }
  reviewLimits() {
    const { vehicle } = this.limits;
    if (vehicle !== this.vehicle) throw Error("בחירת הרכב השתנתה. יש לפתוח את המגבלות מחדש.");
    const daily = limitValue(this.sheet.querySelector("[name=dailyCap]").value);
    const monthly = limitValue(this.sheet.querySelector("[name=monthlyCap]").value);
    if (daily === this.limits.daily && monthly === this.limits.monthly) throw Error("המגבלות לא השתנו.");
    this.pendingLimits = { vehicle, daily, monthly };
    this.show(
      "אישור מגבלות הוצאה",
      summaryRow("רכב", esc(vehicle)) +
        summaryRow("ליום", daily ? amount(daily) : "ללא מגבלה") +
        summaryRow("לחודש", monthly ? amount(monthly) : "ללא מגבלה") +
        '<p class="notice">השינוי ייכנס לתוקף מיד ויחול גם על תזמונים קיימים והארכות שאושרו בטלפון.</p>',
      btn("editLimits", "עריכה") + btn("saveLimits", "שמירת מגבלות", "", "primary"),
    );
  }
  async loadAccount(changeMonth = false, refresh = false) {
    const previous = changeMonth || refresh ? this.account : null;
    const vehicle = previous?.vehicle ?? this.vehicle;
    if (!ok(vehicle)) throw Error("יש לבחור רכב להצגת החיובים.");
    if (vehicle !== this.vehicle) throw Error(checkoutStale);
    const month = changeMonth ? this.sheet.querySelector("[name=accountMonth]").value : previous?.month ?? monthAt();
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(month) || month < "2000-01" || month > monthAt())
      throw Error("בחרו חודש מינואר 2000 ועד החודש הנוכחי.");
    const account = this.account = { vehicle, month, tab: previous?.tab ?? "lots", owner: this.ha.user?.id };
    this.drawAccount(true);
    const result = await this.read("account_report", { vehicle, month });
    if (!this.dialog.open || this.account !== account) return;
    this.account.result = result;
    this.drawAccount();
  }
  chargeList(title, items, active = false) {
    const heading = `<h3>${title}</h3>`;
    if (!Array.isArray(items)) return heading + "<p>המידע אינו זמין כרגע ב־Cello.</p>";
    if (!items.length)
      return heading + (active ? "<p>אין חניה פעילה בחניון.</p>" : "<p>לא נמצאו חיובים לחודש הזה.</p>");
    return (
      heading +
      items
        .map((item) => {
          const time = [item.start, item.end]
            .filter((t) => t && Number.isFinite(Date.parse(t)))
            .map(when)
            .join(" עד ");
          return `<div class="expense-line bill"><div><strong>${esc(item.location || (active ? "חניון" : "חיוב"))}</strong>
        ${time ? `<small>${time}</small>` : ""}</div>${active ? "" : `<b>${amount(item.amount)}</b>`}</div>`;
        })
        .join("")
    );
  }
  documentList({ invoices, pdf }, month) {
    let body = `<p>הדוח מתייחס לכל החשבון וכולל גם עסקאות של רכבים נוספים. הוא אינו קבלה.</p>
      <h3>דוח חודשי</h3>`;
    body +=
      pdf === true
        ? btn("getReport", "הכנת דוח להורדה", "file-pdf-box", "soft")
        : "<p>אין דוח זמין להורדה לחודש הזה.</p>";
    body += `<h3>חשבוניות לשנת ${esc(month.slice(0, 4))}</h3>`;
    if (!Array.isArray(invoices)) return body + "<p>רשימת החשבוניות אינה זמינה כרגע ב־Cello.</p>";
    if (!invoices.length) return body + "<p>לא נמצאו חשבוניות לשנה הזאת.</p>";
    return (
      body +
      invoices
        .map((doc) => {
          const status = doc.paid === true ? "שולם" : doc.paid === false ? "טרם שולם" : "";
          const link =
            doc.available === true && Number.isInteger(doc.index)
              ? btn("getInvoice", "הכנה להורדה", "download-outline", "flat", `data-id="${doc.index}"`)
              : "";
          return `<div class="expense-line bill"><div><strong>${calendarStamp(doc.date) || "חשבונית"}</strong>
        <small>${amount(doc.amount)}${status ? " · " + status : ""}</small></div>${link}</div>`;
        })
        .join("")
    );
  }
  drawAccount(loading = false) {
    this.checkout = null;
    this.releaseDocument();
    const { vehicle, month, tab, result } = this.account;
    const tabs = Object.entries(accountTabs)
      .map(([key, label]) =>
        btn(
          "accountTab",
          label,
          "",
          tab === key ? "chosen" : "",
          `data-id="${key}" aria-pressed="${tab === key}"`,
        ),
      )
      .join("");
    let body = `<div class="segmented periods">${tabs}</div>`;
    if (tab !== "docs" && !loading) {
      body += `<div class="checkout-head">${icon("car-outline")}${this.vehicleTitle(vehicle)}</div>`;
      if (this.otherOwner(vehicle)) body += "<p>ניהול השירותים זמין למשתמש המשויך לרכב.</p>";
      else {
        const controls = Object.entries(checkoutSections)
          .filter(([, view]) => view.tab === tab)
          .map(([section, view]) => btn("checkoutOptions", view.title, view.icon, "soft", `data-id="${section}"`));
        body += `<div class="actions ledger">${controls.join("")}</div>`;
      }
    }
    const monthFilter = `<div class="query billing"><label>חודש חיוב<input type="month" dir="ltr" name="accountMonth" value="${esc(month)}" placeholder="YYYY-MM" min="2000-01" max="${monthAt()}" required></label>
        ${btn("accountMonth", "הצגה", "calendar-search", "soft")}</div>
        <p class="expense-date">${fmt(month + "-01", { month: "long", year: "numeric" })}${tab === "docs" ? " · כל החשבון" : ""}</p>`;
    if (loading) body += '<p class="note" role="status">טוען את נתוני החשבון…</p>';
    else if (result) {
      if (tab === "docs") body += monthFilter + this.documentList(result, month);
      else if (tab === "lots") {
        body +=
          summaryRow("שירות חניונים בחשבון", enrollment(result.lot_service)) +
          summaryRow(
            "מנויים בכל החשבון",
            Number.isInteger(result.lot_subscriptions) ? result.lot_subscriptions : "—",
          ) +
          this.chargeList("חניה בחניון כעת", result.active_lots, true) +
          monthFilter +
          this.chargeList("חיובי חניונים", result.lots);
      } else {
        const registered = result.toll_registered;
        const roads = Array.isArray(result.roads)
          ? result.roads.map((r) => summaryRow(esc(r.name), esc(r.status || "לא ידוע"))).join("")
          : "";
        body +=
          summaryRow("שירות הנתיב המהיר", enrollment(result.fast_lane_service)) +
          summaryRow(
            "רכב ברשימת האגרות",
            registered === true ? "מופיע" : registered === false ? "אינו מופיע" : "לא ידוע",
          ) +
          roads +
          "<p>הופעה ברשימה אינה מאשרת כיסוי לנסיעה. בדקו את תנאי השירות לפני הנסיעה.</p>" +
          monthFilter +
          this.chargeList("חיובי כבישי אגרה", result.tolls);
      }
    }
    this.show("שירותי Cello", body, tab === "lots" ? btn("lotSearch", "חיפוש חניון", "magnify", "soft") : "");
  }
  checkCheckout(flow) {
    if (
      !flow || !this.dialog.open || flow !== this.checkout ||
      !flow.account || flow.account !== this.account ||
      !Object.hasOwn(checkoutSections, flow.section) || checkoutSections[flow.section].tab !== this.account.tab ||
      !ok(this.vehicle) || this.vehicle !== this.account.vehicle || this.otherOwner(this.vehicle) ||
      this.account.owner !== this.ha.user?.id || this.fleetData?.auth_issue
    )
      throw Error(checkoutStale);
  }
  async checkoutOptions(section, query = "") {
    const flow = this.checkout = { account: this.account, section, query, offers: [] };
    this.checkCheckout(flow);
    const { vehicle } = flow.account;
    const title = checkoutSections[section].title;
    const back = btn("accountBack", "חזרה לשירותים", "chevron-right");
    let body = `<div class="checkout-head">${icon("car-outline")}${this.vehicleTitle(vehicle)}</div>`;
    if (section !== "tolls") {
      if (section === "payment")
        body += '<p class="checkout-hint">בחרו את החניון שבו אתם חונים עכשיו. לפי החניון אפשר לשלם באמצעות מספר הרכב, קוד QR או ברקוד על הכרטיס.</p>';
      body += `<div class="query"><label>שם חניון או כתובת<input type="search" name="checkoutQuery" minlength="2" maxlength="64" autocomplete="off" value="${esc(query)}"></label>
        ${btn("searchCheckout", "חיפוש", "magnify", "soft")}</div>`;
      if (query)
        body += btn("checkoutOptions", section === "payment" ? "חניות פעילות" : "לכל המנויים", checkoutSections[section].icon, "flat", `data-id="${section}"`);
    }
    this.show(title, body + '<p role="status">בודק את האפשרויות ב־Cello…</p>', back);
    const response = await this.read("checkout_options", { vehicle, section, ...(query && { query }) });
    if (!this.dialog.open || flow !== this.checkout) return;
    this.checkCheckout(flow);
    if (!Array.isArray(response?.items)) throw Error("לא ניתן לקרוא את אפשרויות השירות כרגע.");
    if (!response.items.length)
      body += `<p class="explain">${{
        payment: query
          ? "לא נמצאו חניונים מתאימים. בדקו את התשלום בחניון לפני היציאה."
          : "אין כרגע חניה זמינה לתשלום ברשימה. אפשר לחפש את החניון לפי שם או כתובת.",
        subscriptions: query ? "לא נמצאו מנויים מתאימים. נסו שם חניון או כתובת אחרת." : "לא נמצאו מנויים זמינים לרכב הזה.",
        tolls: "אין כרגע אפשרויות לניהול מנויים לרכב הזה.",
      }[section]}</p>`;
    for (const item of response.items) {
      body += `<article class="checkout-item"><strong>${esc(item.title)}</strong><p>${esc(item.detail)}</p>`;
      for (const offer of item.offers || []) {
        if (!hasText(offer?.option_id) || !validCheckout(offer, section)) {
          body += '<p class="warn">פרטי הפעולה אינם מלאים. יש לבדוק אותם ב־Cello.</p>';
          continue;
        }
        // Keep option and approval tokens out of the rendered markup.
        const index = flow.offers.push(offer) - 1;
        const includeTitle = offer.title !== item.title && !(section === "payment" && offer.title.startsWith(item.title + " · "));
        const detail = [includeTitle && esc(offer.title), esc(offer.recurring)].filter(Boolean);
        const prompt = offer.ticket_type ? "סריקת " + ticketKinds[offer.ticket_type] : esc(offer.label);
        const symbol = offer.ticket_type ? (offer.ticket_type === "qr" ? "qrcode-scan" : "barcode-scan") : "";
        const label = `<span class="grow">${prompt}${detail.length ? `<small>${detail.join(" · ")}</small>` : ""}</span>`;
        const price = offer.amount === null ? "" : amount(offer.amount);
        body += btn("reviewCheckout", label + price + icon("chevron-left"), symbol, "soft checkout-option", `data-id="${index}"`);
      }
      body += "</article>";
    }
    this.show(title, body, back);
  }
  searchCheckout() {
    const flow = this.checkout;
    this.checkCheckout(flow);
    if (flow.section === "tolls" || flow.review) throw Error(checkoutStale);
    const query = this.sheet.querySelector("[name=checkoutQuery]").value.trim();
    if (query.length < 2 || query.length > 64) throw Error("הזינו שם חניון או כתובת באורך 2 עד 64 תווים.");
    return this.checkoutOptions(flow.section, query);
  }
  showTicket(flow, offer) {
    flow.ticket = offer;
    const kind = ticketKinds[offer.ticket_type];
    const pick = (capture) => `<label class="ticket-picker">
      ${icon(capture ? "camera-outline" : "image-outline")}${capture ? "צילום כרטיס" : "בחירה מהגלריה"}
      <input type="file" name="${capture ? "ticketCamera" : "ticketPhoto"}" accept="image/*" ${capture ? 'capture="environment"' : ""}>
    </label>`;
    this.show(
      "סריקת " + kind,
      summaryRow("רכב", this.vehicleTitle(flow.account.vehicle)) +
        summaryRow("חניון", esc(offer.title)) +
        `<p class="explain">צלמו את הקוד בשלמותו כשהכרטיס ישר ובתאורה טובה. התמונה נשארת במכשיר. רק הקוד מועבר ל־Home Assistant להצגת התנאים לפני אישור התשלום.</p>
        <div class="ticket-pickers">${pick(true)}${pick(false)}</div>
        <details><summary>הקלדה או הדבקה של הקוד</summary>
          <label>הקוד שעל הכרטיס<textarea name="ticketCode" dir="ltr" rows="2" autocomplete="off" autocorrect="off" autocapitalize="none" spellcheck="false"></textarea></label>
          <p class="checkout-hint">הזינו את הקוד בדיוק כפי שהופיע, כולל אפסים בתחילתו. אם נדרשת גם שעת כניסה, בדקו את הכרטיס ב־Cello לפני התשלום.</p>
          ${btn("enterTicket", "הצגת פרטי התשלום", "chevron-left", "soft")}
        </details><p class="ticket-status" aria-live="polite"></p>`,
      btn("ticketBack", "חזרה לחניונים", "chevron-right"),
    );
  }
  async decodeTicketImage(file, kind) {
    const { decodeTicket } = await import("/cello-static/ticket-reader.js?v=0.8.1");
    return decodeTicket(file, kind);
  }
  async readTicket(input) {
    const flow = this.checkout;
    this.checkCheckout(flow);
    const offer = flow.ticket;
    if (!offer || flow.review || flow.section !== "payment") throw Error(checkoutStale);
    const manual = this.sheet.querySelector("[name=ticketCode]");
    const status = this.sheet.querySelector(".ticket-status");
    if (!manual || !status) throw Error(checkoutStale);
    const error = this.sheet.querySelector('.error[role="alert"]');
    if (error) error.hidden = true;
    let code;
    if (input) {
      if (input !== this.sheet.querySelector(`[name=${input.name}]`)) throw Error(checkoutStale);
      const file = input.files?.[0];
      input.value = "";
      if (!file) return;
      manual.value = "";
      status.textContent = "קורא את הקוד במכשיר…";
      try {
        code = await this.decodeTicketImage(file, offer.ticket_type);
      } catch {
        throw Error("לא ניתן לקרוא את הכרטיס. נסו תמונה ברורה של קוד אחד או הדביקו את הקוד.");
      } finally {
        status.textContent = "";
      }
    } else {
      code = manual.value;
      manual.value = "";
    }
    if (typeof code !== "string" || !/^[!-~]{4,512}$/.test(code))
      throw Error("יש להזין קוד כרטיס באורך 4 עד 512 תווים ללא רווחים.");
    this.checkCheckout(flow);
    if (flow.ticket !== offer || flow.review) throw Error(checkoutStale);
    status.textContent = "מכין את פרטי התשלום…";
    const suffix = code.slice(code.length >= 8 ? -4 : -2);
    const started = Date.now();
    let review;
    try {
      // Keep the ticket out of HA service calls, event payloads and rendered HTML.
      review = await this.ha.callWS({
        type: "cello/review_ticket",
        vehicle: flow.account.vehicle,
        option_id: offer.option_id,
        code,
      });
    } catch {
      throw Error("לא ניתן להכין את פרטי הכרטיס. חזרו לרשימת החניונים ובחרו מחדש.");
    } finally {
      status.textContent = "";
    }
    if (!this.dialog.open || flow !== this.checkout) return this.discardCheckout(flow, review);
    try {
      if (review?.ticket_suffix !== suffix || flow.ticket !== offer) throw Error(checkoutStale);
      this.showCheckoutReview(flow, offer, review, started);
    } catch (err) {
      await this.discardCheckout(flow, review);
      throw err;
    }
  }
  async reviewCheckout(id) {
    const flow = this.checkout;
    this.checkCheckout(flow);
    const offer = /^(0|[1-9]\d*)$/.test(id) && flow.offers[+id];
    if (!offer || flow.review || flow.ticket) throw Error(checkoutStale);
    if (offer.ticket_type) return this.showTicket(flow, offer);
    const { vehicle } = flow.account;
    const started = Date.now();
    const review = await this.read("request_checkout", { vehicle, option_id: offer.option_id });
    if (!this.dialog.open || flow !== this.checkout) return this.discardCheckout(flow, review);
    return this.showCheckoutReview(flow, offer, review, started);
  }
  showCheckoutReview(flow, offer, review, started) {
    this.checkCheckout(flow);
    const { vehicle } = flow.account;
    if (
      !hasText(review?.checkout_id) || review.vehicle !== vehicle || review.section !== flow.section ||
      !Number.isInteger(review.expires_in) || review.expires_in <= 0 || review.expires_in > 90 ||
      started + review.expires_in * 1000 <= Date.now() || !validCheckout(review, flow.section) ||
      (review.ticket_type ?? null) !== (offer.ticket_type ?? null) ||
      !!review.auto_renewal !== !!offer.auto_renewal ||
      ["title", "label", "terms", "amount", "recurring", "terms_url"].some((k) => review[k] !== offer[k])
    )
      throw Error(checkoutStale);
    flow.ticket = null;
    flow.review = review;
    flow.expires = started + review.expires_in * 1000;
    const total = review.amount !== null ? amount(review.amount)
      : flow.section === "payment" ? "ייקבע ביציאה מהחניון" : "לא נמסר סכום קבוע";
    this.show(
      "אישור פעולה ב־Cello",
      summaryRow("רכב", this.vehicleTitle(vehicle)) +
        summaryRow("שירות", esc(review.title)) +
        (review.ticket_type
          ? summaryRow(ticketKinds[review.ticket_type], `<bdi dir="ltr">••••${esc(review.ticket_suffix)}</bdi>`)
          : "") +
        summaryRow("פעולה", esc(review.label)) +
        (review.auto_renewal || (flow.section !== "payment" && review.amount === null && !review.recurring)
          ? "" : summaryRow("סכום החיוב", total)) +
        (review.recurring ? summaryRow(review.auto_renewal ? "חיובים בחידוש" : "תנאי החיוב", esc(review.recurring)) : "") +
        `<p class="notice">${esc(review.terms)}</p>` +
        (review.terms_url
          ? `<a class="terms" href="${esc(review.terms_url)}" target="_blank" rel="noopener noreferrer">לתנאים המלאים${icon("open-in-new")}</a>`
          : "") +
        (review.auto_renewal
          ? '<label class="line consent"><input type="checkbox" name="acceptRenewal">ברצוני להפעיל חידוש אוטומטי וחיובים חוזרים לפי תנאי המנוי</label>'
          : "") +
        `<label class="line consent"><input type="checkbox" name="acceptCheckout">קראתי את התנאים והם מקובלים עליי</label>
        <p class="checkout-expiry" aria-live="polite">חלון האישור ייסגר תוך ${review.expires_in} שניות.</p>`,
      btn("cancelCheckout", "ביטול") +
        btn("payCheckout", esc(review.label) + (review.amount === null ? "" : " · " + total), "", "primary", "disabled"),
    );
  }
  async discardCheckout(flow, review) {
    if (hasText(review?.checkout_id) && review.vehicle === flow.account.vehicle && flow.account.owner === this.ha.user?.id) {
      try {
        await this.read("cancel_checkout", { vehicle: review.vehicle, checkout_id: review.checkout_id });
      } catch {
        // The single-use server preview expires on its own. Never submit it after cancellation.
      }
    }
  }
  async cancelCheckout(close = false) {
    const flow = this.checkout;
    this.checkout = null;
    await this.discardCheckout(flow, flow?.review);
    if (!this.dialog.open) return;
    if (close || !flow || flow.account !== this.account || flow.account.vehicle !== this.vehicle) this.dialog.close();
    else this.drawAccount();
  }
  async payCheckout() {
    const flow = this.checkout;
    this.checkCheckout(flow);
    const review = flow.review;
    if (!review || Date.now() >= flow.expires) throw Error("האישור פג. יש לבדוק את התנאים מחדש.");
    if (!this.sheet.querySelector("[name=acceptCheckout]")?.checked) throw Error("יש לאשר את התנאים תחילה.");
    if (review.auto_renewal && !this.sheet.querySelector("[name=acceptRenewal]")?.checked)
      throw Error("יש לאשר בנפרד את החידוש האוטומטי ואת החיובים החוזרים.");
    // Spend the local review before awaiting a response, including on timeout.
    flow.review = null;
    flow.offers = [];
    this.show("אימות מול Cello", '<p role="status">שולח את הבקשה ובודק אם נקלטה…</p>');
    const { vehicle, checkout_id } = review;
    let result;
    try {
      result = await this.read("confirm_checkout", {
        vehicle, checkout_id, confirm: true, accept_terms: true,
        ...(review.auto_renewal && { accept_renewal: true }),
      });
    } catch {
      // A lost response cannot establish whether a charge or registration went through.
    }
    if (!this.dialog.open || flow !== this.checkout) return;
    const verified = result?.verified === true && (result.vehicle == null || result.vehicle === vehicle);
    this.show(
      verified ? "הפעולה אומתה מול Cello" : "הפעולה לא אומתה",
      summaryRow("רכב", this.vehicleTitle(vehicle)) +
        summaryRow(esc(review.label), esc(review.title)) +
        (review.amount === null ? "" : summaryRow("הסכום שאושר", amount(review.amount))) +
        (hasText(result?.message) ? `<p class="explain">${esc(result.message)}</p>` : "") +
        (verified ? "" : '<p class="notice" role="alert">ייתכן שהבקשה נקלטה. בדקו את המצב ב־Cello לפני כל פעולה נוספת.</p>'),
      vehicle === this.vehicle
        ? btn("refreshAccount", "רענון שירותי Cello", "refresh", "primary")
        : btn("close", "סגירה"),
    );
  }
  async searchLots(submit) {
    const query = submit ? this.sheet.querySelector("[name=lotQuery]").value.trim() : "";
    if (submit && (query.length < 2 || query.length > 64))
      throw Error("הזינו שם חניון או כתובת באורך 2 עד 64 תווים.");
    const back = btn("accountBack", "חזרה לחניונים", "chevron-right");
    const form = `<div class="query"><label>שם חניון או כתובת<input type="search" name="lotQuery" minlength="2" maxlength="64" autocomplete="off" value="${esc(query)}"></label>
      ${btn("lotSubmit", "חיפוש", "magnify", "soft")}</div>`;
    this.show("חיפוש חניון", form + (submit ? '<p role="status">מחפש חניונים…</p>' : ""), back);
    if (!submit) return;
    const { lots, total } = await this.read("search_lots", { query });
    if (!this.dialog.open) return;
    const results = lots
      .map((lot) => {
        const options = [lot.subscriptions && "מנויים", lot.auto_approval && "אישור אוטומטי"]
          .filter(Boolean)
          .join(" · ");
        return `<div class="expense-line bill"><div><strong>${esc(lot.name)}</strong>
        <small>${esc(lot.address)}</small>${options ? `<small>אפשרויות בחניון · ${options}</small>` : ""}</div>
        ${lot.status ? `<span>${esc(lot.status)}</span>` : ""}</div>`;
      })
      .join("");
    this.show(
      "חיפוש חניון",
      form +
        (results
          ? `<p class="expense-date">חניונים שנמצאו · ${lots.length}${total > lots.length ? " מתוך " + esc(total) : ""}</p>${results}`
          : "<p>לא נמצאו חניונים. נסו שם או כתובת אחרים.</p>"),
      back,
    );
  }
  releaseDocument() {
    if (this.pdfUrl) URL.revokeObjectURL(this.pdfUrl);
    this.pdfUrl = null;
  }
  async prepareDocument(invoice, id) {
    const account = this.account;
    const { month, result, tab } = account;
    const valid = invoice
      ? result?.invoices?.some(
          (doc) => doc.available === true && Number.isInteger(doc.index) && String(doc.index) === id,
        )
      : result?.pdf === true;
    if (tab !== "docs" || !valid) throw Error("המסמך אינו זמין. רעננו את הרשימה.");
    const request = invoice ? { month, kind: "invoice", index: +id } : { month, kind: "report" };
    const title = invoice ? "חשבונית" : "דוח חודשי";
    const back = btn("accountBack", "חזרה למסמכים", "chevron-right");
    this.show(title, '<p role="status">מכין מסמך להורדה…</p>', back);
    const { pdf } = await this.read("download_document", request);
    if (!this.dialog.open || account !== this.account || !this.isConnected) return;
    if (typeof pdf !== "string" || !pdf.startsWith("JVBERi0")) throw Error("לא התקבל מסמך PDF תקין מ־Cello.");
    const bytes = Uint8Array.from(atob(pdf), (c) => c.charCodeAt(0));
    this.releaseDocument();
    this.pdfUrl = URL.createObjectURL(new Blob([bytes], { type: "application/pdf" }));
    const href = esc(this.pdfUrl);
    this.show(
      title,
      `<p>המסמך מכיל פרטים אישיים של החשבון. שמרו אותו במקום פרטי.</p>
      <div class="actions"><a class="file" download="cello-${request.kind}.pdf" href="${href}">${icon("download-outline")}שמירת PDF</a>
      <a class="file" target="_blank" rel="noopener noreferrer" href="${href}">${icon("open-in-new")}פתיחה</a></div>
      <p class="note">אם המסמך אינו נפתח באפליקציה, נסו לפתוח את הלוח בדפדפן.</p>`,
      back,
    );
  }
  renewal() {
    const a = this.auto,
      state = a.status,
      on = this.autoOn;
    const close = a.closes_at;
    const superseded =
      state === "offer" &&
      a.tomorrow_at &&
      a.vehicle_suffix === this.vehicle?.slice(-3) &&
      this.planOn(dateAt(a.tomorrow_at));
    const info =
      {
        off: "כבויה",
        monitoring: !a.prompt_at
          ? "ממתינה לחניה"
          : `${a.extends_at ? "בקשת אישור" : "התראה"} ב־${clock(a.prompt_at)}`,
        asking: "ממתינה לאישור בטלפון",
        approved: "התקבל אישור חד־פעמי בטלפון",
        reminded: a.reminder_sent === false ? "תום הזמן לאישור בטלפון" : "נשלחה תזכורת 5 דקות לפני הסיום",
        final: "סוף שעות התשלום מתקרב",
        skipped: "לא תתבצע הארכה",
        checking: "בדיקה מול Cello",
        blocked: "נדרשת בדיקה ב־Cello",
        offer: superseded ? "כבר קיים תזמון לרכב" : "הרכב עדיין חונה באותו מקום?",
        scheduled: a.tomorrow_at ? "נקבעה הפעלה ל" + momentLabel(a.tomorrow_at) : "נקבעה הפעלה",
      }[state] || "המצב אינו זמין";
    const locked = this.otherOwner(this.vehicle);
    const control = btn(
      "switch",
      "<i></i>",
      "",
      "toggle",
      `role="switch" aria-label="בקשות הארכה בטלפון לרכב ${esc(this.vehicle)}" aria-checked="${on}" ${carId(this.vehicle)} ${ok(this.vehicle) && !locked && ok(this.state("switch.cello_auto_extend")) ? "" : "disabled"}`,
    );
    let out = heading(
      "autorenew",
      "הארכה באישור אישי",
      (ok(this.vehicle) ? this.vehicleTitle(this.vehicle) + " · " : "") +
        (a.plan_auto_extend === true ? "לחניה זו בלבד · " : "") +
        info,
      control,
    );
    if (locked) return out;
    if (state === "scheduled" || (state === "offer" && this.plansReady && !this.listError && !superseded)) {
      out += `<p class="note">${esc(place(a.location))} · ${when(a.tomorrow_at)} · ${amount(a.tomorrow_price)} לשעה</p><div class="actions">${state === "offer" ? btn("approveTomorrow", "תזמון ל" + (a.tomorrow_at ? relative(a.tomorrow_at) : "בוקר"), "calendar-check", "primary", carId(this.vehicle)) : ""}${btn("cancelTomorrow", state === "offer" ? "לא לתזמן" : "ביטול התזמון", "", "", carId(this.vehicle))}</div>`;
    } else if (a.plan_auto_extend === false)
      out += '<p class="note">בקשות הארכה כבויות לחניה המתוזמנת הזאת.</p>';
    else if (state === "reminded")
      out += '<p class="note">לא התקבל אישור. החניה לא הוארכה ואין חיוב נוסף. אם הרכב עדיין חונה, לחצו על ״הארכה״ לאישור ידני.</p>';
    else if (state === "skipped" && this.parked(this.vehicle))
      out += '<p class="note">החניה תישאר בתוקף עד שעת הסיום המקורית.</p>';
    else if (on && close && !a.extends_at && ["monitoring", "final"].includes(state))
      out += `<p class="note">התשלום מסתיים ב־${clock(close)}. לא תתבצע הארכה נוספת היום.</p>`;
    else if (on && ["monitoring", "asking", "approved"].includes(state) && a.extends_at) {
      const timing = `ב־${clock(a.extends_at)} נסגור את החניה לחיוב ונבקש להפעיל חניה חדשה בתשלום באותו אזור`;
      out += state === "approved"
        ? `<p class="note">${timing}, אם החניה עדיין פעילה. האישור תקף לחניה זו בלבד.</p>`
        : `<p class="note">רק באישור חד־פעמי בטלפון, ${timing}. ללא תשובה תישלח תזכורת בלבד, ללא חיוב נוסף.</p>`;
    } else if (on && a.prompt_at && !close && state === "monitoring")
      out += '<p class="notice">שעות התשלום עדיין בבדיקה.</p>';
    else if (on && state === "monitoring")
      out += '<p class="note">לכל הארכה נדרש אישור נפרד בטלפון. ללא אישור לא תתבצע הארכה.</p>';
    if (
      ["monitoring", "asking", "approved", "checking"].includes(state) &&
      (a.can_skip ?? this.available("skip_extension"))
    )
      out += btn(
        "skip",
        state === "approved" ? "ביטול ההארכה שאושרה" : "דילוג על ההארכה הקרובה",
        "skip-next-outline",
        "flat",
        carId(this.vehicle),
      );
    return out;
  }
  detectionPanel() {
    const state = this.state(detectionSwitch),
      on = state === "on";
    if (!on && this.hasAndroidPhone())
      return heading("cellphone-marker", "זיהוי חניה", "הדמיית מיקום ותנועה זמינה באייפון בלבד") +
        '<p class="note">להתראת חזרה לרכב ב־Android בחרו Bluetooth או Android Auto בהגדרות הרכב.</p>';
    const a = this.attrs("sensor.cello_detection_status");
    const status = !ok(state)
      ? "הזיהוי אינו זמין"
      : !on
        ? detectionText.off
        : detectionText[this.sensor("detection_status")] || "ממתין לעדכון מהאייפון";
    const toggle = btn(
      "detectSwitch",
      "<i></i>",
      "",
      "toggle",
      `role="switch" aria-label="זיהוי חניה בהדמיה" aria-checked="${on}" ${!ok(state) || (!on && !ok(this.vehicle)) ? "disabled" : ""}`,
    );
    const top = heading("cellphone-marker", "זיהוי חניה", "הדמיה באייפון בלבד · " + status, toggle);
    if (!on)
      return (
        top +
        (!ok(this.vehicle) && state === "off" ? '<p class="note">בחרו רכב כדי להפעיל את ההדמיה.</p>' : "")
      );
    // Keep the disclosure open through HA refreshes and the dashboard's clock update.
    const open = this.page?.querySelector?.(".detector")?.open;
    const permission = a.permission == null ? "לא ידועה" : a.permission ? "ניתנה" : "נדרשת הרשאה";
    return (
      top +
      `<details class="detector" ${open ? "open" : ""}>
      <summary>פרטים ובדיקות${a.vehicle_suffix ? " · רכב ···" + esc(a.vehicle_suffix) : ""}</summary>
      ${summaryRow("הרשאת מיקום", permission)}
      ${summaryRow("עדכון מיקום", when(a.gps_at))}
      ${summaryRow("דיוק", accuracy(a.accuracy_m))}
      ${summaryRow("נתוני תנועה", a.activity_ok ? "זמינים" : "ממתין לעדכון")}
      <p>תשובות ״כן״ ו״לא״ משמשות למשוב בלבד. החניה לא תשתנה.</p>
      <div class="actions">${btn("detectLocation", "בדיקת מיקום", "crosshairs-gps", "soft")}${btn("detectTests", "בדיקת התראות", "bell-outline")}</div>
    </details>`
    );
  }
  hasAndroidPhone() {
    const id = this.car(this.vehicle)?.phone_id;
    return !!id && this.fleetData.phones.some((p) => p.phone_id === id && p.platform === "android");
  }
  async inspectDetection() {
    if (this.state(detectionSwitch) !== "on") return;
    const result = await this.read("check_location");
    if (this.state(detectionSwitch) !== "on") return;
    const { status, candidates = [], active_match, active_candidate, registered, hours } = result;
    const choices = zoneChoices(result);
    this.locationCheck = choices;
    const suggested = choices?.suggestion;
    const matched = status === "matched" && candidates.length === 1;
    let body = result.accuracy_m ? summaryRow("דיוק המיקום", accuracy(result.accuracy_m)) : "";
    if (!matched) {
      const explanation =
        status === "ambiguous"
          ? active_candidate === true
            ? "אזור החניה הפעילה נמצא בין האפשרויות. יש לבדוק את השלט."
            : "נמצאו כמה אזורים אפשריים. בדקו את השלט במקום."
          : status === "unavailable"
            ? result.reason || "המיקום אינו זמין. בדקו את ההרשאות ואת העדכון האחרון באייפון."
            : "לא ניתן לקבוע את אזור החניה לפי המיקום. בדקו את השלט במקום.";
      body += `<p class="notice">${esc(explanation)}</p>`;
    }
    if (registered?.city && registered.zone) {
      body += `<h3>האזור הרשום ב־Cello</h3><p>${esc(registered.city)} · ${esc(registered.zone)}</p>`;
      if (status === "unavailable")
        body += '<p class="note">אומת מול שני מקורות ב־Cello. אין בכך אימות של המיקום ברחוב.</p>';
    }
    if (candidates.length)
      body += matched ? "<h3>האזור לפי המיקום</h3>" : "<h3>אזורים אפשריים לפי המיקום</h3>";
    const ordered = suggested ? [suggested, ...candidates.filter((c) => c !== suggested)] : candidates;
    for (const c of ordered) {
      const action =
        c === suggested
          ? "<span>מוצע לפי הבחירה הקודמת כאן</span>"
          : choices?.location_token
            ? btn(
                "rememberZone",
                "שמירה לפעם הבאה כאן",
                "map-marker-plus-outline",
                "flat",
                `data-id="${candidates.indexOf(c)}"`,
              )
            : "";
      body += `<article><strong>${esc(c.city)}</strong><p>${esc(c.zone)}</p>${action}</article>`;
    }
    if (matched) {
      if (typeof active_match === "boolean")
        body += summaryRow("האזור בחניה הפעילה", active_match ? "תואם" : "שונה");
      if (hours?.status === "open") {
        body +=
          summaryRow("תעריף אורח לשעה", amount(hours.price)) + summaryRow("תשלום עד", clock(hours.closes_at));
      } else if (hours?.next_at && hours.status !== "unknown")
        body += summaryRow("תחילת התשלום הבאה", when(hours.next_at));
      else body += '<p class="note">שעות התשלום אינן ודאיות.</p>';
    }
    this.show(
      "בדיקת מיקום",
      body +
        (choices?.location_token
          ? '<p class="explain">בדקו את השלט במקום. שמירת אזור לפעם הבאה לא תשנה את החניה.</p>'
          : '<p class="explain">הבדיקה לא משנה את החניה או את האזור שנבחר.</p>'),
      btn("close", "סגירה", "", "primary"),
    );
  }
  async rememberZone(choices, candidate) {
    if (this.state(detectionSwitch) !== "on" || !choices?.location_token || !candidate)
      throw Error("יש לבדוק את המיקום מחדש.");
    const { city_id, zone_id } = candidate;
    const result = await this.read("remember_zone", {
      location_token: choices.location_token,
      city_id,
      zone_id,
    });
    if (result?.saved !== true) throw Error("האזור לא נשמר. יש לבדוק את המיקום מחדש.");
  }
  scheduleList() {
    const plans = this.plans.filter((p) => p.vehicle === this.vehicle);
    let body = heading(
      "calendar-clock-outline",
      "תזמונים",
      ok(this.vehicle) ? this.vehicleTitle(this.vehicle) : "",
      this.plansReady && !this.listError
        ? btn(
            "schedule",
            plans.length || this.auto.status === "scheduled" ? "תזמון נוסף" : "תזמון חניה",
            "plus",
            "soft",
          )
        : "",
    );
    if (this.listError) return body + '<p class="notice">טעינת התזמונים נכשלה. יש לרענן את הלוח.</p>';
    if (!this.plansReady) return body + '<p class="note" role="status">בודק תזמונים…</p>';
    if (!plans.length && this.auto.status === "scheduled" && this.auto.tomorrow_at)
      return (
        body +
        `<p class="note">נקבעה הפעלה ל${momentLabel(this.auto.tomorrow_at)}. אפשר לנהל אותה בכרטיס ההארכה.</p>`
      );
    if (!plans.length)
      return (
        body +
        `<div class="empty"><strong>אין תזמונים עתידיים</strong><p>אפשר לבחור מועד אחד או ימים קבועים בשבוע.</p>${btn("weekly", "בחירת ימים קבועים", "calendar-week", "flat")}</div>`
      );
    return (
      body +
      plans
        .map(
          (p) => `<article>
      <strong>${when(p.next_at)}</strong><span>${esc(dayNames(p.weekdays))}</span>
      <p>${esc(place(p.location))} · ${this.vehicleTitle(p.vehicle)}</p>
      <p>${amount(nextRate(p))} לשעה · ${p.auto_extend ? "בקשת הארכה בטלפון" : "הארכה ידנית בלבד"} · ${p.reminder_minutes ? `התראה ${p.reminder_minutes} דק׳ מראש` : "ללא תזכורת"}</p>
      <div class="inline">${btn("edit", "עריכה", "pencil-outline", "flat", `data-id="${esc(p.plan_id)}"`)}${btn("cancel", "ביטול תזמון", "calendar-remove-outline", "flat danger", `data-id="${esc(p.plan_id)}"`)}</div>
    </article>`,
        )
        .join("")
    );
  }
  checkoutReady() {
    return this.sheet.querySelector("[name=acceptCheckout]")?.checked &&
      (!this.checkout?.review?.auto_renewal || this.sheet.querySelector("[name=acceptRenewal]")?.checked);
  }
  show(title, html, actions = "") {
    clearTimeout(this.checkoutTimer);
    this.sheet.innerHTML = `<div class="sheet-head"><h2 id="sheet-title">${title}</h2>${btn("close", "", "close", "square", 'aria-label="סגירה"')}</div>
      <div class="scroll">${html}<p class="error notice" role="alert" hidden></p></div>
      ${actions ? `<footer>${actions}</footer>` : ""}`;
    // A rapid second press must never land on a newly inserted confirmation button.
    for (const button of this.sheet.querySelectorAll(
      'footer [data-do^="pay"],footer [data-do^="save"],footer [data-do="remove"],footer [data-do="enable"],footer [data-do="disable"],footer [data-do^="detect"],footer [data-do="removeFavorite"]',
    )) {
      button.disabled = true;
      if (button.dataset.do === "payCheckout") {
        const checks = this.sheet.querySelectorAll(".consent input");
        const expiry = this.sheet.querySelector(".checkout-expiry");
        this.checkoutTimer = setTimeout(() => {
          for (const check of checks) {
            check.disabled = true;
            check.checked = false;
          }
          button.disabled = true;
          expiry.textContent = "האישור פג. חזרו לרשימת השירותים ובחרו מחדש.";
          expiry.classList.add("warn");
        }, Math.max(0, this.checkout.expires - Date.now()));
      }
      setTimeout(() => {
        if (button.dataset.do === "payCheckout") {
          button.dataset.ready = "true";
          button.disabled = !this.checkoutReady();
        } else button.disabled = false;
      }, 700);
    }
    if (!this.dialog.open) this.dialog.showModal();
    this.sheet.querySelector(".scroll").scrollTop = 0;
  }
  confirm(title, description, action, label, cls = "primary", back = "close") {
    this.show(
      title,
      description,
      btn(back, back === "back" ? "עריכה" : "חזרה") + btn(action, label, "", cls),
    );
  }
  async form(kind, plan) {
    const now = Date.now();
    const opening = kind === "tomorrow";
    const vehicle = this.vehicle;
    const selected = this.attrs("sensor.cello_active_location");
    const city = selected.city_id ?? locationId(this.state("select.cello_city"));
    const zoneId = selected.zone_id ?? locationId(this.state("select.cello_zone"));
    this.cities = (await this.read("get_locations")).cities.sort((a, b) =>
      a.name.localeCompare(b.name, "he"),
    );
    if (vehicle !== this.vehicle) throw Error("בחירת הרכב השתנתה. פתחו את הטופס מחדש.");
    const preferred = this.fleetData?.default_vehicle;
    const target = ok(vehicle)
      ? vehicle
      : this.vehicles.includes(preferred) && !this.otherOwner(preferred)
        ? preferred
        : this.vehicles.length === 1
          ? this.vehicles[0]
          : "";
    this.draft = {
      kind,
      vehicle: target,
      city_id: city,
      zone_id: zoneId,
      date: opening ? tomorrow() : dateAt(now),
      time: opening || kind === "weekly" ? "opening" : "",
      weekdays: kind === "weekly" ? [0, 1, 2, 3, 4] : [],
      weekly: kind === "weekly",
      reminder_minutes: 15,
      auto_extend: ok(target) && this.profile(target).enabled === true,
    };
    if (plan) {
      const {
        plan_id,
        revision,
        vehicle,
        city_id,
        zone_id,
        date,
        time,
        weekdays,
        reminder_minutes,
        auto_extend,
      } = plan;
      Object.assign(this.draft, {
        plan_id,
        revision,
        vehicle,
        city_id,
        zone_id,
        date: date < dateAt(now) ? dateAt(now) : date,
        time,
        weekdays: weekdays.slice(),
        weekly: !!weekdays.length,
        reminder_minutes,
        auto_extend,
      });
    }
    this.favorites = null;
    await Promise.all([this.loadZones(), this.readFavorites(), this.readNearby()]);
    this.drawForm();
    if (kind === "tomorrow" && this.hasPlace()) {
      const info = await this.read("parking_availability", this.validatePlace());
      if (!this.dialog.open) return;
      if (!info.next_at || dateAt(info.next_at) !== this.draft.date || info.status === "unknown")
        throw Error("לא ניתן לאמת פתיחה למחר. בדקו את התאריך ואת שעות התשלום.");
      if (info.covered) return this.showAvailability(info);
    }
    if (kind === "start") await this.checkInitialPlace();
  }
  async checkInitialPlace() {
    // Do not cover a new suggestion with the old default's after-hours dialog.
    const suggested = this.zoneHint()?.suggestion;
    if (!suggested || sameZone(this.draft, suggested)) await this.checkLocation();
  }
  canSuggest() {
    const d = this.draft;
    return (
      d?.kind === "start" &&
      this.state(detectionSwitch) === "on" &&
      ok(d.vehicle) &&
      !this.otherOwner(d.vehicle) &&
      !this.parked(d.vehicle)
    );
  }
  async readNearby() {
    this.nearby = null;
    if (!this.canSuggest()) return;
    const d = this.draft;
    const { vehicle } = d;
    try {
      const choices = zoneChoices(await this.read("check_location", { vehicle, passive: true }));
      if (choices && this.draft === d && vehicle === d.vehicle && this.canSuggest())
        this.nearby = { ...choices, draft: d, vehicle };
    } catch {
      // Manual parking must remain available without the detector.
    }
  }
  zoneHint() {
    const hint = this.nearby;
    if (hint && this.canSuggest() && hint.draft === this.draft && hint.vehicle === this.draft.vehicle)
      return hint;
  }
  nearbyBar() {
    const hint = this.zoneHint();
    if (!hint) return "";
    if (hint.failed) return '<p class="notice">האזור נבחר לטופס בלבד. השמירה למיקום הזה לא הצליחה.</p>';
    const c = hint.suggestion;
    if (!c)
      return hint.location_token ? '<p class="nearby">בחירת אזור ש־Cello מציעה כאן תישמר לפעם הבאה.</p>' : "";
    const selected = sameZone(this.draft, c);
    const title = selected ? "האזור ששמרת כאן" : "מוצע לפי הבחירה הקודמת כאן";
    const action = selected ? "" : btn("useZone", "בחירה באזור הזה", "map-marker-check-outline", "flat");
    return `<div class="nearby"><strong>${title}</strong><p>${esc(c.city)} · ${esc(c.zone)}</p>
      <small>בדקו את השלט במקום.</small>${action}</div>`;
  }
  async rememberChoice() {
    const hint = this.zoneHint();
    if (!hint?.location_token || !this.dialog.open || sameZone(this.draft, hint.suggestion)) return;
    const candidate = hint.candidates.find((c) => sameZone(this.draft, c));
    if (!candidate) return;
    try {
      await this.rememberZone(hint, candidate);
      hint.suggestion = candidate;
      hint.failed = false;
    } catch {
      hint.failed = true;
    }
  }
  async readFavorites() {
    const d = this.draft;
    if (!ok(d?.vehicle)) return;
    try {
      const { favorites } = await this.read("preferences", { vehicle: d.vehicle });
      if (d === this.draft) this.favorites = favorites;
    } catch {
      // Favorites are optional. Keep manual parking and its review available.
      this.favorites = null;
    }
  }
  favoriteBar() {
    const d = this.draft;
    if (!this.favorites || !ok(d.vehicle)) return "";
    const selected = this.hasPlace()
      ? this.favorites.findIndex((f) => f.city_id === +d.city_id && f.zone_id === +d.zone_id)
      : -1;
    const list = this.favorites.map((f, i) => [i, f.city + " · " + place(f.zone)]);
    const picker = list.length
      ? `<select name="favorite" aria-label="בחירה מהמועדפים">${options([[-1, "בחירה מהמועדפים"], ...list], selected)}</select>`
      : "";
    const toggle =
      selected === -1
        ? btn("favorite", "שמירה במועדפים", "star-outline", "flat", this.hasPlace() ? "" : "disabled")
        : btn("forgetFavorite", "הסרה", "star", "flat", `data-id="${selected}" aria-label="הסרה מהמועדפים"`);
    return `<div class="favorites">${picker}${toggle}</div>`;
  }
  async chooseFavorite(id) {
    if (+id === -1) return this.drawForm();
    return this.chooseSavedPlace(this.favorites?.[+id]);
  }
  async chooseSavedPlace(f) {
    const d = this.draft;
    if (!f || !this.cities.some((c) => c.city_id === f.city_id))
      throw Error("המקום השמור אינו זמין. בחרו עיר ואזור מהרשימה.");
    this.unavailablePlace = null;
    d.city_id = f.city_id;
    d.zone_id = f.zone_id;
    try {
      await this.loadZones(true);
      if (!this.hasPlace()) throw Error("האזור השמור השתנה ב־Cello. בחרו אזור מחדש.");
      await this.rememberChoice();
    } catch (exc) {
      d.zone_id = "";
      throw exc;
    } finally {
      if (this.dialog.open) this.drawForm();
    }
    if (this.dialog.open) await this.checkLocation();
  }
  async changeFavorite(remove) {
    const data = this.validatePlace();
    if (
      remove &&
      (!this.removingFavorite || Object.entries(data).some(([k, v]) => v !== this.removingFavorite[k]))
    )
      throw Error("הבחירה השתנתה. יש לבדוק את המיקום מחדש.");
    const { favorites } = await this.read(remove ? "remove_favorite" : "save_favorite", data);
    if (!this.dialog.open) return;
    this.removingFavorite = null;
    this.favorites = favorites;
    this.drawForm();
  }
  async loadZones(preserveSelection = false) {
    const d = this.draft;
    this.zones = [];
    this.tariffs = [];
    if (d.city_id === "") return;
    this.zones = (await this.read("get_locations", { city_id: +d.city_id })).zones;
    if (!this.zones.some((z) => z.zone_id === +d.zone_id && d.zone_id !== ""))
      d.zone_id = !preserveSelection && this.zones.length === 1 ? this.zones[0].zone_id : "";
    await this.loadRates();
  }
  async loadRates() {
    const d = this.draft;
    this.tariffs = [];
    if (d.city_id === "" || d.zone_id === "") return;
    const data = await this.read("get_tariffs", { city_id: +d.city_id, zone_id: +d.zone_id });
    this.tariffs = data.schedules;
  }
  rateTable() {
    const groups = new Map();
    for (const r of this.tariffs) {
      const name = (r.CategoryTypeName || "רגיל").trim();
      const rows = groups.get(name) || [];
      rows.push(r);
      groups.set(name, rows);
    }
    return Array.from(
      groups,
      ([name, rows]) =>
        `<h3>${esc(name)}</h3>${rows
          .sort((a, b) => a.DaysOfWeek - b.DaysOfWeek)
          .map((r) => {
            const dates = days.filter((_, i) => r.DaysOfWeek & (1 << i));
            const label =
              dates.length >= 3 && days.indexOf(dates.at(-1)) - days.indexOf(dates[0]) === dates.length - 1
                ? dates[0] + "–" + dates.at(-1)
                : dates.join(", ");
            return (
              summaryRow(
                `${label} · <bdi>${esc(isoTime(r.BeginAt))}–${esc(isoTime(r.EndAt))}</bdi>`,
                amount(r.HourPrice) + " לשעה",
              ) +
              (r.ParkingMaxTime ? `<small>עד ${esc(r.ParkingMaxTime)} דקות</small>` : "") +
              (r.ExtraText ? `<p>${esc(r.ExtraText)}</p>` : "")
            );
          })
          .join("")}`,
    ).join("");
  }
  drawForm() {
    const d = this.draft;
    if (!d) return;
    const schedule = !["rates", "start"].includes(d.kind);
    const isOpening = d.time === "opening";
    const cityOptions = [["", "בחירת עיר"], ...this.cities.map((c) => [c.city_id, c.name])];
    const zoneOptions = [["", "בחירת אזור"], ...this.zones.map((z) => [z.zone_id, z.name])];
    const location = `${this.favoriteBar()}<div class="row">${field("vehicle", "רכב", [["", "בחירת רכב"], ...this.vehicles.map((v) => [v, [v, this.car(v)?.nickname].filter(Boolean).join(" · ")])], d.vehicle)}${field("city_id", "עיר", cityOptions, d.city_id)}</div>
      ${field("zone_id", "אזור חניה", zoneOptions, d.zone_id)}`;
    const title = d.plan_id
      ? "עריכת תזמון"
      : schedule
        ? "תזמון חניה"
        : d.kind === "rates"
          ? "ערים ותעריפים"
          : "הפעלת חניה";
    const table = this.tariffs.length ? this.rateTable() : "";
    if (!schedule) {
      this.show(
        title,
        this.nearbyBar() +
          location +
          (this.otherOwner(d.vehicle)
            ? '<p class="explain">הרכב משויך למשתמש אחר.</p>'
            : this.parked(d.vehicle)
              ? '<p class="explain">כבר קיימת חניה פעילה לרכב.</p>'
              : "") +
          table +
          (d.zone_id !== "" && !table ? '<p class="notice">התעריפים אינם זמינים.</p>' : ""),
        btn("scheduleHere", "תזמון כאן", "calendar-plus", d.kind === "rates" ? "primary" : "") +
          (this.parked(d.vehicle) || this.otherOwner(d.vehicle)
            ? ""
            : btn(
                "checkStart",
                this.unavailablePlace === d.zone_id ? "בדיקת שעות" : "הפעלה עכשיו",
                this.unavailablePlace === d.zone_id ? "clock-outline" : "play",
                d.kind === "rates" ? "" : "primary",
              )),
      );
      return;
    }
    const weekly = d.weekly;
    const tabs = `<div class="segmented">${btn("once", "חד־פעמי", "", !weekly ? "chosen" : "", `aria-pressed="${!weekly}"`)}${btn("repeat", "חזרה שבועית", "", weekly ? "chosen" : "", `aria-pressed="${weekly}"`)}</div>`;
    const dates = `<div class="row"><label>${weekly ? "החל מתאריך" : "תאריך"}<input name="date" type="date" min="${dateAt(Date.now())}" value="${esc(d.date)}" required></label>
      <label>שעה בישראל${isOpening ? btn("manual", "לפי הפתיחה", "clock-outline", "soft") : `<input name="time" type="time" value="${esc(d.time)}" required>`}</label></div>
      <label class="line"><input type="checkbox" name="opening" ${isOpening ? "checked" : ""}>בתחילת שעות התשלום</label>`;
    const week = weekly
      ? `<div class="week" role="group" aria-label="ימים בשבוע">${days.map((name, i) => btn("day", name, "", d.weekdays.includes(i) ? "chosen" : "", `data-id="${i}" aria-pressed="${d.weekdays.includes(i)}"`)).join("")}</div>`
      : "";
    const reminder = field(
      "reminder_minutes",
      "תזכורת לטלפון",
      [0, 5, 10, 15, 30, 60].map((t) => [t, t ? t + " דקות לפני ההפעלה" : "ללא תזכורת"]),
      d.reminder_minutes,
    );
    const auto = `<label class="line"><input type="checkbox" name="auto_extend" ${d.auto_extend ? "checked" : ""}>לבקש בטלפון אישור לכל הארכה</label>`;
    const tariff = table ? `<details><summary>תעריפי האזור</summary>${table}</details>` : "";
    const savedScroll = this.dialog.open ? this.sheet.querySelector(".scroll")?.scrollTop : 0;
    this.show(
      title,
      tabs + week + dates + location + reminder + auto + tariff,
      btn("preview", "בדיקת מועד ותעריף", "calendar-search", "primary"),
    );
    this.sheet.querySelector(".scroll").scrollTop = savedScroll || 0;
  }
  async change(el) {
    if (["person_id", "phone", "return_source", "bluetooth_id"].includes(el.name))
      return this.changeBinding(el);
    if (["lotQuery", "accountMonth", "checkoutQuery", "ticketCode"].includes(el.name)) return;
    if (el.name === "ticketCamera" || el.name === "ticketPhoto") return this.readTicket(el);
    if (el.name === "acceptCheckout" || el.name === "acceptRenewal") {
      const button = this.sheet.querySelector('[data-do="payCheckout"]');
      if (button) button.disabled = button.dataset.ready !== "true" || !this.checkoutReady();
      return;
    }
    if (el.name === "favorite") return this.chooseFavorite(el.value);
    if (["dailyCap", "monthlyCap", "reportFrom", "reportTo"].includes(el.name)) return;
    const d = this.draft;
    if (!d || !el.name || el.name === "reference") return;
    if (["vehicle", "city_id", "zone_id"].includes(el.name)) this.unavailablePlace = null;
    if (el.name === "vehicle" && el.value !== d.vehicle) {
      d.auto_extend = this.profile(el.value).enabled === true;
      this.favorites = null;
    }
    if (el.name === "opening") {
      if (el.checked) d.manualTime = d.time;
      d.time = el.checked ? "opening" : d.manualTime || "";
      this.drawForm();
      return;
    }
    d[el.name] = el.type === "checkbox" ? el.checked : el.value;
    if (el.name === "vehicle") {
      await Promise.all([this.favorites == null && this.readFavorites(), this.readNearby()]);
      this.drawForm();
      return this.checkInitialPlace();
    }
    if (el.name === "city_id" || el.name === "zone_id") {
      try {
        if (el.name === "city_id") {
          d.zone_id = "";
          await this.loadZones();
        } else {
          await this.loadRates();
          await this.rememberChoice();
        }
      } finally {
        if (this.dialog.open) this.drawForm();
      }
      if (this.dialog.open) await this.checkLocation();
    }
  }
  hasPlace() {
    const d = this.draft;
    return d && ok(d.vehicle) && ok(d.city_id) && ok(d.zone_id);
  }
  parked(vehicle) {
    return (this.active && this.vehicle === vehicle) || this.sessions.some((s) => s.vehicle === vehicle);
  }
  async checkLocation() {
    if (this.draft?.kind !== "start" || !this.hasPlace() || this.otherOwner(this.draft.vehicle)) return;
    await this.checkHours(this.validatePlace());
  }
  async checkHours(data, timed = false) {
    const draft = this.draft;
    const info = await this.read("parking_availability", data);
    if (!this.dialog.open || draft !== this.draft) return null;
    if (!timed && (info.active || this.parked(data.vehicle))) throw Error("כבר קיימת חניה פעילה לרכב.");
    if (info.status === "open") {
      this.unavailablePlace = null;
      return info;
    }
    this.showAvailability(info, timed);
    return null;
  }
  showAvailability(info, timed = false) {
    const d = this.draft;
    this.suggestion = null;
    this.startData = null;
    const back = btn("back", timed ? "שינוי מועד" : "שינוי מיקום");
    if (!timed && ["rates", "start"].includes(d.kind)) this.unavailablePlace = d.zone_id;
    const target = timed ? momentLabel(info.as_of) : "עכשיו";
    const explanation = {
      after: `שעות התשלום הסתיימו ב־${clock(info.closes_at)}.`,
      before: `שעות התשלום מתחילות ב־${clock(info.opens_at)}.`,
      closed: "ליום זה אין שעות תשלום בתעריף הרגיל.",
    }[info.status];
    let body = `<h3>${esc(info.location)}</h3>${summaryRow("רכב", esc(d.vehicle))}`;
    if (explanation) {
      body += `<p class="explain">${explanation} לפי תעריף האורח של Cello אין צורך להפעיל חניה ${target}. יש לבדוק את השילוט במקום.</p>`;
    } else if (info.status !== "open") {
      return this.show(
        "שעות התשלום אינן ודאיות",
        body +
          '<p class="notice">לא ניתן לאמת את שעות התשלום באזור למועד שנבחר. לא נשלחה בקשת הפעלה. בדקו את השילוט ואת התעריפים ב־Cello.</p>',
        back + btn("close", "סגירה", "", "primary"),
      );
    }
    const next = info.next_at;
    let action = btn("close", "סגירה", "", "primary");
    if (next && info.covered) {
      const previous = info.existing;
      const at = info.existing_at ? momentLabel(info.existing_at) : relative(next);
      body += `<h3>כבר נקבעה הפעלה ל${at}</h3>`;
      if (previous) {
        body += `<p>${esc(previous.location)} · ${esc(dayNames(previous.weekdays))}</p>`;
        this.suggestion = { existing: previous };
        action = btn("existing", "עריכת התזמון", "pencil-outline", "primary");
      }
      if (!info.exact_match)
        body +=
          '<p class="notice">כבר קיים תזמון לרכב באותו יום. יש לבדוק את השעה ואת המיקום לפני יצירת תזמון נוסף.</p>';
    } else if (next) {
      this.suggestion = { next };
      body += `<h3>לתזמן הפעלה ${d.plan_id ? "במקום המועד הקיים " : ""}ל${momentLabel(next)}?</h3>
        <p>החניה תופעל אוטומטית בתחילת שעות התשלום באותו אזור, בכפוף לאישור שלך במסך הבא.</p>
        ${summaryRow("תעריף משוער לשעה", amount(info.next_price))}`;
      action = btn("nextOpening", "בדיקת התזמון", "calendar-clock", "primary");
    } else {
      body += '<p class="notice">לא נמצאה שעת פתיחה ודאית להמשך.</p>';
    }
    this.show(explanation ? "מחוץ לשעות התשלום" : "תזמון קיים", body, back + action);
  }
  async nextOpening() {
    const d = this.draft;
    const next = this.suggestion?.next;
    if (!next || !d) throw Error("יש לבדוק את שעות התשלום מחדש.");
    // An offer fills in a single date. The existing confirmation step is still mandatory.
    d.kind = "schedule";
    d.date = dateAt(next);
    d.time = "opening";
    d.weekdays = [];
    d.weekly = false;
    this.suggestion = null;
    this.drawForm();
    if (Date.parse(next) <= Date.now() + d.reminder_minutes * 60000)
      throw Error("שעת התזכורת כבר חלפה. בחרו תזכורת קצרה יותר או ללא תזכורת.");
    return this.reviewSchedule();
  }
  validatePlace() {
    const d = this.draft;
    if (!this.hasPlace()) throw Error("יש לבחור רכב, עיר ואזור חניה.");
    return { vehicle: d.vehicle, city_id: +d.city_id, zone_id: +d.zone_id };
  }
  // Lovelace sets element.preview to a boolean, including on normal cards.
  async reviewSchedule() {
    const d = this.draft;
    const data = this.validatePlace();
    if (!d.date || !d.time) throw Error("יש לבחור תאריך ושעה.");
    if (!d.weekly && d.time !== "opening") {
      const today = dateAt(Date.now());
      if (d.date < today || (d.date === today && d.time <= clock(Date.now())))
        throw Error("יש לבחור מועד עתידי לפי שעון ישראל.");
      if (!(await this.checkHours({ ...data, date: d.date, time: d.time }, true))) return;
    }
    if (d.weekly && !d.weekdays.length) throw Error("יש לבחור לפחות יום אחד בשבוע.");
    Object.assign(data, {
      date: d.date,
      time: d.time,
      weekdays: d.weekly ? d.weekdays : [],
      auto_extend: d.auto_extend,
      reminder_minutes: +d.reminder_minutes,
    });
    if (d.plan_id) Object.assign(data, { plan_id: d.plan_id, revision: d.revision });
    const p = await this.read("preview_plan", data);
    if (!this.dialog.open) return;
    this.review = p;
    const overlap = this.sessions.some(
      (s) => s.vehicle === p.vehicle && Date.parse(s.ends) > Date.parse(p.next_at),
    );
    const rates = p.rates
      .map((r) => {
        const time = p.time === "opening" ? r.opens : p.time;
        const mins = (v) => Number(v.slice(0, 2)) * 60 + Number(v.slice(3, 5));
        const duration = Math.min(r.max_minutes || Infinity, mins(r.closes) - mins(time));
        return (
          summaryRow(`יום ${days[r.weekday]} · <bdi>${time}–${r.closes}</bdi>`, amount(r.price) + " לשעה") +
          `<small>עד ${duration} דקות בהפעלה הראשונה · אומדן ${amount((r.price * duration) / 60)}</small>`
        );
      })
      .join("");
    this.confirm(
      "אישור תזמון בתשלום",
      `<h3>${esc(p.location)}</h3>${summaryRow("רכב", esc(p.vehicle))}
      ${summaryRow("הפעלה קרובה", when(p.next_at))}${summaryRow("חזרה", dayNames(p.weekdays))}
      ${summaryRow("התראה", p.reminder_minutes ? p.reminder_minutes + " דקות מראש" : "ללא תזכורת")}
      ${summaryRow("בקשות הארכה בטלפון", p.auto_extend ? "כן" : "לא")}
      <h3>תעריף ייחוס ושעת סיום התשלום</h3>${rates}
      ${overlap ? '<p class="notice">המועד חופף לחניה הפעילה. אם עדיין תהיה חניה לרכב, ההפעלה תידלג.</p>' : ""}
      <p class="explain">${p.weekdays.length ? "ההפעלה תחזור בכל שבוע עד לביטול. חגים וערבי חג יידלגו. " : ""}החיוב בפועל נקבע ב־Cello לפי הזכאות. אם הרכב זז, יש לבטל לפני המועד.</p>
      ${p.auto_extend ? `<p class="explain">${renewalTerms}</p>` : ""}`,
      "save",
      p.weekdays.length ? "אישור תזמון שבועי בתשלום" : "אישור תזמון בתשלום",
      "primary",
      "back",
    );
  }
  async commit(method, args, message) {
    this.epoch++;
    const result = await this.read(method, { ...args, confirm: true });
    this.plans = result.plans;
    this.plansReady = true;
    this.listError = false;
    this.dialog.close();
    this.notice(message);
  }
  currentDetails() {
    return (
      summaryRow("רכב", esc(this.vehicle)) +
      summaryRow("מקום", esc(this.sensor("active_location"))) +
      summaryRow("בתוקף עד", clock(this.sensor("parking_ends")))
    );
  }
  renewalSession() {
    if (
      !this.selectedReady ||
      !this.active ||
      !this.session ||
      this.pendingAction ||
      this.otherOwner(this.vehicle)
    )
      return null;
    const rows = this.sessions.filter((s) => s.vehicle === this.vehicle);
    const end = Date.parse(this.sensor("parking_ends"));
    if (
      rows.length !== 1 ||
      rows[0].session_id !== this.session ||
      !ok(rows[0].location) ||
      Date.parse(rows[0].ends) !== end ||
      end <= Date.now()
    )
      return null;
    return rows[0];
  }
  checkRenewal(review) {
    const current = this.renewalSession();
    if (
      !review ||
      !current ||
      current.session_id !== review.session_id ||
      current.vehicle !== review.vehicle ||
      current.location !== review.location ||
      Date.parse(current.ends) !== Date.parse(review.ends) ||
      (ok(current.hourly_rate) && current.hourly_rate !== review.price) ||
      (ok(current.paid_until) && Date.parse(current.paid_until) !== Date.parse(review.closes_at)) ||
      !(Date.parse(review.expires_at) > Date.now())
    )
      throw Error("החניה השתנתה או שהאישור פג. יש לבדוק את ההארכה מחדש.");
  }
  async previewRenewal() {
    this.extension = null;
    const session = this.renewalSession();
    if (!session) throw Error("יש לבחור חניה פעילה ולבדוק את פרטיה.");
    const { vehicle, session_id, ends, location } = session;
    const review = await this.read("request_renewal", { vehicle, session_id, confirm: true });
    if (
      review?.pending !== true ||
      review.vehicle !== vehicle ||
      review.session_id !== session_id ||
      typeof review.renewal_id !== "string" ||
      !review.renewal_id.trim() ||
      Date.parse(review.ends) !== Date.parse(ends) ||
      !(Date.parse(review.closes_at) > Date.parse(ends)) ||
      !Number.isFinite(review.price) ||
      review.price <= 0 ||
      !Number.isInteger(review.max_minutes) ||
      review.max_minutes <= 0
    )
      throw Error("לא ניתן לאמת את תנאי ההארכה. החניה לא שונתה.");
    const approved = { ...review, location };
    this.checkRenewal(approved);
    this.extension = approved;
    return this.confirm(
      "הארכה חד־פעמית",
      summaryRow("רכב", esc(vehicle)) +
        summaryRow("מקום", esc(location)) +
        summaryRow("בתוקף עד", clock(ends)) +
        summaryRow("תעריף לשעה", amount(review.price)) +
        summaryRow("משך מרבי", `${review.max_minutes} דקות, עד ${clock(review.closes_at)} לכל המאוחר`) +
        '<p class="notice">החניה הנוכחית תיסגר לחיוב. לאחר אימות הסיום נבקש להפעיל חניה חדשה בתשלום באותו אזור ובאותו תעריף. ייתכן פער ללא כיסוי. אם ההפעלה תיכשל, הרכב יישאר ללא חניה פעילה.</p>',
      "payExtend",
      "אישור סיום והפעלה מחדש",
    );
  }
  async respondToRenewal(vehicle, action) {
    if (!ok(vehicle) || vehicle !== this.vehicle) throw Error("בחירת הרכב השתנתה. יש לבדוק את ההארכה מחדש.");
    const expected_at = action === "skip" ? this.auto.extends_at : this.auto.tomorrow_at;
    if (!expected_at) throw Error("מועד הפעולה השתנה. יש לבדוק שוב את מצב ההארכה.");
    const result = await this.read("renewal_action", { vehicle, action, expected_at, confirm: true });
    if (!result?.verified || result.vehicle !== vehicle)
      throw Error("לא ניתן לאמת את ההחלטה. בדקו את מצב ההארכה.");
  }
  async action(key, id) {
    const p = this.plans.find((item) => item.plan_id === id);
    switch (key) {
      case "close":
        if (this.checkout?.review) return this.cancelCheckout(true);
        this.dialog.close();
        return;
      case "fleet":
        return this.loadFleet();
      case "refreshFleet":
        await this.press("refresh");
        return this.loadFleet();
      case "fleetBack":
        return this.drawFleet();
      case "chooseCar":
        await this.selectCar(id);
        if (this.dialog.open) this.dialog.close();
        return;
      case "manageCar":
        return this.manageCar(id);
      case "copyConnection":
        return this.copyConnection(id);
      case "settingsBack":
        if (this.vehicleReview?.draft && this.vehicleReview.draft === this.vehicleDraft) {
          this.vehicleReview = null;
          return this.drawCarSettings();
        }
        return this.manageCar(this.vehicleDraft.vehicle);
      case "reviewSettings":
        return this.reviewSettings();
      case "saveSettings":
        return this.saveSettings();
      case "addCar":
        return this.editCar();
      case "renameCar":
        return this.editCar(id);
      case "carBack":
        return this.drawCarForm();
      case "deleteCar":
        if (id !== this.vehicleDraft?.vehicle) throw Error("הרכב השתנה. יש לבחור מחדש.");
        return this.reviewCar(true);
      case "reviewCar":
        return this.reviewCar(false);
      case "saveCar":
        return this.saveCar();
      case "journal":
        return this.journal();
      case "account":
      case "accountMonth":
        return this.loadAccount(key === "accountMonth");
      case "accountTab":
        if (!Object.hasOwn(accountTabs, id)) throw Error("בחרו שירות מהרשימה.");
        this.account.tab = id;
        return this.drawAccount();
      case "accountBack":
        return this.drawAccount();
      case "refreshAccount":
        return this.loadAccount(false, true);
      case "checkoutOptions":
        return this.checkoutOptions(id);
      case "searchCheckout":
        return this.searchCheckout();
      case "reviewCheckout":
        return this.reviewCheckout(id);
      case "enterTicket":
        return this.readTicket();
      case "ticketBack":
        this.checkCheckout(this.checkout);
        if (!this.checkout.ticket || this.checkout.review) throw Error(checkoutStale);
        return this.checkoutOptions("payment", this.checkout.query);
      case "cancelCheckout":
        return this.cancelCheckout();
      case "payCheckout":
        return this.payCheckout();
      case "getReport":
      case "getInvoice":
        return this.prepareDocument(key === "getInvoice", id);
      case "lotSearch":
      case "lotSubmit":
        return this.searchLots(key === "lotSubmit");
      case "reportMonth":
      case "reportWeek":
      case "reportApply":
        return this.loadReport(key === "reportApply" ? "custom" : key === "reportWeek" ? "week" : "month");
      case "reportFilter":
        return this.drawReport(false, true);
      case "limits":
        return this.editLimits();
      case "reviewLimits":
        return this.reviewLimits();
      case "editLimits":
        return this.drawLimits(this.pendingLimits);
      case "saveLimits": {
        const data = this.pendingLimits;
        if (!data || data.vehicle !== this.vehicle)
          throw Error("בחירת הרכב השתנתה. יש לפתוח את המגבלות מחדש.");
        const current = await this.read("preferences", { vehicle: data.vehicle });
        if (
          this.vehicle !== data.vehicle ||
          current.daily !== this.limits.daily ||
          current.monthly !== this.limits.monthly
        )
          throw Error("הרכב או המגבלות השתנו. יש לבדוק אותם מחדש לפני שמירה.");
        const result = await this.read("set_limits", { ...data, confirm: true });
        if (result?.daily !== data.daily || result?.monthly !== data.monthly)
          throw Error("לא ניתן לאמת את שמירת המגבלות. פתחו את המסך מחדש ובדקו את הסכומים.");
        this.pendingLimits = null;
        this.dialog.close();
        this.notice("מגבלות ההוצאה נשמרו");
        return;
      }
      case "favorite":
      case "removeFavorite":
        return this.changeFavorite(key === "removeFavorite");
      case "rememberZone": {
        const choices = this.locationCheck;
        await this.rememberZone(choices, choices?.candidates[+id]);
        if (!this.dialog.open || this.locationCheck !== choices) return;
        this.locationCheck = null;
        this.dialog.close();
        this.notice("האזור נשמר להצעה הבאה כאן. החניה לא השתנתה.");
        return;
      }
      case "useZone": {
        const candidate = this.zoneHint()?.suggestion;
        if (!candidate) throw Error("יש לבדוק את המיקום מחדש.");
        await this.readNearby();
        if (!this.dialog.open) return;
        if (!sameZone(candidate, this.zoneHint()?.suggestion)) {
          this.drawForm();
          throw Error("הצעת האזור השתנתה. בדקו את השלט ובחרו אזור.");
        }
        return this.chooseSavedPlace(candidate);
      }
      case "forgetFavorite": {
        const f = this.favorites[+id];
        const data = this.validatePlace();
        if (!f || data.city_id !== f.city_id || data.zone_id !== f.zone_id)
          throw Error("הבחירה השתנתה. יש לבדוק את המיקום מחדש.");
        this.removingFavorite = data;
        return this.show(
          "הסרה מהמועדפים",
          `<strong>${esc(f.city)} · ${esc(place(f.zone))}</strong>
            <p class="note">המקום יוסר מהרשימה המשותפת לרכבים. תזמונים קיימים יישמרו.</p>`,
          btn("back", "חזרה") + btn("removeFavorite", "הסרה", "", "danger"),
        );
      }
      case "detectSwitch": {
        const state = this.state(detectionSwitch);
        if (state === "on")
          return this.confirm(
            "כיבוי זיהוי החניה",
            "ההדמיה וההתראות שלה ייפסקו, ובחירות האזור לפי מיקום יימחקו. החניה והתזמונים יישארו ללא שינוי.",
            "detectOff",
            "כיבוי ההדמיה",
          );
        if (this.hasAndroidPhone()) throw Error("הדמיית מיקום ותנועה זמינה באייפון בלבד.");
        if (state !== "off" || !ok(this.vehicle)) throw Error("בחרו רכב ובדקו את זמינות הזיהוי.");
        this.detectionCar = this.vehicle;
        return this.confirm(
          "הדמיית זיהוי חניה",
          summaryRow("רכב", esc(this.detectionCar)) +
            `<p>הזיהוי משתמש במיקום ובנתוני התנועה של האייפון. מדי פעם המיקום יישלח ל־Cello לבדיקת אזור החניה.</p>
          <p class="note">בפתיחת טופס הפעלה נבדוק את המיקום הזמין ב־Home Assistant. בחירת אזור מתאים תישמר מקומית להצעה בביקור הבא.</p>
          <p class="note">הרכיב אינו שומר מסלול. זמני עדכון, מצב הזיהוי והמשוב עשויים להישמר בהיסטוריה של Home Assistant.</p>
          <p class="explain">תשובות ״כן״ ו״לא״ הן משוב בלבד. ההדמיה לא תפעיל, תאריך או תסיים חניה.</p>`,
          "detectOn",
          "אישור ההדמיה",
        );
      }
      case "detectOn":
      case "detectOff": {
        const enable = key === "detectOn";
        if (
          this.state(detectionSwitch) !== (enable ? "off" : "on") ||
          (enable && (this.hasAndroidPhone() || !ok(this.detectionCar) || this.vehicle !== this.detectionCar))
        )
          throw Error("הבחירה השתנתה. יש לבדוק שוב את פרטי הזיהוי.");
        await this.service(enable ? "turn_on" : "turn_off", { entity_id: detectionSwitch }, "switch");
        this.dialog.close();
        this.notice(enable ? "הדמיית זיהוי החניה הופעלה" : "ההדמיה כובתה");
        return;
      }
      case "detectLocation":
      case "detectTests":
      case "detectArrival":
      case "detectDeparture":
        if (this.state(detectionSwitch) !== "on") throw Error("יש להפעיל קודם את ההדמיה.");
        if (key === "detectLocation") return this.inspectDetection();
        if (key === "detectTests")
          return this.show(
            "התראת בדיקה לאייפון",
            "בחרו איזו התראה לשלוח. תשובות ״כן״ ו״לא״ הן משוב בלבד. הבדיקה לא תפעיל או תסיים חניה.",
            btn("detectArrival", "בדיקת הגעה", "car-outline", "soft") +
              btn("detectDeparture", "בדיקת יציאה", "car-arrow-right", "soft"),
          );
        await this.read("test_detection", { kind: key === "detectArrival" ? "arrival" : "departure" });
        this.dialog.close();
        this.notice("נשלחה בקשה להתראת בדיקה בלבד. החניה לא השתנתה.");
        return;
      case "refresh":
        await this.press("refresh");
        this.epoch++;
        this.plans = (await this.read("list_plans")).plans;
        this.plansReady = true;
        this.listError = false;
        await this.loadFleet(true);
        this.notice("נתוני החניה עודכנו");
        return;
      case "rates":
      case "start":
      case "tomorrow":
      case "weekly":
      case "schedule":
        return this.form(key);
      case "edit":
        if (!p) throw Error("התזמון השתנה. יש לרענן את הרשימה.");
        return this.form(key, p);
      case "existing":
        if (!this.suggestion?.existing) throw Error("יש לרענן את רשימת התזמונים.");
        return this.form("edit", this.suggestion.existing);
      case "nextOpening":
        return this.nextOpening();
      case "scheduleHere":
        this.validatePlace();
        this.draft.kind = "schedule";
        return this.drawForm();
      case "back":
        return this.drawForm();
      case "repeat":
      case "once":
        this.draft.weekly = key === "repeat";
        return this.drawForm();
      case "manual":
        this.draft.time = this.draft.manualTime || "";
        return this.drawForm();
      case "day": {
        const list = this.draft.weekdays;
        this.draft.weekdays = list.includes(+id) ? list.filter((n) => n !== +id) : [...list, +id].sort();
        this.drawForm();
        this.sheet.querySelector('[data-do="day"][data-id="' + id + '"]')?.focus({ preventScroll: true });
        return;
      }
      case "preview":
        return this.reviewSchedule();
      case "save":
        return this.commit(
          "save_plan",
          { preview_id: this.review.preview_id },
          this.review.plan_id ? "התזמון עודכן" : "התזמון נשמר",
        );
      case "cancel":
        if (!p) throw Error("התזמון השתנה. יש לרענן את הרשימה.");
        this.removing = { plan_id: p.plan_id, revision: p.revision };
        return this.confirm(
          "ביטול תזמון",
          `<h3>${esc(p.location)}</h3>${summaryRow("רכב", esc(p.vehicle))}${summaryRow("הפעלה קרובה", when(p.next_at))}${summaryRow("חזרה", dayNames(p.weekdays))}<p class="explain">${p.weekdays.length ? "כל מועדי הסדרה יבוטלו. " : ""}החניה הפעילה תישאר בתוקף.</p>`,
          "remove",
          "ביטול התזמון",
          "danger",
        );
      case "remove":
        return this.commit("cancel_plan", this.removing, "התזמון בוטל");
      case "checkStart": {
        const data = this.validatePlace();
        const info = await this.checkHours(data);
        if (!info) return;
        this.startData = {
          ...data,
          expected_close: info.closes_at,
          expected_price: info.price,
          expected_tariff: info.tariff_id,
        };
        this.startSelection = this.vehicle;
        return this.confirm(
          "הפעלת חניה בתשלום",
          summaryRow("רכב", esc(data.vehicle)) +
            summaryRow("מיקום", esc(info.location)) +
            summaryRow("תשלום עד", clock(info.closes_at)) +
            summaryRow("תעריף אורח לשעה", amount(info.price)) +
            '<p class="explain">החיוב בפועל נקבע ב־Cello לפי הזכאות. בדקו את השילוט באזור.</p>' +
            this.rateTable(),
          "payStart",
          "הפעלה בתשלום",
          "primary",
          "back",
        );
      }
      case "payStart": {
        const data = this.validatePlace();
        const current = await this.checkHours(data);
        if (!current) return;
        const approved = this.startData;
        if (
          !approved ||
          this.startSelection !== this.vehicle ||
          current.closes_at !== approved.expected_close ||
          current.price !== approved.expected_price ||
          current.tariff_id !== approved.expected_tariff ||
          Object.entries(data).some(([k, v]) => v !== approved[k])
        ) {
          this.drawForm();
          throw Error("פרטי החניה השתנו. בדקו אותם לפני אישור נוסף.");
        }
        if (this.vehicle !== approved.vehicle) await this.selectCar(approved.vehicle);
        await this.service("start_parking", { ...approved, confirm: true });
        break;
      }
      case "extend":
        return this.previewRenewal();
      case "payExtend": {
        const review = this.extension;
        this.extension = null;
        const button = this.sheet.querySelector('[data-do="payExtend"]');
        if (button) button.disabled = true;
        this.checkRenewal(review);
        const { vehicle, session_id, renewal_id } = review;
        await this.service("confirm_renewal", { vehicle, session_id, renewal_id, confirm: true });
        this.dialog.close();
        this.notice("החניה הוארכה");
        return;
      }
      case "stop": {
        if (!this.selectedReady || !this.active || !this.session) throw Error("יש לבחור חניה פעילה.");
        const data = { vehicle: this.vehicle, session_id: this.session, confirm: true };
        const details = this.currentDetails();
        const result = await this.read("request_stop", data);
        if (
          !result?.pending ||
          data.session_id !== result.session_id ||
          data.vehicle !== this.vehicle ||
          data.session_id !== this.session
        )
          throw Error("החניה השתנתה. יש לרענן.");
        this.stopCar = data.vehicle;
        this.stopId = data.session_id;
        this.stopExpiry = result.expires_at;
        return this.stopPrompt(details);
      }
      case "reviewStop":
        this.stopCar = this.attrs("binary_sensor.cello_stop_pending").vehicle;
        this.stopExpiry = this.attrs("binary_sensor.cello_stop_pending").expires_at;
        this.stopId = this.attrs("binary_sensor.cello_stop_pending").session_id;
        if (!this.stopId || this.stopId !== this.session || this.stopCar !== this.vehicle)
          throw Error("יש לבדוק את בקשת הסיום.");
        return this.stopPrompt(this.currentDetails());
      case "payStop":
        if (
          !this.selectedReady ||
          this.stopCar !== this.vehicle ||
          this.stopCar !== this.attrs("binary_sensor.cello_stop_pending").vehicle ||
          !this.stopExpiry ||
          !(Date.parse(this.stopExpiry) > Date.now()) ||
          this.stopExpiry !== this.attrs("binary_sensor.cello_stop_pending").expires_at ||
          !this.stopId ||
          this.stopId !== this.session ||
          this.stopId !== this.attrs("binary_sensor.cello_stop_pending").session_id
        )
          throw Error("האישור פג או שהחניה השתנתה.");
        this.stopId = null;
        await this.press("confirm_stop");
        break;
      case "cancelStop":
        await this.press("cancel_stop");
        this.dialog.close();
        this.notice("בקשת הסיום בוטלה");
        return;
      case "switch":
        if (
          !ok(id) ||
          id !== this.vehicle ||
          this.otherOwner(id) ||
          !ok(this.state("switch.cello_auto_extend"))
        )
          throw Error("הבחירה השתנתה. יש לבדוק את הרכב מחדש.");
        this.renewalReview = { vehicle: id, enabled: !this.autoOn, status: this.auto.status };
        if (this.autoOn)
          return this.confirm(
            "כיבוי בקשות הארכה",
            summaryRow("רכב", this.vehicleTitle(id)) +
              "כיבוי המתג יבטל גם הפעלת בוקר שאושרה לרכב הזה דרך התראת סוף היום. תזמונים נפרדים יישארו בתוקף.",
            "disable",
            "כיבוי",
          );
        return this.confirm(
          "בקשות הארכה בטלפון",
          summaryRow("רכב", this.vehicleTitle(id)) +
            renewalTerms +
            " ההגדרה תישמר גם לחניות הבאות של הרכב הזה. כל הארכה תצריך אישור חדש.",
          "enable",
          "הפעלת בקשות אישור",
        );
      case "enable":
      case "disable": {
        const request = this.renewalReview;
        this.renewalReview = null;
        if (
          !request ||
          request.vehicle !== this.vehicle ||
          request.enabled !== (key === "enable") ||
          request.enabled === this.autoOn ||
          request.status !== this.auto.status
        )
          throw Error("הרכב או מצב ההארכה השתנו. יש לבדוק שוב את ההגדרה.");
        const result = await this.read("set_renewal", {
          vehicle: request.vehicle,
          enabled: request.enabled,
          confirm: true,
        });
        if (!result?.verified || result.vehicle !== request.vehicle)
          throw Error("לא ניתן לאמת את השינוי. בדקו את מצב ההארכה לרכב.");
        this.dialog.close();
        this.notice("ההגדרה נשמרה");
        return;
      }
      case "skip":
        await this.respondToRenewal(id, "skip");
        this.notice("ההארכה הקרובה בוטלה");
        return;
      case "approveTomorrow":
        if (id !== this.vehicle || this.auto.status !== "offer" || !this.auto.tomorrow_at)
          throw Error("הצעת הבוקר השתנתה. יש לבדוק את ההצעה מחדש.");
        this.morning = JSON.stringify([this.vehicle, this.auto]);
        return this.confirm(
          "תזמון ל" + relative(this.auto.tomorrow_at),
          `הרכב ${this.vehicleTitle(this.vehicle)} עדיין חונה ב${esc(this.auto.location)}?${summaryRow("הפעלה", when(this.auto.tomorrow_at))}${summaryRow("תעריף לשעה", amount(this.auto.tomorrow_price))}`,
          "payTomorrow",
          "אישור תזמון בתשלום",
        );
      case "payTomorrow": {
        if (this.morning !== JSON.stringify([this.vehicle, this.auto])) throw Error("הפרטים השתנו.");
        const opening = this.auto.tomorrow_at;
        this.morning = null;
        await this.respondToRenewal(this.vehicle, "tomorrow");
        this.dialog.close();
        this.notice("נקבעה הפעלה ל" + momentLabel(opening));
        return;
      }
      case "cancelTomorrow":
        await this.respondToRenewal(id, "cancel");
        this.notice("לא תופעל חניה בהצעת הבוקר");
        return;
      case "offer": {
        this.offerCar = this.vehicle;
        let message = "";
        try {
          await this.press("review_offer");
        } catch (e) {
          message = e.message;
        }
        if (!ok(this.offerCar) || this.offerCar !== this.vehicle || !this.available("review_offer"))
          throw Error("הרכב או ההצעה השתנו. יש לפתוח את ההודעה מחדש.");
        return this.show(
          "הודעה מ־Cello",
          `<p class="explain">${esc(message)}</p><label>קוד ההצעה מההודעה<input name="reference" maxlength="6" autocomplete="off"></label>`,
          btn("cancelOffer", "ביטול") + btn("payOffer", "אישור בתשלום", "", "primary"),
        );
      }
      case "cancelOffer":
        await this.press("cancel_offer");
        this.dialog.close();
        return;
      case "payOffer":
        if (!this.offerCar || this.offerCar !== this.vehicle || !this.available("review_offer"))
          throw Error("הרכב או ההצעה השתנו. יש לפתוח את ההודעה מחדש.");
        await this.service(
          "set_value",
          {
            entity_id: "text.cello_offer_reference",
            value: this.sheet.querySelector("[name=reference]").value,
          },
          "text",
        );
        if (this.offerCar !== this.vehicle) throw Error("בחירת הרכב השתנתה. יש לבדוק את ההצעה מחדש.");
        this.offerCar = null;
        await this.press("confirm_offer");
        break;
      default:
        throw Error("הפעולה אינה זמינה. יש לרענן את הלוח.");
    }
    this.dialog.close();
    this.notice("הפעולה אומתה מול Cello");
  }
  stopPrompt(details) {
    this.show(
      "אישור סיום חניה",
      details +
        '<p class="notice">האישור יסיים את החניה עכשיו ויסגור אותה לחיוב. הבקשה בתוקף ל־60 שניות.</p>',
      btn("cancelStop", "להשאיר פעילה") + btn("payStop", "לסיים עכשיו", "", "danger"),
    );
  }
}

const styles = /* CSS */ `
:host{display:block;--bg:#f3f7f9;--surface:#fff;--ink:#18364a;--muted:#637789;--line:#dce6ec;--accent:#126b72;--soft:#e8f3f2;--warning:#a55d16;--warning-bg:#fff7e9;--red:#a43b35;--on-accent:white;font-family:Arial,"Noto Sans Hebrew",sans-serif}
*{box-sizing:border-box}main{background:var(--bg);color:var(--ink);font-size:15px;line-height:1.45;padding:32px clamp(16px,3.2vw,56px) 26px;min-height:calc(100dvh - 56px);color-scheme:light}
main[data-dark=true]{--bg:#17232d;--surface:#202f3b;--ink:#edf5f9;--muted:#adbfcc;--line:#354957;--accent:#75d3d4;--soft:#293f47;--warning:#f3c37d;--warning-bg:#3b3328;--red:#ffafa5;--on-accent:#152c38;color-scheme:dark}
[hidden]{display:none!important}.page{max-width:1400px;margin:auto;container-type:inline-size}h1,h2,h3,p{margin:0}h1{font-size:clamp(27px,3vw,38px);line-height:1.2;letter-spacing:-1.2px}h2{font-size:20px;line-height:1.3}h3{font-size:16px;margin:16px 0 6px}p,small,.timeline,.note,.pair>span{color:var(--muted);font-size:13px}p,span,strong,b,h2,h3{overflow-wrap:anywhere}small{display:block}
button,select,input,summary{-webkit-tap-highlight-color:transparent;touch-action:manipulation;cursor:pointer;color:inherit;font:inherit}
button,input,select{background:var(--surface);border-radius:12px;border:1px solid var(--line);padding:10px 13px;min-height:44px;min-width:0}
button{display:inline-flex;align-items:center;justify-content:center;gap:8px;line-height:1.3;font-weight:600}
button:hover:enabled,summary:hover,select:hover{border-color:var(--accent);color:var(--accent);background:var(--soft)}
button:focus-visible,select:focus-visible,summary:focus-visible,input:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
button:disabled{opacity:.5;cursor:not-allowed}
main[aria-busy=true] :is(button,input,select){pointer-events:none;cursor:wait}main[aria-busy=true] footer .primary{opacity:.6}
button.primary,button.chosen{background:var(--accent);color:var(--on-accent);border-color:var(--accent)}button.primary:hover{background:var(--accent);color:var(--on-accent);filter:brightness(1.1)}
.page:has(.live [data-do="schedule"]) .plans .head [data-do="schedule"]{display:none}
button.danger{color:var(--red)}button.soft{background:var(--soft);color:var(--accent);border-color:transparent}
.flat{padding:6px 2px;border:0;color:var(--accent);background:transparent;font-size:14px}
ha-icon{display:inline-flex;width:22px;height:22px;--mdc-icon-size:22px;flex:none;pointer-events:none}
button *{pointer-events:none}.grow{flex:1;min-width:0}
header,.tools,.vehicle,.head,.badge,.timeline,.pair,.note,.actions,.inline,.totals,.sheet-head,footer,.line,.check,.metrics,.segmented,.rates{display:flex;align-items:center;gap:12px}
header,.timeline,.pair,.totals,.sheet-head{justify-content:space-between}
header{margin-bottom:26px}.date{font-size:14px;margin-bottom:6px}.tools{gap:10px}.vehicle{padding:6px 10px;gap:8px}.vehicle ha-icon,.session ha-icon{color:var(--accent)}.vehicle ha-icon:last-child{--mdc-icon-size:16px;width:16px;height:16px}.vehicle small{font-size:12px;font-weight:400}
.plate{font-variant-numeric:tabular-nums;letter-spacing:.04em;white-space:nowrap}.other-cars{margin:-8px 0 16px}.other-cars .notice{margin:0 0 12px}.other-cars nav{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,265px),1fr));gap:8px}
.session{justify-content:flex-start;text-align:start;min-height:60px}.session[aria-pressed=true]{background:var(--soft);border-color:var(--accent)}.session small,.car-row small{font-weight:400;margin-top:2px}.session .until{margin-inline-start:auto;text-align:end;white-space:nowrap;font-variant-numeric:tabular-nums;color:var(--accent)}.session .soon{color:var(--warning)}
.car-row{display:flex;align-items:center;justify-content:space-between;gap:9px;min-height:58px;font-weight:600}.car-row+.car-row{border-top:1px solid var(--line)}.car-row .flat{padding-block:14px}.car-row .flat[aria-pressed]{flex:1;justify-content:flex-start;text-align:start;color:var(--ink)}.car-row .flat[aria-pressed=true]{color:var(--accent)}.car-row .square{flex:none}.car-row .flat[aria-pressed] ha-icon{width:23px;height:23px;--mdc-icon-size:23px}
.square{width:44px;padding:0;color:var(--accent)}
.grid,.column,.row,.week{display:grid;gap:20px;align-items:start;min-width:0}
.rates ha-icon:last-child{margin-inline-start:auto;--mdc-icon-size:18px;width:18px;color:var(--muted)}
.planned small{font-size:13px;margin-top:3px;font-weight:400;color:var(--ink)}
.grid{grid-template-columns:minmax(0,7fr) minmax(0,5fr)}
section,.rates{border:1px solid var(--line);background:var(--surface);border-radius:20px;padding:24px;min-width:0;overflow:hidden}
.tile{display:grid;place-items:center;width:42px;height:42px;flex:none;border-radius:13px;color:var(--accent);background:var(--soft)}.head p{font-size:13px;margin-top:3px}.badge{padding:6px 10px;gap:4px;border:1px solid var(--line);border-radius:30px;white-space:nowrap;font-size:13px;color:var(--accent);font-weight:600}
.badge ha-icon,.check ha-icon,.flat ha-icon{width:17px;height:17px;--mdc-icon-size:17px}
.metrics{margin:28px 0 20px;gap:0;text-align:center}.metrics>div{flex:1}.metrics>div+div{border-inline-start:1px solid var(--line)}.metrics strong,.totals b{font-size:clamp(30px,4vw,54px);display:block;letter-spacing:-1.7px;line-height:1.25;font-variant-numeric:tabular-nums;margin-top:3px}
.metrics div+div strong{font-size:clamp(25px,3.2vw,42px)}
.track{height:7px;border-radius:20px;background:var(--soft);overflow:hidden}.track i{display:block;height:100%;background:var(--accent);border-radius:20px}
.timeline{margin-top:8px}.timeline span:nth-child(2){font-size:12px}.note{gap:6px 20px;flex-wrap:wrap;justify-content:space-between;margin-top:15px;font-size:14px}
.actions{margin-top:20px}.actions button{flex:1;min-height:47px}.check{gap:5px;margin-top:15px;font-size:12px}.check ha-icon{color:var(--accent)}
.totals{margin:16px 0}.totals b{font-size:34px}.totals span{font-size:19px}
.pair{padding:11px 0;border-top:1px solid var(--line);font-size:14px}.pair b{text-align:left}.pair>span{flex-shrink:0;max-width:52%}
article{margin-top:16px;padding-top:14px;border-top:1px solid var(--line)}article>span{display:inline-block;margin-inline-start:10px;font-size:13px;color:var(--accent)}article p{margin-top:6px}.inline{gap:16px}
.empty{padding:18px 0 0;margin-top:16px;border-top:1px solid var(--line)}.empty p{margin-top:4px}.empty button{margin-top:4px}.rates{justify-content:flex-start;padding:18px 22px;font-size:16px}.rates ha-icon{color:var(--accent)}
.toggle{width:52px;min-height:44px;position:relative;border:none;background:none;padding:0}
.toggle:before,.toggle i{content:"";position:absolute;border-radius:20px}.toggle:before{background:var(--muted);width:49px;height:29px}.toggle i{background:var(--surface);width:23px;height:23px;left:5px}
.toggle[aria-checked=true]:before{background:var(--accent)}.toggle[aria-checked=true] i{left:24px}
.toast{position:fixed;inset:auto 12px max(20px,env(safe-area-inset-bottom));margin:auto;max-width:490px;padding:15px 18px;border-radius:14px;background:var(--ink);color:var(--surface);z-index:5;overflow-wrap:anywhere;white-space:pre-wrap}
dialog{margin:auto;background:var(--surface);color:var(--ink);padding:0;border:none;border-radius:22px;box-shadow:0 14px 64px #102c4133;width:min(560px,calc(100vw - 32px));max-width:100vw;max-height:94dvh;overflow:hidden}
dialog::backdrop{background:#0c23375c}.sheet{display:flex;flex-direction:column;max-height:94dvh}.sheet-head,footer{padding:16px 24px;flex:none}footer{border-top:1px solid var(--line);padding-bottom:max(16px,env(safe-area-inset-bottom))}.sheet-head{border-bottom:1px solid var(--line)}.sheet-head button{border:0;background:var(--bg);border-radius:50%}
.scroll{overflow:auto;overscroll-behavior:contain;padding:18px 24px 20px;min-height:0}
footer button{flex:1;min-height:48px}footer button.primary{flex:2}
.row{grid-template-columns:1fr 1fr;gap:12px}.scroll label{display:flex;flex-direction:column;gap:6px;min-width:0;font-size:14px;font-weight:600;margin:0 0 14px}
input,select{width:100%;font-size:16px;font-weight:400;max-width:100%;text-overflow:ellipsis}input[type=date],input[type=time]{direction:ltr;min-height:46px;text-align:center;appearance:none}
.scroll label.line{flex-direction:row;align-items:center;min-height:44px;gap:10px;margin:0 0 10px}input[type=checkbox]{width:20px;height:20px;min-height:20px;flex:none;accent-color:var(--accent);padding:0;margin:0}
.segmented{background:var(--bg);border-radius:14px;padding:4px;gap:4px;margin-bottom:16px}.segmented button{flex:1;border:none;background:transparent;font-size:14px}.segmented button.chosen{background:var(--surface);color:var(--accent);box-shadow:0 1px 4px #18364a16}
.week{grid-template-columns:repeat(7,minmax(0,1fr));gap:6px;margin-bottom:14px}.week button{padding:0}
details{padding-top:4px;border-top:1px solid var(--line)}summary{padding:12px 0;color:var(--accent);font-weight:600}
.detector{margin-top:14px}.detector summary{padding-bottom:6px;font-size:14px}.detector[open] summary{padding-bottom:14px}.detector .actions{flex-wrap:wrap;margin-top:14px}.detector .actions button{flex-basis:125px;padding-inline:6px}
.connect-guide{font-size:14px}.connect-guide ol{margin:0 0 12px;padding-inline-start:20px}.connect-guide li+li{margin-top:6px}.copy-row{display:flex;align-items:flex-end;gap:8px;margin-bottom:12px}.copy-row .square{flex:none}.scroll .copy-row label{flex:1;margin:0}.copy-row input{background:var(--bg);cursor:text}.copy-status{color:var(--accent)}
.notice,.explain{padding:13px 15px;margin:14px 0 0;border-radius:12px;font-size:14px;white-space:pre-wrap}.notice{background:var(--warning-bg);color:var(--warning)}.explain{background:var(--soft);color:var(--ink)}.warn{color:var(--red)}
.log-link{width:100%;justify-content:flex-start;font-size:13px;margin:10px 0 -10px;border-top:1px solid var(--line);border-radius:0}
.log-link ha-icon:last-child{margin-inline-start:auto}.ledger{margin-top:10px;gap:8px;flex-wrap:wrap}.ledger button{padding:8px 6px;font-size:14px;flex:1 1 130px;gap:6px}
.favorites,.range-filter,.expense-line,.expense-figure figcaption{display:flex;align-items:center;gap:10px;justify-content:space-between}
.favorites{margin-bottom:12px}.favorites button{flex:none}.favorites select{color:var(--accent);border-color:var(--soft);background:var(--soft)}
.nearby{padding:12px 14px;margin-bottom:14px;border-radius:12px;background:var(--soft);color:var(--accent);font-size:14px}.nearby p{color:var(--ink);margin:4px 0}.nearby .flat{background:transparent}
.journal{list-style:none;margin:0;padding:0}.journal li{display:flex;gap:12px;align-items:flex-start;padding:12px 0;border-top:1px solid var(--line);overflow-wrap:anywhere}
.journal small,.expense-line small{margin-top:3px}.journal li>span{color:var(--muted)}.journal .ok>span{color:var(--accent)}.journal .warning>span{color:var(--warning)}.journal .error>span{color:var(--red)}
.caps{margin-top:18px}.periods button{padding:8px 4px}.range-filter{margin-bottom:14px}
.expense-summary{padding-top:4px}.expense-summary .totals{margin:4px 0}.expense-figure{margin:18px 0 24px}
.expense-figure figcaption{font-size:14px;font-weight:600;flex-wrap:wrap}.expense-figure figcaption span{font-size:13px;font-weight:400;color:var(--muted)}
.bars{display:flex;gap:1px;border-top:1px solid var(--line);margin:12px 0 0;padding:0 7px}
.bars>div{min-width:0;flex:1;position:relative}.bars>div>div{height:80px;display:flex;align-items:flex-end;justify-content:center;border-bottom:1px solid var(--line)}
.bars i{display:block;max-width:28px;width:84%;border-radius:4px 4px 0 0;background:var(--accent);opacity:.65}.bars .peak{opacity:1}
.bars small{display:flex;justify-content:center;min-height:18px;margin-top:3px;font-size:12px;overflow-wrap:normal}.expense-date{padding-top:10px;margin-top:10px;border-top:1px solid var(--line);color:var(--accent);font-weight:600}
.expense-line{padding:7px 0;font-size:14px}.expense-line b{flex:none;font-variant-numeric:tabular-nums}
.links{display:grid;gap:1px;background:var(--line);border:1px solid var(--line);border-radius:18px;overflow:hidden}.links .rates{border:0;border-radius:0;padding:15px 18px}
.query{display:flex;gap:10px;align-items:flex-end;margin-bottom:14px}.query label{flex:1}.scroll .query label{margin:0}.periods button small{font-weight:400;margin-top:2px;font-size:12px}
.expense-summary .totals{flex-wrap:wrap}.expense-summary .totals b{font-size:clamp(25px,8vw,34px)}
.bill{padding:12px 0}.bill+.bill{border-top:1px solid var(--line)}.bill .flat{flex:none}.bill>span{color:var(--accent);font-size:13px}
.checkout-head,.terms{display:flex;align-items:center;gap:8px;font-weight:600;color:var(--accent)}.checkout-head,.checkout-hint{margin-bottom:12px}.checkout-head+.ledger{margin:0 0 16px}
.checkout-item p{white-space:pre-wrap}.checkout-option{width:100%;text-align:start;justify-content:flex-start;margin-top:10px;min-height:48px}.checkout-option small{margin-top:3px;font-weight:400;color:var(--ink)}.checkout-option bdi,footer bdi{white-space:nowrap}
.ticket-pickers{display:grid;grid-template-columns:repeat(auto-fit,minmax(128px,1fr));gap:10px;margin:16px 0}
.scroll label.ticket-picker{position:relative;align-items:center;justify-content:center;background:var(--soft);color:var(--accent);min-height:82px;margin:0;padding:12px 6px;border-radius:14px;overflow:hidden;cursor:pointer}
.ticket-picker input{position:absolute;inset:0;opacity:0;height:100%;padding:0}.ticket-picker:focus-within,.scroll textarea:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
.scroll textarea{width:100%;font:inherit;font-size:16px;font-weight:400;background:var(--surface);color:var(--ink);border-radius:12px;border:1px solid var(--line);padding:10px 13px;resize:vertical}.ticket-status:not(:empty){margin-top:12px;color:var(--accent)}
.terms{min-height:44px;width:fit-content}.terms ha-icon{--mdc-icon-size:17px}.scroll label.consent{margin:10px 0 4px}.billing{margin:20px 0 0;padding-top:16px;border-top:1px solid var(--line)}.billing+.expense-date{border:0;padding-top:0}
.file{display:flex;flex:1;justify-content:center;align-items:center;gap:8px;padding:10px;background:var(--soft);border-radius:12px;color:var(--accent);font-weight:600;text-decoration:none;min-height:44px}
.file:focus-visible{outline:3px solid var(--accent);outline-offset:2px}.file:hover{text-decoration:underline}
@container (max-width:920px){.grid,.column{gap:16px}section{padding:18px}.head{gap:9px}h2{font-size:18px}.head .soft{padding:8px;font-size:13px}}
@container (max-width:760px){
.grid{grid-template-columns:minmax(0,1fr)}
.metrics strong{font-size:44px}.metrics div+div strong{font-size:33px}
}
@media(max-width:700px){
main{padding:16px 14px max(20px,env(safe-area-inset-bottom))}header{margin-bottom:16px;gap:6px}.date{font-size:11px;margin-bottom:5px}h1{font-size:25px;letter-spacing:-.6px}.tools{gap:6px}.vehicle{padding:5px 7px;font-size:14px;gap:5px}.vehicle ha-icon{--mdc-icon-size:19px;width:19px;height:19px}
.other-cars{margin:0 0 14px}.session{padding:8px 10px;font-size:14px}.session small{font-size:12px}.car-row{flex-wrap:wrap}.car-row .flat[aria-pressed]{min-width:0}
section{padding:16px;border-radius:18px}.grid,.column{gap:14px}.tile{width:34px;height:34px;border-radius:11px}.tile ha-icon{width:20px;height:20px;--mdc-icon-size:20px}.head p{font-size:12px}h2{font-size:18px}
.metrics{margin:20px 0 16px}.badge{font-size:12px;padding:5px 8px}.actions{gap:8px;margin-top:16px}.actions button{font-size:14px;padding:10px 6px;gap:5px}.note{font-size:13px;gap:5px 10px}.totals b{font-size:29px}
dialog{width:100%;margin:auto 0 0;max-height:calc(100dvh - 20px);border-radius:24px 24px 0 0}.sheet{max-height:calc(100dvh - 20px)}.sheet-head,footer{padding:12px 16px}.scroll{padding:16px}.sheet-head button{min-height:40px;width:40px}footer{padding-bottom:max(16px,env(safe-area-inset-bottom));gap:8px}footer button{padding:9px 8px;font-size:14px}
}
@media(max-width:375px){.vehicle ha-icon{display:none}h1{font-size:22px}.metrics strong{font-size:37px}.metrics div+div strong{font-size:28px}.head{gap:6px}.badge ha-icon{display:none}.actions button{font-size:13px}.week{gap:3px}.week button{border-radius:9px}.row{gap:8px}.scroll input,.scroll select{padding:8px 5px}}
`;

if (!customElements.get("cello-parking-card")) customElements.define("cello-parking-card", CelloParkingCard);
