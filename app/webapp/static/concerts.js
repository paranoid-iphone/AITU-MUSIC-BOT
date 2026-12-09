"use strict";

const instruments = ["vocals", "guitar", "bass", "drums", "keys"];

function labeledInput(key, id, type, value = "", attrs = {}) {
  return inputField(t(key), id, { type, ...attrs }, value);
}

function concertAction(title, path, body = {}, method = "POST") {
  return actionButton(title, async () => {
    try {
      await api(path, { method, body });
      render();
    } catch (failure) {
      toast(sessionAwareMessage(failure, "webapp.error.save"), true);
    }
  });
}

function concertForm(title, fields, run, submit = t("webapp.edit.save")) {
  openBandForm({ title, fields, run, submitLabel: submit, errorKey: "webapp.error.save", doneKey: "webapp.edit.saved" });
}

function createConcertForm() {
  const title = textField(t("webapp.concert.title"), "concert-title");
  title.required = true;
  const date = labeledInput("webapp.edit.date", "concert-date", "date");
  date.required = true;
  const fields = [
    title, date, labeledInput("webapp.edit.start", "concert-start", "time"),
    textField(t("webapp.concert.location"), "concert-location"),
    labeledInput("webapp.concert.deadline", "concert-deadline", "date"),
    labeledInput("webapp.concert.dress_start", "concert-dress-start", "datetime-local"),
    labeledInput("webapp.concert.dress_end", "concert-dress-end", "datetime-local"),
    ...instruments.map((instrument) => labeledInput(`webapp.instrument.${instrument}`, `concert-limit-${instrument}`, "number", "", { min: "0", max: "99" })),
  ];
  fields[7].field.prepend(el("p", { text: t("webapp.concert.limits") }));
  concertForm(t("webapp.concert.create"), fields, async ([name, event_date, start_time, location, deadline, dressStart, dressEnd, ...limits]) => {
    const { id } = await api("/concerts", { method: "POST", body: {
      title: name, event_date, start_time: start_time || null, location: location || null, submission_deadline: deadline || null,
      dress: dressStart || dressEnd ? { start: dressStart, end: dressEnd } : null,
      limits: Object.fromEntries(instruments.map((key, index) => [key, Number(limits[index])])),
    } });
    locationToConcert(id);
  });
}

function locationToConcert(id) {
  location.hash = `#/concerts/${id}`;
}

function concertLink(concert) {
  return el("a", { className: "card band-entry", href: `#/concerts/${concert.id}` }, [
    el("strong", { text: concert.title }),
    el("div", { className: "meta", text: [concert.event_date, concert.start_time?.slice(0, 5), concert.location, t(`webapp.concert.stage.${concert.stage}`)].filter(Boolean).join(" · ") }),
  ]);
}

function concertNav(pane) {
  const nav = el("nav", { className: "concert-nav segments" });
  const tabs = [["", "webapp.nav.concerts"], ["history", "webapp.concert.history"]];
  if (can("events.manage")) tabs.push(["past", "webapp.concert.past"]);
  for (const [key, label] of tabs) {
    const current = key === pane || (!key && /^\d+$/.test(pane));
    nav.append(el("a", {
      href: key ? `#/concerts/${key}` : "#/concerts", className: `segment${current ? " active" : ""}`,
      ...(current ? { "aria-current": "page" } : {}), text: t(label),
    }));
  }
  return nav;
}

async function renderConcerts(screen, token) {
  document.getElementById("meta").textContent = "";
  if (!canBook()) {
    screen.replaceChildren(registrationNotice() || notice(t("webapp.select.hint_readonly")));
    return;
  }
  const pane = location.hash.split("/")[2] || "";
  const nav = concertNav(pane);
  if (pane === "history") {
    await renderPersonalHistory(screen, token, nav);
    return;
  }
  if (/^\d+$/.test(pane)) {
    const concert = await api(`/concerts/${pane}`);
    if (token === state.renderToken) screen.replaceChildren(nav, concertDetail(concert));
    return;
  }
  const { concerts } = await api(pane === "past" ? "/admin/concerts/past" : "/concerts");
  if (token !== state.renderToken) return;
  screen.replaceChildren(nav,
    ...(can("events.manage") && pane !== "past" ? [actionButton(t("webapp.concert.create"), createConcertForm, true)] : []),
    ...concerts.map(concertLink),
    ...(concerts.length ? [] : [notice(t("webapp.concert.empty"))]),
  );
}

