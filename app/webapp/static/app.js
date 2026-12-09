"use strict";

const tg = window.Telegram && window.Telegram.WebApp;
const initData = (tg && tg.initData) || "";
const REFRESH_MS = 30000;
const LOADING_DELAY_MS = 300; // the top bar appears only when a request takes longer than this
const TOAST_MS = 3000;
const ROUTES = ["schedule", "concerts", "bands", "me", "admin", "mine"];
const TELEGRAM_LANGUAGES = { ru: "ru", en: "en", kk: "kz", kz: "kz" };
const BOOKABLE_PURPOSES = ["self", "concert"];
const PERSONAL = "personal";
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
  takeover: false, // DSVR/admin picks any future time, busy or not, to take the room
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
  return TELEGRAM_LANGUAGES[(code || "").slice(0, 2).toLowerCase()] || "en";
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
  document.body.dataset.route = route; // lets the desktop CSS give the schedule a wider column than the other screens
  document.getElementById("title").textContent = t("webapp.title", "AITU Music Club");
  const nav = document.getElementById("nav");
  nav.replaceChildren(
    ...ROUTES.filter((name) => name !== "mine" && (name !== "admin" || canAdmin())).map((name) =>
      el("a", { href: `#/${name}`, className: name === route ? "active" : "",
        ...(name === route ? { "aria-current": "page" } : {}) }, [
        navIcon(name), el("span", { text: t(`webapp.nav.${name}`) }),
      ])
    )
  );
  document.getElementById("context-help").setAttribute("aria-label", t("webapp.help.title"));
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

// `from`..`to` is the tapped unit: one free cell, or in takeover mode also a whole booking or closed block.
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
    state.selection = state.takeover || cellsAreFree(date, spanFrom, spanTo) ? { date, from: spanFrom, to: spanTo } : { date, from, to };
  }
  applySelection();
}

function applySelection() {
  const selection = state.selection;
  for (const cell of document.querySelectorAll("td[data-from], .closure-slot")) {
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
    el("button", { className: "btn", type: "button", text: t(state.takeover ? "webapp.member.close_time" : "webapp.select.book") })
  );
  const [clear, book] = bar.querySelectorAll("button");
  clear.addEventListener("click", () => { state.selection = null; applySelection(); });
  book.addEventListener("click", state.takeover ? openTakeoverForm : openBookingForm);
}

