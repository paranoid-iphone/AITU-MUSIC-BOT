"use strict";

function actionButton(text, run, primary = false) {
  const button = el("button", { type: "button", className: primary ? "btn" : "btn secondary", text });
  button.addEventListener("click", run);
  return button;
}

function memberLink(id, label) {
  if (!id || !label) return label;
  const button = el("button", { type: "button", className: "text-link", text: label });
  button.addEventListener("click", async () => {
    try {
      const person = await api(`/people/${id}`);
      if (person.can_moderate) {
        openPersonSheet(person);
        return;
      }
      openSheet([
        el("h2", { text: personName(person) }),
        detailRow(t("webapp.profile.username"), person.telegram_username ? `@${person.telegram_username}` : ""),
        detailRow(t("webapp.profile.study_group"), person.study_group),
        detailRow(t("webapp.nav.bands"), person.bands.join(", ")),
        person.telegram_username ? actionButton(t("webapp.card.write"), () => openTelegramUser(person.telegram_username), true) : null,
      ]);
    } catch (failure) {
      toast(loadFailureText(failure), true);
    }
  });
  return button;
}

function alternateDetail(label, value) {
  return value ? el("div", { className: "row" }, [el("span", { text: label }), value]) : null;
}

function languageSelector(value, change) {
  const select = el("select", { "aria-label": t("webapp.member.language") }, [
    el("option", { value: "kz", text: "Қазақша" }),
    el("option", { value: "ru", text: "Русский" }),
    el("option", { value: "en", text: "English" }),
  ]);
  select.value = value;
  select.addEventListener("change", () => change(select.value));
  return select;
}

function profileFields(values) {
  return [
    textField(t("webapp.member.first"), "profile-first", values.first_name || "", 100),
    textField(t("webapp.member.last"), "profile-last", values.last_name || "", 100),
    textField(t("webapp.profile.study_group"), "profile-study", values.study_group || "", 50),
  ];
}

