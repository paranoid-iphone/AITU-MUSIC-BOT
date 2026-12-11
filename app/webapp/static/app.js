"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const initData = (tg && tg.initData) || "";
const REFRESH_MS = 30000;
const LOADING_DELAY_MS = 300; // the top bar appears only when a request takes longer than this
const TOAST_MS = 3000;
const ROUTES = ["schedule", "mine", "bands", "admin", "me", "concerts"];
const NAV_ROUTES = ["schedule", "concerts", "bands", "me", "admin"];
const NAV_ICONS = { schedule: "▦", concerts: "✶", mine: "◷", bands: "♬", me: "◎", admin: "⋯" };
const TELEGRAM_LANGUAGES = { ru: "ru", en: "en", kk: "kz", kz: "kz" };
const BOOKABLE_PURPOSES = ["self", "concert"];
const PERSONAL = "personal";
const CLUB = "club"; // "Для кого" → the club: staff time through /priority
const JOIN_PARAM = /^join_([A-Za-z0-9]{1,30})$/;

const state = {
  me: null,
  sessionExpired: false, // /me answered 401: the signed session is gone, not the server
  shownRoute: null, // the route whose content is on screen (a placeholder is drawn when it changes)
  strings: {},
  renderToken: 0,
  refreshTimer: null,
  data: null, // last /schedule payload
  free: new Map(), // date -> Set of "HH:MM" cells that can be booked
  selection: null, // { date, from, to } in minutes; `to` is exclusive
  closeSheet: null, // set while a bottom sheet is open
  adminTab: "requests",
  adminQuery: "",
  adminStatus: "",
  adminSearchToken: 0,
  historyGroup: "", // club group id filtering the history tab, "" = every group
  historyQuery: "", // free text over the band and the person who made the change
  historyAction: "",
  historyDate: "", // rehearsal date, YYYY-MM-DD
  historyView: "bookings", // "bookings" | "actions" (the action journal, main admin only)
  actionsQuery: "",
  actionsCategory: "",
};

if (tg) {
  document.documentElement.classList.add("tg");
  tg.ready();
  tg.expand();
}

/* ---------- helpers ---------- */

function t(key, fallback) {
  return state.strings[key] || fallback || key;
}

// The server stores "Personal rehearsal" / "Staff" labels in Russian; rows say what the owner is and the app words it.
function ownerLabel(item) {
  if (item.owner_kind === "personal") {
    return item.owner_person ? `${t("webapp.label.personal")} | ${item.owner_person}` : t("webapp.label.personal");
  }
  if (item.owner_kind === "staff") return t("webapp.label.staff");
  return item.band_name;
}

function actorName(item) {
  return item.actor_is_system ? t("webapp.label.system") : item.actor_name;
}

// A history reason: known ones are translated, free text (an admin's own words) is shown as written.
function reasonText(item) {
  if (item.reason_code === "preempted") return fill(`webapp.admin.history.reason_preempted_${item.reason_by}`, { title: item.reason_title });
  if (item.reason_code) return t(`webapp.admin.history.reason_code.${item.reason_code}`, item.reason);
  return item.reason;
}

function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props)) {
    if (name === "className") node.className = value;
    else if (name === "text") node.textContent = value;
    else node.setAttribute(name, value);
  }
  for (const child of [].concat(children)) {
    if (child) node.append(child);
  }
  return node;
}

class ApiError extends Error {
  constructor(status, detail, code = "", params = {}) {
    super(detail || `HTTP ${status}`);
    this.status = status;
    this.detail = detail || "";
    this.code = code;
    this.params = params;
  }
}

// The server's message is English; known ones come with a code that the locale translates.
function failureDetail(failure) {
  const key = `webapp.error.code.${failure.code}`;
  if (failure.code && state.strings[key]) return fill(key, failure.params || {});
  return failure.detail;
}

// 401 means the signed session is gone (a restart of the Mini App fixes it); anything else is a plain load failure.
function loadFailureText(failure) {
  return failure && failure.status === 401 ? t("webapp.error.session") : t("webapp.error.load");
}

// A thin bar on top shows that something is loading, but only after a short delay so quick calls do not flicker.
const loading = { count: 0, timer: null };

function loadingStart() {
  loading.count += 1;
  if (loading.count === 1) loading.timer = setTimeout(() => document.body.classList.add("loading"), LOADING_DELAY_MS);
}

function loadingEnd() {
  loading.count = Math.max(0, loading.count - 1);
  if (loading.count === 0) {
    clearTimeout(loading.timer);
    document.body.classList.remove("loading");
  }
}

// Writes that are already on their way are not sent twice: a second tap gets the answer of the first one.
const writesInFlight = new Map();

function api(path, options = {}) {
  const method = options.method || "GET";
  if (method === "GET") return send(path, options);
  const key = `${method} ${path} ${JSON.stringify(options.body === undefined ? null : options.body)}`;
  if (!writesInFlight.has(key)) {
    writesInFlight.set(key, send(path, options).finally(() => writesInFlight.delete(key)));
  }
  return writesInFlight.get(key);
}

async function send(path, options) {
  loadingStart();
  try {
    return await request(path, options);
  } finally {
    loadingEnd();
  }
}

async function request(path, options) {
  const headers = { "X-Telegram-Init-Data": initData };
  const init = { cache: "no-store", method: options.method || "GET", headers };
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch(`/webapp/api${path}`, init);
  if (!response.ok) {
    let body = {};
    try { body = await response.json(); } catch (_) { /* not JSON */ }
    throw new ApiError(response.status, typeof body.detail === "string" ? body.detail : "", body.code || "", body.params || {});
  }
  return response.json();
}

function minutesToTime(total) {
  return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
}

function timeToMinutes(value) {
  const [hours, minutes] = value.slice(0, 5).split(":").map(Number);
  return hours * 60 + minutes;
}

function shortDate(iso) {
  return `${iso.slice(8, 10)}.${iso.slice(5, 7)}`;
}

function weekdayLabel(iso) {
  const [year, month, day] = iso.split("-").map(Number);
  return t(`webapp.weekday.${(new Date(year, month - 1, day).getDay() + 6) % 7}`);
}

function formatMinutes(total) {
  const hours = Math.floor(total / 60);
  const minutes = total % 60;
  const parts = [];
  if (hours) parts.push(`${hours} ${t("webapp.unit.h")}`);
  if (minutes || !hours) parts.push(`${minutes} ${t("webapp.unit.min")}`);
  return parts.join(" ");
}

function telegramLanguage() {
  const code = tg && tg.initDataUnsafe && tg.initDataUnsafe.user && tg.initDataUnsafe.user.language_code;
  const short = (code || "").slice(0, 2).toLowerCase();
  return TELEGRAM_LANGUAGES[short] || (short ? "en" : "ru");
}

function canBook() {
  return Boolean(state.me && state.me.registered && state.me.status === "approved");
}

// /me.permissions maps a permission to {all, group_ids}: club-wide, or only for those groups. Absent = not held.
function can(permission, groupId = null) {
  const grant = ((state.me && state.me.permissions) || {})[permission];
  if (!grant) return false;
  return grant.all || (groupId !== null && grant.group_ids.includes(groupId));
}

function canAnywhere(permission) {
  return Boolean(((state.me && state.me.permissions) || {})[permission]);
}

function roleLabel(item) {
  return item.group ? `${item.name}: ${item.group.title}` : item.name;
}

function haptic(kind) {
  if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred(kind);
}

function openTelegramUser(username) {
  const url = `https://t.me/${encodeURIComponent(username)}`;
  if (tg && tg.openTelegramLink) tg.openTelegramLink(url);
  else window.open(url, "_blank", "noopener");
}

/* ---------- bootstrap ---------- */

async function loadMe() {
  if (!initData) return null; // opened outside Telegram
  try {
    return await api("/me");
  } catch (failure) {
    state.sessionExpired = failure.status === 401;
    return null;
  }
}

async function loadStrings(language) {
  try {
    state.strings = await api(`/locales/${language}`);
  } catch (_) {
    state.strings = {};
  }
  document.documentElement.lang = language === "kz" ? "kk" : language;
}