async function renderSchedule(screen, token) {
  const data = await api("/schedule");
  if (token !== state.renderToken) return;
  state.data = data;
  state.free = new Map(Object.entries(data.free_slots).map(([date, times]) => [date, new Set(times)]));
  const selection = state.selection;
  if (!canTakeOver()) state.takeover = false;
  if (selection && !state.takeover && !cellsAreFree(selection.date, selection.from, selection.to)) state.selection = null;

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
    if (!closedByDate.has(day.date)) continue;
    let runStart = null;
    let runLength = 0;
    const endRun = () => {
      if (runStart !== null) closedStart.set(`${day.date}|${runStart}`, runLength);
      runStart = null;
      runLength = 0;
    };
    for (let minute = data.window_start_minutes; minute < data.window_end_minutes; minute += data.slot_minutes) {
      const time = minutesToTime(minute);
      const key = `${day.date}|${time}`;
      if (byStart.has(key) || covered.has(key)) {
        endRun();
        continue;
      }
      if (runStart === null) runStart = time;
      else covered.add(key);
      runLength += 1;
    }
    endRun();
  }

  function dayHeading(day) {
    const heading = el("th", { className: day.date === data.today ? "today" : "" }, [
      weekdayLabel(day.date), el("br"), shortDate(day.date),
    ]);
    const first = day.date === data.today
      ? Math.max(data.window_start_minutes, (Math.floor(timeToMinutes(data.now.slice(11)) / data.slot_minutes) + 1) * data.slot_minutes)
      : data.window_start_minutes;
    if (state.takeover && first < data.window_end_minutes) heading.append(actionButton(t("webapp.member.whole_day"), () => {
      state.selection = { date: day.date, from: first, to: data.window_end_minutes };
      applySelection();
    }));
    return heading;
  }

  const head = el("tr", {}, [
    el("th", { text: t("webapp.time") }),
    ...data.days.map(dayHeading),
  ]);
  const rows = [head];
  const bookable = canBook();
  const step = data.slot_minutes;
  const nowMinutes = timeToMinutes(data.now.slice(11, 16));
  // In takeover mode any cell that has not started yet can be picked, busy or not.
  const markPickable = (cell, date, from, to) => {
    cell.dataset.date = date;
    cell.dataset.from = String(from);
    cell.dataset.to = String(to);
    cell.classList.add("pick");
    cell.tabIndex = 0;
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
        if (state.takeover && upcoming(day.date, minute)) {
          const controls = el("div", { className: "closure-slots" });
          block.removeAttribute("role");
          block.removeAttribute("tabindex");
          for (let from = minute; from < timeToMinutes(item.end_time); from += step) {
            const to = Math.min(from + step, timeToMinutes(item.end_time));
            const button = el("button", { type: "button", className: "closure-slot",
              "aria-label": `${minutesToTime(from)}–${minutesToTime(to)}` });
            button.dataset.date = day.date;
            button.dataset.from = String(from);
            button.dataset.to = String(to);
            button.addEventListener("click", () => pickRange(day.date, from, to));
            controls.append(button);
          }
          cell.append(controls);
        }
      } else if (closedStart.has(key)) {
        cell.rowSpan = closedStart.get(key);
        if (state.takeover && upcoming(day.date, minute)) markPickable(cell, day.date, minute, minute + cell.rowSpan * step);
        cell.append(el("div", { className: "closed" }, [
          el("div", { className: "closed-label" }, [
            el("div", { className: "closed-title", text: t("webapp.day_busy") }),
            closedByDate.get(day.date) ? el("div", { className: "closed-note", text: closedByDate.get(day.date) }) : null,
          ]),
        ]));
      } else {
        const isFree = state.free.has(day.date) && state.free.get(day.date).has(time);
        if (state.takeover) {
          if (upcoming(day.date, minute)) markPickable(cell, day.date, minute, minute + step);
        } else if (isFree && bookable) {
          cell.className = "free";
          markPickable(cell, day.date, minute, minute + step);
        }
        if (isFree) {
          cell.setAttribute("aria-label", t("webapp.free"));
          if (cell.dataset.from) cell.tabIndex = 0;
        } else {
          cell.classList.add("unavailable");
          if (!state.takeover) {
            const explanation = el("button", { className: "slot-explanation", type: "button", "aria-label": t("webapp.member.unavailable") });
            const passed = day.date < data.today || (day.date === data.today && minute <= timeToMinutes(data.now.slice(11)));
            explanation.addEventListener("click", () => openSheet([
              notice(t(passed ? "webapp.member.past" : "webapp.member.unavailable")),
            ]));
            cell.append(explanation);
          }
        }
      }
      row.append(cell);
    }
    rows.push(row);
  }

  const table = el("table", { className: `schedule${state.takeover ? " takeover" : ""}` }, rows);
  table.addEventListener("click", (event) => {
    const cell = event.target.closest("td[data-from]");
    if (cell) pickRange(cell.dataset.date, Number(cell.dataset.from), Number(cell.dataset.to));
  });
  table.addEventListener("keydown", (event) => {
    if (event.target.matches("td[data-from], .event") && ["Enter", " "].includes(event.key)) {
      event.preventDefault();
      event.target.click();
    }
  });
  const previous = screen.querySelector(".grid-wrap");
  const wrap = el("div", { className: "grid-wrap" }, [table]);
  const hintKey = state.takeover ? "webapp.takeover.hint" : bookable ? "webapp.select.hint" : "webapp.select.hint_readonly";
  const hint = el("div", { className: "notice hint", text: t(hintKey) });
  const dress = canBook() ? await api("/design/today-dress").catch(() => ({ concerts: [] })) : { concerts: [] };
  if (token !== state.renderToken) return;
  screen.replaceChildren(
    registrationNotice() || document.createTextNode(""),
    ...dress.concerts.map(dressBanner),
    ...(canBook() ? [el("a", { className: "mine-link", href: "#/mine", text: t("webapp.nav.mine") })] : []),
    hint, ...(canTakeOver() ? [takeoverToggle()] : []), wrap,
  );
  if (previous) {
    wrap.scrollLeft = previous.scrollLeft;
    wrap.scrollTop = previous.scrollTop;
  }
  applySelection();
  document.getElementById("meta").textContent =
    `${t("webapp.schedule.subtitle")} · ${t("webapp.updated")} ${data.now.slice(11, 16)}`;
}

function bookingBlock(item) {
  const group = item.group_title ? ` · ${item.group_title}` : "";
  const responsible = item.responsible_name
    ? `${t("webapp.responsible_short")}: ${item.responsible_name}${item.responsible_username ? " @" + item.responsible_username : ""}`
    : "";
  const purpose = t(`webapp.purpose.${item.purpose}`, item.purpose);
  const block = el("div", { className: `event${item.purpose === "staff" ? " staff" : item.is_mine ? " mine" : ""}`, role: "button", tabindex: "0" }, [
    el("div", { className: "song", text: item.song_title || t("webapp.member.rehearsal") }),
    el("div", { className: "band", text: `${ownerLabel(item)}${group}` }),
    responsible ? el("div", { className: "resp", text: responsible }) : null,
    el("div", { className: "purpose", text: `${item.start_time.slice(0, 5)}-${item.end_time.slice(0, 5)} · ${purpose}` }),
  ]);
  // In takeover mode the tap belongs to the cell (it selects the whole booking), not to the card.
  block.addEventListener("click", () => { if (!state.takeover) openBookingCard(item); });
  return block;
}