function concertDetail(concert) {
  const path = `/concerts/${concert.id}`;
  const box = el("div", { className: "concert-detail" }, [
    el("h2", { text: concert.title }),
    el("div", { className: "meta", text: [concert.event_date, concert.start_time?.slice(0, 5), concert.location].filter(Boolean).join(" · ") }),
    concert.submission_deadline ? detailRow(t("webapp.concert.deadline"), concert.submission_deadline) : null,
  ]);
  const stages = ["submission", "selection", "published", "rehearsal", "performance"];
  const current = concert.event_date < concert.today ? 4 : concert.order.length ? 3 : stages.indexOf(concert.stage);
  if (current >= 0) box.append(el("ol", { className: "stage-list" }, stages.map((stage, index) =>
    el("li", { text: t(`webapp.concert.stage.${stage}`), ...(index === current ? { "aria-current": "step" } : {}) })
  )));
  if (concert.stage === "submission") {
    box.append(actionButton(t("webapp.concert.submit"), () => submitNumber(concert), true));
    if (concert.manage) box.append(concertAction(t("webapp.concert.start_selection"), `${path}/stage`));
  }
  if (concert.manage) {
    const actions = [actionButton(t("webapp.concert.roster"), () => openRoster(concert))];
    if (concert.stage === "selection") {
      const publish = concertAction(t("webapp.concert.publish"), `${path}/publish`);
      publish.disabled = concert.applications.some((item) => !["accepted", "rejected"].includes(item.decision));
      actions.push(publish);
    }
    box.append(sheetActions(...actions));
  }
  for (const item of concert.applications) box.append(numberCard(concert, item));
  const dress = el("section", { className: "card" }, [
    el("h3", { text: t("webapp.concert.dress") }),
    el("div", { text: concert.dress_start ? dressTime(concert) : t("webapp.concert.dress_unscheduled") }),
    concert.manage && stages.includes(concert.stage) ? actionButton(t("webapp.concert.schedule_dress"), () => dressForm(concert)) : null,
  ]);
  box.append(dress);
  if (concert.order.length) box.append(orderView(concert.order, concert.my_applications));
  if (concert.manage && concert.stage === "published" && concert.draft_order.length) box.append(editOrder(concert));
  return box;
}

function numberCard(concert, item) {
  const stateKey = item.decision || (concert.stage === "submission" ? "submitted" : "review");
  const path = `/concerts/${concert.id}/applications/${item.id}`;
  const card = el("article", { className: "card" }, [
    el("h3", { text: item.song_title || t("webapp.member.rehearsal") }),
    el("div", { className: "meta", text: item.band_name }),
    el("div", { className: `status${stateKey === "revise" ? " st-pending" : ""}`, text: t(`webapp.concert.decision.${stateKey}`) }),
    item.comment ? el("p", { text: item.comment }) : null,
    /^https?:\/\//.test(item.video_url || "") ? el("a", { href: item.video_url, target: "_blank", rel: "noopener noreferrer", text: t("webapp.concert.video") }) : null,
    el("ul", {}, item.members.map((member) => el("li", {}, [
      memberLink(member.telegram_id, personName(member)), " · ", t(`webapp.instrument.${member.instrument}`, member.instrument),
    ]))),
  ]);
  if (concert.manage && concert.stage === "selection") card.append(sheetActions(
    ...["accepted", "revise", "rejected"].map((status) => actionButton(t(`webapp.concert.decision.${status}`), () => {
      const comment = textField(t("webapp.concert.comment"), "decision-comment", item.comment || "", 500);
      concertForm(t(`webapp.concert.decision.${status}`), [comment], ([value]) => api(`/concerts/${concert.id}/decision`, {
        method: "POST", body: { application_id: item.id, status, comment: value },
      }));
    })),
  ));
  if (item.decision === "revise" && concert.stage === "selection" && concert.my_applications.includes(item.id)) {
    card.append(actionButton(t("webapp.concert.resubmit"), () => {
      const video = labeledInput("webapp.concert.video", "new-video", "url");
      video.required = true;
      concertForm(t("webapp.concert.resubmit"), [video], ([video_url]) => api(`${path}/resubmit`, { method: "POST", body: { video_url } }));
    }));
  }
  return card;
}