function currentRoute() {
  const route = (location.hash.replace(/^#\/?/, "") || "schedule").split("/")[0];
  return ROUTES.includes(route) ? route : "schedule";
}

function syncBackButton() {
  if (!tg || !tg.BackButton) return;
  if (state.closeSheet || currentRoute() !== "schedule") tg.BackButton.show();
  else tg.BackButton.hide();
}

function renderChrome(route) {
  document.body.dataset.route = route;
  document.getElementById("title").textContent = t("webapp.title", "AITU Music Club");
  const nav = document.getElementById("nav");
  const active = route === "mine" ? "schedule" : route;
  const routes = NAV_ROUTES.filter((name) => name !== "admin" || canAdmin());
  nav.hidden = Boolean(state.me && !state.me.registered);
  nav.style.gridTemplateColumns = `repeat(${routes.length}, minmax(0, 1fr))`;
  nav.setAttribute("aria-label", t("webapp.nav.label"));
  nav.replaceChildren(...routes.map((name) => {
    const link = el("a", { href: `#/${name}`, className: name === active ? "active" : "" }, [
      navIcon(name),
      el("span", { text: t(`webapp.nav.${name}`) }),
    ]);
    if (name === active) link.setAttribute("aria-current", "page");
    return link;
  }));
  syncBackButton();
}

/* ---------- overlays ---------- */

function toast(text, isError = false) {
  const node = document.getElementById("toast");
  node.textContent = text;
  node.className = `toast show${isError ? " error" : ""}`;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { node.className = "toast"; }, TOAST_MS);
}

function openSheet(children) {
  closeSheet();
  const overlay = el("div", { className: "overlay" });
  const sheet = el("div", { className: "sheet", role: "dialog" }, children);
  overlay.append(sheet);
  overlay.addEventListener("click", (event) => { if (event.target === overlay) closeSheet(); });
  document.body.append(overlay);
  state.closeSheet = () => {
    overlay.remove();
    state.closeSheet = null;
    syncBackButton();
  };
  syncBackButton();
}

function closeSheet() {
  if (state.closeSheet) state.closeSheet();
}

/* ---------- schedule ---------- */

function cellsAreFree(date, from, to) {
  const free = state.free.get(date);
  if (!free) return false;
  for (let minute = from; minute < to; minute += state.data.slot_minutes) {
    if (!free.has(minutesToTime(minute))) return false;
  }
  return true;
}

function withinDateHours(data, date, from, to) {
  const hours = data.date_hours[date];
  return !hours || (from >= hours.start_minutes && to <= hours.end_minutes);
}

// `from`..`to` is the tapped unit: one free cell.
function pickRange(date, from, to) {
  const selection = state.selection;
  if (!selection || selection.date !== date) {
    state.selection = { date, from, to };
  } else if (from >= selection.from && to <= selection.to) {
    // tapping a selected unit switches it off; the range must stay in one piece, so a middle unit cuts it short
    if (from === selection.from) state.selection = selection.to > to ? { ...selection, from: to } : null;
    else state.selection = { ...selection, to: from };
  } else {
    const spanFrom = Math.min(selection.from, from);
    const spanTo = Math.max(selection.to, to);
    // a booking range may not jump over a busy cell: start over from the tapped one instead
    state.selection = cellsAreFree(date, spanFrom, spanTo) ? { date, from: spanFrom, to: spanTo } : { date, from, to };
  }
  applySelection();
}

function applySelection() {
  const selection = state.selection;
  for (const cell of document.querySelectorAll("td[data-from]")) {
    const selected =
      Boolean(selection) && cell.dataset.date === selection.date && Number(cell.dataset.from) >= selection.from && Number(cell.dataset.to) <= selection.to;
    cell.classList.toggle("selected", selected);
  }
  renderSelectionBar();
}

function renderSelectionBar() {
  const bar = document.getElementById("selbar");
  const selection = currentRoute() === "schedule" ? state.selection : null;
  document.body.classList.toggle("has-selbar", Boolean(selection));
  if (!selection) {
    bar.className = "selbar"; // keep the old content so the bar can slide out with it
    return;
  }
  bar.className = "selbar show";
  bar.replaceChildren(
    el("div", { className: "selbar-text" }, [
      el("strong", { text: `${weekdayLabel(selection.date)} ${shortDate(selection.date)}` }),
      ` ${minutesToTime(selection.from)}–${minutesToTime(selection.to)} · ${formatMinutes(selection.to - selection.from)}`,
    ]),
    el("button", { className: "btn secondary", type: "button", text: t("webapp.select.clear") }),
    el("button", { className: "btn", type: "button", text: t("webapp.select.book") })
  );
  const [clear, book] = bar.querySelectorAll("button");
  clear.addEventListener("click", () => { state.selection = null; applySelection(); });
  book.addEventListener("click", openBookingForm);
}

async function renderSchedule(screen, token) {
  const view = await gridStart();
  const [data, { notices }, dressDay] = await Promise.all([
    api(view === "monday" ? "/schedule?from=monday" : "/schedule"), api("/notices"), api("/concerts/today-dress"),
  ]);
  if (token !== state.renderToken) return;
  state.data = data;
  state.free = new Map(Object.entries(data.free_slots).map(([date, times]) => [date, new Set(times)]));
  const selection = state.selection;
  if (selection && (!withinDateHours(data, selection.date, selection.from, selection.to)
    || !cellsAreFree(selection.date, selection.from, selection.to))) state.selection = null;

  const byStart = new Map();
  const covered = new Set();
  for (const item of data.bookings) {
    const start = item.start_time.slice(0, 5);
    byStart.set(`${item.booking_date}|${start}`, item);
    for (let minute = timeToMinutes(start) + data.slot_minutes; minute < timeToMinutes(item.end_time); minute += data.slot_minutes) {
      covered.add(`${item.booking_date}|${minutesToTime(minute)}`);
    }
  }
  const closedByDate = new Map(data.day_closures.map((item) => [item.date, item.occupied_by || ""]));
  // A closed day is one tall block per gap between bookings, so a booking made before the closure stays visible.
  const closedStart = new Map();
  for (const day of data.days) {
    if (!closedByDate.has(day.date) && !data.date_hours[day.date]) continue;
    let runStart = null;
    let runLength = 0;
    let runOutside = false;
    const endRun = () => {
      if (runStart !== null) closedStart.set(`${day.date}|${runStart}`, { length: runLength, outside: runOutside });
      runStart = null;
      runLength = 0;
    };
    for (let minute = data.window_start_minutes; minute < data.window_end_minutes; minute += data.slot_minutes) {
      const time = minutesToTime(minute);
      const key = `${day.date}|${time}`;
      const outside = !withinDateHours(data, day.date, minute, minute + data.slot_minutes);
      if (byStart.has(key) || covered.has(key) || (!outside && !closedByDate.has(day.date))) {
        endRun();
        continue;
      }
      if (runStart !== null && runOutside !== outside) endRun();
      if (runStart === null) {
        runStart = time;
        runOutside = outside;
      } else covered.add(key);
      runLength += 1;
    }
    endRun();
  }

  const head = el("tr", {}, [
    el("th", { text: t("webapp.time") }),
    ...data.days.map((day) => dayHeader(day, data)),
  ]);
  const rows = [head];
  const bookable = canBook();
  const step = data.slot_minutes;
  const nowMinutes = timeToMinutes(data.now.slice(11, 16));
  const markPickable = (cell, date, from, to) => {
    cell.dataset.date = date;
    cell.dataset.from = String(from);
    cell.dataset.to = String(to);
    cell.classList.add("pick");
  };
  const upcoming = (date, from) => date > data.today || (date === data.today && from > nowMinutes);
  for (let minute = data.window_start_minutes; minute < data.window_end_minutes; minute += data.slot_minutes) {
    const time = minutesToTime(minute);
    const row = el("tr", {}, [el("td", { className: "time", text: time })]);
    for (const day of data.days) {
      const key = `${day.date}|${time}`;
      if (covered.has(key)) continue;
      const cell = el("td");
      const item = byStart.get(key);
      if (item) {
        cell.rowSpan = Math.max(1, Math.ceil((timeToMinutes(item.end_time) - timeToMinutes(item.start_time)) / data.slot_minutes));
        const block = bookingBlock(item);
        if (cell.rowSpan === 1) block.classList.add("short");
        cell.append(block);
      } else if (closedStart.has(key)) {
        const { length, outside } = closedStart.get(key);
        cell.rowSpan = length;
        cell.append(el("div", { className: outside ? "closed off" : "closed" }, [
          el("div", { className: "closed-label" }, [
            el("div", { className: "closed-title", text: t(outside ? "webapp.room_unavailable" : "webapp.day_busy") }),
            !outside && closedByDate.get(day.date) ? el("div", { className: "closed-note", text: closedByDate.get(day.date) }) : null,
          ]),
        ]));
      } else {
        const isFree = state.free.has(day.date) && state.free.get(day.date).has(time);
        if (isFree && bookable) {
          cell.className = "free";
          markPickable(cell, day.date, minute, minute + step);
        }
        cell.append(el("span", { className: "empty" })); // an empty cell is free time: no word in it
        if (!isFree) { cell.classList.add("off"); cell.dataset.off = upcoming(day.date, minute) ? "closed" : "past"; }
      }
      if (afterGap(day, data)) cell.classList.add("after-gap");
      row.append(cell);
    }
    rows.push(row);
  }

  const table = el("table", { className: "schedule" }, rows);
  table.addEventListener("click", (event) => {
    const off = event.target.closest("td.off, .closed.off");
    if (off) { toast(off.dataset.off === "past" ? tx("Это время уже прошло") : tx("В это время зал не работает")); return; }
    const cell = event.target.closest("td[data-from]");
    if (cell) pickRange(cell.dataset.date, Number(cell.dataset.from), Number(cell.dataset.to));
  });
  const previous = screen.querySelector(".grid-wrap");
  const wrap = el("div", { className: "grid-wrap" }, [table]);
  const hintKey = bookable ? "webapp.select.hint" : "webapp.select.hint_readonly";
  const hint = el("div", { className: "notice hint", text: t(hintKey) });
  screen.replaceChildren(...[...noticeCards(notices), pendingCard(), dressBanner(dressDay), myStrip(data), hint, scheduleLegend(data), gridStartSwitch(view), wrap].filter(Boolean));
  if (previous && !state.gridScrollReset) {
    wrap.scrollLeft = previous.scrollLeft;
    wrap.scrollTop = previous.scrollTop;
  }
  state.gridScrollReset = false;
  applySelection();
  document.getElementById("meta").textContent =
    `${opensLater(data) ? tx("Запись открыта до {0}", shortDate(data.days[data.days.length - 1].date)) : t("webapp.schedule.subtitle")} · ${t("webapp.updated")} ${data.now.slice(11, 16)}`;
}

function bookingBlock(item) {
  const group = item.group_title ? ` · ${item.group_title}` : "";
  const responsible = item.responsible_name
    ? `${t("webapp.responsible_short")}: ${item.responsible_name}${item.responsible_username ? " @" + item.responsible_username : ""}`
    : "";
  const purpose = t(`webapp.purpose.${item.purpose}`, item.purpose);
  const block = el("div", { className: `event${item.purpose === "staff" ? " staff" : ""}`, role: "button", tabindex: "0" }, [
    el("div", { className: "song", text: item.song_title || t("webapp.song_missing") }),
    el("div", { className: "band", text: `${ownerLabel(item)}${group}` }),
    responsible ? el("div", { className: "resp", text: responsible }) : null,
    el("div", { className: "purpose", text: `${item.start_time.slice(0, 5)}-${item.end_time.slice(0, 5)} · ${purpose}` }),
  ]);
  block.dataset.id = String(item.id);
  if (item.is_mine) block.classList.add("mine");
  if (item.past) { // the "from Monday" view: a rehearsal already played, shown for the record only
    block.classList.add("past");
    block.removeAttribute("role");
    block.removeAttribute("tabindex");
    return block;
  }
  block.addEventListener("click", () => openBookingCard(item));
  return block;
}

/* ---------- where the grid starts: each person's own choice ---------- */
// "today": today and the next 13 days; "monday": from this week's Monday, the days already over shown greyed.
// Only the view changes: what can be booked is the same two weeks ahead. Kept in Telegram's CloudStorage (the person's
// other devices see it too), with localStorage as the fallback outside Telegram.
const GRID_START_KEY = "grid_start";
const GRID_STARTS = [["today", N_("С сегодня")], ["monday", N_("С понедельника")]];
const validGridStart = (value) => (value === "monday" || value === "today" ? value : null);
function cloudStorage() {
  return tg && tg.CloudStorage && (!tg.isVersionAtLeast || tg.isVersionAtLeast("6.9")) ? tg.CloudStorage : null;
}
async function gridStart() {
  if (state.gridStart) return state.gridStart;
  let stored = null;
  try { stored = validGridStart(localStorage.getItem(`aitu-${GRID_START_KEY}`)); } catch {}
  const cloud = cloudStorage();
  if (cloud) {
    const fromCloud = await new Promise((resolve) => {
      const timer = setTimeout(() => resolve(null), 800); // never hold the schedule up for it
      try {
        cloud.getItem(GRID_START_KEY, (error, value) => { clearTimeout(timer); resolve(error ? null : validGridStart(value)); });
      } catch { clearTimeout(timer); resolve(null); }
    });
    stored = fromCloud || stored;
  }
  state.gridStart = stored || "today";
  return state.gridStart;
}
function setGridStart(value) {
  if (state.gridStart === value) return;
  state.gridStart = value;
  state.gridScrollReset = true; // the other view has other columns: start from its first day
  try { localStorage.setItem(`aitu-${GRID_START_KEY}`, value); } catch {}
  const cloud = cloudStorage();
  if (cloud) { try { cloud.setItem(GRID_START_KEY, value); } catch {} }
  render();
}
function gridStartSwitch(current) {
  return el("div", { className: "segments grid-start", role: "group", "aria-label": tx("Начало таблицы") }, GRID_STARTS.map(([value, label]) => {
    const node = el("button", { type: "button", className: `segment${value === current ? " active" : ""}`, text: tx(label) });
    node.setAttribute("aria-pressed", String(value === current));
    node.addEventListener("click", () => setGridStart(value));
    return node;
  }));
}

// DSVR / admin: may take the room for the club ("Для кого" → the club) — /priority.
function canTakeOver() {
  return Boolean(canBook() && can("bookings.priority"));
}

function detailRow(label, value) {
  return value ? el("div", { className: "row" }, [el("span", { text: label }), el("span", { text: value })]) : null;
}

function openBookingCard(item) {
  const responsible = item.responsible_name
    ? item.responsible_name + (item.responsible_username ? ` (@${item.responsible_username})` : "")
    : "";
  const actions = [];
  if (item.responsible_username) {
    const write = el("button", { className: "btn", type: "button", text: t("webapp.card.write") });
    write.addEventListener("click", () => openTelegramUser(item.responsible_username));
    actions.push(write);
  } else if (item.contact_alt && !item.is_mine) {
    actions.push(button(tx("Написать: {0}", item.contact_alt.name.split(" ")[0]), () => openTelegramUser(item.contact_alt.username)));
  }
  if (item.can_manage) {
    const edit = el("button", { className: "btn", type: "button", text: t("webapp.mine.edit") });
    edit.addEventListener("click", () => openEditForm(item));
    const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.mine.cancel") });
    cancel.addEventListener("click", () => openCancelConfirm(item));
    actions.push(edit, cancel);
  }
  if (canAskToMove(item)) {
    const ask = el("button", { className: "btn", type: "button", text: t("webapp.move.ask") });
    ask.addEventListener("click", () => openMoveForm(item));
    actions.push(ask);
  }
  if (canWait(item)) {
    const wait = el("button", { className: "btn", type: "button", text: t("webapp.waitlist.join") });
    wait.addEventListener("click", () => openWaitlistForm(item));
    actions.push(wait);
  }
  const close = el("button", { className: "btn secondary", type: "button", text: t("webapp.card.close") });
  close.addEventListener("click", closeSheet);
  actions.push(close);
  openSheet([
    el("h2", { text: item.song_title || t("webapp.song_missing") }),
    detailRow(t("webapp.card.when"), `${weekdayLabel(item.booking_date)} ${shortDate(item.booking_date)} · ${item.start_time.slice(0, 5)}–${item.end_time.slice(0, 5)}`),
    detailRow(t("webapp.card.band"), ownerLabel(item)),
    detailRow(t("webapp.card.group"), item.group_title),
    linkRow(t("webapp.card.booked_by"), item.responsible_tid === item.created_by_tid ? responsible : item.created_by, item.created_by_tid),
    item.responsible_tid !== item.created_by_tid ? linkRow(t("webapp.card.responsible"), responsible, item.responsible_tid) : null,
    detailRow(t("webapp.card.purpose"), t(`webapp.purpose.${item.purpose}`, item.purpose)),
    contactNote(item),
    el("div", { className: "actions" }, actions),
  ]);
}

/* ---------- ask to move ---------- */

// Staff time is not asked for, and whoever may change a booking (own, admin, DSVR, group admin, band owner) does so directly.
function canAskToMove(item) {
  return false && canBook() && item.is_mine === false && item.purpose !== "staff" && !item.can_manage;
}

function movePlaces(item) {
  const length = timeToMinutes(item.end_time) - timeToMinutes(item.start_time);
  const places = new Map();
  for (const [date, cells] of state.free) {
    const starts = [...cells].map(timeToMinutes).sort((a, b) => a - b)
      .filter((minute) => cellsAreFree(date, minute, minute + length))
      .filter((minute) => !(date === item.booking_date && minute === timeToMinutes(item.start_time)));
    if (starts.length) places.set(date, starts);
  }
  return { places, length };
}

function openMoveForm(item) {
  const { places, length } = movePlaces(item);
  const day = el("select", { id: "move-day" }, [...places.keys()].map((date) => el("option", { value: date, text: `${weekdayLabel(date)} ${shortDate(date)}` })));
  const start = el("select", { id: "move-start" });
  const note = textField(t("webapp.move.message"), "move-message", "", 200);
  const error = el("div", { className: "form-error" });
  const send = el("button", { className: "btn", type: "submit", text: t("webapp.move.send") });
  const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.form.cancel") });
  cancel.addEventListener("click", closeSheet);
  function fillStarts() {
    const minutes = places.get(day.value) || [];
    start.replaceChildren(...minutes.map((minute) => el("option", { value: String(minute), text: `${minutesToTime(minute)}–${minutesToTime(minute + length)}` })));
  }
  day.addEventListener("change", fillStarts);
  fillStarts();
  send.disabled = !places.size;
  if (!places.size) error.textContent = t("webapp.move.no_free");

  const form = el("form", { className: "form" }, [
    el("h2", { text: t("webapp.move.title") }),
    el("div", { className: "summary", text: `${ownerLabel(item)} · ${bookingWhen(item)}` }),
    el("div", { className: "meta", text: t("webapp.move.hint") }),
    el("label", {}, [t("webapp.move.date"), day]),
    el("label", {}, [t("webapp.move.start"), start]),
    note.field,
    error,
    el("div", { className: "actions" }, [send, cancel]),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    send.disabled = true;
    error.textContent = "";
    const from = Number(start.value);
    try {
      await api("/move-requests", {
        method: "POST",
        body: {
          booking_id: item.id,
          proposed_date: day.value,
          start_time: minutesToTime(from),
          end_time: minutesToTime(from + length),
          message: note.input.value.trim() || null,
        },
      });
    } catch (failure) {
      send.disabled = false;
      error.textContent = sessionAwareMessage(failure, "webapp.move.error");
      haptic("error");
      return;
    }
    closeSheet();
    haptic("success");
    toast(t("webapp.move.sent"));
  });
  openSheet([form]);
}

/* ---------- waiting list ---------- */

// Same people as for "ask to move": staff time is not waited for, and one's own booking can be changed directly.
function canWait(item) {
  return canAskToMove(item);
}

async function openWaitlistForm(item) {
  let options;
  try {
    options = await api("/my-bands");
  } catch (error) {
    toast(loadFailureText(error), true);
    return;
  }
  const choices = options.bands.map((band) => el("option", { value: String(band.id), text: band.name }));
  if (options.personal_enabled) choices.push(el("option", { value: PERSONAL, text: t("webapp.form.personal") }));
  const close = el("button", { className: "btn secondary", type: "button", text: t("webapp.form.cancel") });
  close.addEventListener("click", closeSheet);
  const summary = el("div", { className: "summary", text: `${weekdayLabel(item.booking_date)} ${shortDate(item.booking_date)} · ${item.start_time.slice(0, 5)}–${item.end_time.slice(0, 5)}` });
  if (!choices.length) {
    openSheet([el("h2", { text: t("webapp.waitlist.title") }), summary, el("div", { className: "notice", text: t("webapp.form.no_bands") }), el("div", { className: "actions" }, [close])]);
    return;
  }
  const who = el("select", { id: "wait-who" }, choices);
  const error = el("div", { className: "form-error" });
  const send = el("button", { className: "btn", type: "submit", text: t("webapp.waitlist.send") });
  const form = el("form", { className: "form" }, [
    el("h2", { text: t("webapp.waitlist.title") }),
    summary,
    el("div", { className: "meta", text: t("webapp.waitlist.hint") }),
    el("label", {}, [t("webapp.form.who"), who]),
    error,
    el("div", { className: "actions" }, [send, close]),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    send.disabled = true;
    error.textContent = "";
    try {
      await api("/waitlist", {
        method: "POST",
        body: {
          band_id: who.value === PERSONAL ? null : Number(who.value),
          booking_date: item.booking_date,
          start_time: item.start_time.slice(0, 5),
          end_time: item.end_time.slice(0, 5),
        },
      });
    } catch (failure) {
      send.disabled = false;
      error.textContent = sessionAwareMessage(failure, "webapp.waitlist.error");
      haptic("error");
      return;
    }
    closeSheet();
    haptic("success");
    toast(t("webapp.waitlist.joined"));
  });
  openSheet([form]);
}

async function answerWaitlist(entry, action, doneKey) {
  try {
    await api(`/waitlist/${entry.id}/${action}`, { method: "POST" });
  } catch (failure) {
    toast(sessionAwareMessage(failure, "webapp.waitlist.action_error"), true);
    haptic("error");
    render();
    return;
  }
  haptic("success");
  toast(t(doneKey));
  render();
}

function waitlistCard(entry) {
  const buttons = [];
  const press = (labelKey, className, action, doneKey) => {
    const button = el("button", { className, type: "button", text: t(labelKey) });
    button.addEventListener("click", () => { buttons.forEach((item) => { item.disabled = true; }); answerWaitlist(entry, action, doneKey); });
    buttons.push(button);
  };
  if (entry.is_free) press("webapp.waitlist.take", "btn", "take", "webapp.waitlist.taken");
  press("webapp.waitlist.leave", "btn secondary", "leave", "webapp.waitlist.left");
  return el("div", { className: "card" }, [
    el("h2", { text: ownerLabel(entry) }),
    el("div", { className: "summary", text: bookingWhen(entry) }),
    el("div", { className: "meta", text: t(entry.is_free ? "webapp.waitlist.free" : "webapp.waitlist.waiting") }),
    el("div", { className: "actions" }, buttons),
  ]);
}

function waitlistSection(entries) {
  if (!entries.length) return [];
  return [el("div", { className: "section-title", text: t("webapp.waitlist.section") }), ...entries.map(waitlistCard)];
}

/* ---------- booking form ---------- */

async function openBookingForm() {
  const selection = state.selection;
  if (!selection) return;
  let options;
  try {
    options = await api("/my-bands");
  } catch (error) {
    toast(loadFailureText(error), true);
    return;
  }

  const choices = options.bands.map((band) => el("option", { value: String(band.id), text: band.name }));
  if (options.personal_enabled) choices.push(el("option", { value: PERSONAL, text: t("webapp.form.personal") }));
  if (canTakeOver()) choices.push(el("option", { value: CLUB, text: tx("Занято клубом (стафф)") }));
  const summary = el("div", { className: "summary", text: `${weekdayLabel(selection.date)} ${shortDate(selection.date)} · ${minutesToTime(selection.from)}–${minutesToTime(selection.to)} · ${formatMinutes(selection.to - selection.from)}` });
  const close = el("button", { className: "btn secondary", type: "button", text: t("webapp.card.close") });
  close.addEventListener("click", closeSheet);
  const bandsLink = el("a", { className: "more-link", href: "#/bands", text: t("webapp.form.manage_bands") });
  if (!choices.length) {
    openSheet([el("h2", { text: t("webapp.form.title") }), summary, el("div", { className: "notice", text: t("webapp.form.no_bands") }), bandsLink, el("div", { className: "actions" }, [close])]);
    return;
  }

  const who = el("select", { id: "who" }, choices);
  const whoHint = el("div", { className: "meta" }, [t("webapp.form.bands_context"), bandsLink]);
  const purpose = el("select", { id: "purpose" }, BOOKABLE_PURPOSES.map((name) => el("option", { value: name, text: t(`webapp.purpose.${name}`) })));
  const song = el("input", { id: "song", type: "text", maxlength: "150", autocomplete: "off" });
  const limits = el("div", { className: "limits" });
  const error = el("div", { className: "form-error" });
  const submit = el("button", { className: "btn", type: "submit", text: t("webapp.form.submit") });
  const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.form.cancel") });
  cancel.addEventListener("click", closeSheet);
  const purposeField = el("label", {}, [t("webapp.form.purpose"), purpose]);
  const songField = el("label", {}, [t("webapp.form.song"), song]);
  const chips = songChips(song, who);
  const reason = input({ type: "text", maxlength: "150", id: "club-reason", placeholder: tx("Например, мастер-класс") });
  const presets = el("div", { className: "chips" }, [tx("Мероприятие клуба"), tx("Уборка"), tx("Ремонт"), tx("Занятие")].map((text) =>
    button(text, () => { reason.value = text; }, "chip")));
  const clubFields = el("div", { className: "club-fields" }, [field(tx("Причина — её увидят в сетке"), reason), presets]);
  const show = (node, visible) => { node.hidden = !visible; node.style.display = visible ? "" : "none"; };

  async function refreshLimits() {
    const personal = who.value === PERSONAL;
    const club = who.value === CLUB;
    show(purposeField, !personal && !club);
    show(songField, !club);
    show(chips, !club);
    show(whoHint, !club);
    show(clubFields, club);
    limits.textContent = "";
    limits.className = "limits";
    submit.disabled = false;
    submit.textContent = club ? tx("Занять время") : t("webapp.form.submit");
    if (personal || club) return;
    const bandId = who.value;
    try {
      const status = await api(`/limits?band_id=${encodeURIComponent(bandId)}&date=${selection.date}`);
      if (who.value !== bandId) return; // the choice changed while the request was running
      limitPlaque(status, selection, who.selectedOptions[0].text, limits, submit);
    } catch (_) { /* limits are informative; the server enforces them */ }
  }
  who.addEventListener("change", refreshLimits);

  const form = el("form", { className: "form" }, [
    el("h2", { text: t("webapp.form.title") }),
    summary,
    el("label", {}, [t("webapp.form.who"), who]),
    whoHint,
    purposeField,
    songField,
    chips,
    clubFields,
    limits,
    error,
    el("div", { className: "actions" }, [submit, cancel]),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const personal = who.value === PERSONAL;
    const club = who.value === CLUB;
    const title = reason.value.trim();
    if (club && !title) { error.textContent = tx("Укажите причину."); return; }
    submit.disabled = true;
    error.textContent = "";
    try {
      if (club) {
        await api("/priority", {
          method: "POST",
          body: { booking_date: selection.date, start_time: minutesToTime(selection.from), end_time: minutesToTime(selection.to), title },
        });
      } else await api("/bookings", {
        method: "POST",
        body: {
          band_id: personal ? null : Number(who.value),
          booking_date: selection.date,
          start_time: minutesToTime(selection.from),
          end_time: minutesToTime(selection.to),
          purpose: personal ? PERSONAL : purpose.value,
          song_title: song.value.trim() || null,
        },
      });
    } catch (failure) {
      submit.disabled = false;
      if (failure.status === 401) error.textContent = t("webapp.error.session");
      else error.textContent = `${t("webapp.error.save")}${failureDetail(failure) ? `: ${failureDetail(failure)}` : ""}`;
      if (failure.status === 409) render(); // somebody else may have taken the time: show the fresh grid
      haptic("error");
      return;
    }
    state.selection = null;
    closeSheet();
    haptic("success");
    toast(club ? tx("Время занято для клуба") : t("webapp.booked"));
    render();
  });
  openSheet([form]);
  refreshLimits();
}

/* ---------- my bookings ---------- */

function bookingWhen(item) {
  return `${weekdayLabel(item.booking_date)} ${shortDate(item.booking_date)} · ${item.start_time.slice(0, 5)}–${item.end_time.slice(0, 5)}`;
}

function sessionAwareMessage(failure, fallbackKey) {
  if (failure.status === 401) return t("webapp.error.session");
  return `${t(fallbackKey)}${failureDetail(failure) ? `: ${failureDetail(failure)}` : ""}`;
}

function moveWhen(date, start, end) {
  return `${weekdayLabel(date)} ${shortDate(date)} · ${start.slice(0, 5)}–${end.slice(0, 5)}`;
}

async function answerMoveRequest(request, action, doneKey) {
  try {
    await api(`/move-requests/${request.id}/${action}`, { method: "POST" });
  } catch (failure) {
    toast(sessionAwareMessage(failure, "webapp.move.answer_error"), true);
    haptic("error");
    render();
    return;
  }
  haptic("success");
  toast(t(doneKey));
  render();
}

function moveRequestCard(request, incoming) {
  const person = request.requester_name + (request.requester_username ? ` @${request.requester_username}` : "");
  const summary = fill("webapp.move.row", {
    name: incoming ? person : ownerLabel(request),
    from: moveWhen(request.booking_date, request.start_time, request.end_time),
    to: moveWhen(request.proposed_date, request.proposed_start, request.proposed_end),
  });
  const buttons = [];
  const press = (label, className, action, doneKey) => {
    const button = el("button", { className, type: "button", text: t(label) });
    button.addEventListener("click", () => { buttons.forEach((item) => { item.disabled = true; }); answerMoveRequest(request, action, doneKey); });
    buttons.push(button);
  };
  if (incoming) {
    press("webapp.move.accept", "btn", "accept", "webapp.move.accepted");
    press("webapp.move.decline", "btn secondary", "decline", "webapp.move.declined");
  } else {
    press("webapp.move.withdraw", "btn secondary", "cancel", "webapp.move.withdrawn");
  }
  const until = `${shortDate(request.expires_at.slice(0, 10))} ${request.expires_at.slice(11, 16)}`;
  return el("div", { className: "card" }, [
    el("h2", { text: request.song_title || ownerLabel(request) }),
    el("div", { className: "summary", text: summary }),
    request.message ? el("div", { className: "meta", text: request.message }) : null,
    el("div", { className: "meta", text: fill("webapp.move.until", { time: until }) }),
    el("div", { className: "actions" }, buttons),
  ]);
}

function moveRequestSections(requests) {
  const sections = [];
  for (const [rows, titleKey, incoming] of [[requests.incoming, "webapp.move.incoming", true], [requests.outgoing, "webapp.move.outgoing", false]]) {
    if (!rows.length) continue;
    sections.push(el("div", { className: "section-title", text: t(titleKey) }), ...rows.map((request) => moveRequestCard(request, incoming)));
  }
  return sections;
}

async function renderMine(screen, token) {
  document.getElementById("meta").textContent = "";
  if (!canBook()) {
    screen.replaceChildren(notice(t("webapp.select.hint_readonly")));
    return;
  }
  const [bookingsResult, requestsResult, waitlistResult] = await Promise.allSettled([api("/my-bookings"), api("/move-requests"), api("/waitlist")]);
  if (token !== state.renderToken) return;
  if (bookingsResult.status === "rejected") throw bookingsResult.reason;
  const { bookings } = bookingsResult.value;
  // The bookings are the point of the page; if only the requests or the waiting list failed, say so and show the rest.
  const partial = requestsResult.status === "rejected" || waitlistResult.status === "rejected";
  const partialNotice = partial ? [notice(t("webapp.error.partial"), true)] : [];
  const requestCards = [
    ...(requestsResult.status === "fulfilled" ? moveRequestSections(requestsResult.value) : []),
    ...(waitlistResult.status === "fulfilled" ? waitlistSection(waitlistResult.value.entries) : []),
  ];
  if (!bookings.length && !requestCards.length) {
    screen.replaceChildren(...partialNotice, ...(partial ? [] : [notice(t("webapp.mine.empty"))]));
    return;
  }
  const cards = bookings.map((item) => {
    const actions = [];
    if (item.can_manage) {
      const edit = el("button", { className: "btn", type: "button", text: t("webapp.mine.edit") });
      edit.addEventListener("click", () => openEditForm(item));
      const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.mine.cancel") });
      cancel.addEventListener("click", () => openCancelConfirm(item));
      actions.push(edit, cancel);
    }
    return el("div", { className: "card" }, [
      el("h2", { text: item.song_title || t("webapp.song_missing") }),
      detailRow(t("webapp.card.when"), bookingWhen(item)),
      detailRow(t("webapp.card.band"), ownerLabel(item)),
      detailRow(t("webapp.card.purpose"), t(`webapp.purpose.${item.purpose}`, item.purpose)),
      actions.length ? el("div", { className: "actions" }, actions) : el("div", { className: "meta", text: t("webapp.mine.read_only") }),
    ]);
  });
  const divider = requestCards.length && cards.length ? [el("div", { className: "section-title", text: t("webapp.mine.bookings") })] : [];
  screen.replaceChildren(el("a", { className: "back-link", href: "#/schedule", text: tx("‹ Расписание") }), ...partialNotice, ...requestCards, ...divider, ...cards);
}

async function openEditForm(item) {
  let schedule;
  try {
    schedule = await api("/schedule");
  } catch (failure) {
    toast(loadFailureText(failure), true);
    return;
  }
  const step = schedule.slot_minutes;
  let owners = [];
  try {
    owners = (await api(`/bookings/${item.id}/owner-options`)).options;
  } catch (_) { /* without options the form edits time only, as today */ }
  const ownFrom = timeToMinutes(item.start_time);
  const ownTo = timeToMinutes(item.end_time);
  const dates = Object.keys(schedule.free_slots).sort();
  if (!dates.includes(item.booking_date)) dates.unshift(item.booking_date);

  // The booking's own cells count as free: it may slide over the time it already holds.
  function freeMinutes(date) {
    const cells = new Set((schedule.free_slots[date] || []).map(timeToMinutes));
    if (date === item.booking_date) {
      for (let minute = ownFrom; minute < ownTo; minute += step) {
        if (withinDateHours(schedule, date, minute, minute + step)) cells.add(minute);
      }
    }
    return cells;
  }
  function endChoices(cells, from) {
    const ends = [];
    for (let minute = from; cells.has(minute); minute += step) ends.push(minute + step);
    return ends;
  }

  const day = el("select", { id: "edit-day" }, dates.map((date) => el("option", { value: date, text: `${weekdayLabel(date)} ${shortDate(date)}` })));
  const start = el("select", { id: "edit-start" });
  const end = el("select", { id: "edit-end" });
  const song = el("input", { id: "edit-song", type: "text", maxlength: "150", autocomplete: "off" });
  song.value = item.song_title || "";
  const purpose = el("select", { id: "edit-purpose" }, BOOKABLE_PURPOSES.map((name) => el("option", { value: name, text: t(`webapp.purpose.${name}`) })));
  purpose.value = BOOKABLE_PURPOSES.includes(item.purpose) ? item.purpose : BOOKABLE_PURPOSES[0];
  const purposeField = el("label", {}, [t("webapp.form.purpose"), purpose]);
  purposeField.hidden = item.band_id === null || item.band_id === undefined;
  const error = el("div", { className: "form-error" });
  const save = el("button", { className: "btn", type: "submit", text: t("webapp.edit.save") });
  const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.form.cancel") });
  cancel.addEventListener("click", closeSheet);

  const ownerKey = (option) => (option.kind === "personal" ? PERSONAL : String(option.id));
  const currentKey = item.band_id === null || item.band_id === undefined ? PERSONAL : String(item.band_id);
  let ownerChoice = currentKey;
  const ownerNote = el("div", { className: "owner-note" });
  const leftOf = (option) => (option.limit_minutes ? option.limit_minutes - option.used_minutes : 1e6);
  owners.sort((a, b) => (ownerKey(b) === currentKey) - (ownerKey(a) === currentKey) || (a.kind === "personal") - (b.kind === "personal") || leftOf(b) - leftOf(a));
  const ownerInputs = owners.map((option) => {
    const key = ownerKey(option);
    const input = el("input", { type: "radio", name: "edit-owner", value: key });
    input.checked = key === currentKey;
    const extra = el("span", { className: "owner-extra" });
    const row = el("label", { className: "owner-opt" }, [input, el("span", { className: "owner-name", text: option.label }), extra]);
    input.addEventListener("change", () => { ownerChoice = key; refreshOwners(); });
    return { option, key, input, extra, row };
  });
  const ownerSearch = ownerInputs.length > 6 ? el("input", { type: "search", className: "owner-search", placeholder: tx("Найти среди {0}", ownerInputs.length), autocomplete: "off" }) : null;
  if (ownerSearch) ownerSearch.addEventListener("input", () => {
    const q = ownerSearch.value.trim().toLowerCase();
    for (const entry of ownerInputs) entry.row.hidden = Boolean(q) && entry.key !== currentKey && !entry.option.label.toLowerCase().includes(q);
  });
  const ownerField = el("fieldset", { className: "owner-field" }, [
    el("legend", { text: tx("Для кого") }),
    ownerSearch,
    el("div", { className: `owner-list${ownerInputs.length > 6 ? " long" : ""}` }, ownerInputs.map((entry) => entry.row)),
    ownerNote,
  ]);
  function refreshOwners() {
    if (!ownerInputs.length) return;
    const minutes = Number(end.value) - Number(start.value);
    for (const { option, key, input, extra, row } of ownerInputs) {
      let text = "";
      let blocked = false;
      if (key === currentKey) text = tx("сейчас");
      else if (option.limit_minutes) {
        const left = option.limit_minutes - option.used_minutes;
        blocked = left < minutes;
        text = left <= 0 ? tx("лимит недели исчерпан · {0} из {1}", formatMinutes(option.limit_minutes), formatMinutes(option.limit_minutes))
          : blocked ? tx("не хватает лимита · осталось {0}", formatMinutes(left))
            : tx("осталось {0} из {1} на неделе", formatMinutes(left), formatMinutes(option.limit_minutes));
      }
      input.disabled = blocked;
      row.classList.toggle("blocked", blocked);
      extra.textContent = text;
      if (blocked && ownerChoice === key) ownerChoice = currentKey;
    }
    for (const entry of ownerInputs) entry.input.checked = entry.key === ownerChoice;
    purposeField.hidden = ownerChoice === PERSONAL;
    const target = ownerInputs.find((entry) => entry.key === ownerChoice);
    const from = ownerInputs.find((entry) => entry.key === currentKey);
    const time = formatMinutes(minutes);
    if (ownerChoice === currentKey) ownerNote.textContent = "";
    else if (ownerChoice === PERSONAL) ownerNote.textContent = tx("Бронь станет вашей личной репетицией. Коллективу «{0}» вернётся {1} лимита, его участникам придёт сообщение.", from.option.label, time);
    else if (currentKey === PERSONAL) ownerNote.textContent = tx("Бронь перейдёт коллективу «{0}»: {1} спишется с его недельного лимита. Участникам придёт сообщение.", target.option.label, time);
    else ownerNote.textContent = tx("Бронь перейдёт коллективу «{0}»: {1} спишется с его лимита и вернётся коллективу «{2}». Участникам обоих придёт сообщение.", target.option.label, time, from.option.label);
  }

  let length = ownTo - ownFrom; // the length the user wants; kept while the start and the day change
  function fillTimes(preferredStart) {
    const cells = freeMinutes(day.value);
    const starts = [...cells].sort((a, b) => a - b);
    start.replaceChildren(...starts.map((minute) => el("option", { value: String(minute), text: minutesToTime(minute) })));
    save.disabled = !starts.length;
    if (!starts.length) {
      end.replaceChildren();
      error.textContent = t("webapp.edit.no_free");
      return;
    }
    error.textContent = "";
    start.value = String(starts.includes(preferredStart) ? preferredStart : starts[0]);
    fillEnds();
  }
  function fillEnds() {
    const from = Number(start.value);
    const ends = endChoices(freeMinutes(day.value), from);
    end.replaceChildren(...ends.map((minute) => el("option", { value: String(minute), text: minutesToTime(minute) })));
    const wanted = from + length;
    end.value = String(ends.includes(wanted) ? wanted : ends[0]);
    refreshOwners();
  }
  day.addEventListener("change", () => fillTimes(Number(start.value)));
  start.addEventListener("change", fillEnds);
  end.addEventListener("change", () => { length = Number(end.value) - Number(start.value); refreshOwners(); });
  day.value = item.booking_date;
  fillTimes(ownFrom);

  const form = el("form", { className: "form" }, [
    el("h2", { text: t("webapp.edit.title") }),
    el("div", { className: "summary", text: `${ownerLabel(item)} · ${bookingWhen(item)}` }),
    ownerInputs.length ? ownerField : null,
    el("label", {}, [t("webapp.edit.date"), day]),
    el("label", {}, [t("webapp.edit.start"), start]),
    el("label", {}, [t("webapp.edit.end"), end]),
    purposeField,
    el("label", {}, [t("webapp.form.song"), song]),
    error,
    el("div", { className: "actions" }, [save, cancel]),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const body = {};
    const newStart = minutesToTime(Number(start.value));
    const newEnd = minutesToTime(Number(end.value));
    if (day.value !== item.booking_date) body.booking_date = day.value;
    if (newStart !== item.start_time.slice(0, 5)) body.start_time = newStart;
    if (newEnd !== item.end_time.slice(0, 5)) body.end_time = newEnd;
    // moving only one edge still sends both, so the server validates the whole new range
    if (body.start_time || body.end_time) { body.start_time = newStart; body.end_time = newEnd; }
    if (!purposeField.hidden && purpose.value !== item.purpose) body.purpose = purpose.value;
    if (song.value.trim() !== (item.song_title || "")) body.song_title = song.value.trim();
    if (ownerChoice !== currentKey) {
      body.band_id = ownerChoice === PERSONAL ? null : Number(ownerChoice);
      body.purpose = ownerChoice === PERSONAL ? PERSONAL : purpose.value;
    }
    if (!Object.keys(body).length) { closeSheet(); return; }
    save.disabled = true;
    error.textContent = "";
    try {
      await api(`/bookings/${item.id}`, { method: "PATCH", body });
    } catch (failure) {
      save.disabled = false;
      error.textContent = sessionAwareMessage(failure, "webapp.edit.error");
      haptic("error");
      return;
    }
    closeSheet();
    haptic("success");
    toast(t("webapp.edit.saved"));
    render();
  });
  openSheet([form]);
}

function openCancelConfirm(item) {
  const error = el("div", { className: "form-error" });
  const confirm = el("button", { className: "btn", type: "button", text: t("webapp.cancel.confirm") });
  const keep = el("button", { className: "btn secondary", type: "button", text: t("webapp.cancel.keep") });
  keep.addEventListener("click", closeSheet);
  confirm.addEventListener("click", async () => {
    confirm.disabled = true;
    error.textContent = "";
    try {
      await api(`/bookings/${item.id}`, { method: "DELETE" });
    } catch (failure) {
      confirm.disabled = false;
      error.textContent = sessionAwareMessage(failure, "webapp.cancel.error");
      haptic("error");
      return;
    }
    closeSheet();
    haptic("success");
    toast(t("webapp.cancel.done"));
    render();
  });
  openSheet([
    el("h2", { text: t("webapp.cancel.title") }),
    el("div", { className: "summary", text: `${ownerLabel(item)} · ${bookingWhen(item)}` }),
    error,
    el("div", { className: "actions" }, [confirm, keep]),
  ]);
}

/* ---------- bands ---------- */

function fill(key, values) {
  return Object.entries(values).reduce((text, [name, value]) => text.replace(`{${name}}`, value), t(key));
}

function copyText(text, doneKey = "webapp.bands.copied") {
  try {
    navigator.clipboard.writeText(text).then(() => toast(t(doneKey)), () => toast(text));
  } catch (_) {
    toast(text);
  }
}

// t.me/<bot>?start=join_<code> opens the bot, whose /start offers the join form (also to people not registered yet).
function inviteLink(code) {
  const bot = state.me && state.me.bot_username;
  return bot && code ? `https://t.me/${encodeURIComponent(bot)}?start=join_${encodeURIComponent(code)}` : null;
}

function shareInvite(band, link) {
  const url = `https://t.me/share/url?url=${encodeURIComponent(link)}&text=${encodeURIComponent(fill("webapp.bands.share_text", { name: band.name }))}`;
  if (tg && tg.openTelegramLink) tg.openTelegramLink(url);
  else window.open(url, "_blank", "noopener");
}

function sheetActions(...buttons) {
  return el("div", { className: "actions" }, buttons);
}

function textField(label, id, value = "", maxlength = 150) {
  const input = el("input", { id, type: "text", maxlength: String(maxlength), autocomplete: "off" });
  input.value = value;
  return { input, field: el("label", {}, [label, input]) };
}

// One form sheet: `run(values)` rejects with an ApiError to keep the sheet open.
function openBandForm({ title, fields, submitLabel, errorKey, doneKey, run }) {
  const error = el("div", { className: "form-error" });
  const submit = el("button", { className: "btn", type: "submit", text: submitLabel });
  const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.form.cancel") });
  cancel.addEventListener("click", closeSheet);
  const form = el("form", { className: "form" }, [
    el("h2", { text: title }),
    ...fields.map((item) => item.field),
    error,
    sheetActions(submit, cancel),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (fields.some((item) => item.required && !item.input.value.trim())) {
      error.textContent = t("webapp.form.required");
      haptic("error");
      return;
    }
    submit.disabled = true;
    error.textContent = "";
    try {
      await run(fields.map((item) => item.input?.value.trim()));
    } catch (failure) {
      submit.disabled = false;
      error.textContent = sessionAwareMessage(failure, errorKey);
      haptic("error");
      return;
    }
    closeSheet();
    haptic("success");
    toast(t(doneKey));
    render();
  });
  openSheet([form]);
  fields[0].input.focus();
}

function openConfirm({ title, text, confirmLabel, errorKey, doneKey, run }) {
  const error = el("div", { className: "form-error" });
  const confirm = el("button", { className: "btn", type: "button", text: confirmLabel });
  const keep = el("button", { className: "btn secondary", type: "button", text: t("webapp.bands.keep") });
  keep.addEventListener("click", closeSheet);
  confirm.addEventListener("click", async () => {
    confirm.disabled = true;
    error.textContent = "";
    try {
      await run();
    } catch (failure) {
      confirm.disabled = false;
      error.textContent = sessionAwareMessage(failure, errorKey);
      haptic("error");
      return;
    }
    closeSheet();
    haptic("success");
    toast(t(doneKey));
    render();
  });
  openSheet([el("h2", { text: title }), el("div", { className: "summary", text }), error, sheetActions(confirm, keep)]);
}

function openCreateBandForm() {
  const name = textField(t("webapp.bands.name"), "band-name");
  name.required = true;
  const role = textField(t("webapp.bands.role"), "band-role", "", 80);
  openBandForm({
    title: t("webapp.bands.create_title"),
    fields: [name, role],
    submitLabel: t("webapp.bands.create_submit"),
    errorKey: "webapp.bands.create_error",
    doneKey: "webapp.bands.created",
    run: ([bandName, bandRole]) => api("/bands", { method: "POST", body: { name: bandName, instrument_role: bandRole || "owner" } }),
  });
}

function openJoinForm(code = "") {
  const codeField = textField(t("webapp.bands.code_input"), "band-code", code, 30);
  codeField.required = true;
  const role = textField(t("webapp.bands.role"), "band-join-role", "", 80);
  openBandForm({
    title: t("webapp.bands.join_title"),
    fields: [codeField, role],
    submitLabel: t("webapp.bands.join_submit"),
    errorKey: "webapp.bands.join_error",
    doneKey: "webapp.bands.joined",
    run: ([inviteCode, bandRole]) => api("/bands/join", { method: "POST", body: { invite_code: inviteCode, instrument_role: bandRole || "other" } }),
  });
}

function openRenameForm(band) {
  const name = textField(t("webapp.bands.name"), "band-rename", band.name);
  name.required = true;
  openBandForm({
    title: t("webapp.bands.rename_title"),
    fields: [name],
    submitLabel: t("webapp.bands.save"),
    errorKey: "webapp.bands.rename_error",
    doneKey: "webapp.bands.renamed",
    run: ([bandName]) => api(`/bands/${band.id}`, { method: "PATCH", body: { name: bandName } }),
  });
}

function openDeleteBand(band) {
  openConfirm({
    title: t("webapp.bands.delete_title"),
    text: fill("webapp.bands.delete_confirm", { name: band.name }),
    confirmLabel: t("webapp.bands.delete_yes"),
    errorKey: "webapp.bands.delete_error",
    doneKey: "webapp.bands.deleted",
    run: () => api(`/bands/${band.id}`, { method: "DELETE" }),
  });
}

function openMemberSheet(band, member) {
  const buttons = [];
  if (member.telegram_username && !member.is_me) {
    const write = el("button", { className: "btn", type: "button", text: t("webapp.bands.write") });
    write.addEventListener("click", () => openTelegramUser(member.telegram_username));
    buttons.push(write);
  }
  const children = [
    el("h2", { text: member.name }),
    detailRow(t("webapp.bands.role_member"), member.instrument_role),
    detailRow(t("webapp.profile.username"), member.telegram_username ? `@${member.telegram_username}` : ""),
  ];
  if (band.can_manage) {
    const role = textField(t("webapp.bands.role_member"), "member-role", member.instrument_role, 80);
    const save = el("button", { className: "btn", type: "button", text: t("webapp.bands.save") });
    const error = el("div", { className: "form-error" });
    save.addEventListener("click", async () => {
      const value = role.input.value.trim();
      if (!value || value === member.instrument_role) return;
      save.disabled = true;
      try {
        await api(`/bands/${band.id}/members/${member.id}`, { method: "PATCH", body: { instrument_role: value } });
      } catch (failure) {
        save.disabled = false;
        error.textContent = sessionAwareMessage(failure, "webapp.bands.member_error");
        haptic("error");
        return;
      }
      closeSheet();
      haptic("success");
      toast(t("webapp.bands.member_saved"));
      render();
    });
    children.push(el("div", { className: "form" }, [role.field, error, sheetActions(save)]));

    const confirmable = (label, text, doneKey, run) => {
      const button = el("button", { className: "btn secondary", type: "button", text: label });
      button.addEventListener("click", () => openConfirm({ title: label, text, confirmLabel: label, errorKey: "webapp.bands.member_error", doneKey, run }));
      buttons.push(button);
    };
    if (!member.is_owner) {
      confirmable(t("webapp.bands.make_leader"), fill("webapp.bands.leader_confirm", { name: member.name }), "webapp.bands.leader_done",
        () => api(`/bands/${band.id}/owner`, { method: "PATCH", body: { member_id: member.id } }));
      confirmable(t("webapp.bands.remove"), fill("webapp.bands.remove_confirm", { name: member.name }), "webapp.bands.removed",
        () => api(`/bands/${band.id}/members/${member.id}`, { method: "DELETE" }));
    }
  }
  const close = el("button", { className: "btn secondary", type: "button", text: t("webapp.card.close") });
  close.addEventListener("click", closeSheet);
  buttons.push(close);
  children.push(sheetActions(...buttons));
  openSheet(children);
}

function memberRow(band, member) {
  const tags = [];
  if (member.is_owner) tags.push(t("webapp.bands.leader"));
  if (member.is_responsible) tags.push(t("webapp.bands.responsible"));
  if (member.is_me) tags.push(t("webapp.bands.you"));
  const row = el("div", { className: "member", role: "button", tabindex: "0" }, [
    el("div", {}, [
      el("div", { className: "member-name", text: member.name }),
      el("div", { className: "meta", text: [member.instrument_role, member.study_group].filter(Boolean).join(" · ") }),
    ]),
    tags.length ? el("div", { className: "badges" }, tags.map((text) => el("span", { className: "badge", text }))) : null,
  ]);
  row.addEventListener("click", () => openMemberSheet(band, member));
  return row;
}

/* ---------- admin ---------- */

const ADMIN_TABS = ["requests", "users", "roles", "settings", "history"];
const TAB_PERMISSIONS = {
  requests: ["users.moderate"],
  users: ["users.moderate"],
  roles: ["roles.manage"],
  settings: ["settings.manage"],
  history: ["schedule.history", "audit.view"],
};
const HISTORY_PAGE_SIZE = 20;
const USER_STATUSES = ["pending", "approved", "rejected", "banned", "deleted"];
const REASON_ACTIONS = ["reject", "ban", "delete"];
const SEARCH_DEBOUNCE_MS = 300;

// The admin screen shows the tabs whose permission the member holds, for any group (the backend scopes the data).
function adminTabs() {
  return ADMIN_TABS.filter((tab) => TAB_PERMISSIONS[tab].some(canAnywhere));
}

function canAdmin() {
  return Boolean(canBook() && adminTabs().length);
}

// Bookings history and the action journal are two views of the history tab; each needs its own permission.
function historyViews() {
  return [
    ...(canAnywhere("schedule.history") ? ["bookings"] : []),
    ...(canAnywhere("audit.view") ? ["actions"] : []),
  ];
}

function personName(person) {
  const full = [person.last_name, person.first_name].filter(Boolean).join(" ");
  return full || (person.telegram_username ? `@${person.telegram_username}` : String(person.telegram_id));
}

// Only offer what the backend will accept; it still enforces the same rules.
function personActions(person) {
  if (person.telegram_id === state.me.telegram_id) return [];
  if (person.roles.length && !state.me.is_admin) return [];
  if (person.status === "pending") return ["approve", "reject"];
  if (person.status === "approved") return ["ban", "delete"];
  if (person.status === "rejected") return ["approve", "ban"];
  return state.me.is_admin ? ["restore"] : [];
}

function runPersonAction(person, action) {
  const name = personName(person);
  const endpoint = action === "restore" ? "approve" : action;
  const path = `/admin/users/${person.telegram_id}/${endpoint}`;
  const title = t(`webapp.admin.confirm.${action}.title`);
  const text = fill(`webapp.admin.confirm.${action}.text`, { name });
  if (!REASON_ACTIONS.includes(action)) {
    openConfirm({
      title,
      text,
      confirmLabel: t(`webapp.admin.action.${action}`),
      errorKey: "webapp.admin.error.action",
      doneKey: `webapp.admin.done.${action}`,
      run: () => api(path, { method: "POST", body: {} }),
    });
    return;
  }
  // The reason and the confirmation share one sheet: the submit button is the confirmation.
  const reason = textField(t("webapp.admin.reason"), "admin-reason", "", 255);
  reason.field = el("div", {}, [el("div", { className: "summary", text }), reason.field]);
  openBandForm({
    title,
    fields: [reason],
    submitLabel: t(`webapp.admin.action.${action}`),
    errorKey: "webapp.admin.error.action",
    doneKey: `webapp.admin.done.${action}`,
    run: ([value]) => api(path, { method: "POST", body: { reason: value || null } }),
  });
}

function openPersonSheet(person) {
  const buttons = personActions(person).map((action, index) => {
    const button = el("button", {
      className: index === 0 ? "btn" : "btn secondary",
      type: "button",
      text: t(`webapp.admin.action.${action}`),
    });
    button.addEventListener("click", () => runPersonAction(person, action));
    return button;
  });
  if (person.telegram_username && person.telegram_id !== state.me.telegram_id) {
    const write = el("button", { className: "btn secondary", type: "button", text: t("webapp.bands.write") });
    write.addEventListener("click", () => openTelegramUser(person.telegram_username));
    buttons.push(write);
  }
  if (canAdmin()) buttons.push(button(tx("Действия в журнале"), () => openJournalFor(person), "btn secondary journal-for"));
  const close = el("button", { className: "btn secondary", type: "button", text: t("webapp.card.close") });
  close.addEventListener("click", closeSheet);
  buttons.push(close);
  openSheet([
    el("h2", { text: personName(person) }),
    detailRow(t("webapp.profile.username"), person.telegram_username ? `@${person.telegram_username}` : ""),
    detailRow(t("webapp.profile.study_group"), person.study_group),
    detailRow(t("webapp.profile.club_group"), person.group ? person.group.title : ""),
    detailRow(t("webapp.profile.status"), t(`webapp.admin.status.${person.status}`)),
    rolesRow(person.roles),
    bandsRow(person),
    detailRow(t("webapp.admin.reason_label"), person.moderation_reason),
    detailRow(t("webapp.admin.created"), shortDate(person.created_at.slice(0, 10))),
    personActions(person).length ? null : el("div", { className: "meta", text: t("webapp.admin.no_actions") }),
    sheetActions(...buttons),
  ]);
}

function personRow(person) {
  const username = person.telegram_username ? `@${person.telegram_username}` : "";
  const groupTitle = person.group ? person.group.title : "";
  const badges = [t(`webapp.admin.status.${person.status}`), ...person.roles.map(roleLabel)];
  const row = el("div", { className: "member", role: "button", tabindex: "0" }, [
    el("div", {}, [
      el("div", { className: "member-name", text: personName(person) }),
      el("div", { className: "meta", text: [username, person.study_group, groupTitle].filter(Boolean).join(" · ") }),
    ]),
    el("div", { className: "badges" }, [el("span", { className: "badge", text: badges[0] }), ...person.roles.map(roleBadge)]),
  ]);
  row.addEventListener("click", () => openPersonSheet(person));
  return row;
}

function peopleList(people, emptyText) {
  return people.length ? el("div", { className: "card" }, people.map(personRow)) : notice(emptyText);
}

function adminSegments(tabs, pending) {
  return el("div", { className: "segments" }, tabs.map((tab) => {
    const button = el("button", { className: `segment${tab === state.adminTab ? " active" : ""}`, type: "button" }, [
      t(`webapp.admin.tab.${tab}`),
      tab === "requests" && pending ? el("span", { className: "badge-count", text: String(pending) }) : null,
    ]);
    button.addEventListener("click", () => { state.adminTab = tab; render(); });
    return button;
  }));
}

function usersPath() {
  const params = new URLSearchParams();
  if (state.adminStatus) params.set("status", state.adminStatus);
  if (state.adminQuery.trim()) params.set("q", state.adminQuery.trim());
  const query = params.toString();
  return `/admin/users${query ? `?${query}` : ""}`;
}

function usersControls(list) {
  const search = el("input", { type: "search", maxlength: "100", autocomplete: "off", placeholder: t("webapp.admin.search") });
  search.value = state.adminQuery;
  const status = el("select", {}, [
    el("option", { value: "", text: t("webapp.admin.filter.all") }),
    ...USER_STATUSES.map((value) => el("option", { value, text: t(`webapp.admin.status.${value}`) })),
  ]);
  status.value = state.adminStatus;
  const reload = async () => {
    const mine = ++state.adminSearchToken;
    try {
      const data = await api(usersPath());
      if (mine === state.adminSearchToken) list.replaceChildren(peopleList(data.users, t("webapp.admin.empty.users")));
    } catch (failure) {
      if (mine === state.adminSearchToken) list.replaceChildren(notice(loadFailureText(failure), true));
    }
  };
  let timer = null;
  search.addEventListener("input", () => {
    state.adminQuery = search.value;
    clearTimeout(timer);
    timer = setTimeout(reload, SEARCH_DEBOUNCE_MS);
  });
  status.addEventListener("change", () => { state.adminStatus = status.value; reload(); });
  return el("div", { className: "form admin-filters" }, [search, status]);
}

/* ---------- admin: roles ---------- */

function permissionLabel(key) {
  return t(`webapp.admin.perm.${key}`);
}

// Checkbox list for the role editor; `input.value` is the checked keys joined by commas, so it plugs into openBandForm.
function permissionsField(catalog, selected) {
  const boxes = catalog.map((item) => {
    const box = el("input", { type: "checkbox", value: item.key });
    box.checked = selected.includes(item.key);
    return el("label", { className: "check" }, [
      box,
      el("span", {}, [
        permissionLabel(item.key),
        item.scope === "club" ? el("span", { className: "meta", text: t("webapp.admin.perm.club_only") }) : null,
      ]),
    ]);
  });
  const checked = () => boxes.map((label) => label.querySelector("input")).filter((box) => box.checked).map((box) => box.value);
  return {
    input: { focus() {}, get value() { return checked().join(","); } },
    field: el("fieldset", { className: "perms" }, [el("legend", { text: t("webapp.admin.roles.permissions") }), ...boxes]),
  };
}

function openRoleForm(data, role) {
  const name = textField(t("webapp.admin.roles.name"), "role-name", role ? role.name : "", 60);
  name.required = true;
  const permissions = permissionsField(data.catalog, role ? role.permissions : []);
  openBandForm({
    title: t(role ? "webapp.admin.roles.edit" : "webapp.admin.roles.new"),
    fields: [name, permissions],
    submitLabel: t(role ? "webapp.admin.settings.save" : "webapp.admin.roles.add"),
    errorKey: "webapp.admin.error.action",
    doneKey: role ? "webapp.admin.roles.saved" : "webapp.admin.roles.created",
    run: ([title, keys]) => api(role ? `/admin/roles/${role.id}` : "/admin/roles", {
      method: role ? "PATCH" : "POST",
      body: { name: title, permissions: keys ? keys.split(",") : [] },
    }),
  });
}

function holderRow(role, item) {
  const username = item.person.telegram_username ? `@${item.person.telegram_username}` : "";
  const where = item.group ? item.group.title : t("webapp.admin.roles.scope_club");
  const children = [
    el("div", {}, [
      el("div", { className: "member-name" }, [personLink(item.person, personName(item.person))]),
      el("div", { className: "meta" }, [username ? personLink(item.person, username) : null, where].filter(Boolean).flatMap((x, i) => (i ? [" · ", x] : [x]))),
    ]),
  ];
  if (!(role.is_system && item.person.telegram_id === state.me.telegram_id)) {
    const revoke = el("button", { className: "btn secondary small", type: "button", text: t("webapp.admin.roles.remove") });
    revoke.addEventListener("click", () => openConfirm({
      title: t("webapp.admin.roles.remove_title"),
      text: fill("webapp.admin.roles.remove_text", { name: personName(item.person) }),
      confirmLabel: t("webapp.admin.roles.remove"),
      errorKey: "webapp.admin.error.action",
      doneKey: "webapp.admin.roles.removed",
      run: () => api(`/admin/role-assignments/${item.id}`, { method: "DELETE" }),
    }));
    children.push(revoke);
  }
  return el("div", { className: "member static" }, children);
}

async function openHolders(role) {
  let holders;
  try {
    holders = await api(`/admin/roles/${role.id}/assignments`);
  } catch (failure) {
    toast(loadFailureText(failure), true);
    return;
  }
  const close = el("button", { className: "btn secondary", type: "button", text: t("webapp.card.close") });
  close.addEventListener("click", closeSheet);
  openSheet([
    el("h2", { text: fill("webapp.admin.roles.holders_title", { name: role.name }) }),
    holders.length
      ? el("div", { className: "card" }, holders.map((item) => holderRow(role, item)))
      : el("div", { className: "meta", text: t("webapp.admin.roles.no_holders") }),
    sheetActions(close),
  ]);
}

function confirmRoleDelete(role) {
  openConfirm({
    title: t("webapp.admin.roles.delete_title"),
    text: fill("webapp.admin.roles.delete_text", { name: role.name, n: role.holders }),
    confirmLabel: t("webapp.admin.roles.delete"),
    errorKey: "webapp.admin.error.action",
    doneKey: "webapp.admin.roles.deleted",
    run: () => api(`/admin/roles/${role.id}`, { method: "DELETE" }),
  });
}

function roleCard(data, role) {
  const what = role.is_system
    ? t("webapp.admin.roles.all_permissions")
    : role.permissions.length
      ? role.permissions.map(permissionLabel).join(", ")
      : t("webapp.admin.roles.no_permissions");
  const button = (key, handler, secondary = true) => {
    const node = el("button", { className: `btn${secondary ? " secondary" : ""} small`, type: "button", text: t(key) });
    node.addEventListener("click", handler);
    return node;
  };
  const buttons = [
    button("webapp.admin.roles.assign", () => openAssignForm(data, role), false),
    button("webapp.admin.roles.holders", () => openHolders(role)),
    ...(role.is_system ? [] : [
      button("webapp.admin.roles.edit", () => openRoleForm(data, role)),
      button("webapp.admin.roles.delete", () => confirmRoleDelete(role)),
    ]),
  ];
  return el("div", { className: "card" }, [
    el("h2", { text: role.is_system ? `${role.name} · ${t("webapp.admin.roles.system")}` : role.name }),
    el("div", { className: "summary", text: what }),
    el("div", { className: "meta", text: fill("webapp.admin.roles.holders_count", { n: role.holders }) }),
    sheetActions(...buttons),
  ]);
}

function roleCards(data) {
  const create = el("button", { className: "btn", type: "button", text: t("webapp.admin.roles.new") });
  create.addEventListener("click", () => openRoleForm(data, null));
  return [sheetActions(create), ...data.roles.map((role) => roleCard(data, role))];
}

/* ---------- admin: settings ---------- */

function inputField(label, id, attrs, value) {
  const input = el("input", { id, autocomplete: "off", ...attrs });
  input.value = value;
  return { input, field: el("label", {}, [label, input]) };
}

function hoursText(hours, zeroKey = null) {
  if (zeroKey && !hours) return t(zeroKey);
  return fill("webapp.admin.settings.hours", { n: String(hours) });
}

function settingsRow(label, value, onClick) {
  const row = el("div", { className: "member" }, [
    el("div", {}, [el("div", { className: "member-name", text: label }), el("div", { className: "meta", text: value })]),
    el("div", { className: "badges" }, [el("span", { className: "badge", text: t("webapp.admin.settings.edit") })]),
  ]);
  row.addEventListener("click", onClick);
  return row;
}

function putSettings(path, body) {
  return api(`/admin/settings/${path}`, { method: "PUT", body });
}

function openSettingsForm(title, fields, run) {
  openBandForm({
    title,
    fields,
    submitLabel: t("webapp.admin.settings.save"),
    errorKey: "webapp.admin.settings.error",
    doneKey: "webapp.admin.settings.saved",
    run,
  });
}

function openDayForm(day) {
  const status = el("select", { id: "settings-day-state" }, [
    el("option", { value: "open", text: t("webapp.admin.settings.day_open") }),
    el("option", { value: "closed", text: t("webapp.admin.settings.day_closed") }),
  ]);
  status.value = day.is_enabled ? "open" : "closed";
  const dayState = { input: status, field: el("label", {}, [t("webapp.admin.settings.day_state"), status]) };
  const note = inputField(t("webapp.admin.settings.occupied_by"), "settings-day-note", { type: "text", maxlength: "150" }, day.occupied_by || "");
  const syncNote = () => { note.field.style.display = status.value === "open" ? "none" : ""; };
  status.addEventListener("change", syncNote);
  syncNote();
  openSettingsForm(t(`webapp.weekday.${day.day_of_week}`), [dayState, note], ([value, occupiedBy]) =>
    putSettings("days", { day_of_week: day.day_of_week, is_enabled: value === "open", occupied_by: value === "open" ? null : occupiedBy || null })
  );
}

function openWindowForm(hours) {
  const attrs = { type: "time", step: "1800" };
  const start = inputField(t("webapp.admin.settings.window_start"), "settings-window-start", attrs, hours.start_time);
  const end = inputField(t("webapp.admin.settings.window_end"), "settings-window-end", attrs, hours.end_time);
  start.required = true;
  end.required = true;
  openSettingsForm(t("webapp.admin.settings.window"), [start, end], ([from, to]) => putSettings("window", { start_time: from, end_time: to }));
}

function openDateHoursForm(settings, selectedDate = null) {
  const days = settings.date_hours;
  const picker = el("select", {}, days.map((day) => el("option", {
    value: day.date,
    text: `${weekdayLabel(day.date)} ${shortDate(day.date)}`,
  })));
  const dateField = { input: picker, field: el("label", {}, [t("webapp.admin.settings.date"), picker]) };
  const attrs = { type: "time", step: "1800", min: settings.window.start_time, max: settings.window.end_time };
  const start = inputField(t("webapp.admin.settings.window_start"), "date-hours-start", attrs, "");
  const end = inputField(t("webapp.admin.settings.window_end"), "date-hours-end", attrs, "");
  const restore = el("input", { type: "checkbox" });
  const restoreLabel = el("label", { className: "restore-hours" }, [restore, t("webapp.admin.settings.date_restore")]);
  const restoreField = { input: restore, field: restoreLabel };
  const status = el("div", { className: "meta" });

  function toggleRestore() {
    start.input.disabled = end.input.disabled = restore.checked;
    start.required = end.required = !restore.checked;
  }
  function showDate() {
    const day = days.find((item) => item.date === picker.value);
    start.input.value = day.start_time;
    end.input.value = day.end_time;
    status.textContent = t(day.is_empty ? "webapp.room_unavailable"
      : day.overridden ? "webapp.admin.settings.date_custom" : "webapp.admin.settings.date_default");
    restore.checked = false;
    restoreLabel.hidden = !day.overridden;
    toggleRestore();
  }
  picker.addEventListener("change", showDate);
  restore.addEventListener("change", toggleRestore);
  if (days.some((day) => day.date === selectedDate)) picker.value = selectedDate;
  showDate();

  openSettingsForm(
    t("webapp.admin.settings.date_hours"),
    [dateField, { field: status }, start, end, restoreField],
    ([date, , from, to]) => restore.checked
      ? api(`/admin/settings/date-hours/${date}`, { method: "DELETE" })
      : putSettings(`date-hours/${date}`, { start_time: from, end_time: to }),
  );
}

function parseNumber(value) {
  const number = Number(value.replace(",", "."));
  if (!Number.isFinite(number)) throw new ApiError(0, "");
  return number;
}

function openLimitsForm(settings) {
  const number = { type: "text", inputmode: "decimal", maxlength: "5" };
  const weekly = inputField(t("webapp.admin.settings.weekly"), "settings-weekly", number, String(settings.weekly_hours));
  const daily = inputField(t("webapp.admin.settings.daily"), "settings-daily", number, String(settings.daily_hours));
  const future = inputField(t("webapp.admin.settings.future"), "settings-future", { type: "text", inputmode: "numeric", maxlength: "3" }, String(settings.max_future_bookings));
  for (const item of [weekly, daily, future]) item.required = true;
  openSettingsForm(t("webapp.admin.settings.limits"), [weekly, daily, future], ([w, d, f]) =>
    putSettings("limits", { weekly_hours: parseNumber(w), daily_hours: parseNumber(d), max_future_bookings: parseNumber(f) })
  );
}

function openPersonalConfirm(enabled) {
  const next = !enabled;
  const key = next ? "on" : "off";
  openConfirm({
    title: t(`webapp.admin.settings.personal_${key}_title`),
    text: t(`webapp.admin.settings.personal_${key}_text`),
    confirmLabel: t(`webapp.admin.settings.personal_${key}`),
    errorKey: "webapp.admin.settings.error",
    doneKey: "webapp.admin.settings.saved",
    run: () => putSettings("personal", { enabled: next }),
  });
}

/* ---------- «Даты записи»: dates opened beyond the week or closed because the room is taken ---------- */
const DATE_STATES = [["open", N_("Открыть для записи")], ["closed", N_("Закрыть — кабинет занят")], ["default", N_("Как обычно")]];

function dateSpan(item) {
  return item.from === item.to ? `${weekdayLabel(item.from)} ${shortDate(item.from)}` : `${shortDate(item.from)} – ${shortDate(item.to)}`;
}

function dateStatesCard(settings) {
  const rows = settings.date_states.map((item) => settingsRow(
    dateSpan(item),
    item.state === "open" ? tx("открыто для записи") : [tx("закрыто"), item.reason].filter(Boolean).join(": "),
    () => openDateStatesForm(item),
  ));
  const add = button(tx("Открыть или закрыть даты"), () => openDateStatesForm(null), "btn secondary");
  return el("div", { className: "card" }, [
    el("h2", { text: tx("Даты записи") }),
    el("div", { className: "meta", text: tx("Обычно запись открыта на 2 недели вперёд. Здесь можно открыть даты дальше или закрыть дни, когда кабинет занят.") }),
    ...rows,
    el("div", { className: "actions" }, [add]),
  ]);
}

function openDateStatesForm(item) {
  const today = (state.data && state.data.today) || new Date().toISOString().slice(0, 10);
  const attrs = { type: "date", min: today };
  const from = inputField(tx("С"), "settings-dates-from", attrs, item ? item.from : "");
  const to = inputField(tx("По"), "settings-dates-to", attrs, item ? item.to : "");
  from.required = true;
  const mode = el("select", { id: "settings-dates-state" }, DATE_STATES.map(([value, label]) => el("option", { value, text: tx(label) })));
  mode.value = item ? (item.state === "open" ? "open" : "closed") : "open";
  const modeField = { input: mode, field: el("label", {}, [tx("Что сделать"), mode]) };
  const reason = inputField(tx("Чем занят кабинет"), "settings-dates-reason", { type: "text", maxlength: "150" }, item && item.reason ? item.reason : "");
  const sync = () => { reason.field.style.display = mode.value === "closed" ? "" : "none"; };
  mode.addEventListener("change", sync);
  sync();
  from.input.addEventListener("change", () => { if (!to.input.value || to.input.value < from.input.value) to.input.value = from.input.value; });
  openSettingsForm(tx("Даты записи"), [from, to, modeField, reason], async ([first, last, value, why]) => {
    const result = await putSettings("dates", { from: first, to: last || first, state: value, reason: value === "closed" ? why || null : null });
    if (result.bookings_left) setTimeout(() => toast(tx("На этих датах остались брони: {0}. Отмените их, если кабинет правда занят.", result.bookings_left), true), 1600);
  });
}

const REGISTRATION_MODES = ["chat", "mini_app", "off"];

function openRegistrationForm(current) {
  const mode = el("select", { id: "settings-registration-mode" }, REGISTRATION_MODES.map((value) =>
    el("option", { value, text: t(`webapp.admin.settings.registration_${value}`) })
  ));
  mode.value = current;
  const field = { input: mode, field: el("label", {}, [t("webapp.admin.settings.registration_mode"), mode]) };
  openSettingsForm(t("webapp.admin.settings.registration"), [field], ([value]) => putSettings("registration-notify", { mode: value }));
}

function settingsCards(settings) {
  const dayRows = settings.days.map((day) =>
    settingsRow(
      t(`webapp.weekday.${day.day_of_week}`),
      day.is_enabled ? t("webapp.admin.settings.day_open") : [t("webapp.admin.settings.day_closed"), day.occupied_by].filter(Boolean).join(" · "),
      () => openDayForm(day)
    )
  );
  return [
    el("div", { className: "card" }, [el("h2", { text: t("webapp.admin.settings.days") }), ...dayRows]),
    el("div", { className: "card" }, [
      el("h2", { text: t("webapp.admin.settings.window") }),
      settingsRow(`${settings.window.start_time}–${settings.window.end_time}`, "", () => openWindowForm(settings.window)),
      settingsRow(t("webapp.admin.settings.date_hours"), "", () => openDateHoursForm(settings)),
    ]),
    dateStatesCard(settings),
    el("div", { className: "card" }, [
      el("h2", { text: t("webapp.admin.settings.limits") }),
      settingsRow(t("webapp.admin.settings.weekly"), hoursText(settings.weekly_hours), () => openLimitsForm(settings)),
      settingsRow(t("webapp.admin.settings.daily"), hoursText(settings.daily_hours, "webapp.admin.settings.none"), () => openLimitsForm(settings)),
      settingsRow(t("webapp.admin.settings.future"), settings.max_future_bookings || t("webapp.admin.settings.none"), () => openLimitsForm(settings)),
    ]),
    el("div", { className: "card" }, [
      el("h2", { text: t("webapp.admin.settings.personal") }),
      settingsRow(
        t(settings.personal_enabled ? "webapp.admin.settings.on" : "webapp.admin.settings.off"),
        "",
        () => openPersonalConfirm(settings.personal_enabled)
      ),
    ]),
    el("div", { className: "card" }, [
      el("h2", { text: t("webapp.admin.settings.registration") }),
      settingsRow(
        t(`webapp.admin.settings.registration_${settings.registration_notify}`),
        "",
        () => openRegistrationForm(settings.registration_notify)
      ),
    ]),
  ];
}

// The badge on the "Requests" tab; if it cannot be loaded the tab itself still opens.
async function pendingRequests() {
  if (!canAnywhere("users.moderate")) return 0;
  try {
    return (await api("/admin/users?status=pending")).counts.pending;
  } catch (_) {
    return 0;
  }
}

function adminHead(tabs, pending) {
  return tabs.length > 1 ? [adminSegments(tabs, pending)] : [];
}

async function renderAdmin(screen, token) {
  document.getElementById("meta").textContent = "";
  if (!canAdmin()) {
    screen.replaceChildren(notice(t("webapp.admin.not_allowed"), true));
    return;
  }
  const tabs = adminTabs();
  if (!tabs.includes(state.adminTab)) state.adminTab = tabs[0];
  if (state.adminTab === "history") {
    const pending = await pendingRequests();
    const body = state.historyMode === "hours" ? await hoursView() : await journalView();
    if (token !== state.renderToken) return;
    screen.replaceChildren(...adminHead(tabs, pending), historyModeSwitch(), ...body);
  } else if (state.adminTab === "settings") {
    const [settings, pending] = await Promise.all([api("/admin/settings"), pendingRequests()]);
    if (token !== state.renderToken) return;
    screen.replaceChildren(...adminHead(tabs, pending), ...settingsCards(settings));
  } else if (state.adminTab === "roles") {
    const [data, pending] = await Promise.all([api("/admin/roles"), pendingRequests()]);
    if (token !== state.renderToken) return;
    screen.replaceChildren(...adminHead(tabs, pending), ...roleCards(data));
  } else if (state.adminTab === "requests") {
    const data = await api("/admin/users?status=pending");
    if (token !== state.renderToken) return;
    screen.replaceChildren(...adminHead(tabs, data.counts.pending), peopleList(data.users, t("webapp.admin.empty.requests")));
  } else {
    const data = await api(usersPath());
    if (token !== state.renderToken) return;
    const list = el("div", {}, [peopleList(data.users, t("webapp.admin.empty.users"))]);
    screen.replaceChildren(...adminHead(tabs, data.counts.pending), usersControls(list), list);
  }
}

/* ---------- admin: history ---------- */

function historyPath(beforeId) {
  const params = new URLSearchParams({ limit: String(HISTORY_PAGE_SIZE) });
  if (state.historyGroup) params.set("group_id", state.historyGroup);
  if (state.historyQuery.trim()) params.set("q", state.historyQuery.trim());
  if (state.historyAction) params.set("action", state.historyAction);
  if (state.historyDate) params.set("date", state.historyDate);
  if (beforeId) params.set("before_id", String(beforeId));
  return `/admin/history?${params}`;
}

function historySlot(snapshot) {
  if (!snapshot) return "—";
  const title = snapshot.song_title ? ` · ${snapshot.song_title}` : "";
  return `${shortDate(snapshot.date)} ${snapshot.start}–${snapshot.end}${title}`;
}

function historyRow(item) {
  const slot = item.action === "updated"
    ? `${historySlot(item.before)} → ${historySlot(item.after)}`
    : historySlot(["cancelled", "preempted"].includes(item.action) ? item.before || item.after : item.after);
  const stamp = `${shortDate(item.created_local.slice(0, 10))} ${item.created_local.slice(11, 16)}`;
  const lines = [`${stamp} · ${ownerLabel(item) || "—"}`, slot];
  const reason = reasonText(item);
  if (reason) lines.push(`${t("webapp.admin.history.reason")}: ${reason}`);
  return el("div", { className: "member static" }, [
    el("div", {}, [
      el("div", { className: "member-name", text: `${actorName(item)} ${t(`webapp.admin.history.action.${item.action}`, item.action)}` }),
      ...lines.map((text) => el("div", { className: "meta", text })),
    ]),
  ]);
}

// A cursor-paged list: `first` is the already fetched first page; `load(null)` refetches it, "show more" appends.
function pagedFeed(first, pathFor, rowFor, emptyKey) {
  const body = el("div", {});
  let items = first.items;
  let cursor = first.next_before_id;
  let latest = 0;
  const more = el("button", { className: "btn secondary", type: "button", text: t("webapp.admin.history.more") });
  const paint = () => body.replaceChildren(...[
    items.length ? el("div", { className: "card" }, items.map(rowFor)) : notice(t(emptyKey)),
    cursor ? el("div", { className: "actions" }, [more]) : null,
  ].filter(Boolean));
  const load = async (beforeId) => {
    const mine = ++latest;
    try {
      const data = await api(pathFor(beforeId));
      if (mine !== latest) return;
      items = beforeId ? items.concat(data.items) : data.items;
      cursor = data.next_before_id;
      paint();
    } catch (failure) {
      if (mine !== latest) return;
      if (beforeId) toast(loadFailureText(failure), true);
      else body.replaceChildren(notice(loadFailureText(failure), true));
    }
  };
  more.addEventListener("click", () => load(cursor));
  paint();
  return { body, load };
}

function historyView(first) {
  const feed = pagedFeed(first, historyPath, historyRow, "webapp.admin.history.empty");
  if (state.historyGroup && !first.groups.some((group) => String(group.id) === state.historyGroup)) {
    state.historyGroup = "";
    feed.load(null);
  }
  return [historyFilters(first.groups, feed.load), feed.body];
}

/* ---------- admin: action journal (a view of the history tab, main admin only) ---------- */

const ACTION_CATEGORIES = ["user", "admin", "dsvr", "group", "band", "booking", "move_request", "event", "planning", "schedule", "settings", "role"];

function actionsPath(beforeId) {
  const params = new URLSearchParams({ limit: String(HISTORY_PAGE_SIZE) });
  if (state.actionsQuery.trim()) params.set("q", state.actionsQuery.trim());
  if (state.actionsCategory) params.set("category", state.actionsCategory);
  if (beforeId) params.set("before_id", String(beforeId));
  return `/admin/actions?${params}`;
}

function actionRow(item) {
  const stamp = `${shortDate(item.created_local.slice(0, 10))} ${item.created_local.slice(11, 16)}`;
  return el("div", { className: "member static" }, [
    el("div", {}, [
      el("div", { className: "member-name", text: actorName(item) }),
      el("div", { className: "meta", text: item.description || item.action }),
      el("div", { className: "meta", text: stamp }),
    ]),
  ]);
}

function actionsFilters(load) {
  const search = el("input", { type: "search", maxlength: "100", autocomplete: "off", placeholder: t("webapp.admin.actions.search") });
  search.value = state.actionsQuery;
  const category = el("select", {}, [
    el("option", { value: "", text: t("webapp.admin.actions.all_categories") }),
    ...ACTION_CATEGORIES.map((value) => el("option", { value, text: t(`webapp.admin.actions.category.${value}`) })),
  ]);
  category.value = state.actionsCategory;
  const reset = el("button", { className: "btn secondary", type: "button", text: t("webapp.admin.history.reset") });
  reset.addEventListener("click", () => {
    state.actionsQuery = state.actionsCategory = "";
    search.value = category.value = "";
    load(null);
  });
  let timer = null;
  search.addEventListener("input", () => {
    state.actionsQuery = search.value;
    clearTimeout(timer);
    timer = setTimeout(() => load(null), SEARCH_DEBOUNCE_MS);
  });
  category.addEventListener("change", () => { state.actionsCategory = category.value; load(null); });
  return el("div", { className: "form admin-filters" }, [search, category, reset]);
}

function actionsView(first) {
  const feed = pagedFeed(first, actionsPath, actionRow, "webapp.admin.actions.empty");
  return [actionsFilters(feed.load), feed.body];
}

// Bookings | Actions: shown only to someone who may see both.
function historySwitch() {
  const views = historyViews();
  if (views.length < 2) return [];
  return [el("div", { className: "segments" }, views.map((view) => {
    const button = el("button", { className: `segment${view === state.historyView ? " active" : ""}`, type: "button", text: t(`webapp.admin.history.view.${view}`) });
    button.addEventListener("click", () => { state.historyView = view; render(); });
    return button;
  }))];
}

const HISTORY_ACTIONS = ["created", "updated", "cancelled", "preempted", "auto_assigned", "restored"];

// Text, action, rehearsal date and (for staff who see several) group; every change reloads the first page.
function historyFilters(groups, load) {
  const search = el("input", { type: "search", maxlength: "100", autocomplete: "off", placeholder: t("webapp.admin.history.search") });
  search.value = state.historyQuery;
  const action = el("select", {}, [
    el("option", { value: "", text: t("webapp.admin.history.all_actions") }),
    ...HISTORY_ACTIONS.map((value) => el("option", { value, text: t(`webapp.admin.history.action_filter.${value}`) })),
  ]);
  action.value = state.historyAction;
  const day = el("input", { type: "date", "aria-label": t("webapp.admin.history.date") });
  day.value = state.historyDate;
  const controls = [search, action, day];
  let group = null;
  if (groups.length > 1) {
    group = el("select", {}, [
      el("option", { value: "", text: t("webapp.admin.history.all_groups") }),
      ...groups.map((item) => el("option", { value: String(item.id), text: item.title })),
    ]);
    group.value = state.historyGroup;
    group.addEventListener("change", () => { state.historyGroup = group.value; load(null); });
    controls.push(group);
  }
  const reset = el("button", { className: "btn secondary", type: "button", text: t("webapp.admin.history.reset") });
  reset.addEventListener("click", () => {
    state.historyQuery = state.historyAction = state.historyDate = state.historyGroup = "";
    search.value = action.value = day.value = "";
    if (group) group.value = "";
    load(null);
  });
  let timer = null;
  search.addEventListener("input", () => {
    state.historyQuery = search.value;
    clearTimeout(timer);
    timer = setTimeout(() => load(null), SEARCH_DEBOUNCE_MS);
  });
  action.addEventListener("change", () => { state.historyAction = action.value; load(null); });
  day.addEventListener("change", () => { state.historyDate = day.value; load(null); });
  return el("div", { className: "form admin-filters" }, [...controls, reset]);
}

/* ---------- profile ---------- */

function notice(text, isError = false) {
  return el("div", { className: `notice${isError ? " error" : ""}`, text });
}

function renderProfile(screen) {
  document.getElementById("meta").textContent = "";
  const me = state.me;
  if (!me) {
    screen.replaceChildren(notice(t("webapp.open_in_telegram"), true));
    return;
  }
  const cards = [];
  const name = [me.first_name, me.last_name].filter(Boolean).join(" ");
  const rows = [
    [t("webapp.profile.name"), name || "—"],
    [t("webapp.profile.username"), me.telegram_username ? `@${me.telegram_username}` : "—"],
  ];
  if (me.registered) {
    rows.push([t("webapp.profile.study_group"), me.study_group || "—"]);
    rows.push([t("webapp.profile.club_group"), me.group ? me.group.title : "—"]);
    rows.push([t("webapp.profile.status"), t(`webapp.status.${me.status}`, me.status)]);
  }
  cards.push(el("div", { className: "card" }, [
    el("h2", { text: t("webapp.profile.title") }),
    ...rows.map(([label, value]) => el("div", { className: "row" }, [el("span", { text: label }), el("span", { text: value })])),
    me.registered ? button(tx("Изменить"), () => openProfileForm(me), "btn secondary profile-edit") : null,
  ]));
  cards.push(languageCard());
  const warn = profileNameCard(me);
  if (warn) cards.unshift(warn);
  if (!me.registered) {
    cards.push(notice(t("webapp.profile.not_registered")));
  } else {
    const badges = me.roles.map(roleLabel);
    if (badges.length) {
      cards.push(el("div", { className: "card" }, [
        el("h2", { text: t("webapp.profile.roles") }),
        el("div", { className: "badges" }, me.roles.map(roleBadge)),
      ]));
    }
    if (canBook()) cards.push(notificationSettings(me));
    cards.push(helpCard());
  }
  screen.replaceChildren(...cards);
}

function concertBotLink() {
  const bot = state.me && state.me.bot_username;
  if (bot && /^[a-zA-Z0-9_]+$/.test(bot)) {
    const openBot = el("a", { className: "more-link", href: `https://t.me/${bot}`, text: t("webapp.more.open_bot") });
    openBot.addEventListener("click", (event) => {
      if (tg && tg.openTelegramLink) {
        event.preventDefault();
        tg.openTelegramLink(openBot.href);
      }
    });
    return openBot;
  }
  return null;
}

function concertCard(title, iso, details, status) {
  return el("article", { className: "card concert-card" }, [
    el("time", { datetime: iso, className: "meta", text: `${shortDate(iso)}.${iso.slice(0, 4)}` }),
    el("h3", { text: title }),
    ...details.filter(Boolean).map((value) => el("p", { className: "meta", text: value })),
    el("span", { className: "badge", text: status }),
  ]);
}

// Screens of the app in each language (made with a demo club; the frame comes from .help-shot).
const HELP_SHOTS = ["book", "limit", "mine", "contact", "bands", "concerts", "history", "notify"];
const helpShot = (key) => (HELP_SHOTS.includes(key) ? `/webapp/static/help/${appLanguage()}/${key}.jpg` : null);

/* ---------- helpers the mockup's test server provided ---------- */

// A full name: at least two words, each starting with a capital letter (Kazakh letters included).
const isFullName = (name) => /^\p{Lu}[\p{Ll}'’-]+(\s\p{Lu}[\p{Ll}'’-]+)+$/u.test(name);
const fmtMin = (m) => (m % 60 ? (m >= 60 ? tx("{0} ч {1} мин", Math.floor(m / 60), m % 60) : tx("{0} мин", m)) : tx("{0} ч", m / 60));