/* ---------- takeover (DSVR / admin) ---------- */

function canTakeOver() {
  return Boolean(canBook() && can("bookings.priority"));
}

function takeoverToggle() {
  const toggle = el("button", {
    className: `btn takeover-toggle${state.takeover ? "" : " secondary"}`,
    type: "button",
    text: t(state.takeover ? "webapp.takeover.off" : "webapp.takeover.on"),
  });
  toggle.addEventListener("click", () => {
    state.takeover = !state.takeover;
    state.selection = null;
    render();
  });
  return toggle;
}

function affectedLine(row) {
  const who = row.responsible_name ? `${ownerLabel(row)} (${t("webapp.responsible_short")}: ${row.responsible_name})` : ownerLabel(row);
  return `${row.start_time.slice(0, 5)}–${row.end_time.slice(0, 5)} · ${who} · ${row.song_title || t("webapp.member.rehearsal")}`;
}

async function openTakeoverForm() {
  const selection = state.selection;
  if (!selection) return;
  const query = new URLSearchParams({
    booking_date: selection.date,
    start_time: minutesToTime(selection.from),
    end_time: minutesToTime(selection.to),
  });
  let affected;
  try {
    affected = (await api(`/priority/preview?${query}`)).bookings;
  } catch (failure) {
    toast(sessionAwareMessage(failure, "webapp.takeover.error"), true);
    return;
  }
  const summary = el("div", { className: "summary", text: `${weekdayLabel(selection.date)} ${shortDate(selection.date)} · ${minutesToTime(selection.from)}–${minutesToTime(selection.to)} · ${formatMinutes(selection.to - selection.from)}` });
  const title = textField(t("webapp.takeover.title_field"), "takeover-title", "", 150);
  const error = el("div", { className: "form-error" });
  const submit = el("button", {
    className: "btn",
    type: "submit",
    text: affected.length ? `${t("webapp.takeover.submit_n")}: ${affected.length}` : t("webapp.takeover.submit"),
  });
  const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.form.cancel") });
  cancel.addEventListener("click", closeSheet);
  const impact = affected.length
    ? el("div", { className: "notice error" }, [
        el("strong", { text: t("webapp.takeover.affected") }),
        ...affected.map((row) => el("div", { text: affectedLine(row) })),
      ])
    : el("div", { className: "notice", text: t("webapp.takeover.none") });
  const form = el("form", { className: "form" }, [
    el("h2", { text: t("webapp.takeover.heading") }),
    summary,
    impact,
    title.field,
    error,
    el("div", { className: "actions" }, [submit, cancel]),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const name = title.input.value.trim();
    if (!name) {
      error.textContent = t("webapp.takeover.title_required");
      return;
    }
    submit.disabled = true;
    error.textContent = "";
    try {
      await api("/priority", {
        method: "POST",
        body: {
          booking_date: selection.date,
          start_time: minutesToTime(selection.from),
          end_time: minutesToTime(selection.to),
          title: name,
        },
      });
    } catch (failure) {
      submit.disabled = false;
      error.textContent = sessionAwareMessage(failure, "webapp.takeover.error");
      if (failure.status === 409) render();
      haptic("error");
      return;
    }
    state.selection = null;
    state.takeover = false;
    closeSheet();
    haptic("success");
    toast(t("webapp.takeover.done"));
    render();
  });
  openSheet([form]);
}

function detailRow(label, value) {
  return value ? el("div", { className: "row" }, [el("span", { text: label }), el("span", { text: value })]) : null;
}