async function submitNumber(concert) {
  try {
    const { bands } = await api("/bands");
    const eligible = bands.filter((band) => band.members.some((member) => member.is_me && member.is_owner));
    if (!eligible.length) {
      openSheet([notice(t("webapp.concert.no_band"))]);
      return;
    }
    const band = el("select", { id: "performance-band" }, eligible.map((row) => el("option", { value: row.id, text: row.name })));
    const song = textField(t("webapp.form.song"), "number-song");
    const video = labeledInput("webapp.concert.video", "number-video", "url");
    const people = el("fieldset", {}, el("legend", { text: t("webapp.bands.members") }));
    const problem = el("div", { className: "form-error", role: "alert" });
    const sendNumber = actionButton(t("webapp.concert.submit"), async () => {
      const members = Object.fromEntries([...people.querySelectorAll("select[data-member]")].filter((input) => input.value).map((input) => [input.dataset.member, input.value]));
      if (!Object.keys(members).length || !song.input.value.trim() || !video.input.value.trim()) {
        problem.textContent = t("webapp.form.required");
        return;
      }
      sendNumber.disabled = true;
      try {
        await api(`/concerts/${concert.id}/applications`, {
          method: "POST",
          body: { band_id: Number(band.value), song_title: song.input.value.trim(), video_url: video.input.value.trim(), members },
        });
        closeSheet();
        render();
      } catch (failure) {
        problem.textContent = sessionAwareMessage(failure, "webapp.error.save");
        sendNumber.disabled = false;
      }
    }, true);
    async function showMembers() {
      const bandId = Number(band.value);
      const selectedBand = eligible.find((item) => item.id === bandId);
      sendNumber.disabled = true;
      people.replaceChildren(el("legend", { text: t("webapp.bands.members") }));
      try {
        const { usage } = await api(`/concerts/${concert.id}/usage/${bandId}`);
        if (Number(band.value) !== bandId) return;
        for (const member of selectedBand.members) {
          const choices = instruments.map((name) => {
            const limit = concert.limits[name];
            const used = usage[member.id]?.[name] || 0;
            const label = t(`webapp.instrument.${name}`);
            return el("option", { value: name, text: limit ? `${label} · ${used}/${limit}` : label, ...(limit && used >= limit ? { disabled: "" } : {}) });
          });
          const instrument = el("select", { "data-member": member.id }, [
            el("option", { value: "", text: "—" }), ...choices,
          ]);
          people.append(el("label", {}, [member.name, instrument]));
        }
        sendNumber.disabled = false;
      } catch (failure) {
        problem.textContent = loadFailureText(failure);
      }
    }
    band.addEventListener("change", showMembers);
    openSheet([el("h2", { text: t("webapp.concert.submit") }), el("label", {}, [t("webapp.form.who"), band]), song.field, video.field, people, problem, sendNumber]);
    await showMembers();
  } catch (failure) {
    toast(loadFailureText(failure), true);
  }
}

function dressTime(concert) {
  return `${concert.dress_start.slice(0, 10)} · ${concert.dress_start.slice(11, 16)}–${concert.dress_end.slice(11, 16)}`;
}

function dressForm(concert) {
  const date = labeledInput("webapp.edit.date", "dress-date", "date", concert.dress_start?.slice(0, 10) || concert.event_date);
  const start = labeledInput("webapp.edit.start", "dress-start", "time", concert.dress_start?.slice(11, 16));
  const end = labeledInput("webapp.edit.end", "dress-end", "time", concert.dress_end?.slice(11, 16));
  for (const field of [date, start, end]) field.required = true;
  if (concert.start_time && timeToMinutes(concert.start_time) >= 180) date.field.append(actionButton(t("webapp.concert.same_day"), () => {
    date.input.value = concert.event_date;
    start.input.value = minutesToTime(timeToMinutes(concert.start_time) - 180);
    end.input.value = minutesToTime(timeToMinutes(concert.start_time) - 60);
  }));
  concertForm(t("webapp.concert.dress"), [date, start, end], ([day, from, to]) => api(`/concerts/${concert.id}/dress`, {
    method: "PUT", body: { start: `${day}T${from}`, end: `${day}T${to}` },
  }));
}