/* ---------- small helpers ---------- */

function plural(n, one, few, many) {
  if (appLanguage() !== "ru") {
    // webapp.tx.<one|few|many>: "member|members" in English, one form in Kazakh
    const forms = state.strings[`webapp.tx.${one}|${few}|${many}`];
    if (forms) {
      const [single, several = single] = forms.split("|");
      return `${n} ${n === 1 ? single : several}`;
    }
  }
  const mod10 = n % 10, mod100 = n % 100;
  const word = mod10 === 1 && mod100 !== 11 ? one : mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14) ? few : many;
  return `${n} ${word}`;
}
const membersCount = (n) => plural(n, "участник", "участника", "участников");
const fullDate = (iso) => `${shortDate(iso)}.${iso.slice(0, 4)}`;

function button(text, onClick, cls = "btn") {
  const node = el("button", { className: cls, type: "button", text });
  node.addEventListener("click", onClick);
  return node;
}

function closeButton(text = t("webapp.card.close")) {
  return button(text, closeSheet, "btn secondary");
}

function field(label, input) {
  return el("label", {}, [label, input]);
}

function input(attrs = {}, value = "") {
  const node = el("input", { autocomplete: "off", ...attrs });
  node.value = value;
  return node;
}

/* ---------- schedule: own rehearsals on top, special hours in the header ---------- */