function openBookingCard(item) {
  const responsible = item.responsible_name
    ? item.responsible_name + (item.responsible_username ? ` (@${item.responsible_username})` : "")
    : "";
  const actions = [];
  const contact = item.contact_username || item.responsible_username;
  if (contact) {
    const write = el("button", { className: "btn", type: "button", text: t("webapp.card.write") });
    write.addEventListener("click", () => openTelegramUser(contact));
    actions.push(write);
  }
  if (item.can_manage) {
    const edit = el("button", { className: "btn", type: "button", text: t("webapp.mine.edit") });
    edit.addEventListener("click", () => openEditForm(item));
    const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.mine.cancel") });
    cancel.addEventListener("click", () => openCancelConfirm(item));
    actions.push(edit, cancel);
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
    el("h2", { text: item.song_title || t("webapp.member.rehearsal") }),
    detailRow(t("webapp.card.when"), `${weekdayLabel(item.booking_date)} ${shortDate(item.booking_date)} · ${item.start_time.slice(0, 5)}–${item.end_time.slice(0, 5)}`),
    detailRow(t("webapp.card.band"), ownerLabel(item)),
    detailRow(t("webapp.card.group"), item.group_title),
    alternateDetail(t("webapp.card.booked_by"), memberLink(item.created_by_telegram_id, item.created_by)),
    alternateDetail(t("webapp.card.responsible"), memberLink(item.responsible_telegram_id, responsible)),
    contact && !item.can_manage ? notice(t("webapp.member.ask_contact")) : null,
    detailRow(t("webapp.card.purpose"), t(`webapp.purpose.${item.purpose}`, item.purpose)),
    el("div", { className: "actions" }, actions),
  ]);
}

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
  const summary = el("div", { className: "summary", text: `${weekdayLabel(selection.date)} ${shortDate(selection.date)} · ${minutesToTime(selection.from)}–${minutesToTime(selection.to)} · ${formatMinutes(selection.to - selection.from)}` });
  const close = el("button", { className: "btn secondary", type: "button", text: t("webapp.card.close") });
  close.addEventListener("click", closeSheet);
  if (!choices.length) {
    openSheet([el("h2", { text: t("webapp.form.title") }), summary, el("div", { className: "notice", text: t("webapp.form.no_bands") }), el("div", { className: "actions" }, [close])]);
    return;
  }

  const who = el("select", { id: "who" }, choices);
  if (options.bands.some((band) => band.id === state.preferredBand)) who.value = String(state.preferredBand);
  state.preferredBand = null;
  const purpose = el("select", { id: "purpose" }, BOOKABLE_PURPOSES.map((name) => el("option", { value: name, text: t(`webapp.purpose.${name}`) })));
  const song = el("input", { id: "song", type: "text", maxlength: "150", autocomplete: "off" });
  const limits = el("div", { className: "limits" });
  const suggestions = el("div", { className: "suggestion-row" });
  const error = el("div", { className: "form-error" });
  const submit = el("button", { className: "btn", type: "submit", text: t("webapp.form.submit") });
  const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.form.cancel") });
  cancel.addEventListener("click", closeSheet);
  const purposeField = el("label", {}, [t("webapp.form.purpose"), purpose]);

  let override = false;
  let version = 0;
  async function refreshLimits() {
    const requestId = ++version;
    const bandId = who.value;
    const personal = bandId === PERSONAL;
    purposeField.hidden = personal;
    limits.replaceChildren();
    suggestions.replaceChildren();
    submit.textContent = t("webapp.form.submit");
    submit.disabled = !personal;
    override = false;
    const [status, recent, band] = await Promise.all([
      personal ? null : api(`/limits?band_id=${bandId}&date=${selection.date}`).catch(() => null),
      api(`/design/recent-songs?who=${bandId}`).catch(() => ({ songs: [] })),
      personal ? null : api(`/bands/${bandId}`).catch(() => null),
    ]);
    if (version !== requestId) return;
    const concertSongs = (band?.numbers || []).map((number) => number.song_title).filter(Boolean);
    const titles = [...new Set([...concertSongs, ...recent.songs])];
    suggestions.replaceChildren(...titles.map((title) => actionButton(title, () => {
      song.value = title;
      if (concertSongs.includes(title)) purpose.value = "concert";
    })));
    submit.disabled = false;
    if (!status) return;
    const available = Math.min(
      status.weekly_limit_minutes ? status.remaining_minutes : Infinity,
      status.daily_limit_minutes ? status.daily_remaining_minutes : Infinity,
      status.future_full ? 0 : Infinity,
    );
    const over = selection.to - selection.from > available;
    override = over && status.can_override;
    submit.disabled = over && !override;
    if (override) submit.textContent = t("webapp.member.book_override");
    const message = status.weekly_limit_minutes
      ? fill("webapp.member.limit_status", { used: formatMinutes(status.used_minutes), total: formatMinutes(status.weekly_limit_minutes) })
      : t("webapp.member.no_limit");
    const label = over ? `${message} · ${t(override ? "webapp.member.over_limit" : "webapp.member.limit_reached")}` : message;
    limits.append(notice(label, over && !override));
    if (status.next_release && over) limits.append(el("p", { className: "meta", text: fill("webapp.member.limit_release", {
      when: `${shortDate(status.next_release)} ${status.next_release.slice(11, 16)}`,
    }) }));
    if (over && available >= state.data.slot_minutes) {
      const shorter = Math.floor(available / state.data.slot_minutes) * state.data.slot_minutes;
      limits.append(actionButton(fill("webapp.member.shorten", { duration: formatMinutes(shorter) }), () => {
        state.selection = { ...selection, to: selection.from + shorter };
        applySelection();
        openBookingForm();
      }));
    }
  }
  who.addEventListener("change", refreshLimits);

  const form = el("form", { className: "form" }, [
    el("h2", { text: t("webapp.form.title") }),
    summary,
    el("label", {}, [t("webapp.form.who"), who]),
    purposeField,
    el("label", {}, [t("webapp.form.song"), song]),
    suggestions, limits,
    error,
    el("div", { className: "actions" }, [submit, cancel]),
  ]);
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const personal = who.value === PERSONAL;
    submit.disabled = true;
    error.textContent = "";
    try {
      await api("/bookings", {
        method: "POST",
        body: {
          band_id: personal ? null : Number(who.value),
          override_limits: override,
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
    toast(t("webapp.booked"));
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
      el("h2", { text: item.song_title || t("webapp.member.rehearsal") }),
      detailRow(t("webapp.card.when"), bookingWhen(item)),
      detailRow(t("webapp.card.band"), ownerLabel(item)),
      detailRow(t("webapp.card.purpose"), t(`webapp.purpose.${item.purpose}`, item.purpose)),
      actions.length ? el("div", { className: "actions" }, actions) : el("div", { className: "meta", text: t("webapp.mine.read_only") }),
    ]);
  });
  const divider = requestCards.length && cards.length ? [el("div", { className: "section-title", text: t("webapp.mine.bookings") })] : [];
  screen.replaceChildren(...partialNotice, ...requestCards, ...divider, ...cards);
}