function placeSummary(order, ids) {
  return order.flatMap((item, index) => ids.includes(item.id) ? [index === 0
    ? fill("webapp.concert.place_first", { song: item.song_title })
    : fill("webapp.concert.place_after", { place: index + 1, song: item.song_title, previous: order[index - 1].song_title })
  ] : []);
}

function orderView(order, ids) {
  return el("section", { className: "card" }, [
    el("h3", { text: t("webapp.concert.order") }),
    ...placeSummary(order, ids).map((text) => el("div", { className: "summary", text })),
    el("ol", {}, order.map((item) => el("li", { text: `${item.song_title} · ${item.band_name}` }))),
  ]);
}

function dressBanner(concert) {
  return el("a", { href: `#/concerts/${concert.id}`, className: "dress-banner" }, [
    el("strong", { text: `${t("webapp.concert.dress")} · ${concert.title}` }),
    el("span", { text: dressTime(concert) }),
    ...placeSummary(concert.order, concert.my_applications).map((text) => el("span", { text })),
  ]);
}

function editOrder(concert) {
  const list = el("ol", { className: "order-edit" });
  const draft = [...concert.draft_order];
  const path = `/concerts/${concert.id}`;
  function repaint() {
    list.replaceChildren(...draft.map((item, index) => {
      const move = (direction) => {
        const destination = index + direction;
        [draft[index], draft[destination]] = [draft[destination], draft[index]];
        repaint();
      };
      const up = actionButton("↑", () => move(-1));
      up.setAttribute("aria-label", t("webapp.concert.move_up"));
      up.disabled = index === 0;
      const down = actionButton("↓", () => move(1));
      down.setAttribute("aria-label", t("webapp.concert.move_down"));
      down.disabled = index === draft.length - 1;
      return el("li", {}, [el("span", { text: item.song_title }), sheetActions(up, down)]);
    }));
  }
  repaint();
  return el("section", { className: "card" }, [
    el("h3", { text: t("webapp.concert.order") }), list,
    actionButton(t(concert.order.length ? "webapp.concert.order_update" : "webapp.concert.order_publish"), async () => {
      try {
        await api(`${path}/order-publish`, { method: "POST", body: { application_ids: draft.map((item) => item.id) } });
        render();
      } catch (failure) {
        toast(sessionAwareMessage(failure, "webapp.error.save"), true);
      }
    }, true),
  ]);
}

async function rawWebApp(path, options = {}) {
  const response = await fetch(`/webapp/api${path}`, { ...options, cache: "no-store", headers: { "X-Telegram-Init-Data": initData } });
  if (!response.ok) throw new ApiError(response.status, "");
  return response;
}