// Whether the admins opened dates beyond the usual two weeks (the subtitle then says until when booking is open).
function opensLater(data) {
  const last = new Date(`${data.days[data.days.length - 1].date}T12:00:00`);
  return (last - new Date(`${data.today}T12:00:00`)) > 13.5 * 86400 * 1000;
}

// The days after the usual week are only those the admins opened: a column that does not follow the one before it
// gets a divider, so the skipped dates show.
function afterGap(day, data) {
  const index = data.days.indexOf(day);
  if (index <= 0) return false;
  const previous = new Date(`${data.days[index - 1].date}T12:00:00`);
  return (new Date(`${day.date}T12:00:00`) - previous) > 36 * 3600 * 1000;
}

function dayHeader(day, data) {
  const hours = data.date_hours[day.date];
  const closure = data.day_closures.find((item) => item.date === day.date);
  const admin = can("settings.manage");
  const special = Boolean(hours || closure);
  const th = el("th", { className: [day.date === data.today ? "today" : "", day.date < data.today ? "past" : "", special ? "special" : ""].filter(Boolean).join(" ") });
  th.dataset.date = day.date;
  if (afterGap(day, data)) th.classList.add("after-gap");
  const name = el("span", { className: "day-name" }, [t(`webapp.weekday.${day.weekday}`), " ", shortDate(day.date)]);
  const chip = closure ? el("span", { className: "hours-chip closed-chip", text: tx("Закрыто") })
    : hours ? el("span", { className: "hours-chip", text: `${minutesToTime(hours.start_minutes)}–${minutesToTime(hours.end_minutes)}` })
      : null;
  if (!admin && !special) {
    th.append(...[name, chip].filter(Boolean));
    return th;
  }
  const open = el("button", { type: "button", className: "day-btn" }, [name, chip]);
  open.setAttribute("aria-label", tx("{0} {1}: часы работы зала", weekdayLabel(day.date), shortDate(day.date)));
  open.addEventListener("click", () => openDayInfo(day.date, data));
  th.append(open);
  return th;
}

function scheduleLegend() {
  return null;
}

function openDayInfo(date, data) {
  const hours = data.date_hours[date];
  const closure = data.day_closures.find((item) => item.date === date);
  const actions = [];
  if (can("settings.manage")) actions.push(button(tx("Изменить часы дня"), () => openDayHoursFromGrid(date), "btn secondary"));
  actions.push(button(tx("Понятно"), closeSheet));
  openSheet([
    el("h2", { text: `${weekdayLabel(date)} ${shortDate(date)}` }),
    closure ? detailRow(tx("Зал"), tx("закрыт весь день"))
      : detailRow(hours ? tx("Зал открыт") : tx("Часы"), `${minutesToTime(hours ? hours.start_minutes : data.window_start_minutes)}–${minutesToTime(hours ? hours.end_minutes : data.window_end_minutes)}`),
    closure ? detailRow(tx("Причина"), closure.occupied_by) : null,
    hours || closure ? detailRow(tx("Обычно"), `${minutesToTime(data.window_start_minutes)}–${minutesToTime(data.window_end_minutes)}`) : null,
    can("settings.manage") ? el("div", { className: "summary sheet-note", text: tx("Закрыть отдельные часы проще прямо в сетке: «Закрыть время» над таблицей.") }) : null,
    sheetActions(...actions),
  ]);
}

async function openDayHoursFromGrid(date) {
  try {
    openDateHoursForm(await api("/admin/settings"), date);
  } catch (failure) {
    toast(loadFailureText(failure), true);
  }
}