async function openEditForm(item) {
  let schedule;
  let owners;
  try {
    [schedule, owners] = await Promise.all([api("/schedule"), api("/my-bands")]);
  } catch (failure) {
    toast(loadFailureText(failure), true);
    return;
  }
  const step = schedule.slot_minutes;
  const ownFrom = timeToMinutes(item.start_time);
  const ownTo = timeToMinutes(item.end_time);
  const dates = Object.keys(schedule.free_slots).sort();
  if (!dates.includes(item.booking_date)) dates.unshift(item.booking_date);

  // The booking's own cells count as free: it may slide over the time it already holds.
  function freeMinutes(date) {
    const cells = new Set((schedule.free_slots[date] || []).map(timeToMinutes));
    if (date === item.booking_date) for (let minute = ownFrom; minute < ownTo; minute += step) cells.add(minute);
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
  const current = item.band_id == null ? PERSONAL : String(item.band_id);
  const bandChoices = owners.bands.map((band) => ({ value: String(band.id), text: band.name }));
  if (owners.personal_enabled) bandChoices.push({ value: PERSONAL, text: t("webapp.form.personal") });
  if (!bandChoices.some((choice) => choice.value === current)) bandChoices.unshift({ value: current, text: ownerLabel(item) });
  const who = el("select", { id: "edit-who", size: String(bandChoices.length > 6 ? 6 : 1) });
  const search = el("input", { type: "search", placeholder: t("webapp.member.find_band") });
  const statuses = new Map();
  function listOwners() {
    const selected = who.value && statuses.get(who.value) !== false ? who.value : current;
    const query = search.value.trim().toLocaleLowerCase();
    const disabled = (choice) => choice.value !== current && statuses.get(choice.value) === false;
    const shown = bandChoices.filter((choice) => choice.value === selected || choice.text.toLocaleLowerCase().includes(query));
    shown.sort((a, b) => Number(disabled(a)) - Number(disabled(b)));
    who.replaceChildren(...shown.map((choice) => el("option", { ...choice, ...(disabled(choice) ? { disabled: "" } : {}) })));
    who.value = selected;
  }
  async function checkOwners() {
    const date = day.value;
    const entries = await Promise.all(owners.bands.map(async (band) => {
      try {
        const limit = await api(`/limits?band_id=${band.id}&date=${date}`);
        return [String(band.id), (!limit.weekly_limit_minutes || limit.remaining_minutes >= step)
          && (!limit.daily_limit_minutes || limit.daily_remaining_minutes >= step)];
      } catch (_) { return [String(band.id), true]; }
    }));
    if (date !== day.value) return;
    entries.forEach(([id, available]) => statuses.set(id, available));
    listOwners();
  }
  search.addEventListener("input", listOwners);
  listOwners();
  const purposeField = el("label", {}, [t("webapp.form.purpose"), purpose]);
  purposeField.hidden = who.value === PERSONAL;
  who.addEventListener("change", () => { purposeField.hidden = who.value === PERSONAL; });
  day.addEventListener("change", checkOwners);
  const error = el("div", { className: "form-error" });
  const save = el("button", { className: "btn", type: "submit", text: t("webapp.edit.save") });
  const cancel = el("button", { className: "btn secondary", type: "button", text: t("webapp.form.cancel") });
  cancel.addEventListener("click", closeSheet);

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
  }
  day.addEventListener("change", () => fillTimes(Number(start.value)));
  start.addEventListener("change", fillEnds);
  end.addEventListener("change", () => { length = Number(end.value) - Number(start.value); });
  day.value = item.booking_date;
  fillTimes(ownFrom);
  checkOwners();

  const form = el("form", { className: "form" }, [
    el("h2", { text: t("webapp.edit.title") }),
    el("div", { className: "summary", text: `${ownerLabel(item)} · ${bookingWhen(item)}` }),
    el("label", {}, [t("webapp.edit.date"), day]),
    el("label", {}, [t("webapp.edit.start"), start]),
    el("label", {}, [t("webapp.edit.end"), end]),
    item.purpose === "staff" ? null : el("label", {}, [t("webapp.form.who"), bandChoices.length > 6 ? search : null, who]),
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
    if (item.purpose !== "staff" && who.value !== current) body.band_id = who.value === PERSONAL ? null : Number(who.value);
    if (!purposeField.hidden && purpose.value !== item.purpose) body.purpose = purpose.value;
    if (song.value.trim() !== (item.song_title || "")) body.song_title = song.value.trim();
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
      await run(fields.map((item) => item.input.value.trim()));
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
    if (!member.is_responsible) {
      confirmable(t("webapp.bands.make_responsible"), member.name, "webapp.bands.responsible_done",
        () => api(`/bands/${band.id}/responsible`, { method: "PATCH", body: { member_id: member.id } }));
    }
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

function bandCard(band) {
  const children = [el("h2", { text: band.name })];
  if (band.group_title) children.push(el("div", { className: "meta", text: band.group_title }));
  if (band.invite_code) {
    const copy = el("button", { className: "btn secondary", type: "button", text: t("webapp.bands.copy") });
    copy.addEventListener("click", () => copyText(band.invite_code));
    children.push(el("div", { className: "code" }, [
      el("span", { text: t("webapp.bands.code") }),
      el("strong", { className: "code-value", text: band.invite_code }),
      copy,
    ]));
    const link = inviteLink(band.invite_code);
    if (link) {
      const copyLink = el("button", { className: "btn secondary", type: "button", text: t("webapp.bands.link_copy") });
      copyLink.addEventListener("click", () => copyText(link, "webapp.bands.link_copied"));
      const share = el("button", { className: "btn", type: "button", text: t("webapp.bands.link_share") });
      share.addEventListener("click", () => shareInvite(band, link));
      children.push(el("div", { className: "meta invite-link", text: link }));
      children.push(sheetActions(share, copyLink));
    }
  }
  children.push(el("div", { className: "section-title", text: t("webapp.bands.members") }));
  children.push(...band.members.map((member) => memberRow(band, member)));
  if (band.can_manage) {
    const rename = el("button", { className: "btn", type: "button", text: t("webapp.bands.rename") });
    rename.addEventListener("click", () => openRenameForm(band));
    const remove = el("button", { className: "btn secondary", type: "button", text: t("webapp.bands.delete") });
    remove.addEventListener("click", () => openDeleteBand(band));
    children.push(sheetActions(rename, remove));
  } else {
    children.push(el("div", { className: "meta", text: t("webapp.bands.read_only") }));
  }
  return el("div", { className: "card" }, children);
}

async function renderBands(screen, token) {
  const pane = location.hash.split("/")[2];
  if (canBook() && /^\d+$/.test(pane || "")) {
    const band = await api(`/bands/${pane}`);
    if (token === state.renderToken) screen.replaceChildren(bandDetailView(band));
    return;
  }
  document.getElementById("meta").textContent = "";
  if (!canBook()) {
    screen.replaceChildren(notice(t("webapp.select.hint_readonly")));
    return;
  }
  const { bands } = await api(pane === "club" ? "/bands/club" : "/bands");
  if (token !== state.renderToken) return;
  const create = el("button", { className: "btn", type: "button", text: t("webapp.bands.create") });
  create.addEventListener("click", openCreateBandForm);
  const join = el("button", { className: "btn secondary", type: "button", text: t("webapp.bands.join") });
  join.addEventListener("click", () => openJoinForm());
  screen.replaceChildren(
    el("div", { className: "actions toolbar" }, [create, join]),
    ...(canAnywhere("bands.manage") ? [el("a", { className: "btn secondary", href: pane === "club" ? "#/bands" : "#/bands/club",
      text: t(pane === "club" ? "webapp.nav.bands" : "webapp.member.club_bands") })] : []),
    ...(bands.length ? bands.map((band) => el("a", { className: "card band-entry", href: `#/bands/${band.id}` }, [
      el("strong", { text: band.name }), el("div", { className: "meta", text: band.group_title || "" }),
    ])) : [notice(t("webapp.bands.empty"))])
  );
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
    ...(canAnywhere("schedule.history") ? ["bookings", "hours"] : []),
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
  const close = el("button", { className: "btn secondary", type: "button", text: t("webapp.card.close") });
  close.addEventListener("click", closeSheet);
  if (can("audit.view")) buttons.push(actionButton(t("webapp.admin.history.view.actions"), () => {
    state.actionsQuery = person.telegram_username || person.first_name || String(person.telegram_id);
    state.adminTab = "history";
    state.historyView = "actions";
    closeSheet();
    if (currentRoute() === "admin") render();
    else location.hash = "#/admin";
  }));
  buttons.push(close);
  openSheet([
    el("h2", { text: personName(person) }),
    detailRow(t("webapp.profile.username"), person.telegram_username ? `@${person.telegram_username}` : ""),
    detailRow(t("webapp.profile.study_group"), person.study_group),
    detailRow(t("webapp.profile.club_group"), person.group ? person.group.title : ""),
    detailRow(t("webapp.profile.status"), t(`webapp.admin.status.${person.status}`)),
    detailRow(t("webapp.profile.roles"), person.roles.map(roleLabel).join(", ")),
    detailRow(t("webapp.admin.reason_label"), person.moderation_reason),
    detailRow(t("webapp.nav.bands"), person.registration_band || person.bands?.join(", ")),
    detailRow(t("webapp.admin.created"), shortDate(person.created_at.slice(0, 10))),
    personActions(person).length ? null : el("div", { className: "meta", text: t("webapp.admin.no_actions") }),
    sheetActions(...buttons),
  ]);
}

function personRow(person) {
  const username = person.telegram_username ? `@${person.telegram_username}` : "";
  const groupTitle = person.group ? person.group.title : "";
  const badges = [el("span", { className: "status", text: t(`webapp.admin.status.${person.status}`) })];
  for (const role of person.roles) badges.push(roleDetails(role));
  const row = el("div", { className: "member", role: "button", tabindex: "0" }, [
    el("div", {}, [
      el("div", { className: "member-name", text: personName(person) }),
      el("div", { className: "meta", text: [username, person.study_group, groupTitle].filter(Boolean).join(" · ") }),
    ]),
    el("div", { className: "badges" }, badges),
  ]);
  row.addEventListener("click", (event) => { if (!event.target.closest("details")) openPersonSheet(person); });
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

// The scope is chosen here, not in the role: club-wide, or one group (the Admin role is club-wide only).
function openAssignForm(data, role) {
  const search = el("input", { type: "search", maxlength: "100", placeholder: t("webapp.admin.roles.target") });
  const scope = el("select", { id: "role-scope" }, [
    el("option", { value: "", text: t("webapp.admin.roles.scope_club") }),
    ...(role.is_system ? [] : data.groups.map((group) => el("option", { value: String(group.id), text: group.title }))),
  ]);
  const candidates = el("div", { className: "role-candidates" });
  let version = 0;
  async function refresh() {
    const requestId = ++version;
    const params = new URLSearchParams({ q: search.value.trim() });
    if (scope.value) params.set("group_id", scope.value);
    try {
      const { people } = await api(`/admin/roles/${role.id}/candidates?${params}`);
      if (version !== requestId) return;
      candidates.replaceChildren(...people.map((person) => {
        const label = [personName(person), person.telegram_username && `@${person.telegram_username}`, person.study_group].filter(Boolean).join(" · ");
        const button = actionButton(label, () => openConfirm({
          title: t("webapp.admin.roles.assign"), text: `${label} · ${role.name}`,
          confirmLabel: t("webapp.admin.roles.assign"), errorKey: "webapp.admin.error.action", doneKey: "webapp.admin.roles.added",
          run: () => api("/admin/role-assignments", { method: "POST", body: {
            target: String(person.telegram_id), role_id: role.id, group_id: scope.value ? Number(scope.value) : null,
          } }),
        }));
        button.disabled = person.assigned;
        return button;
      }));
    } catch (failure) { if (version === requestId) candidates.replaceChildren(notice(loadFailureText(failure), true)); }
  }
  search.addEventListener("input", refresh);
  scope.addEventListener("change", refresh);
  openSheet([el("h2", { text: role.name }), el("label", {}, [t("webapp.admin.roles.scope"), scope]), search, candidates]);
  refresh();
}

function holderRow(role, item) {
  const username = item.person.telegram_username ? `@${item.person.telegram_username}` : "";
  const where = item.group ? item.group.title : t("webapp.admin.roles.scope_club");
  const children = [
    el("div", {}, [
      el("div", { className: "member-name" }, [memberLink(item.person.telegram_id, personName(item.person))]),
      el("div", { className: "meta", text: [username, where].filter(Boolean).join(" · ") }),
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
    ]),
    el("div", { className: "card" }, [
      el("h2", { text: t("webapp.admin.settings.limits") }),
      settingsRow(t("webapp.admin.settings.weekly"), hoursText(settings.weekly_hours, "webapp.admin.settings.none"), () => openLimitsForm(settings)),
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
    const views = historyViews();
    if (!views.includes(state.historyView)) state.historyView = views[0];
    if (state.historyView === "hours") {
      const [data, pending] = await Promise.all([api(`/design/hours?offset=${state.hoursOffset || 0}`), pendingRequests()]);
      if (token === state.renderToken) screen.replaceChildren(...adminHead(tabs, pending), ...historySwitch(), hoursView(data));
      return;
    }
    const actionsMode = state.historyView === "actions";
    const [page, pending] = await Promise.all([api(actionsMode ? actionsPath() : historyPath()), pendingRequests()]);
    if (token !== state.renderToken) return;
    screen.replaceChildren(...adminHead(tabs, pending), ...historySwitch(), ...(actionsMode ? actionsView(page) : historyView(page)));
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
  return `/design/journal?${params}`;
}

function actionRow(item) {
  const stamp = `${shortDate(item.created_local.slice(0, 10))} ${item.created_local.slice(11, 16)}`;
  return el("div", { className: "member static" }, [
    el("div", {}, [
      el("div", { className: "member-name" }, [memberLink(item.actor_telegram_id, actorName(item))]),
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
  ]));
  if (!me.registered) {
    cards.push(notice(t("webapp.profile.not_registered")));
  } else {
    const badges = me.roles.map(roleLabel);
    if (badges.length) {
      cards.push(el("div", { className: "card" }, [
        el("h2", { text: t("webapp.profile.roles") }),
        el("div", { className: "badges" }, badges.map((text) => el("span", { className: "badge", text }))),
      ]));
    }
  }
  screen.replaceChildren(...cards, el("div", { className: "profile-actions" }, profileActions()));
}

/* ---------- router ---------- */

async function render() {
  const token = ++state.renderToken;
  const route = currentRoute();
  const screen = document.getElementById("screen");
  renderChrome(route);
  clearTimeout(state.refreshTimer);
  if (route !== "schedule") {
    renderSelectionBar();
  }
  if (state.shownRoute !== route) {
    screen.replaceChildren(notice(t("webapp.loading")));
    state.shownRoute = route;
  }
  try {
    if (state.sessionExpired && route !== "schedule") screen.replaceChildren(notice(t("webapp.error.session"), true));
    else if (route === "me") renderProfile(screen);
    else if (route === "concerts") await renderConcerts(screen, token);
    else if (route === "mine") await renderMine(screen, token);
    else if (route === "bands") await renderBands(screen, token);
    else if (route === "admin") await renderAdmin(screen, token);
    else await renderSchedule(screen, token);
  } catch (error) {
    if (token === state.renderToken) {
      screen.replaceChildren(notice(loadFailureText(error), true));
    }
  }
  if (route === "schedule" && token === state.renderToken) {
    // While the app is in the background the timer idles; the visibilitychange handler refreshes on return.
    state.refreshTimer = setTimeout(() => { if (!document.hidden && !state.closeSheet) render(); }, REFRESH_MS);
  }
}

async function main() {
  state.me = await loadMe();
  await loadStrings(state.me ? state.me.language : telegramLanguage());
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
  const joinMatch = JOIN_PARAM.exec(startParam || (query.has("join") ? `join_${query.get("join")}` : ""));
  state.registrationInvite = joinMatch?.[1] || "";
  document.getElementById("context-help").addEventListener("click", () => openHelp(currentRoute()));
  if (ADMIN_TABS.includes(query.get("tab"))) state.adminTab = query.get("tab");
  if (query.get("view") === "actions" && state.me && canAnywhere("audit.view")) state.historyView = "actions";
  if (query.get("mode") === "takeover" && canTakeOver()) state.takeover = true; // the DSVR button of the bot
  if (joinMatch && canBook()) location.hash = "#/bands";
  else if (ROUTES.includes(query.get("screen")) && !ROUTES.includes(location.hash.replace(/^#\/?/, "").split("/")[0])) {
    location.hash = `#/${query.get("screen")}`; // Telegram fills the hash with its own launch data, so only a route counts
  }
  window.addEventListener("hashchange", () => { closeSheet(); render(); });
  document.addEventListener("visibilitychange", async () => {
    if (document.hidden || state.closeSheet || state.tourRunning) return;
    const prior = state.me;
    if (prior && prior.status !== "approved") {
      state.me = await loadMe() || prior;
      if (state.me.tour_pending && canBook()) {
        await render();
        startTour();
        return;
      }
    }
    if (currentRoute() === "schedule") render();
  });
  await render();
  if (state.sessionExpired) toast(t("webapp.error.session"), true);
  if (query.get("mode") === "help") openHelp();
  else if (joinMatch && canBook()) openJoinForm(joinMatch[1]);
  else if (state.me && (!state.me.registered || (state.me.status === "pending" && !state.me.profile_completed))) registrationForm();
  else if (state.me?.tour_pending && canBook()) startTour();
}