async function registrationForm() {
  const me = state.me;
  if (!me) return;
  const invite = state.registrationInvite;
  let band = null;
  if (invite) {
    try {
      band = await api(`/register/invite?code=${encodeURIComponent(invite)}`);
    } catch (_) {
      toast(t("webapp.member.bad_invite"), true);
    }
  }
  const draft = { ...me, language: state.onboardingLanguage || me.language };
  let step = 1;
  function show() {
    if (step === 1) {
      const fields = profileFields(draft);
      const problem = el("div", { className: "form-error", role: "alert" });
      const next = actionButton(t("webapp.member.next"), () => {
        [draft.first_name, draft.last_name, draft.study_group] = fields.map(({ input }) => input.value.trim());
        if (![draft.first_name, draft.last_name].every((name) => /\p{L}/u.test(name) && /^[\p{L}\p{M} '’\-]+$/u.test(name)) || !draft.study_group) {
          problem.textContent = t("webapp.member.invalid_profile");
          return;
        }
        step = 2;
        show();
      }, true);
      openSheet([
        languageSelector(draft.language, async (value) => {
          [draft.first_name, draft.last_name, draft.study_group] = fields.map(({ input }) => input.value);
          draft.language = state.onboardingLanguage = value;
          await loadStrings(value);
          document.documentElement.lang = value === "kz" ? "kk" : value;
          renderChrome(currentRoute());
          show();
        }),
        el("h2", { text: t("webapp.member.register") }),
        ...fields.map(({ field }) => field),
        problem, next,
      ]);
      return;
    }
    const choice = el("select", {}, ["solo", "create", "join"].map((mode) =>
      el("option", { value: mode, text: t(`webapp.member.${mode}`) })
    ));
    if (band) choice.value = "join";
    const code = textField(t("webapp.bands.code"), "reg-code", band ? invite : "", 30);
    const name = textField(t("webapp.member.band_name"), "reg-band");
    const instrument = textField(t("webapp.concert.instrument"), "reg-instrument", "", 80);
    const problem = el("div", { className: "form-error", role: "alert" });
    function toggleFields() {
      code.field.hidden = Boolean(band) || choice.value !== "join";
      name.field.hidden = choice.value !== "create";
      instrument.field.hidden = choice.value === "solo";
    }
    choice.addEventListener("change", toggleFields);
    toggleFields();
    const sendForm = actionButton(band ? fill("webapp.member.join_named", { band: band.name }) : t("webapp.member.submit"), async () => {
      problem.textContent = "";
      sendForm.disabled = true;
      try {
        await api("/register", {
          method: "POST", body: {
            first_name: draft.first_name, last_name: draft.last_name, study_group: draft.study_group,
            language: draft.language, band_choice: choice.value, band_name: name.input.value,
            invite_code: code.input.value, instrument_role: instrument.input.value,
          },
        });
        state.me = await loadMe();
        closeSheet();
        toast(t("webapp.member.submitted"));
        await render();
      } catch (failure) {
        problem.textContent = failure.status === 404 ? t("webapp.member.bad_invite") : sessionAwareMessage(failure, "webapp.member.invalid_profile");
        sendForm.disabled = false;
      }
    }, true);
    openSheet([
      el("h2", { text: t("webapp.nav.bands") }),
      band ? notice(band.name) : choice,
      code.field, name.field, instrument.field, problem,
      sheetActions(sendForm, actionButton(t("webapp.member.back"), () => { step = 1; show(); })),
    ]);
  }
  show();
}

function registrationNotice() {
  const me = state.me;
  if (!me || me.status === "approved") return null;
  if (me.status === "banned") return notice(t("webapp.select.hint_readonly"));
  const pending = me.status === "pending" && me.profile_completed;
  const text = pending ? t("webapp.member.pending") : me.status === "rejected"
    ? t("webapp.status.rejected") : t("webapp.member.register");
  return el("section", { className: "card onboarding" }, [
    el("h2", { text }), me.registration_band ? el("div", { text: me.registration_band }) : null,
    me.moderation_reason ? el("div", { text: me.moderation_reason }) : null,
    actionButton(t(pending ? "webapp.member.edit" : "webapp.member.register"), registrationForm, !pending),
  ]);
}

function profileActions() {
  const me = state.me;
  if (!me || !canBook()) return [registrationNotice(), actionButton(t("webapp.help.title"), () => openHelp())];
  const fields = profileFields(me);
  return [
    !me.first_name || !me.last_name ? notice(t("webapp.member.incomplete")) : null,
    el("section", { className: "card" }, [
      actionButton(t("webapp.member.edit"), () => openBandForm({
        title: t("webapp.profile.title"), fields,
        submitLabel: t("webapp.edit.save"), errorKey: "webapp.member.invalid_profile", doneKey: "webapp.edit.saved",
        run: async ([first_name, last_name, study_group]) => {
          if (!first_name || !last_name || !study_group) throw new Error("Incomplete profile");
          await api("/me", { method: "PUT", body: { first_name, last_name, study_group } });
          state.me = await loadMe();
        },
      })),
      el("label", {}, [t("webapp.member.language"), languageSelector(me.language, async (language) => {
        try {
          await api("/me", { method: "PUT", body: { language } });
          state.me.language = language;
          await loadStrings(language);
        } catch (failure) {
          toast(loadFailureText(failure), true);
        }
        render();
      })]),
      actionButton(t("webapp.member.notifications"), openNotificationSettings),
      actionButton(t("webapp.member.notices"), openNotices),
      actionButton(t("webapp.help.title"), () => openHelp()),
    ]),
  ];
}

const reminderTimes = [15, 30, 60, 120, 180, 1440];

function openNotificationSettings() {
  const preferences = state.me.notifications;
  function check(label, selected, into) {
    const input = el("input", { type: "checkbox" });
    input.checked = selected;
    into.append(el("label", { className: "check-row" }, [input, label]));
    return input;
  }
  const form = el("div", { className: "form" }, el("h2", { text: t("webapp.member.notifications") }));
  const enabled = check(t("webapp.member.notifications"), preferences.enabled, form);
  const bands = check(t("webapp.nav.bands"), preferences.bands, form);
  const reminders = check(t("webapp.member.reminders"), preferences.reminders, form);
  const times = el("fieldset", {}, el("legend", { text: t("webapp.member.reminder_times") }));
  const options = reminderTimes.map((minutes) => check(formatMinutes(minutes), (preferences.reminder_minutes || [120]).includes(minutes), times));
  const update = () => { times.disabled = !enabled.checked || !reminders.checked; bands.disabled = reminders.disabled = !enabled.checked; };
  enabled.addEventListener("change", update);
  reminders.addEventListener("change", update);
  update();
  const problem = el("div", { className: "form-error", role: "alert" });
  const save = actionButton(t("webapp.edit.save"), async () => {
    const body = { enabled: enabled.checked, bands: bands.checked, reminders: reminders.checked,
      reminder_minutes: reminderTimes.filter((_, index) => options[index].checked) };
    if (body.enabled && body.reminders && !body.reminder_minutes.length) {
      problem.textContent = t("webapp.member.pick_time");
      return;
    }
    save.disabled = true;
    try {
      await api("/me/notifications", { method: "PUT", body });
      state.me.notifications = body;
      closeSheet();
      toast(t("webapp.edit.saved"));
    } catch (failure) {
      problem.textContent = sessionAwareMessage(failure, "webapp.error.save");
      save.disabled = false;
    }
  }, true);
  form.append(times, problem, save);
  openSheet([form]);
}

async function openNotices() {
  try {
    const { items } = await api("/design/notices");
    openSheet([
      el("h2", { text: t("webapp.member.notices") }),
      ...items.map((item) => {
        const entry = el("article", { className: "card" }, [
          el("p", { text: item.text }),
          el("a", { href: `#/${item.screen}`, text: t(`webapp.nav.${item.screen}`) }),
        ]);
        if (canBook()) entry.append(actionButton(t("webapp.member.dismiss"), async () => {
          try {
            await api(`/design/notices/${item.id}`, { method: "DELETE" });
            entry.remove();
          } catch (failure) {
            toast(loadFailureText(failure), true);
          }
        }));
        return entry;
      }),
      items.length ? null : notice(t("webapp.member.no_notices")),
    ]);
  } catch (failure) {
    toast(loadFailureText(failure), true);
  }
}

const helpTopics = ["schedule", "limits", "mine", "contact", "bands", "concerts", "history", "notifications"];
const helpRoute = { me: "notifications", admin: "limits" };

function openHelp(route = "") {
  const topic = helpRoute[route] || route;
  const nodes = helpTopics.map((name) => {
    const detail = el("details", {}, [
      el("summary", { text: t(`webapp.help.${name}`) }),
      el("ol", {}, t(`webapp.help.${name}.steps`).split("|").map((text) => el("li", { text }))),
    ]);
    detail.open = name === topic;
    return detail;
  });
  openSheet([
    el("h2", { text: t("webapp.help.title") }),
    ...nodes,
    canBook() ? actionButton(t("webapp.help.tour"), () => { closeSheet(); startTour(); }, true) : null,
    state.me?.support_username ? actionButton(t("webapp.help.contact_admin"), () => openTelegramUser(state.me.support_username)) : null,
  ]);
}

const tourSteps = [
  ["schedule", "td.free", "free"], ["schedule", ".event:not(.mine):not(.staff)", "contact"],
  ["schedule", "td.unavailable", "unavailable"], ["mine", ".card", "mine"],
  ["concerts", ".concert-nav", "concerts"], ["bands", ".band-entry", "bands"],
  ["me", ".profile-actions", "notifications"], ["me", "#context-help", "help"],
];

async function startTour() {
  if (state.tourRunning) return;
  state.tourRunning = true;
  for (const [route, selector, key] of tourSteps) {
    if (currentRoute() !== route) {
      history.replaceState(null, "", `#/${route}`);
      await render();
    }
    const target = document.querySelector(selector);
    if (!target) continue;
    target.classList.add("tour-target");
    target.scrollIntoView({ block: "nearest", inline: "nearest" });
    const advance = await new Promise((resolve) => {
      const panel = el("aside", { className: "tour-panel", role: "region", "aria-label": t("webapp.help.tour") }, [
        el("p", { text: t(`webapp.tour.${key}`) }),
        sheetActions(
          actionButton(t("webapp.member.next"), () => { panel.remove(); resolve(true); }, true),
          actionButton(t("webapp.tour.finish"), () => { panel.remove(); resolve(false); }),
        ),
      ]);
      document.body.append(panel);
      panel.querySelector("button").focus({ preventScroll: true });
    });
    target.classList.remove("tour-target");
    if (!advance) break;
  }
  state.tourRunning = false;
  if (state.me.tour_pending) {
    try {
      await api("/me/tour", { method: "POST" });
      state.me.tour_pending = false;
    } catch (failure) {
      toast(loadFailureText(failure), true);
    }
  }
}

function bandDetailView(band) {
  const bookings = band.bookings || [];
  const view = el("div", {}, [
    el("a", { href: "#/bands", text: t("webapp.nav.bands") }),
    el("section", { className: "card" }, [
      el("h2", { text: band.name }),
      detailRow(t("webapp.bands.members"), String(band.members.length)),
      detailRow(t("webapp.nav.mine"), String(bookings.length)),
      detailRow(t("webapp.nav.concerts"), String((band.numbers || []).length)),
      sheetActions(
        actionButton(t("webapp.select.book"), () => { state.preferredBand = band.id; location.hash = "#/schedule"; }, true),
        band.invite_code ? actionButton(t("webapp.bands.link_share"), () => {
          const link = inviteLink(band.invite_code);
          if (link) shareInvite(band, link);
          else copyText(band.invite_code);
        }) : null,
      ),
    ]),
    ...bookings.map((booking) => actionButton(
      [bookingWhen(booking), booking.song_title].filter(Boolean).join(" · "), () => openBookingCard(booking),
    )),
    ...(band.numbers || []).map((number) => el("a", { className: "card band-entry", href: `#/concerts/${number.event_id}`, text: number.song_title })),
  ]);
  const management = el("details", {}, [
    el("summary", { text: t(band.can_manage ? "webapp.member.manage" : "webapp.bands.members") }),
    bandCard(band),
  ]);
  management.open = !band.can_manage;
  view.append(management);
  return view;
}

function hoursView(data) {
  const current = state.hoursOffset || 0;
  const weeks = el("select", { "aria-label": t("webapp.member.week") }, Array.from({ length: 4 }, (_, offset) => el("option", {
    value: offset, text: offset ? fill("webapp.member.weeks_ago", { count: offset }) : t("webapp.member.this_week"),
  })));
  weeks.value = String(current);
  weeks.addEventListener("change", () => { state.hoursOffset = Number(weeks.value); render(); });
  return el("section", { className: "card" }, [
    weeks,
    el("h3", { text: `${data.start} – ${data.end}` }),
    detailRow(t("webapp.member.average"), formatMinutes(Math.round(data.average))),
    ...data.people.map((person) => el("details", {}, [
      el("summary", { text: `${person.name} · ${formatMinutes(person.minutes)}` }),
      memberLink(person.telegram_id, person.name),
      person.double_average ? notice(t("webapp.member.double_average")) : null,
      person.personal_at_band_limit ? notice(t("webapp.member.personal_exhausted")) : null,
      detailRow(t("webapp.form.personal"), formatMinutes(person.personal)),
      ...Object.values(person.bands).map((band) => detailRow(band.name, formatMinutes(band.minutes))),
      ...person.bookings.map((row) => el("div", { className: "meta", text: [
        row.date, `${row.start.slice(0, 5)}–${row.end.slice(0, 5)}`, row.band, row.song_title,
      ].filter(Boolean).join(" · ") })),
    ])),
  ]);
}

function roleDetails(role) {
  const permissions = (role.permissions || []).map(permissionLabel).join(" · ");
  const summary = el("summary", { className: "badge", title: permissions, text: `${roleLabel(role)} ⓘ` });
  return el("details", { className: "role-details" }, [summary, el("div", { text: permissions })]);
}