function noticeCards(notices) {
  return notices.map((item) => {
    const ok = button(tx("Понятно"), async () => {
      await api(`/notices/${item.id}`, { method: "DELETE" });
      render();
    }, "btn secondary small");
    return el("div", { className: "bot-message", role: "status" }, [
      el("div", { className: "bot-from", text: tx("Сообщение от бота") }),
      el("div", { className: "bot-text", text: item.text }),
      ok,
    ]);
  });
}

function myStrip(data) {
  const mine = data.bookings.filter((item) => item.is_mine && (item.booking_date > data.today
    || (item.booking_date === data.today && timeToMinutes(item.end_time) > timeToMinutes(data.now.slice(11, 16)))))
    .sort((a, b) => (a.booking_date + a.start_time).localeCompare(b.booking_date + b.start_time));
  if (!mine.length) return null;
  const chips = mine.map((item) => {
    const chip = el("button", { type: "button", className: "my-chip" }, [
      el("strong", { text: `${weekdayLabel(item.booking_date)} ${item.start_time.slice(0, 5)}` }),
      el("span", { text: ownerLabel(item).replace(`${t("webapp.label.personal")} | `, tx("Лично · ")) }),
    ]);
    chip.addEventListener("click", () => {
      const block = document.querySelector(`.event[data-id="${item.id}"]`);
      if (block) {
        block.scrollIntoView({ block: "center", inline: "center", behavior: "smooth" });
        block.classList.add("spot");
        setTimeout(() => block.classList.remove("spot"), 1800);
      }
      openBookingCard(item);
    });
    return chip;
  });
  return el("section", { className: "my-strip" }, [
    el("div", { className: "my-strip-head" }, [el("span", { text: tx("Мои репетиции") }), el("a", { href: "#/mine", text: tx("Списком ›") })]),
    el("div", { className: "my-chips" }, chips),
  ]);
}

/* ---------- bands: a short list, a full screen per band ---------- */

function bandRow(band) {
  return el("a", { className: "band-row", href: `#/bands/${band.id}` }, [
    el("span", { className: "avatar", "aria-hidden": "true", text: band.name.slice(0, 1) }),
    el("div", {}, [
      el("div", { className: "band-name", text: band.name }),
      el("div", { className: "meta", text: `${membersCount(band.members.length)} · ${band.group_title}` }),
    ]),
    el("span", { className: `role-tag${band.my_role === "лидер" ? " lead" : ""}`, text: tx(band.my_role) }),
    el("span", { className: "chev", "aria-hidden": "true", text: "›" }),
  ]);
}

async function renderBands(screen, token) {
  document.getElementById("meta").textContent = "";
  if (!canBook()) {
    screen.replaceChildren(lockedNotice());
    return;
  }
  const [{ bands }, club] = await Promise.all([api("/bands"), canAnywhere("bands.manage") ? api("/bands/club") : { bands: [] }]);
  if (token !== state.renderToken) return;
  const openId = Number(location.hash.split("/")[2]);
  const opened = [...bands, ...club.bands].find((band) => band.id === openId);
  if (opened) {
    screen.replaceChildren(...bandDetail(opened));
    return;
  }
  const create = button(t("webapp.bands.create"), openCreateBandForm);
  const join = button(t("webapp.bands.join"), () => openJoinForm(), "btn secondary");
  screen.replaceChildren(
    el("div", { className: "actions toolbar" }, [create, join]),
    ...(bands.length ? [el("div", { className: "section-title", text: tx("Мои коллективы") }), el("div", { className: "card list" }, bands.map(bandRow))]
      : [notice(t("webapp.bands.empty"))]),
    ...(club.bands.length ? [el("div", { className: "section-title", text: tx("Остальные коллективы клуба") }), el("div", { className: "card list" }, club.bands.map(bandRow))] : []),
  );
}

function stat(value, label) {
  return el("div", { className: "stat" }, [el("strong", { text: value }), el("span", { text: label })]);
}

function bandDetail(band) {
  const preview = 4;
  const left = band.weekly_limit_minutes - band.week_used_minutes;
  const next = band.upcoming[0];
  const book = button(tx("Записать репетицию"), () => {
    location.hash = "#/schedule";
    toast(tx("Выберите свободное время, в форме — «{0}»", band.name));
  });
  const actions = [book, button(tx("Пригласить"), () => openInviteSheet(band), "btn secondary invite-btn")];
  if (band.can_manage) actions.push(button(tx("Управление"), () => openManageSheet(band), "btn secondary manage-btn"));
  const rehearsals = band.upcoming.map((item) => {
    const row = el("button", { type: "button", className: "list-row" }, [
      el("span", { className: "when" }, [el("strong", { text: `${weekdayLabel(item.booking_date)} ${shortDate(item.booking_date)}` }), el("span", { text: `${item.start_time.slice(0, 5)}–${item.end_time.slice(0, 5)}` })]),
      el("span", { className: "what", text: item.song_title || t("webapp.song_missing") }),
      el("span", { className: "chev", "aria-hidden": "true", text: "›" }),
    ]);
    row.addEventListener("click", () => openBookingCard(item));
    return row;
  });
  const concerts = band.concerts.map((item) => el("a", { className: "list-row", href: `#/concerts/c/${item.concert_id}` }, [
    el("span", { className: "when" }, [el("strong", { text: shortDate(item.date) }), el("span", { text: item.title })]),
    el("span", { className: "what", text: tx("«{0}» · {1} чел.", item.number, item.people) }),
    el("span", { className: "chev", "aria-hidden": "true", text: "›" }),
  ]));
  const all = button(tx("Весь состав · {0}", band.members.length), () => openRosterSheet(band), "btn secondary full-roster");
  return [
    el("a", { className: "back-link", href: "#/bands", text: tx("‹ Коллективы") }),
    el("section", { className: "band-hero" }, [
      el("div", { className: "band-hero-top" }, [
        el("span", { className: "avatar big", "aria-hidden": "true", text: band.name.slice(0, 1) }),
        el("div", {}, [el("h2", { className: "band-title", text: band.name }), el("div", { className: "meta", text: tx("{0} · лидер {1} · вы {2}", band.group_title, band.leader_name, tx(band.my_role)) })]),
      ]),
      el("div", { className: "band-stats" }, [
        stat(String(band.members.length), plural(band.members.length, "участник", "участника", "участников").split(" ")[1]),
        stat(next ? `${weekdayLabel(next.booking_date)} ${next.start_time.slice(0, 5)}` : "—", tx("следующая")),
        stat(formatMinutes(band.weekly_limit_minutes), band.week_used_minutes <= 0 ? tx("лимит на неделю") : left > 0 ? tx("на неделю · осталось {0}", formatMinutes(left)) : tx("на неделю · всё занято")),
      ]),
      el("div", { className: "band-actions" }, actions),
    ]),
    el("section", { className: "card" }, [
      el("h2", { text: tx("Ближайшие репетиции") }),
      ...(rehearsals.length ? rehearsals : [el("div", { className: "empty-line", text: tx("Пока нет — запишитесь в расписании.") })]),
    ]),
    el("section", { className: "card" }, [
      el("h2", { text: tx("Концерты") }),
      ...(concerts.length ? concerts : [el("a", { className: "more-link", href: "#/concerts", text: tx("Подать номер на ближайший концерт ›") })]),
    ]),
    el("section", { className: "card" }, [
      el("h2", { text: tx("Состав · {0}", band.members.length) }),
      ...band.members.slice(0, preview).map((member) => memberRow(band, member)),
      band.members.length > preview ? all : null,
      band.can_manage ? null : el("div", { className: "meta read-only", text: tx("Состав меняет лидер: {0}", band.leader_name) }),
    ]),
  ];
}

function openRosterSheet(band) {
  openSheet([el("h2", { text: `${band.name} · ${membersCount(band.members.length)}` }), ...band.members.map((member) => memberRow(band, member)), sheetActions(closeButton())]);
}

function openInviteSheet(band) {
  const link = inviteLink(band.invite_code);
  openSheet([
    el("h2", { text: tx("Пригласить в «{0}»", band.name) }),
    el("div", { className: "summary", text: tx("Человек откроет ссылку, бот предложит вступить.") }),
    sheetActions(
      button(tx("Отправить ссылку в Telegram"), () => { shareInvite(band, link); toast(tx("Откроется выбор чата в Telegram")); }),
      button(t("webapp.bands.link_copy"), () => copyText(link, "webapp.bands.link_copied"), "btn secondary"),
    ),
    el("div", { className: "section-title", text: tx("Если ссылка не открывается") }),
    el("div", { className: "code" }, [el("span", { text: tx("Код") }), el("strong", { className: "code-value", text: band.invite_code }),
      button(t("webapp.bands.copy"), () => copyText(band.invite_code), "btn secondary small")]),
    sheetActions(closeButton()),
  ]);
}

function openPickMember(band, title, filter, onPick) {
  const rows = band.members.filter(filter).map((member) => {
    const row = el("button", { type: "button", className: "pick-row" }, [
      el("span", { className: "member-name", text: member.name }), el("span", { className: "meta", text: member.instrument_role }),
    ]);
    row.addEventListener("click", () => onPick(member));
    return row;
  });
  openSheet([el("h2", { text: title }), ...rows, sheetActions(button(tx("Назад"), () => openManageSheet(band), "btn secondary"))]);
}

function leaderConfirmText(member) {
  return fill("webapp.bands.leader_confirm", { name: member.name });
}

// Under "Что репетируете": the band's concert numbers and recent titles — one tap instead of typing.
function songChips(song, who) {
  const box = el("div", { className: "chips song-chips" });
  const mark = () => box.querySelectorAll(".chip").forEach((chip) => chip.classList.toggle("on", chip.dataset.title === song.value.trim()));
  async function load() {
    if (who.value === CLUB) { box.replaceChildren(); return; }
    const personal = who.value === PERSONAL;
    const { songs } = await api(`/recent-songs?${personal ? "personal=1" : `band_id=${encodeURIComponent(who.value)}`}`);
    box.replaceChildren(...songs.map((item) => {
      const chip = el("button", { type: "button", className: "chip" }, [item.title, item.concert ? el("span", { className: "chip-note", text: tx(" · концерт") }) : null]);
      chip.dataset.title = item.title;
      chip.addEventListener("click", () => {
        song.value = chip.classList.contains("on") ? "" : item.title;
        const purpose = document.getElementById("purpose");
        if (item.concert && song.value && purpose && !purpose.closest("[hidden]")) purpose.value = "concert";
        mark();
      });
      return chip;
    }));
    box.hidden = !songs.length;
    mark();
  }
  who.addEventListener("change", load);
  song.addEventListener("input", mark);
  load();
  return box;
}

function openManageSheet(band) {
  const action = (label, value, onClick, danger = false) => {
    const row = el("button", { type: "button", className: `manage-row${danger ? " danger" : ""}` }, [
      el("span", {}, [el("span", { className: "member-name", text: label }), value ? el("span", { className: "meta", text: value }) : null]),
      el("span", { className: "chev", "aria-hidden": "true", text: "›" }),
    ]);
    row.addEventListener("click", onClick);
    return row;
  };
  openSheet([
    el("h2", { text: tx("Управление · {0}", band.name) }),
    action(tx("Название"), band.name, () => openRenameForm(band)),
    action(tx("Лидер"), band.leader_name, () => openPickMember(band, tx("Кому передать лидерство?"), (m) => !m.is_owner, (member) =>
      openConfirm({ title: t("webapp.bands.make_leader"), text: leaderConfirmText(member), confirmLabel: t("webapp.bands.make_leader"),
        errorKey: "webapp.bands.member_error", doneKey: "webapp.bands.leader_done", run: () => api(`/bands/${band.id}/owner`, { method: "PATCH", body: { member_id: member.id } }) }))),
    action(tx("Роли и состав"), tx("нажмите на участника, чтобы сменить роль или убрать"), () => openRosterSheet(band)),
    action(t("webapp.bands.delete"), tx("будущие брони отменятся"), () => openDeleteBand(band), true),
    sheetActions(closeButton()),
  ]);
}

/* ---------- profile: notifications ---------- */

/* ---------- language: Қазақша / Русский / English ---------- */
const LANGS = [["kz", "Қазақша"], ["ru", "Русский"], ["en", "English"]];
function chosenLanguage() {
  try { return localStorage.getItem("aitu-lang") || ""; } catch { return ""; }
}
function appLanguage() {
  return (state.me && state.me.registered && state.me.language) || chosenLanguage() || telegramLanguage();
}
// The app's own words are written in Russian; the Russian text is the key of its translation (webapp.tx.<text> in
// app/locales/en.json and kz.json). {0}, {1}… are filled from the arguments. A missing translation shows the Russian.
function tx(text, ...args) {
  const out = appLanguage() === "ru" ? text : state.strings[`webapp.tx.${text}`] || text;
  return args.length ? out.replace(/\{(\d+)\}/g, (_, index) => String(args[Number(index)])) : out;
}
// Marks a Russian text kept in a constant: it is translated with tx() where it is shown.
function N_(text) { return text; } // a declaration, so constants anywhere above can use it
async function setLanguage(lang) {
  try { localStorage.setItem("aitu-lang", lang); } catch {}
  if (state.me && state.me.registered) {
    try {
      await api("/me/language", { method: "PUT", body: { language: lang } });
    } catch (failure) {
      toast(failureDetail(failure) || t("webapp.error.load"), true);
      return;
    }
  }
  if (state.me) state.me.language = lang;
  await loadStrings(lang);
  await render();
}
function languageSwitch() {
  const current = appLanguage();
  return el("div", { className: "segments lang-switch", role: "group", "aria-label": "Тіл · Язык · Language" }, LANGS.map(([code, label]) => {
    const item = el("button", { type: "button", className: `segment${code === current ? " active" : ""}`, text: label });
    item.lang = code === "kz" ? "kk" : code;
    item.setAttribute("aria-pressed", String(code === current));
    item.addEventListener("click", () => setLanguage(code));
    return item;
  }));
}
function languageCard() {
  return el("section", { className: "card lang-card" }, [el("h2", {}, [tx("Язык")]), languageSwitch()]);
}

const REMINDER_OPTIONS = [
  ["evening", "Накануне в 20:00", "Day before, 20:00", "Алдыңғы күні 20:00"], ["180", "За 3 ч", "3 h before", "3 сағат бұрын"],
  ["120", "За 2 ч", "2 h before", "2 сағат бұрын"], ["60", "За 1 ч", "1 h before", "1 сағат бұрын"], ["30", "За 30 мин", "30 min before", "30 минут бұрын"],
];
const reminderLabel = (option) => ({ en: option[2], kz: option[3] })[appLanguage()] || option[1];

function notifySwitch(checked) {
  const node = el("input", { type: "checkbox", role: "switch", className: "switch" });
  node.checked = Boolean(checked);
  return node;
}

function notifyRow(title, sub, control, designed = false) {
  const subNode = el("span", { className: "meta", text: sub });
  const row = el("label", { className: "notify-row" }, [
    el("span", {}, [el("span", { className: "notify-title" }, [title, null]), subNode]),
    control,
  ]);
  row.sub = subNode;
  return row;
}

function notificationSettings(me) {
  const master = notifySwitch(me.notifications_enabled);
  const bands = notifySwitch(me.band_notifications_enabled);
  const reminders = notifySwitch(me.rehearsal_reminders_enabled);
  let offsets = [...(me.reminder_offsets || ["evening", "120"])];
  const status = el("div", { className: "notify-status", role: "status" });
  const offNote = el("div", { className: "notice error off-note", text: tx("Бот сейчас ничего не присылает, даже если вашу бронь перенесут или отменят. Настройки ниже сохранены и заработают, когда включите сообщения.") });
  const reminderRow = notifyRow(tx("Напоминания о репетициях"), "", reminders);
  const chipButtons = REMINDER_OPTIONS.map((option) => {
    const [value] = option;
    const chip = el("button", { type: "button", className: "chip", text: reminderLabel(option) });
    chip.addEventListener("click", () => {
      if (chip.disabled) return;
      if (offsets.includes(value)) {
        if (offsets.length === 1) { toast(tx("Оставьте хотя бы одно время или выключите напоминания")); return; }
        offsets = offsets.filter((item) => item !== value);
      } else offsets.push(value);
      save(null);
    });
    return { chip, value };
  });
  const chips = el("div", { className: "chips reminder-chips" }, [...chipButtons.map((item) => item.chip)]);
  const group = el("div", { className: "notify-group" }, [
    notifyRow(tx("Коллективы"), tx("приглашения, вступление, смена роли"), bands, true),
    reminderRow,
    chips,
    notifyRow(tx("Переносы и отмены броней"), tx("в том числе когда админ закрыл время; отдельно не отключаются"), el("span", { className: "always", text: tx("всегда") })),
  ]);
  function sync() {
    const on = master.checked;
    group.classList.toggle("off", !on);
    bands.disabled = reminders.disabled = !on;
    offNote.hidden = on;
    chips.hidden = !reminders.checked;
    for (const { chip, value } of chipButtons) {
      chip.classList.toggle("on", offsets.includes(value));
      chip.setAttribute("aria-pressed", String(offsets.includes(value)));
      chip.disabled = !on;
    }
    const order = REMINDER_OPTIONS.map(([value]) => value).filter((value) => offsets.includes(value));
    reminderRow.sub.textContent = reminders.checked ? order.map((value) => reminderLabel(REMINDER_OPTIONS.find(([v]) => v === value)).toLowerCase()).join(", ") : tx("выключены");
  }
  async function save(changed) {
    sync();
    status.textContent = tx("Сохраняю…");
    try {
      const updated = await api("/me/notifications", { method: "PUT", body: {
        notifications_enabled: master.checked, rehearsal_reminders_enabled: reminders.checked, band_notifications_enabled: bands.checked, reminder_offsets: offsets,
      } });
      Object.assign(me, updated);
      const now = new Date();
      status.textContent = tx("✓ Сохранено в {0}:{1}", String(now.getHours()).padStart(2, "0"), String(now.getMinutes()).padStart(2, "0"));
    } catch (failure) {
      if (changed) changed.checked = !changed.checked;
      sync();
      status.textContent = loadFailureText(failure);
    }
  }
  for (const node of [master, bands, reminders]) node.addEventListener("change", () => save(node));
  sync();
  return el("section", { className: "card notify" }, [
    el("h2", { text: tx("Уведомления в Telegram") }),
    el("label", { className: "notify-row master" }, [el("span", { className: "notify-title", text: tx("Сообщения от бота") }), master]),
    offNote,
    group,
    status,
  ]);
}

/* ---------- concerts: announce, apply, list for ДСВР, history ---------- */

const HISTORY_SOURCE = {
  club: { text: N_("Концерт клуба"), cls: "st-confirmed" },
  own: { text: N_("Добавлено вами"), cls: "st-personal" },
};

// The club's date (the schedule knows it), else the device's.
function todayIso() {
  if (state.data && state.data.today) return state.data.today;
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
}

const PHOTO_SIDE = 1600;

// A phone photo is several megabytes: shrink it to a JPEG of at most PHOTO_SIDE px before it is sent.
function shrinkPhoto(file) {
  return new Promise((resolve, reject) => {
    const url = URL.createObjectURL(file);
    const image = new Image();
    image.onload = () => {
      const scale = Math.min(1, PHOTO_SIDE / Math.max(image.naturalWidth, image.naturalHeight));
      const canvas = document.createElement("canvas");
      canvas.width = Math.round(image.naturalWidth * scale);
      canvas.height = Math.round(image.naturalHeight * scale);
      canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
      URL.revokeObjectURL(url);
      resolve(canvas.toDataURL("image/jpeg", 0.85));
    };
    image.onerror = () => { URL.revokeObjectURL(url); reject(new Error("not an image")); };
    image.src = url;
  });
}

function photoPicker(onFiles, label = tx("+ Фото")) {
  const picker = el("input", { type: "file", accept: "image/*", multiple: "" });
  picker.addEventListener("change", async () => {
    const files = [...picker.files];
    picker.value = "";
    if (!files.length) return;
    let photos;
    try {
      photos = await Promise.all(files.map(shrinkPhoto));
    } catch (_) {
      toast(tx("Этот файл не похож на фото"), true);
      return;
    }
    try {
      await onFiles(photos);
    } catch (failure) {
      toast(failureDetail(failure) || tx("Не получилось добавить фото"), true);
    }
  });
  return el("label", { className: "photo-add" }, [label, picker]);
}

function photoStrip(urls) {
  return urls.length ? el("div", { className: "photos" }, urls.map((src) => el("img", { src, alt: tx("Фото с выступления") }))) : null;
}

function historyCard(item) {
  const key = item.source;
  const add = photoPicker(async (photos) => {
    await api("/history/photos", { method: "POST", body: { key: item.key, photos } });
    toast(plural(photos.length, "фото добавлено", "фото добавлены", "фото добавлено"));
    render();
  });
  return el("article", { className: `card concert-card history-${key}` }, [
    el("time", { datetime: item.event_date, className: "meta", text: [fullDate(item.event_date), item.event_location].filter(Boolean).join(" · ") }),
    el("h3", { text: item.event_title }),
    el("p", { className: "meta", text: [item.band_name, item.song_title, item.instrument_role].filter(Boolean).join(" · ") }),
    photoStrip(item.photos),
    el("div", { className: "history-foot" }, [el("span", { className: `status ${HISTORY_SOURCE[key].cls}`, text: tx(HISTORY_SOURCE[key].text) }), add]),
  ]);
}

function historyText(items) {
  return items.map((item, index) => `${index + 1}. ${fullDate(item.event_date)} — ${item.event_title}${item.event_location ? `, ${item.event_location}` : ""}${item.instrument_role ? ` (${item.instrument_role})` : ""}`).join("\n");
}

function historySummary(items) {
  const club = items.filter((item) => item.source === "club").length;
  return el("section", { className: "card gpa-summary" }, [
    el("div", { className: "gpa-figure" }, [el("strong", { text: String(items.length) }), el("span", { text: tx(" {0} за учебный год", plural(items.length, "выступление", "выступления", "выступлений").replace(/^\d+ /, "")) })]),
    el("p", { className: "meta", text: tx("Концерты клуба ({0}) появляются здесь сами. Другие мероприятия, за которые дают соцGPA, добавьте вручную — список пригодится, когда будете подавать.", club) }),
    sheetActions(button(tx("Скопировать списком"), () => copyText(historyText(items), "webapp.bands.copied"), "btn secondary copy-history")),
  ]);
}

function openAddEventForm() {
  const title = input({ type: "text", maxlength: "120", placeholder: tx("Например, День студента") });
  const date = input({ type: "date", max: todayIso() });
  const place = input({ type: "text", maxlength: "120" });
  const role = input({ type: "text", maxlength: "80", placeholder: tx("вокал, гитара, ведущий…") });
  let photos = [];
  const thumbs = el("div", { className: "photos" });
  const picker = photoPicker((urls) => { photos = photos.concat(urls); thumbs.replaceChildren(...photos.map((src) => el("img", { src, alt: "" }))); }, tx("Выбрать фото"));
  const error = el("div", { className: "form-error" });
  const form = el("form", { className: "form" }, [
    el("h2", { text: tx("Добавить мероприятие") }),
    field(tx("Название"), title),
    field(tx("Дата"), date),
    field(tx("Место"), place),
    field(tx("Что вы делали"), role),
    el("div", { className: "photo-field" }, [el("span", {}, [tx("Фото")]), picker, thumbs]),
    error,
    sheetActions(el("button", { className: "btn", type: "submit", text: tx("Добавить в историю") }), closeButton(t("webapp.form.cancel"))),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!title.value.trim() || !date.value) { error.textContent = tx("Укажите название и дату."); return; }
    try {
      await api("/history", { method: "POST", body: { title: title.value.trim(), date: date.value, location: place.value.trim(), role: role.value.trim(), photos } });
    } catch (failure) {
      error.textContent = failureDetail(failure) || tx("Не получилось добавить.");
      return;
    }
    closeSheet();
    toast(tx("Добавлено в историю"));
    render();
  });
  openSheet([form]);
}

const NUMBER_STATUS = {
  submitted: [N_("Подан"), "st-open"], review: [N_("На отборе"), "st-pending"], passed: [N_("Прошёл"), "st-confirmed"],
  rework: [N_("Доработать"), "st-pending"], rejected: [N_("Не прошёл"), "st-own"],
};
const STAGE_STEPS = [
  ["applications", N_("Приём")], ["review", N_("Отбор")], ["published", N_("Список")], ["order", N_("Порядок")], ["done", N_("Концерт")],
];

function numberStatus(status) {
  const [text, cls] = NUMBER_STATUS[status] || NUMBER_STATUS.submitted;
  return el("span", { className: `status ${cls}`, text: tx(text) });
}

function stageStepper(concert) {
  const at = STAGE_STEPS.findIndex(([key]) => key === concert.stage);
  const dates = { applications: tx("до {0}", shortDate(concert.deadline)), review: tx("по видео"), published: tx("прошедших"), order: concert.dress ? tx("ген. {0}", concert.dress === concert.date ? concert.dress_from : shortDate(concert.dress)) : tx("время позже"), done: shortDate(concert.date) };
  return el("ol", { className: "stepper" }, STAGE_STEPS.map(([key, label], index) => el("li", { className: index < at ? "past" : index === at ? "now" : "" }, [
    el("span", { className: "dot", "aria-hidden": "true" }), el("strong", { text: tx(label) }), el("span", { text: dates[key] }),
  ])));
}