async function openRoster(concert) {
  const path = `/concerts/${concert.id}/dsvr`;
  try {
    const { people } = await api(path);
    openSheet([
      el("h2", { text: t("webapp.concert.roster") }),
      actionButton(t("webapp.concert.download"), async () => {
        try {
          const file = await (await rawWebApp(`${path}.xlsx`)).blob();
          const url = URL.createObjectURL(file);
          const anchor = el("a", { href: url, download: "dsvr.xlsx" });
          document.body.append(anchor);
          anchor.click();
          anchor.remove();
          setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch (failure) { toast(loadFailureText(failure), true); }
      }, true),
      ...people.map((person) => el("div", { className: `card${person.incomplete ? " needs-action" : ""}` }, [
        memberLink(person.telegram_id, personName(person)),
        el("div", { text: [person.study_group, ...person.instruments.map((name) => t(`webapp.instrument.${name}`, name))].filter(Boolean).join(" · ") }),
        person.incomplete ? actionButton(t("webapp.concert.request_name"), async () => {
          try {
            const { sent } = await api(`${path}/${person.telegram_id}/request-name`, { method: "POST" });
            toast(t(sent ? "webapp.member.submitted" : "webapp.member.notifications_off"));
          } catch (failure) { toast(loadFailureText(failure), true); }
        }) : null,
      ])),
    ]);
  } catch (failure) { toast(loadFailureText(failure), true); }
}

function historyText(item) {
  return [item.event_date, item.event_title, item.event_location, item.band_name, item.song_title,
    t(`webapp.instrument.${item.instrument_role}`, item.instrument_role)].filter(Boolean).join(" · ");
}

async function renderPersonalHistory(screen, token, nav) {
  const { items } = await api("/history");
  if (token !== state.renderToken) return;
  screen.replaceChildren(nav,
    sheetActions(
      actionButton(t("webapp.concert.add_history"), () => noteForm(), true),
      ...(items.length ? [actionButton(t("webapp.concert.copy_history"), () => copyText(items.map(historyText).join("\n")))] : []),
    ),
    ...items.map((item) => el("article", { className: "card" }, [
      el("h3", { text: item.event_title }),
      el("div", { text: historyText(item) }),
      item.source === "personal" ? sheetActions(
        actionButton(t("webapp.member.edit"), () => noteForm(item)),
        actionButton(t("webapp.concert.photos"), () => photoSheet(item)),
      ) : null,
    ])),
  );
}

function noteForm(item) {
  const fields = [
    textField(t("webapp.concert.title"), "history-title", item?.event_title),
    labeledInput("webapp.edit.date", "history-date", "date", item?.event_date),
    textField(t("webapp.concert.location"), "history-location", item?.event_location || ""),
    textField(t("webapp.concert.instrument"), "history-role", item?.instrument_role, 100),
  ];
  for (const index of [0, 1, 3]) fields[index].required = true;
  if (item) fields[3].field.append(actionButton(t("webapp.concert.delete_history"), () => openConfirm({
    title: t("webapp.concert.delete_history"), text: item.event_title, confirmLabel: t("webapp.concert.delete_history"),
    errorKey: "webapp.error.save", doneKey: "webapp.edit.saved",
    run: () => api(`/history/${item.id}`, { method: "DELETE" }),
  })));
  concertForm(t(item ? "webapp.member.edit" : "webapp.concert.add_history"), fields, ([title, event_date, location, role_at_event]) => api(
    item ? `/history/${item.id}` : "/history",
    { method: item ? "PATCH" : "POST", body: { title, event_date, location, role_at_event } },
  ));
}

function photoSheet(item) {
  const photos = el("div", { className: "history-photos" });
  const file = el("input", { type: "file", accept: "image/jpeg,image/png,image/webp", "aria-label": t("webapp.concert.photos") });
  async function display(id) {
    try {
      const blob = await (await rawWebApp(`/history/photos/${id}`)).blob();
      const url = URL.createObjectURL(blob);
      const image = el("img", { alt: t("webapp.concert.photos") });
      image.addEventListener("load", () => URL.revokeObjectURL(url), { once: true });
      image.src = url;
      const card = el("figure", {}, [image, actionButton(t("webapp.concert.delete_photo"), async () => {
        try {
          await api(`/history/photos/${id}`, { method: "DELETE" });
          item.photos = item.photos.filter((value) => value !== id);
          card.remove();
        } catch (failure) { toast(loadFailureText(failure), true); }
      })]);
      photos.append(card);
    } catch (failure) { toast(loadFailureText(failure), true); }
  }
  file.addEventListener("change", async () => {
    if (!file.files.length) return;
    const form = new FormData();
    form.append("file", file.files[0]);
    file.disabled = true;
    try {
      const reply = await rawWebApp(`/history/photos/${item.id}`, { method: "POST", body: form });
      const { id } = await reply.json();
      item.photos.push(id);
      await display(id);
    } catch (failure) { toast(sessionAwareMessage(failure, "webapp.concert.photo_error"), true); }
    finally { file.disabled = false; file.value = ""; }
  });
  openSheet([el("h2", { text: t("webapp.concert.photos") }), file, photos]);
  item.photos.forEach(display);
}