function concertRow(item, admin) {
  const stageText = { applications: tx("Приём номеров до {0}", shortDate(item.deadline)), review: tx("Идёт отбор"), published: tx("Список прошедших готов"), order: item.dress ? tx("Порядок генеральной {0}", shortDate(item.dress)) : tx("Порядок номеров готов"), done: tx("Прошёл") };
  return el("a", { className: "card concert-link", href: `#/concerts/c/${item.id}` }, [
    el("div", { className: "meta", text: `${fullDate(item.date)}, ${item.time} · ${item.location}` }),
    el("h3", { text: item.title }),
    el("div", { className: "concert-tags" }, [
      el("span", { className: `status ${item.accepts ? "st-open" : "st-personal"}`, text: stageText[item.stage] }),
      admin ? el("span", { className: "status st-personal", text: plural(item.numbers, "номер", "номера", "номеров") }) : null,
      ...item.my_numbers.map((n) => el("span", { className: `status ${NUMBER_STATUS[n.status][1]}`, text: `«${n.title}» · ${tx(NUMBER_STATUS[n.status][0]).toLowerCase()}` })),
    ]),
  ]);
}

const LIMIT_ROLES = [N_("вокал"), N_("гитара"), N_("бас"), N_("барабаны"), N_("клавишные")];
N_("другое"); // the server's category of an instrument outside LIMIT_ROLES, shown with tx()
N_("лидер"); N_("участник"); N_("админ клуба"); // the server's band.my_role, shown with tx()

function openCreateConcertForm() {
  const title = input({ type: "text", maxlength: "120", placeholder: tx("Например, Весенний концерт") });
  const date = input({ type: "date", min: todayIso() });
  const time = input({ type: "time", step: "1800" }, "18:00");
  const place = input({ type: "text", maxlength: "120" }, tx("Актовый зал"));
  const deadline = input({ type: "date", min: todayIso() });
  const dress = input({ type: "date", min: todayIso() });
  const dressFrom = input({ type: "time", step: "900" });
  const dressTo = input({ type: "time", step: "900" });
  const defaults = { "вокал": 2, "гитара": 2, "бас": 2, "барабаны": 0, "клавишные": 0 };
  const limitInputs = LIMIT_ROLES.map((role) => {
    const node = input({ type: "number", min: "0", max: "9", inputmode: "numeric", "aria-label": tx(role) }, defaults[role] ? String(defaults[role]) : "");
    node.placeholder = tx("без лимита");
    return { role, node };
  });
  const error = el("div", { className: "form-error" });
  const form = el("form", { className: "form" }, [
    el("h2", { text: tx("Новый концерт") }),
    field(tx("Название"), title),
    el("div", { className: "two" }, [field(tx("Дата"), date), field(tx("Начало"), time)]),
    field(tx("Место"), place),
    field(tx("Приём номеров до"), deadline),
    el("fieldset", { className: "limits-field" }, [el("legend", { text: tx("Генеральная — если уже известна") }), field(tx("День"), dress), el("div", { className: "two" }, [field(tx("С"), dressFrom), field(tx("До"), dressTo)])]),
    el("fieldset", { className: "limits-field" }, [
      el("legend", {}, [tx("Номеров на человека")]),
      ...limitInputs.map(({ role, node }) => el("label", { className: "limit-row" }, [el("span", { text: tx(role) }), node])),
    ]),
    error,
    sheetActions(el("button", { className: "btn", type: "submit", text: tx("Создать концерт") }), closeButton(t("webapp.form.cancel"))),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!title.value.trim() || !date.value || !deadline.value) { error.textContent = tx("Заполните название, дату концерта и срок приёма номеров."); return; }
    if (!(deadline.value < date.value) || (dress.value && !(deadline.value < dress.value && dress.value <= date.value))) { error.textContent = tx("Порядок дат: приём номеров → генеральная → концерт."); return; }
    if (dress.value && (!dressFrom.value || !dressTo.value || dressFrom.value >= dressTo.value)) { error.textContent = tx("Укажите время генеральной: с и до."); return; }
    const limits = Object.fromEntries(limitInputs.map(({ role, node }) => [role, Number(node.value) || 0]));
    let id;
    try {
      ({ id } = await api("/concerts", { method: "POST", body: { title: title.value.trim(), date: date.value, time: time.value, location: place.value.trim(), deadline: deadline.value, dress: dress.value || null, dress_from: dressFrom.value || null, dress_to: dressTo.value || null, limits } }));
    } catch (failure) {
      error.textContent = failureDetail(failure) || tx("Не получилось создать концерт.");
      return;
    }
    closeSheet();
    toast(tx("Концерт создан"));
    location.hash = `#/concerts/c/${id}`;
  });
  openSheet([form]);
}

function openApplyForm(concert) {
  const who = el("select", {}, [...concert.my_bands.map((band) => el("option", { value: String(band.id), text: band.name })), el("option", { value: "solo", text: tx("Сольно — только я") })]);
  const title = input({ type: "text", maxlength: "120", placeholder: tx("Песня или название номера") });
  const soloRole = el("select", {}, LIMIT_ROLES.map((role) => el("option", { value: role, text: tx(role) })));
  const soloField = field(tx("Что вы исполняете"), soloRole);
  const video = videoPicker();
  const people = el("div", { className: "people-checks" });
  const warning = el("div", { className: "name-warning" });
  const error = el("div", { className: "form-error" });
  const submit = el("button", { className: "btn", type: "submit", text: tx("Подать номер") });
  let checks = [];
  const used = (member) => concert.loads[`${member.id}|${member.category}`] || 0;
  const limitOf = (member) => concert.limits[member.category] || 0;
  function fillPeople() {
    const band = concert.my_bands.find((item) => String(item.id) === who.value);
    soloField.style.display = band ? "none" : "";
    const list = band ? band.members : [{ ...concert.me, role: soloRole.value, category: soloRole.value, is_me: true }];
    checks = list.map((member) => {
      const box = el("input", { type: "checkbox" });
      box.checked = true;
      box.disabled = !band;
      box.addEventListener("change", warn);
      const limit = limitOf(member);
      const load = el("span", { className: "meta", text: limit ? tx("{0} · {1} из {2}", member.role, used(member), limit) : member.role });
      return { box, member, row: el("label", { className: "check-row" }, [box, el("span", { text: member.name }), load]) };
    });
    people.replaceChildren(el("div", { className: "people-head", text: band ? tx("Состав номера") : tx("Выступаете вы") }), ...checks.map((c) => c.row));
    warn();
  }
  function warn() {
    const chosen = checks.filter(({ box }) => box.checked);
    const over = chosen.filter(({ member }) => limitOf(member) && used(member) >= limitOf(member));
    checks.forEach(({ member, row }) => row.classList.toggle("over", Boolean(limitOf(member) && used(member) >= limitOf(member))));
    const bad = chosen.filter(({ member }) => !isFullName(member.name)).map(({ member }) => member.name);
    const lines = [];
    if (over.length) lines.push(tx("Лимит: {0} (не больше {1}). Снимите отметку или замените человека.", over.map(({ member }) => tx("{0} уже в {1} номерах как {2}", member.name, used(member), tx(member.category))).join("; "), limitOf(over[0].member)));
    if (bad.length) lines.push(tx("Без имени и фамилии: {0}. В список для ДСВР их не внесут — попросите обновить профиль.", bad.join(", ")));
    warning.replaceChildren(...lines.map((text) => el("div", { text })));
    submit.disabled = over.length > 0;
  }
  who.addEventListener("change", fillPeople);
  soloRole.addEventListener("change", fillPeople);
  fillPeople();
  const form = el("form", { className: "form" }, [
    el("h2", { text: tx("Номер на «{0}»", concert.title) }),
    el("div", { className: "summary", text: tx("Приём до {0}, потом отбор по видео. Кто прошёл — увидите здесь и в Telegram.", shortDate(concert.deadline)) }),
    field(tx("Кто выступает"), who),
    soloField,
    field(tx("Номер"), title),
    video.node,
    people,
    warning,
    error,
    sheetActions(submit, closeButton(t("webapp.form.cancel"))),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const chosen = checks.filter(({ box }) => box.checked);
    if (!title.value.trim()) { error.textContent = tx("Напишите, что будете исполнять."); return; }
    if (!video.value()) { error.textContent = tx("Добавьте видео — по нему проходит отбор."); return; }
    if (!chosen.length) { error.textContent = tx("Отметьте хотя бы одного участника."); return; }
    try {
      const solo = who.value === "solo";
      await api(`/concerts/${concert.id}/applications`, { method: "POST", body: { band_id: solo ? null : Number(who.value), title: title.value.trim(),
        video: video.value(), member_ids: chosen.map(({ member }) => member.id), role: solo ? soloRole.value : null } });
    } catch (failure) {
      error.textContent = failureDetail(failure) || tx("Не получилось подать номер.");
      return;
    }
    closeSheet();
    toast(tx("Номер подан"));
    render();
  });
  openSheet([form]);
}

function openNumberSheet(application) {
  openSheet([
    el("h2", { text: `«${application.title}»` }),
    el("div", { className: "summary", text: tx("{0} · подал(а) {1}", application.band_name, application.by) }),
    el("div", { className: "number-head" }, [numberStatus(application.status), application.video ? videoLink(application) : null]),
    application.comment ? el("div", { className: "review-comment", text: application.comment }) : null,
    ...application.people.map((p) => el("div", { className: "member static" }, [
      el("div", {}, [el("div", { className: "member-name" }, [personLink({ telegram_id: p.telegram_id, name: p.name, telegram_username: p.telegram_username })]), el("div", { className: "meta", text: `${p.role} · ${p.study_group}` })]),
      p.full_name ? null : el("span", { className: "status st-pending", text: tx("нет полного имени") }),
    ])),
    sheetActions(closeButton()),
  ]);
}

function openResubmitForm(concert, application) {
  const video = videoPicker();
  const error = el("div", { className: "form-error" });
  const form = el("form", { className: "form" }, [
    el("h2", {}, [tx("Новое видео: «{0}»", application.title)]),
    el("div", { className: "review-comment", text: application.comment }),
    video.node,
    el("div", { className: "summary", text: tx("Номер вернётся на отбор, решение придёт сообщением.") }),
    error,
    sheetActions(el("button", { className: "btn", type: "submit", text: tx("Отправить на отбор") }), closeButton(t("webapp.form.cancel"))),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!video.value()) { error.textContent = tx("Добавьте новое видео."); return; }
    try {
      await api(`/concerts/${concert.id}/resubmit`, { method: "POST", body: { id: application.id, video: video.value() } });
    } catch (failure) {
      error.textContent = failureDetail(failure) || tx("Не получилось отправить.");
      return;
    }
    closeSheet();
    toast(tx("Номер снова на отборе"));
    render();
  });
  openSheet([form]);
}

function videoPicker() {
  const link = input({ type: "url", placeholder: tx("Ссылка: YouTube, Google Диск, Яндекс Диск") });
  return { node: field(tx("Видео номера"), link), value: () => link.value.trim() };
}

function videoUrl(value) {
  return /^https?:\/\//i.test(value) ? value : `https://${value}`;
}

function videoLink(application) {
  const url = videoUrl(application.video);
  const link = el("a", { className: "video-link", href: url, target: "_blank", rel: "noopener", text: tx("▶ Видео") });
  link.addEventListener("click", (event) => {
    if (!tg || !tg.openLink) return;
    event.preventDefault();
    tg.openLink(url);
  });
  return link;
}

function openDsvrSheet(concert) {
  const source = concert.program.length ? concert.program : concert.applications;
  const rows = new Map();
  for (const application of source) {
    for (const p of application.people) {
      const row = rows.get(p.id) || { ...p, numbers: [], roles: [] };
      row.numbers.push(application.title);
      if (p.role && !row.roles.includes(p.role)) row.roles.push(p.role);
      rows.set(p.id, row);
    }
  }
  const list = [...rows.values()].sort((a, b) => a.name.localeCompare(b.name, "ru"));
  const bad = list.filter((p) => !p.full_name);
  const table = el("table", { className: "dsvr" }, [
    el("thead", {}, [el("tr", {}, ["№", tx("ФИО"), tx("Группа"), tx("Инструмент")].map((text) => el("th", { text })))]),
    el("tbody", {}, list.map((p, index) => el("tr", { className: p.full_name ? "" : "bad" }, [
      el("td", { text: String(index + 1) }), el("td", { text: p.full_name ? p.name : tx("{0} — нет ФИО", p.name) }), el("td", { text: p.study_group }), el("td", { text: p.roles.join(", ") }),
    ]))),
  ]);
  const tsv = ["№\tФИО\tГруппа\tИнструмент", ...list.map((p, index) => `${index + 1}\t${p.name}\t${p.study_group}\t${p.roles.join(", ")}`)].join("\n");
  openSheet([
    el("h2", {}, [tx("Список для ДСВР")]),
    el("div", { className: "summary", text: `${concert.title}, ${fullDate(concert.date)} · ${plural(list.length, "человек", "человека", "человек")} · ${plural(source.length, "номер", "номера", "номеров")}${concert.program.length ? tx(" (прошедшие отбор)") : tx(" (все поданные, отбор ещё не прошёл)")}` }),
    bad.length ? el("div", { className: "name-warning", text: tx("{0} без имени и фамилии — список с ними не примут.", bad.length) }) : null,
    el("div", { className: "scroll-x" }, [table]),
    sheetActions(
      button(tx("Скопировать для таблицы"), () => copyText(tsv, "webapp.bands.copied")),
      bad.length ? button(tx("Попросить указать ФИО · {0}", bad.length), async () => {
        try {
          const { told } = await api(`/concerts/${concert.id}/ask-names`, { method: "POST" });
          toast(told ? tx("Бот попросил {0} указать имя и фамилию", plural(told, "человека", "человек", "человек")) : tx("Все уже указали имя и фамилию"));
        } catch (failure) {
          toast(failureDetail(failure) || tx("Не получилось"), true);
        }
      }, "btn secondary") : null,
      closeButton(),
    ),
  ]);
}

async function concertStep(concert, step, body = {}) {
  try {
    await api(`/concerts/${concert.id}/${step}`, { method: "POST", body });
  } catch (failure) {
    toast(failureDetail(failure) || tx("Не получилось"), true);
    return false;
  }
  await render();
  return true;
}

function reviewRow(concert, application) {
  const comment = input({ type: "text", maxlength: "200", placeholder: tx("Комментарий участникам") }, application.comment);
  comment.hidden = !["rework", "rejected"].includes(application.status);
  const choices = [["passed", tx("Прошёл")], ["rework", tx("Доработать")], ["rejected", tx("Не прошёл")]].map(([status, label]) => {
    const chip = button(label, () => concertStep(concert, "decision", { id: application.id, status, comment: comment.value.trim() }), `chip${application.status === status ? " on" : ""}`);
    chip.setAttribute("aria-pressed", String(application.status === status));
    return chip;
  });
  comment.addEventListener("change", () => concertStep(concert, "decision", { id: application.id, status: application.status, comment: comment.value.trim() }));
  return el("div", { className: "review-row" }, [
    el("div", { className: "review-top" }, [
      el("div", {}, [el("strong", { text: `«${application.title}»` }), el("div", { className: "meta", text: tx("{0} · {1} чел.", application.band_name, application.people.length) })]),
      videoLink(application),
    ]),
    el("div", { className: "chips" }, choices),
    el("div", { className: "form" }, [comment]),
  ]);
}

function orderEditor(concert) {
  const ids = concert.program.map((a) => a.id);
  const move = (index, delta) => {
    const next = [...ids];
    [next[index], next[index + delta]] = [next[index + delta], next[index]];
    concertStep(concert, "order", { ids: next });
  };
  return concert.program.map((application, index) => el("div", { className: "order-row" }, [
    el("span", { className: "order-n", text: String(index + 1) }),
    el("div", {}, [el("strong", { text: `«${application.title}»` }), el("div", { className: "meta", text: application.band_name })]),
    el("div", { className: "order-move" }, [
      Object.assign(button("↑", () => move(index, -1), "chip"), { disabled: index === 0, ariaLabel: tx("Выше") }),
      Object.assign(button("↓", () => move(index, 1), "chip"), { disabled: index === ids.length - 1, ariaLabel: tx("Ниже") }),
    ]),
  ]));
}

function programList(concert) {
  return concert.program.map((application, index) => el("div", { className: `order-row${application.mine ? " mine" : ""}` }, [
    el("span", { className: "order-n", text: String(index + 1) }),
    el("div", {}, [el("strong", { text: `«${application.title}»` }), el("div", { className: "meta", text: application.band_name })]),
  ]));
}

function adminStagePanel(concert) {
  const pending = concert.applications.filter((a) => ["review", "submitted"].includes(a.status)).length;
  if (concert.stage === "applications") {
    return el("section", { className: "card stage-panel" }, [
      el("h2", { text: tx("Поданные номера · {0}", concert.applications.length) }),
      ...concert.applications.map((a) => numberLine(a)),
      sheetActions(button(tx("Закрыть приём и начать отбор"), () => concertStep(concert, "stage", { stage: "review" }), "btn secondary")),
    ]);
  }
  if (concert.stage === "review") {
    const publish = button(pending ? tx("Осталось решить: {0}", pending) : tx("Опубликовать список прошедших"), () => concertStep(concert, "publish"), "btn publish-btn");
    publish.disabled = pending > 0;
    return el("section", { className: "card stage-panel" }, [
      el("h2", {}, [tx("Отбор по видео · {0} из {1}", concert.applications.length - pending, concert.applications.length)]),
      ...concert.applications.map((a) => reviewRow(concert, a)),
      el("div", { className: "summary sheet-note", text: tx("После публикации каждому придёт сообщение: прошёл номер или нет, с комментарием.") }),
      sheetActions(publish),
    ]);
  }
  if (concert.stage === "published") {
    return el("section", { className: "card stage-panel" }, [
      el("h2", {}, [tx("Порядок номеров")]),
      ...orderEditor(concert),
      el("div", { className: "summary sheet-note", text: tx("Порядок можно опубликовать заранее и поправить на генеральной — участники получат обновление. В день генеральной у всех сверху расписания будет плашка с порядком.") }),
      sheetActions(button(tx("Опубликовать порядок"), () => concertStep(concert, "order-publish"), "btn order-publish")),
    ]);
  }
  if (concert.stage === "order") {
    return el("section", { className: "card stage-panel" }, [
      el("h2", { text: tx("Порядок · {0}", concert.program.length) }),
      ...orderEditor(concert),
      el("div", { className: "summary sheet-note", text: tx("Порядок опубликован. Поменяли — нажмите «Сообщить об изменениях», придёт тем, чьё место сдвинулось.") }),
      sheetActions(button(tx("Сообщить об изменениях"), () => concertStep(concert, "order-publish"), "btn secondary order-publish")),
    ]);
  }
  return el("section", { className: "card stage-panel" }, [el("h2", { text: tx("Программа · {0}", concert.program.length) }), ...programList(concert)]);
}

function numberLine(application) {
  const row = el("button", { type: "button", className: "list-row" }, [
    el("span", { className: "when" }, [el("strong", { text: `«${application.title}»` }), el("span", { text: application.band_name })]),
    numberStatus(application.status),
    el("span", { className: "chev", "aria-hidden": "true", text: "›" }),
  ]);
  row.addEventListener("click", () => openNumberSheet(application));
  return row;
}

function concertDetail(concert, admin) {
  const actions = [];
  if (concert.accepts && concert.my_bands) actions.push(button(tx("Подать номер"), () => openApplyForm(concert), "btn apply-btn"));
  if (admin) actions.push(button(tx("Список для ДСВР"), () => openDsvrSheet(concert), `btn ${actions.length ? "secondary " : ""}dsvr-btn`));
  const mine = concert.applications;
  const myPlace = concert.order_published ? concert.program.findIndex((a) => a.mine) : -1;
  const sections = [
    el("a", { className: "back-link", href: "#/concerts", text: tx("‹ Концерты") }),
    el("section", { className: "card concert-hero" }, [
      el("div", { className: "meta", text: `${fullDate(concert.date)}, ${concert.time} · ${concert.location}` }),
      el("h2", { className: "band-title", text: concert.title }),
      stageStepper(concert),
      dressLine(concert, admin),
      actions.length ? sheetActions(...actions) : null,
    ]),
  ];
  if (admin) sections.push(adminStagePanel(concert));
  else {
    if (myPlace >= 0) {
      const item = concert.program[myPlace];
      sections.push(el("section", { className: "card my-place" }, [
        el("div", { className: "meta", text: concert.dress ? tx("Генеральная — {0}", dressText(concert)) : tx("Порядок на генеральной") }),
        el("div", { className: "place-n", text: tx("{0}-й номер", myPlace + 1) }),
        el("div", { text: `«${item.title}»${myPlace ? tx(", после «{0}»", concert.program[myPlace - 1].title) : tx(", открываете концерт")}` }),
      ]));
    }
    sections.push(el("section", { className: "card" }, [
      el("h2", { text: tx("Ваши номера") }),
      ...(mine.length ? mine.map((a) => el("div", {}, [numberLine(a), a.comment ? el("div", { className: "review-comment", text: a.comment }) : null,
        a.status === "rework" && concert.stage === "review" ? button(tx("Отправить новое видео"), () => openResubmitForm(concert, a), "btn secondary resubmit-btn") : null]))
        : [el("div", { className: "empty-line", text: concert.accepts ? tx("Пока нет — подайте номер кнопкой выше.") : tx("Вы не участвуете в этом концерте.") })]),
    ]));
    if (concert.program.length) {
      sections.push(el("section", { className: "card" }, [
        el("h2", { text: concert.order_published ? tx("Порядок на генеральной") : tx("Прошли отбор · {0}", concert.program.length) }),
        ...programList(concert),
      ]));
    }
  }
  return sections;
}

async function renderConcerts(screen, token) {
  document.getElementById("meta").textContent = "";
  if (!canBook()) {
    screen.replaceChildren(lockedNotice());
    return;
  }
  const admin = canAnywhere("events.manage");
  const parts = location.hash.split("/");
  if (parts[2] === "c") {
    const concert = await api(`/concerts/${parts[3]}`);
    if (token !== state.renderToken) return;
    screen.replaceChildren(...concertDetail(concert, admin));
    return;
  }
  const tabs = ["upcoming", "applications", "history"];
  const labels = { upcoming: tx("Ближайшие"), applications: tx("Мои номера"), history: tx("История") };
  const active = tabs.includes(parts[2]) ? parts[2] : "upcoming";
  const data = await api("/concerts");
  if (token !== state.renderToken) return;
  const subnav = el("nav", { className: "concert-nav", "aria-label": tx("Разделы концертов") }, tabs.map((tab) => {
    const link = el("a", { href: `#/concerts/${tab}`, text: labels[tab] });
    if (tab === active) link.setAttribute("aria-current", "page");
    return link;
  }));
  let body = [];
  if (active === "upcoming") {
    body = [
      admin ? el("div", { className: "actions toolbar" }, [button(tx("Создать концерт"), openCreateConcertForm, "btn create-concert")]) : null,
      ...data.upcoming.map((item) => concertRow(item, admin)),
    ];
  } else if (active === "applications") {
    body = data.applications.length ? data.applications.map((item) => el("a", { className: "card concert-link", href: `#/concerts/c/${item.concert_id}` }, [
      el("div", { className: "meta", text: `${fullDate(item.concert_date)} · ${item.concert_title}` }),
      el("h3", { text: `«${item.title}»` }),
      el("div", { className: "meta", text: tx("{0} · {1} чел. · подал(а) {2}", item.band_name, item.people.length, item.by) }),
      numberStatus(item.status),
      item.comment ? el("div", { className: "review-comment", text: item.comment }) : null,
    ])) : [notice(tx("Вы пока не участвуете ни в одном номере. Подать номер можно в карточке концерта."))];
  } else if (active === "history") {
    body = [
      el("div", { className: "actions toolbar" }, [button(tx("Добавить мероприятие"), openAddEventForm, "btn add-event")]),
      ...(data.history.length ? [historySummary(data.history), ...data.history.map(historyCard)] : [notice(t("webapp.concerts.history_empty"))]),
    ];
  }
  screen.replaceChildren(el("h2", { className: "screen-heading", text: tx("Концерты клуба") }), subnav, ...body.filter(Boolean));
}

/* ---------- profile: name and study group ---------- */

function profileNameCard(me) {
  if (!me.registered || isFullName(`${me.first_name || ""} ${me.last_name || ""}`.trim())) return null;
  return el("section", { className: "card profile-warn" }, [
    el("h2", { text: tx("Укажите имя и фамилию") }),
    el("p", { text: tx("Сейчас в профиле не полное имя. В списки выступающих для ДСВР вносят только с именем и фамилией.") }),
    button(tx("Исправить"), () => openProfileForm(me)),
  ]);
}

function openProfileForm(me) {
  const first = input({ type: "text", maxlength: "40", autocomplete: "given-name" }, me.first_name || "");
  const last = input({ type: "text", maxlength: "40", autocomplete: "family-name" }, me.last_name || "");
  const group = input({ type: "text", maxlength: "12" }, me.study_group || "");
  const error = el("div", { className: "form-error" });
  const save = el("button", { className: "btn", type: "submit", text: tx("Сохранить") });
  const form = el("form", { className: "form" }, [
    el("h2", {}, [tx("Имя и группа")]),
    field(tx("Имя"), first), field(tx("Фамилия"), last), field(tx("Учебная группа"), group),
    error,
    sheetActions(save, closeButton(t("webapp.form.cancel"))),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    error.textContent = "";
    const cap = (value) => value.trim().replace(/\s+/g, " ").replace(/^./, (c) => c.toUpperCase());
    const values = [first.value, last.value].map(cap);
    if (values.some((value) => value.length < 2)) { error.textContent = tx("Напишите и имя, и фамилию."); return; }
    if (values.some(looksLikeGroup)) { error.textContent = tx("Похоже на учебную группу — её укажите в поле ниже."); return; }
    if (!values.every(isNamePart)) { error.textContent = tx("В имени и фамилии — только буквы."); return; }
    if (!group.value.trim()) { error.textContent = tx("Укажите учебную группу."); return; }
    save.disabled = true;
    try {
      await api("/me", { method: "PUT", body: { first_name: values[0], last_name: values[1], study_group: group.value.trim().toUpperCase() } });
    } catch (failure) {
      save.disabled = false; // it used to fail silently: an expired session (the app open for over an hour) looked like "nothing happens"
      error.textContent = failure.status === 401 ? t("webapp.error.session") : [tx("Не удалось сохранить"), failureDetail(failure)].filter(Boolean).join(": ");
      haptic("error");
      return;
    }
    state.me = await loadMe();
    closeSheet();
    toast(tx("Профиль обновлён"));
    render();
  });
  openSheet([form]);
}

/* ---------- first visit: real name, then a band ---------- */

// A first or last name: letters, with single spaces, hyphens or apostrophes inside ("Анна Мария", "Ким-Ли", "O’Neil").
function isNamePart(value) {
  return /^[\p{L}'’-]+( [\p{L}'’-]+)*$/u.test(value);
}

function looksLikeGroup(value) {
  return /\d/.test(value) || /^[A-ZА-ЯЁ]{2,4}-?$/.test(value.trim());
}

function renderOnboarding(screen) {
  document.getElementById("meta").textContent = "";
  const ob = state.onboard || (state.onboard = { step: 1, first: "", last: "", group: "", path: "", code: "", band: "", role: "" });
  const progress = el("div", { className: "steps", "aria-label": tx("Шаг {0} из 2", Math.min(ob.step, 2)) }, [1, 2].map((n) => el("span", { className: n <= ob.step ? "on" : "" })));
  if (ob.step === 1) {
    const first = input({ type: "text", maxlength: "40", autocomplete: "given-name", id: "ob-first" }, ob.first);
    const last = input({ type: "text", maxlength: "40", autocomplete: "family-name", id: "ob-last" }, ob.last);
    const group = input({ type: "text", maxlength: "12", placeholder: tx("Например, SE-2203"), id: "ob-group" }, ob.group);
    const error = el("div", { className: "form-error" });
    const form = el("form", { className: "form onboarding" }, [
      languageSwitch(),
      progress,
      ob.invite ? el("div", { className: "invite-banner" }, [
        el("span", { text: tx("{0} приглашает вас в коллектив", ob.invite.from) }), el("strong", { text: `«${ob.invite.band}»` }),
        el("span", { text: tx("Сначала представьтесь — потом вступите в один шаг.") }),
      ]) : null,
      el("h2", { className: "ob-title", text: tx("Как вас зовут?") }),
      el("p", { className: "ob-lead", text: tx("Имя и фамилия как в документах. По ним клуб подаёт списки выступающих в ДСВР — с ником или группой вместо имени вас не внесут.") }),
      field(tx("Имя"), first), field(tx("Фамилия"), last), field(tx("Учебная группа"), group),
      error,
      el("div", { className: "actions" }, [el("button", { className: "btn wide", type: "submit", text: tx("Дальше") })]),
    ]);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const cap = (value) => value.trim().replace(/\s+/g, " ").replace(/^./, (c) => c.toUpperCase());
      const values = [first.value, last.value].map(cap);
      if (values.some((value) => value.length < 2)) { error.textContent = tx("Напишите и имя, и фамилию."); return; }
      if (values.some(looksLikeGroup)) { error.textContent = tx("Похоже на учебную группу. Её укажите в поле «Учебная группа», а здесь — имя и фамилию."); return; }
      if (!values.every(isNamePart)) { error.textContent = tx("В имени и фамилии — только буквы."); return; }
      if (!group.value.trim()) { error.textContent = tx("Укажите учебную группу."); return; }
      Object.assign(ob, { first: values[0], last: values[1], group: group.value.trim().toUpperCase(), step: 2 });
      render();
    });
    screen.replaceChildren(form);
    return;
  }
  if (ob.step === 2) {
    const error = el("div", { className: "form-error" });
    const role = input({ type: "text", maxlength: "60", placeholder: tx("вокал, гитара, танец…"), id: "ob-role" }, ob.role);
    const back = button(tx("Назад"), () => { ob.step = 1; render(); }, "btn secondary");
    async function finish(body) {
      try {
        const result = await api("/register", { method: "POST", body: { first_name: ob.first, last_name: ob.last, study_group: ob.group, instrument_role: role.value.trim(), language: appLanguage(), ...body } });
        ob.step = 3;
        ob.joined = result.joined;
        ob.created = Boolean(body.band_name);
        state.me = await loadMe();
        render();
      } catch (failure) {
        error.textContent = failureDetail(failure) || tx("Не получилось. Попробуйте ещё раз.");
      }
    }
    if (ob.invite) {
      const other = button(tx("Не сейчас — выбрать другое"), () => { ob.invite = null; render(); }, "link-btn");
      const form = el("form", { className: "form onboarding" }, [
        progress,
        el("h2", { className: "ob-title", text: tx("Вступить в «{0}»?", ob.invite.band) }),
        el("p", { className: "ob-lead", text: tx("{0}. Брони коллектива будут видны всем участникам, и записать репетицию может любой из вас. В составе появитесь, когда админ одобрит заявку.", inviteMembers(ob.invite)) }),
        field(tx("Ваша роль в коллективе"), role),
        error,
        el("div", { className: "actions" }, [el("button", { className: "btn", type: "submit", text: tx("Вступить") }), back]),
        other,
      ]);
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        ob.role = role.value;
        finish({ band_code: ob.invite.code });
      });
      screen.replaceChildren(form);
      return;
    }
    const options = [
      ["create", tx("Создать свой коллектив"), tx("остальных позовёте ссылкой")],
      ["solo", tx("Пока репетирую один"), tx("коллектив можно создать или найти позже")],
      ["code", tx("Присоединиться к коллективу"), tx("по ссылке или коду от лидера")],
    ];
    const extra = el("div", { className: "ob-extra" });
    const code = input({ type: "text", maxlength: "12", placeholder: tx("Например, FDF02C31") }, ob.code);
    const bandName = input({ type: "text", maxlength: "60" }, ob.band);
    const cards = options.map(([value, label, sub]) => {
      const radio = el("input", { type: "radio", name: "ob-path", value });
      radio.checked = ob.path === value;
      radio.addEventListener("change", () => { ob.path = value; showExtra(); });
      return el("label", { className: "owner-opt ob-option" }, [radio, el("span", { className: "owner-name", text: label }), el("span", { className: "owner-extra", text: sub })]);
    });
    function showExtra() {
      extra.replaceChildren(...(ob.path === "code" ? [field(tx("Код от лидера коллектива"), code), el("p", { className: "ob-lead", text: tx("Если лидер прислал ссылку — просто откройте её, код подставится сам.") }), field(tx("Ваша роль"), role)]
        : ob.path === "create" ? [field(tx("Название коллектива"), bandName), field(tx("Ваша роль"), role)] : []));
    }
    showExtra();
    const form = el("form", { className: "form onboarding" }, [
      progress,
      el("h2", { className: "ob-title", text: tx("{0}, с кем репетируете?", ob.first) }),
      el("p", { className: "ob-lead", text: tx("Играете вместе — бронируйте от коллектива: время видно всем участникам, и записать может любой из вас.") }),
      el("div", { className: "owner-list" }, cards),
      extra,
      error,
      el("div", { className: "actions" }, [el("button", { className: "btn", type: "submit", text: tx("Готово") }), back]),
    ]);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      Object.assign(ob, { code: code.value, band: bandName.value, role: role.value });
      if (!ob.path) { error.textContent = tx("Выберите один из вариантов."); return; }
      if (ob.path === "code" && !code.value.trim()) { error.textContent = tx("Введите код от лидера коллектива."); return; }
      if (ob.path === "create" && !bandName.value.trim()) { error.textContent = tx("Придумайте название коллектива."); return; }
      finish({ band_code: ob.path === "code" ? code.value : null, band_name: ob.path === "create" ? bandName.value.trim() : null });
    });
    screen.replaceChildren(form);
    return;
  }
}

function renderWelcome(screen) {
  const ob = state.onboard;
  const go = button(tx("Открыть расписание"), () => { state.onboard = null; render(); });
  if (state.me.status === "approved") { // already approved, only the profile was missing: nothing to wait for
    screen.replaceChildren(el("section", { className: "card welcome" }, [
      el("h2", { className: "ob-title", text: tx("Готово, {0}", state.me.first_name) }),
      el("p", { className: "ob-lead", text: ob && ob.created ? tx("Коллектив «{0}» создан — пригласите остальных.", ob.joined)
        : ob && ob.joined ? tx("Вы в коллективе «{0}».", ob.joined) : tx("Профиль заполнен, можно записываться на репетиции.") }),
      sheetActions(go),
    ]));
    return;
  }
  screen.replaceChildren(el("section", { className: "card welcome" }, [
    el("h2", { className: "ob-title", text: tx("Заявка отправлена, {0}", state.me.first_name) }),
    el("p", { className: "ob-lead pending-lead", text: tx("Админ клуба проверит имя и группу — обычно в течение дня. Когда одобрят, придёт сообщение в Telegram и откроется бронирование. Пока можно осмотреться.") }),
    el("p", { className: "ob-lead", text: ob && ob.created ? tx("Коллектив «{0}» появится, когда одобрят заявку, — тогда и пригласите остальных.", ob.joined)
      : ob && ob.joined ? tx("В «{0}» вас добавят, когда одобрят заявку, — участникам придёт сообщение.", ob.joined) : tx("Коллектив можно создать или найти во вкладке «Коллективы» после одобрения.") }),
    sheetActions(go),
  ]));
}

/* ---------- round 4: icons, roles, people links, journal, dress date ---------- */

const NAV_SVG = {
  schedule: '<rect x="3.5" y="5" width="17" height="15.5" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/><path d="M7.5 14h2M11 14h2M14.5 14h2M7.5 17h2M11 17h2"/>',
  concerts: '<path d="M2.5 4h19M2.5 20.5h19"/><path d="M4 4h6.5c-.2 4.2-1.5 7.4-4 9.3 1.3 2 2 4.4 2.2 7.2H4z"/><path d="M20 4h-6.5c.2 4.2 1.5 7.4 4 9.3-1.3 2-2 4.4-2.2 7.2H20z"/>',
  bands: '<circle cx="9" cy="8" r="3.2"/><path d="M3 19.5c.6-3.3 3-5.2 6-5.2s5.4 1.9 6 5.2"/><path d="M15.5 5.2a3 3 0 0 1 0 5.6M17.5 14.6c1.8.7 3 2.4 3.5 4.9"/>',
  me: '<circle cx="12" cy="8.5" r="3.7"/><path d="M4.5 20c1-3.8 4-5.8 7.5-5.8s6.5 2 7.5 5.8"/>',
  admin: '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
  mine: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
};

function navIcon(name) {
  const span = el("span", { className: "nav-icon", "aria-hidden": "true" });
  span.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">${NAV_SVG[name] || ""}</svg>`;
  return span;
}

/* Role badge: tap (or hover on a computer) shows what the role allows. */
function rolePermissions(role) {
  if (role.is_system) return [tx("Все права в клубе")];
  return (role.permissions || []).map(permissionLabel);
}

function closeRolePop() {
  document.querySelectorAll(".role-info").forEach((node) => node.remove());
  document.querySelectorAll(".role-badge[aria-expanded=true]").forEach((node) => node.setAttribute("aria-expanded", "false"));
}

function roleBadge(role) {
  const perms = rolePermissions(role);
  const node = el("button", { type: "button", className: "badge role-badge", title: perms.join("\n") }, [roleLabel(role), el("span", { className: "role-i", "aria-hidden": "true", text: "i" })]);
  node.setAttribute("aria-expanded", "false");
  node.addEventListener("click", (event) => {
    event.stopPropagation();
    const host = node.closest(".member, .row, .card");
    const next = host.nextElementSibling;
    const already = next && next.classList.contains("role-info") && next.dataset.for === roleLabel(role);
    closeRolePop();
    if (already) return;
    const info = el("div", { className: "role-info" }, [
      el("div", { className: "role-info-head" }, [el("strong", { text: roleLabel(role) }), el("span", { text: role.group ? tx("только в группе «{0}»", role.group.title) : tx("во всём клубе") })]),
      el("ul", {}, perms.map((text) => el("li", { text }))),
    ]);
    info.dataset.for = roleLabel(role);
    info.addEventListener("click", (e) => e.stopPropagation());
    host.after(info);
    node.setAttribute("aria-expanded", "true");
  });
  return node;
}

function rolesRow(roles) {
  if (!roles.length) return null;
  return el("div", { className: "row roles-row" }, [el("span", { text: t("webapp.profile.roles") }), el("span", { className: "badges" }, roles.map(roleBadge))]);
}

function bandsRow(person) {
  if (!person.bands || !person.bands.length) return null;
  return el("div", { className: "row" }, [el("span", { text: tx("Коллективы") }),
    el("span", { text: person.bands.map((b) => `${b.name} (${b.role}${b.lead ? tx(", лидер") : ""})`).join(", ") })]);
}

/* A name or @tag that opens the person's card. */
function personLink(person, text) {
  const node = el("button", { type: "button", className: "person-link", text: text || person.name || personName(person) });
  node.addEventListener("click", (event) => { event.stopPropagation(); openPersonById(person.telegram_id); });
  if (person.telegram_username) node.title = `@${person.telegram_username}`;
  return node;
}

async function openPersonById(tid) {
  try {
    const record = await api(`/people/${tid}`);
    if (record) (canAdmin() ? openPersonSheet : openPublicPerson)(record);
  } catch (failure) {
    toast(loadFailureText(failure), true);
  }
}

/* Role assignment: pick a person from the list, search on top. */
async function openAssignForm(data, role) {
  const { users } = await api("/admin/users?status=approved");
  const search = el("input", { type: "search", className: "assign-search", placeholder: tx("Имя, @тег или учебная группа"), autocomplete: "off" });
  const scope = el("select", { id: "role-scope" }, [
    el("option", { value: "", text: t("webapp.admin.roles.scope_club") }),
    ...(role.is_system ? [] : data.groups.map((group) => el("option", { value: String(group.id), text: group.title }))),
  ]);
  const submit = el("button", { className: "btn", type: "submit", text: tx("Выберите человека") });
  submit.disabled = true;
  const error = el("div", { className: "form-error" });
  let chosen = null;
  const has = (u) => u.roles.some((r) => r.id === role.id && (r.group ? String(r.group.id) : "") === scope.value);
  const rows = users.map((u) => {
    const radio = el("input", { type: "radio", name: "assign-who", value: String(u.telegram_id) });
    const note = el("span", { className: "owner-extra" });
    const row = el("label", { className: "owner-opt assign-opt" }, [radio, el("span", { className: "owner-name", text: personName(u) }), note]);
    radio.addEventListener("change", () => { chosen = u; refresh(); });
    return { u, radio, note, row, text: `${personName(u)} ${u.telegram_username || ""} ${u.study_group}`.toLowerCase() };
  });
  function refresh() {
    const q = search.value.trim().toLowerCase().replace(/^@/, "");
    let shown = 0;
    for (const entry of rows) {
      const already = has(entry.u);
      entry.row.hidden = Boolean(q) && !entry.text.includes(q);
      if (!entry.row.hidden) shown += 1;
      entry.radio.disabled = already;
      entry.row.classList.toggle("blocked", already);
      entry.note.textContent = [entry.u.telegram_username ? `@${entry.u.telegram_username}` : tx("без тега"), entry.u.study_group, already ? tx("уже есть") : ""].filter(Boolean).join(" · ");
      if (already && chosen === entry.u) chosen = null;
      entry.radio.checked = chosen === entry.u;
    }
    empty.hidden = shown > 0;
    submit.disabled = !chosen;
    const where = scope.value ? `: ${scope.selectedOptions[0].text}` : "";
    submit.textContent = chosen ? tx("Выдать «{0}{1}» — {2}", role.name, where, personName(chosen)) : tx("Выберите человека");
  }
  const empty = el("div", { className: "empty-line", text: tx("Никого не нашлось. Человек должен сначала открыть приложение и зарегистрироваться.") });
  search.addEventListener("input", refresh);
  scope.addEventListener("change", refresh);
  const form = el("form", { className: "form" }, [
    el("h2", {}, [`${t("webapp.admin.roles.assign")}: ${role.name}`]),
    search,
    el("div", { className: "owner-list long assign-list" }, [...rows.map((entry) => entry.row), empty]),
    el("label", {}, [t("webapp.admin.roles.scope"), scope]),
    error,
    sheetActions(submit, closeButton(t("webapp.form.cancel"))),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!chosen) return;
    try {
      await api("/admin/role-assignments", { method: "POST", body: { target: String(chosen.telegram_id), role_id: role.id, group_id: scope.value ? Number(scope.value) : null } });
    } catch (failure) {
      error.textContent = failureDetail(failure) || tx("Не получилось выдать роль.");
      return;
    }
    closeSheet();
    toast(t("webapp.admin.roles.added"));
    render();
  });
  refresh();
  openSheet([form]);
  setTimeout(() => search.focus(), 50);
}

/* Journal: every change in the club, filtered by kind of event, person or text. */
const JOURNAL_TYPES = [["", N_("Все")], ["booking", N_("Брони")], ["member", N_("Состав")], ["band", N_("Коллективы")], ["role", N_("Роли")], ["user", N_("Заявки")], ["concert", N_("Концерты")], ["settings", N_("Настройки")]];
const JOURNAL_LABEL = Object.fromEntries(JOURNAL_TYPES);

function journalState() {
  return state.journal || (state.journal = { type: "", q: "", person: null });
}

function openJournalFor(person) {
  closeSheet();
  state.journal = { type: "", q: "", person: { telegram_id: person.telegram_id, name: personName(person) } };
  state.adminTab = "history";
  state.historyMode = "journal";
  if (location.hash === "#/admin") render();
  else location.hash = "#/admin";
}

function journalDay(iso, today) {
  const day = iso.slice(0, 10);
  const yesterday = new Date(`${today}T12:00:00`);
  yesterday.setDate(yesterday.getDate() - 1);
  if (day === today) return tx("Сегодня");
  if (day === yesterday.toISOString().slice(0, 10)) return tx("Вчера");
  return fullDate(day);
}

function journalRow(item) {
  const parts = item.parts.map((part) => (typeof part === "string" ? part : part.person ? personLink(part.person) : el("strong", { text: `«${part.band}»` })));
  return el("div", { className: `journal-row jt-${item.type}` }, [
    el("span", { className: "journal-time", text: item.at.slice(11, 16) }),
    el("div", {}, [
      el("div", { className: "journal-text" }, [item.actor && item.actor.telegram_id ? personLink(item.actor) : el("strong", { text: item.actor ? item.actor.name : tx("Система") }), " ", ...parts]),
      el("span", { className: "journal-type", text: JOURNAL_LABEL[item.type] }),
    ]),
  ]);
}

async function journalView() {
  const js = journalState();
  const list = el("div", { className: "journal-list" });
  const chips = el("div", { className: "chips journal-types" });
  const search = el("input", { type: "search", placeholder: tx("Имя, @тег, коллектив или слово"), autocomplete: "off" });
  search.value = js.q;
  const who = el("div", { className: "journal-person" });
  async function load() {
    const params = new URLSearchParams();
    if (js.type) params.set("type", js.type);
    if (js.q.trim()) params.set("q", js.q.trim());
    if (js.person) params.set("person", String(js.person.telegram_id));
    const data = await api(`/admin/journal?${params}`);
    chips.replaceChildren(...JOURNAL_TYPES.map(([value, label]) => {
      const chip = button(tx(label), () => { js.type = value; load(); }, `chip${js.type === value ? " on" : ""}`);
      chip.setAttribute("aria-pressed", String(js.type === value));
      return chip;
    }));
    who.replaceChildren(...(js.person ? [el("span", {}, [tx("Только с участием "), el("strong", { text: js.person.name })]),
      button(tx("Показать всех"), () => { js.person = null; load(); }, "link-btn")] : []));
    who.hidden = !js.person;
    const groups = [];
    for (const item of data.items) {
      const day = journalDay(item.at, data.today);
      if (!groups.length || groups[groups.length - 1].day !== day) groups.push({ day, items: [] });
      groups[groups.length - 1].items.push(item);
    }
    list.replaceChildren(...(groups.length ? groups.map((g) => el("section", { className: "card journal-day" }, [el("h3", { text: g.day }), ...g.items.map(journalRow)]))
      : [notice(tx("Ничего не нашлось. Сбросьте фильтры."))]));
  }
  let timer = null;
  search.addEventListener("input", () => { js.q = search.value; clearTimeout(timer); timer = setTimeout(load, 250); });
  await load();
  return [el("div", { className: "form admin-filters journal-filters" }, [search]), chips, who, list];
}

/* Dress rehearsal: may be unknown when the concert is created. */
function dressText(concert) {
  if (!concert.dress) return "";
  const sameDay = concert.dress === concert.date;
  return `${sameDay ? tx("в день концерта") : fullDate(concert.dress)}, ${concert.dress_from}–${concert.dress_to}`;
}

function dressLine(concert, admin) {
  if (concert.stage === "done") return null;
  const text = concert.dress ? tx("Генеральная — {0}", dressText(concert)) : tx("Генеральная — время пока не назначено");
  return el("div", { className: `dress-line${concert.dress ? "" : " unknown"}` }, [
    el("span", { text: concert.dress || admin ? text : tx("{0}, придёт сообщение", text) }),
    admin ? button(concert.dress ? tx("Перенести") : tx("Назначить"), () => openDressForm(concert), "link-btn dress-btn") : null,
  ]);
}

function openDressForm(concert) {
  const shift = (time, minutes) => minutesToTime(timeToMinutes(time) + minutes);
  const day = input({ type: "date", min: todayIso(), max: concert.date }, concert.dress || "");
  const from = input({ type: "time", step: "900" }, concert.dress_from || shift(concert.time, -180));
  const to = input({ type: "time", step: "900" }, concert.dress_to || shift(concert.time, -60));
  const error = el("div", { className: "form-error" });
  const before = button(tx("В день концерта, {0}–{1}", shift(concert.time, -180), shift(concert.time, -60)), () => {
    day.value = concert.date; from.value = shift(concert.time, -180); to.value = shift(concert.time, -60);
  }, "chip dress-quick");
  const passed = concert.applications.filter((a) => a.status === "passed");
  const people = new Set(passed.flatMap((a) => a.people.map((p) => p.id))).size;
  const form = el("form", { className: "form" }, [
    el("h2", {}, [concert.dress ? tx("Перенести генеральную") : tx("Время генеральной")]),
    el("div", { className: "summary", text: `${concert.title}: ${fullDate(concert.date)}, ${concert.time} · ${concert.location}` }),
    el("div", { className: "chips" }, [before]),
    field(tx("День"), day),
    el("div", { className: "two" }, [field(tx("С"), from), field(tx("До"), to)]),
    el("div", { className: "summary", text: people ? tx("Сообщение получат {0} прошедших номеров.", plural(people, "участник", "участника", "участников")) : tx("Сообщение получат участники, когда номера пройдут отбор.") }),
    error,
    sheetActions(el("button", { className: "btn", type: "submit", text: concert.dress ? tx("Перенести и уведомить") : tx("Назначить и уведомить") }), closeButton(t("webapp.form.cancel"))),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (!day.value || !from.value || !to.value) { error.textContent = tx("Укажите день и время."); return; }
    if (from.value >= to.value) { error.textContent = tx("Конец генеральной — позже начала."); return; }
    if (day.value === concert.date && to.value > concert.time) { error.textContent = tx("Генеральная должна закончиться до начала концерта ({0}).", concert.time); return; }
    try {
      await api(`/concerts/${concert.id}/dress`, { method: "POST", body: { dress: day.value, from: from.value, to: to.value } });
    } catch (failure) {
      error.textContent = failureDetail(failure) || tx("Не получилось сохранить.");
      return;
    }
    closeSheet();
    toast(tx("Время генеральной сохранено"));
    render();
  });
  openSheet([form]);
}

function scheduleLegendNew(data) {
  const hasSpecial = Object.keys(data.date_hours).length || data.day_closures.length;
  return el("div", { className: "legend" }, [
    el("span", { className: "legend-item" }, [el("span", { className: "swatch mine-swatch" }), tx("ваши")]),
    el("span", { className: "legend-item" }, [el("span", { className: "swatch off-swatch" }), tx("нельзя забронировать")]),
    hasSpecial ? el("span", { className: "legend-item" }, [el("span", { className: "hours-chip", text: "12:00–18:00" }), tx("особые часы")]) : null,
  ]);
}

/* ---------- round 5: limit plaque, public person card, dress-day banner ---------- */

function nextMonday(iso) {
  const day = new Date(`${iso}T12:00:00`);
  day.setDate(day.getDate() + ((8 - day.getDay()) % 7 || 7));
  return day.toISOString().slice(0, 10);
}

// Shown in the booking form when the band's weekly limit does not cover the selection.
function limitPlaque(status, selection, bandName, box, submit) {
  const need = selection.to - selection.from;
  const left = status.remaining_minutes;
  submit.disabled = false;
  submit.textContent = t("webapp.form.submit");
  box.className = "limits";
  if (left >= need) {
    box.replaceChildren(tx("Осталось на неделе: {0} из {1}", formatMinutes(left), formatMinutes(status.limit_minutes)));
    return;
  }
  const reset = nextMonday(selection.date);
  const used = tx("Использовано {0} из {1}", formatMinutes(status.used_minutes), formatMinutes(status.limit_minutes));
  if (status.can_exceed) {
    box.className = "limits limit-plaque warn";
    box.replaceChildren(
      el("strong", { text: tx("Сверх лимита «{0}»", bandName) }),
      el("span", { text: tx("{0} — с этой бронью станет {1}. У вас есть право обходить лимит: бронь пройдёт, в журнале будет пометка «сверх лимита».", used, formatMinutes(status.used_minutes + need)) }),
    );
    submit.textContent = tx("Записать сверх лимита");
    return;
  }
  box.className = "limits limit-plaque stop";
  const parts = [
    el("strong", { text: left <= 0 ? tx("У «{0}» закончился лимит на эту неделю", bandName) : tx("Не хватает лимита «{0}»", bandName) }),
    el("span", { text: left <= 0 ? tx("{0}. Новый лимит — с понедельника, {1}.", used, fullDate(reset)) : tx("Нужно {0}, осталось {1}. {2}.", formatMinutes(need), formatMinutes(left), used) }),
  ];
  if (left > 0) {
    parts.push(button(tx("Сократить до {0}", formatMinutes(left)), () => {
      state.selection = { ...selection, to: selection.from + left };
      closeSheet();
      renderSelectionBar();
      render().then(openBookingForm);
    }, "btn secondary limit-fix"));
  } else if (reset <= state.data.days[state.data.days.length - 1].date) {
    parts.push(el("span", { className: "limit-next", text: tx("Понедельник {0} уже виден в расписании — можно выбрать время там.", shortDate(reset)) }));
  }
  box.replaceChildren(...parts);
  submit.disabled = true;
  submit.textContent = tx("Лимит исчерпан");
}

// Anyone may open a person's card by name or @tag: to write to them about a rehearsal or a number.
function openPublicPerson(person) {
  const name = personName(person);
  const actions = [];
  if (person.telegram_username && person.telegram_id !== (state.me && state.me.telegram_id)) {
    actions.push(button(tx("Написать в Telegram"), () => openTelegramUser(person.telegram_username)));
  }
  actions.push(closeButton());
  openSheet([
    el("h2", {}, [name]),
    detailRow("Telegram", person.telegram_username ? `@${person.telegram_username}` : tx("нет @тега")),
    detailRow(t("webapp.profile.study_group"), person.study_group),
    bandsRow(person),
    person.telegram_username ? null : el("div", { className: "summary", text: tx("У человека нет @тега, написать напрямую нельзя. Можно через лидера коллектива.") }),
    sheetActions(...actions),
  ]);
}

function linkRow(label, name, tid) {
  if (!name) return null;
  return el("div", { className: "row" }, [el("span", { text: label }), tid ? personLink({ telegram_id: tid, name }) : el("span", { text: name })]);
}

function mineText(program) {
  const mine = program.map((a, index) => ({ a, index })).filter(({ a }) => a.mine);
  if (!mine.length) return tx("{0} номеров", program.length);
  if (mine.length > 1) return tx("Ваши номера: {0}", mine.map(({ a, index }) => tx("{0}-й «{1}»", index + 1, a.title)).join(", "));
  const { a, index } = mine[0];
  return tx("Вы {0}-й номер — «{1}»{2}", index + 1, a.title, index ? tx(", после «{0}»", program[index - 1].title) : tx(", открываете"));
}

// On the day of a dress rehearsal everyone in the concert sees the running order at the top.
function dressBanner(data) {
  if (!data || !data.items.length) return null;
  const concert = data.items[0];
  const place = concert.program.findIndex((a) => a.mine);
  const open = () => openSheet([
    el("h2", { text: tx("Порядок · {0}", concert.title) }),
    el("div", { className: "summary", text: tx("Генеральная сегодня, {0}, {1}. Порядок может поменяться — придёт сообщение.", concert.time, concert.location) }),
    ...programList(concert),
    sheetActions(closeButton()),
  ]);
  const node = el("button", { type: "button", className: "dress-banner" }, [
    el("span", { className: "dress-kicker", text: tx("Сегодня генеральная · {0} · {1}", concert.time, concert.location) }),
    el("strong", { text: concert.title }),
    el("span", { text: mineText(concert.program) }),
    el("span", { className: "dress-open", text: tx("Порядок номеров ›") }),
  ]);
  node.addEventListener("click", open);
  return node;
}


/* ---------- round 7: waiting for approval, a short tour, bot messages in Telegram ---------- */

// "5 members: Aruzhan, Timur, Aliya and 2 more", in the app's language.
function inviteMembers(invite) {
  const more = invite.member_count - invite.member_names.length;
  const names = invite.member_names.join(", ") + (more > 0 ? tx(" и ещё {0}", more) : "");
  return tx("{0}: {1}", plural(invite.member_count, "участник", "участника", "участников"), names);
}

function isPending() {
  return Boolean(state.me && state.me.registered && state.me.status === "pending");
}

function appliedWhen(iso) {
  if (!iso) return "";
  const today = state.data ? state.data.today : new Date().toISOString().slice(0, 10);
  return tx("{0} в {1}", iso.slice(0, 10) === today ? tx("сегодня") : shortDate(iso.slice(0, 10)), iso.slice(11, 16));
}

function pendingCard() {
  if (!isPending()) return null;
  return el("section", { className: "card pending-card" }, [
    el("div", { className: "pending-head" }, [el("span", { className: "pending-dot", "aria-hidden": "true" }), el("strong", { text: tx("Заявка на рассмотрении") })]),
    el("p", { text: tx("Админ клуба проверит имя и учебную группу — обычно в течение дня. Пока можно смотреть расписание. Бронировать и подавать номера — после одобрения, придёт сообщение в Telegram.") }),
    state.me.pending_band ? el("p", { className: "pending-band", text: state.me.pending_band.kind === "join"
      ? tx("После одобрения вступите в «{0}».", state.me.pending_band.name) : tx("После одобрения создадим коллектив «{0}».", state.me.pending_band.name) }) : null,
    el("div", { className: "pending-meta" }, [
      el("span", { text: tx("Подана {0} · {1} {2}, {3}", appliedWhen(state.me.applied_at), state.me.first_name, state.me.last_name, state.me.study_group) }),
      button(tx("Исправить"), () => openProfileForm(state.me), "link-btn"),
    ]),
  ]);
}

// Tabs that need an approved member explain why they are closed.
function lockedNotice() {
  if (isPending()) return el("div", {}, [pendingCard(), notice(tx("Этот раздел откроется, когда заявку одобрят."))]);
  if (state.me && state.me.registered && state.me.status === "rejected") return notice(tx("Заявку отклонили. Исправьте имя и группу в профиле — заявка уйдёт снова."), true);
  return notice(t("webapp.select.hint_readonly"));
}

/* Tour: five stops, shown once after approval and again from the profile. */
/* Tour: walks through the real screens; each step = screen, what to frame, title, text. Missing targets are skipped. */
const TOUR = [
  ["#/schedule", "td.free", N_("Запись на репетицию"), N_("Нажмите на свободную ячейку — внизу появится «Записаться». Нажмите ячейку ниже в том же дне — время растянется.")],
  ["#/schedule", ".event:not(.staff):not(.mine)", N_("Чужая бронь"), N_("Нажмите на неё — увидите, кто занял. Нужно это время — напишите в Telegram тому, кто записал, — кнопка прямо в карточке.")],
  ["#/schedule", "td.off", N_("Серая полоска"), N_("Прошедшее время или часы, когда зал закрыт. Забронировать нельзя.")],
  ["#/schedule", ".my-strip", N_("Мои репетиции"), N_("Ваши ближайшие брони. Нажмите — откроется карточка: перенести или отменить.")],
  ["#/concerts", ".concert-nav", N_("Концерты"), N_("«Ближайшие» — подать номер с видео. «Мои номера» — результат отбора и место в порядке. «История» — выступления для соцGPA.")],
  ["#/bands", ".toolbar", N_("Коллективы"), N_("Создайте свой или вступите по коду из приглашения. Бронь коллектива видят все его участники, записать может любой.")],
  ["#/me", ".reminder-chips, .notify", N_("Напоминания"), N_("Включите «Сообщения от бота» — и он напомнит о репетиции накануне вечером или за пару часов, как удобнее.")],
  ["#/schedule", ".topbar .help-q", N_("Помощь"), N_("На любом экране кнопка «?» откроет подсказку именно про этот экран — по шагам и со скриншотами. Тур можно повторить там же.")],
];

let tourTimer = null;

function stopTour() {
  clearInterval(tourTimer);
  tourTimer = null;
  document.querySelectorAll(".tour").forEach((node) => node.remove());
  state.tourStep = null;
}

// "a, b": try a first, then b — the first one that is on screen wins.
function firstVisible(selector) {
  for (const part of selector.split(", ")) {
    const node = [...document.querySelectorAll(part)].find((item) => item.offsetParent !== null);
    if (node) return node;
  }
  return null;
}

async function startTour(step = 0) {
  stopTour();
  while (step < TOUR.length) {
    const [route, selector] = TOUR[step];
    const moved = (location.hash || "#/schedule") !== route;
    if (moved) await go(route);
    if (await waitFor(selector, moved ? 1500 : 200) && firstVisible(selector)) break;
    step += 1; // nothing to show on this screen (e.g. no own bookings yet)
  }
  if (step >= TOUR.length) return;
  stopTour();
  state.tourStep = step;
  const [, selector, title, text] = TOUR[step].map((part, index) => (index > 1 ? tx(part) : part));
  const phone = document.body;
  const target = firstVisible(selector);
  const fixed = Boolean(target.closest(".nav, .topbar"));
  if (!fixed) target.scrollIntoView({ block: "center" });
  const last = step === TOUR.length - 1;
  const hole = el("div", { className: "tour-hole" });
  const next = button(last ? tx("Понятно") : tx("Дальше"), () => (last ? stopTour() : startTour(step + 1)), "btn");
  const skip = last ? null : button(tx("Пропустить"), stopTour, "link-btn");
  const tip = el("div", { className: "tour-tip", role: "dialog", "aria-label": title }, [
    el("div", { className: "tour-steps" }, TOUR.map((_, index) => el("span", { className: index === step ? "on" : "" }))),
    el("strong", { text: title }),
    el("p", { text }),
    el("div", { className: "tour-actions" }, [skip, next].filter(Boolean)),
  ]);
  phone.append(el("div", { className: "tour" }, [hole, tip]));
  // Re-measure while the step is open: bot messages and lists load after the screen and push content down.
  const place = () => {
    const box = phone.getBoundingClientRect();
    const raw = target.getBoundingClientRect();
    const top = raw.top - box.top;
    const r = { left: raw.left - box.left, top: fixed ? top : Math.max(top, 60), width: raw.width, height: Math.min(raw.height, box.height * 0.45) };
    Object.assign(hole.style, { left: `${r.left - 4}px`, top: `${r.top - 4}px`, width: `${r.width + 8}px`, height: `${r.height + 8}px` });
    const below = r.top + r.height + 14;
    const tipHeight = tip.offsetHeight;
    tip.style.top = `${below + tipHeight < box.height - 10 ? below : Math.max(10, r.top - tipHeight - 14)}px`;
  };
  place();
  tourTimer = setInterval(() => (target.isConnected ? place() : startTour(step)), 250);
  next.focus();
}

/* "?" in the header of every screen: opens help on the topic of the screen you are on. */
const HELP_BY_ROUTE = { schedule: "book", mine: "mine", concerts: "concerts", bands: "bands", me: "notify" };

function helpTopicFor(hash) {
  if (hash.startsWith("#/concerts/history")) return "history";
  return HELP_BY_ROUTE[hash.replace(/^#\/?/, "").split("/")[0] || "schedule"] || "book";
}

function openHelpHere() {
  state.helpFrom = location.hash || "#/schedule";
  state.helpTopic = helpTopicFor(state.helpFrom);
  go("#/me/help");
}

function syncHelpButton() {
  const bar = document.querySelector(".topbar");
  if (!bar) return;
  let ask = bar.querySelector(".help-q");
  if (!ask) {
    ask = el("button", { className: "help-q", type: "button", "aria-label": tx("Помощь по этому экрану"), text: "?" });
    ask.addEventListener("click", openHelpHere);
    bar.append(ask);
  }
  ask.hidden = location.hash.startsWith("#/me/help") || !(state.me && state.me.registered);
}

function tourCard() {
  return el("section", { className: "card" }, [
    el("h2", { text: tx("Как пользоваться") }),
    el("p", { className: "meta", text: tx("Короткий тур: где расписание, концерты, коллективы и настройки.") }),
    sheetActions(button(tx("Пройти тур"), () => startTour(0), "btn secondary tour-start")),
  ]);
}

/* Bot messages as they would look in Telegram. Texts are a proposal: the bot's real texts live in its own code. */



/* ---------- round 8: help with screenshots ---------- */

const HELP = [
  ["book", N_("Как забронировать зал"), [
    N_("Откройте «Расписание» и нажмите на свободную ячейку."),
    N_("Нужно дольше — нажмите на ячейку ниже в том же дне, выделение растянется."),
    N_("Внизу появится панель — «Записаться», выберите коллектив или «лично»."),
  ]],
  ["limit", N_("Сколько можно бронировать"), [
    N_("У коллектива недельный лимит часов. Остаток видно в форме записи и в карточке коллектива."),
    N_("Если лимит закончился, форма подскажет, с какого дня он обновится."),
  ]],
  ["mine", N_("Изменить или отменить свою бронь"), [
    N_("Свои брони — зелёные, они же над сеткой в «Мои репетиции». Жёлтые — события клуба: генеральные, уборка, закрытый зал."),
    N_("Нажмите на бронь → «Изменить» (время, коллектив, песня) или «Отменить»."),
  ]],
  ["contact", N_("Хочу чужое время"), [
    N_("Нажмите на чужую бронь → «Написать в Telegram» — договоритесь напрямую."),
    N_("Пишете тому, кто записал, — он отвечает за эту репетицию."),
    N_("Договорились — он сам перенесёт свою бронь."),
  ]],
  ["bands", N_("Коллектив"), [
    N_("«Коллективы» → создайте свой или вступите по ссылке от лидера."),
    N_("Бронь от коллектива видят все участники, записать может любой из вас."),
    N_("Позвать людей — «Пригласить», ссылку можно переслать в чат."),
  ]],
  ["concerts", N_("Концерты и номера"), [
    N_("«Концерты» → концерт → «Подать номер»: состав и ссылка на видео."),
    N_("Дальше отбор: статус номера и комментарий видно в карточке и приходят сообщением."),
    N_("Прошёл — после публикации порядка увидите свой номер по счёту, в день генеральной — плашку сверху."),
  ]],
  ["history", N_("История для соцGPA"), [
    N_("«Концерты» → «История»: концерты клуба появляются сами."),
    N_("Другие мероприятия добавьте вручную, можно с фото. «Скопировать списком» — для заявки на соцGPA."),
  ]],
  ["notify", N_("Уведомления"), [
    N_("«Профиль» → «Уведомления в Telegram»: когда напоминать о репетиции."),
    N_("Если зал займут и вашу репетицию сократят или отменят — сообщение придёт всегда."),
  ]],
];

function renderHelp(screen) {
  document.getElementById("meta").textContent = "";
  const sections = HELP.map(([key, title, steps], index) => {
    const shot = helpShot(key);
    const node = el("details", { className: "card help-item" }, [
      el("summary", { text: tx(title) }),
      el("ol", {}, steps.map((text) => el("li", { text: tx(text) }))),
      shot ? el("img", { className: "help-shot", src: shot, alt: tx("Экран: {0}", tx(title)), loading: "lazy" }) : null,
    ]);
    if (key === (state.helpTopic || "book")) node.open = true;
    return node;
  });
  screen.replaceChildren(
    el("a", { className: "back-link", href: state.helpFrom || "#/me", text: state.helpFrom ? tx("‹ Назад") : tx("‹ Профиль") }),
    el("h2", { className: "screen-heading" }, [tx("Помощь")]),
    el("div", { className: "help-top" }, [button(tx("Пройти тур по экранам"), () => startTour(0), "btn secondary tour-start")]),
    ...sections,
    el("section", { className: "card help-ask" }, [
      el("strong", { text: tx("Не нашёл ответа?") }),
      el("p", { className: "meta", text: tx("Напишите админу клуба — ответит в Telegram.") }),
      state.me && state.me.admin_contact ? sheetActions(button(tx("Написать админу"), () => openTelegramUser(state.me.admin_contact))) : null,
    ]),
  );
}

// Opened from "?" — bring that screen's topic into view.
function scrollHelpTopic() {
  if (!state.helpTopic) return;
  const open = document.querySelector(".help-item[open]");
  if (open) open.scrollIntoView({ block: "start" });
}

function helpCard() {
  const help = el("a", { className: "btn help-link", href: "#/me/help", text: tx("Помощь") });
  return el("section", { className: "card" }, [
    el("h2", { text: tx("Как пользоваться") }),
    el("div", { className: "actions" }, [help, button(tx("Пройти тур"), () => startTour(0), "btn secondary tour-start")]),
  ]);
}

// Under someone else's booking: agree directly in Telegram, the owner moves the booking.
function contactNote(item) {
  if (item.is_mine || item.can_manage || item.purpose === "staff") return null;
  if (item.responsible_username) return el("div", { className: "summary contact-note", text: tx("Нужно это время? Напишите тому, кто записал, — договоритесь, и он сам перенесёт бронь.") });
  if (item.contact_alt) {
    return el("div", { className: "summary contact-note" }, [
      tx("У того, кто записал, нет @тега. Напишите другому участнику коллектива — "),
      personLink(item.contact_alt), ".",
    ]);
  }
  return el("div", { className: "summary contact-note", text: tx("У того, кто записал, нет @тега, и в коллективе ни у кого его нет. Спросите в общем чате клуба.") });
}


/* ---------- round 11: hours per person per week (admin → История → Часы) ---------- */

const fmtHours = (m) => fmtMin(m);

function historyModeSwitch() {
  return el("div", { className: "segments history-mode" }, [["journal", tx("Действия")], ["hours", tx("Часы")]].map(([mode, label]) => {
    const active = (state.historyMode || "journal") === mode;
    const node = el("button", { type: "button", className: `segment${active ? " active" : ""}`, text: label });
    node.addEventListener("click", () => { state.historyMode = mode; render(); });
    return node;
  }));
}

async function hoursView() {
  const offset = state.hoursWeek || 0;
  const data = await api(`/admin/hours?week=${offset}`);
  const step = (delta, text, disabled) => {
    const node = button(text, () => { state.hoursWeek = offset + delta; render(); }, "chip week-step");
    node.disabled = disabled;
    return node;
  };
  const label = offset === 0 ? tx("Эта неделя") : offset === -1 ? tx("Прошлая неделя") : tx("{0} недели назад", -offset);
  const head = el("div", { className: "hours-week" }, [
    step(-1, "‹", offset <= -3),
    el("div", {}, [el("strong", { text: label }), el("div", { className: "meta", text: `${data.from}–${data.to}${offset === 0 ? tx(" · вместе с будущими бронями") : ""}` })]),
    step(1, "›", offset >= 0),
  ]);
  const average = data.rows.length ? data.total_minutes / data.rows.length : 0;
  const summary = el("div", { className: "hours-summary" }, data.rows.length
    ? [tx("Всего {0} · {1} · в среднем {2}", fmtHours(data.total_minutes), plural(data.rows.length, "человек", "человека", "человек"), fmtHours(Math.round(average / 30) * 30 || 30))]
    : [tx("За эту неделю броней нет.")]);
  const rows = data.rows.map((row) => {
    const parts = [plural(row.bookings.length, "бронь", "брони", "броней")];
    if (row.personal_minutes) parts.push(tx("личные {0}", fmtHours(row.personal_minutes)));
    for (const band of row.bands) parts.push(`${band.name} ${fmtHours(band.minutes)}`);
    const many = average && row.minutes >= 2 * average && data.rows.length > 2;
    const node = el("button", { type: "button", className: "hours-row" }, [
      el("div", { className: "hours-main" }, [
        el("span", { className: "member-name", text: row.name }),
        el("strong", { className: `hours-total${many ? " many" : ""}`, text: fmtHours(row.minutes) }),
      ]),
      el("div", { className: "meta", text: parts.join(" · ") }),
      many ? el("div", { className: "hours-flag", text: tx("В {0} раза больше среднего", Math.round(row.minutes / average)) }) : null,
      ...row.full_bands.map((name) => el("div", { className: "hours-flag", text: tx("У «{0}» лимит недели исчерпан, а личных броней — {1}", name, fmtHours(row.personal_minutes)) })),
    ]);
    node.addEventListener("click", () => openHoursPerson(row, label));
    return node;
  });
  return [head, summary, rows.length ? el("section", { className: "card hours-list" }, rows) : null].filter(Boolean);
}

function openHoursPerson(row, weekLabel) {
  const weeks = [tx("эта"), tx("прошлая"), tx("2 нед. назад"), tx("3 нед. назад")];
  openSheet([
    el("h2", { text: row.name }),
    el("div", { className: "summary", text: `${weekLabel}: ${fmtHours(row.minutes)}` }),
    ...row.bookings.map((b) => el("div", { className: `row hours-booking${b.past ? "" : " future"}` }, [
      el("span", { text: `${shortDate(b.date)} ${b.from}–${b.to}` }),
      el("span", { text: `${b.owner}${b.song ? ` · «${b.song}»` : ""}` }),
    ])),
    el("h3", { className: "hours-sub", text: tx("По неделям") }),
    el("div", { className: "hours-weeks" }, row.weeks.map((m, i) => el("div", {}, [el("strong", { text: m ? fmtHours(m) : "—" }), el("span", { text: weeks[i] })]))),
    sheetActions(
      button(tx("Профиль"), () => openPersonById(row.telegram_id), "btn"),
      row.telegram_username ? button(tx("Написать"), () => openTelegramUser(row.telegram_username), "btn secondary") : null,
      closeButton(),
    ),
  ]);
}


async function waitFor(selector, timeout = 2500) {
  const started = Date.now();
  while (Date.now() - started < timeout) {
    const found = document.querySelector(selector);
    if (found) return found;
    await new Promise((resolve) => setTimeout(resolve, 60));
  }
  return null;
}

async function go(hash) {
  closeSheet();
  state.selection = null;
  renderSelectionBar();
  if (location.hash !== hash) {
    await new Promise((resolve) => { window.addEventListener("hashchange", resolve, { once: true }); location.hash = hash; });
  }
  await render();
}

/* ---------- router ---------- */

async function render() {
  const token = ++state.renderToken;
  const route = currentRoute();
  const screen = document.getElementById("screen");
  renderChrome(route);
  clearTimeout(state.refreshTimer);
  closeRolePop();
  if (state.tourStep != null && (location.hash || "#/schedule") !== TOUR[state.tourStep][0]) stopTour();
  syncHelpButton();
  renderSelectionBar();
  if (state.shownRoute !== route) {
    document.getElementById("meta").textContent = "";
    screen.replaceChildren(notice(t("webapp.loading")));
    state.shownRoute = route;
    window.scrollTo(0, 0);
  }
  try {
    if (state.me && !state.me.registered) renderOnboarding(screen);
    else if (state.onboard && state.onboard.step === 3) renderWelcome(screen);
    else if (state.sessionExpired && route !== "schedule") screen.replaceChildren(notice(t("webapp.error.session"), true));
    else if (route === "me") (location.hash === "#/me/help" ? (renderHelp(screen), scrollHelpTopic()) : renderProfile(screen));
    else if (route === "mine") await renderMine(screen, token);
    else if (route === "bands") await renderBands(screen, token);
    else if (route === "admin") await renderAdmin(screen, token);
    else if (route === "concerts") await renderConcerts(screen, token);
    else await renderSchedule(screen, token);
  } catch (error) {
    if (token === state.renderToken) {
      screen.replaceChildren(notice(loadFailureText(error), true));
    }
  }
  if (route === "schedule" && token === state.renderToken && !state.onboard) {
    // While the app is in the background the timer idles; the visibilitychange handler refreshes on return.
    state.refreshTimer = setTimeout(() => { if (!document.hidden && !state.closeSheet) render(); }, REFRESH_MS);
  }
}

async function main() {
  state.me = await loadMe();
  await loadStrings(appLanguage());
  if (tg && tg.BackButton) {
    tg.BackButton.onClick(() => {
      if (state.closeSheet) closeSheet();
      else location.hash = "#/schedule";
    });
  }
  // The bot's web_app buttons cannot carry a start_param, so they pass ?screen=<route> and ?join=<code> instead.
  // A direct link like t.me/<bot>/<app>?startapp=join_<code> arrives as start_param.
  const query = new URLSearchParams(location.search);
  const startParam = tg && tg.initDataUnsafe && tg.initDataUnsafe.start_param;
  const joinMatch = canBook() ? JOIN_PARAM.exec(startParam || (query.has("join") ? `join_${query.get("join")}` : "")) : null;
  // A newcomer who opened a band's invite link: register first, then join it in one step (on approval).
  const inviteMatch = state.me && !state.me.registered ? JOIN_PARAM.exec(startParam || (query.has("join") ? `join_${query.get("join")}` : "")) : null;
  if (inviteMatch) {
    try {
      const invite = await api(`/invites/${encodeURIComponent(inviteMatch[1])}`);
      state.onboard = { step: 1, first: "", last: "", group: "", path: "", code: "", band: "", role: "", invite };
    } catch (_) { /* an old or mistyped link: register without the band */ }
  }
  if (ADMIN_TABS.includes(query.get("tab"))) state.adminTab = query.get("tab");
  if (query.get("view") === "actions" && state.me && canAnywhere("audit.view")) state.historyView = "actions";
  if (joinMatch) location.hash = "#/bands";
  else if (ROUTES.includes(query.get("screen")) && !ROUTES.includes(location.hash.replace(/^#\/?/, "").split("/")[0])) {
    location.hash = `#/${query.get("screen")}`; // Telegram fills the hash with its own launch data, so only a route counts
  }
  window.addEventListener("hashchange", () => { closeSheet(); render(); });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && currentRoute() === "schedule" && !state.closeSheet) render();
  });
  await render();
  if (state.sessionExpired) toast(t("webapp.error.session"), true);
  if (joinMatch) openJoinForm(joinMatch[1]);
}

main();
