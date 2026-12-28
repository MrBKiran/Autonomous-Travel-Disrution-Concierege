"use strict";
// Provider data is untrusted, so every value is set with textContent.

const $ = (id) => document.getElementById(id);
let airports = {};
let lastRendered = "";
let showAll = false;

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "onclick") node.addEventListener("click", v);
    else if (k === "class") node.className = v;
    else node.setAttribute(k, v);
  }
  node.append(...children.filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

const city = (code) => airports[code]?.city ?? code;
const when = (iso, code) => new Intl.DateTimeFormat("en-GB", {
  timeZone: airports[code]?.tz ?? "UTC", weekday: "short", day: "numeric", month: "short",
  hour: "2-digit", minute: "2-digit",
}).format(new Date(iso));
const sameTime = (a, b) => new Date(a).getTime() === new Date(b).getTime();
const day = (isoDate) => new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", timeZone: "UTC" })
  .format(new Date(isoDate));
const money = (n) => "$" + Math.round(n).toLocaleString("en-US");

async function post(url, body) {
  $("error").textContent = "";
  const res = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" },
    body: body ? JSON.stringify(body) : undefined });
  if (!res.ok) $("error").textContent = (await res.json().catch(() => ({}))).detail ?? "Something went wrong";
  showAll = false;
  await refresh(true);
}

const findStatus = (seg, statuses) =>
  Object.values(statuses).find((s) => s.flight_no === seg.flight_no && sameTime(s.departs, seg.departs));

function statusBadge(seg, statuses) {
  const st = findStatus(seg, statuses);
  if (!st || st.state === "scheduled") return el("span", { class: "badge good" }, "On time");
  const kind = st.state === "cancelled" ? "bad" : "warn";
  return el("span", { class: `badge ${kind}` }, st.state[0].toUpperCase() + st.state.slice(1));
}

function expected(seg, statuses) {
  const st = findStatus(seg, statuses);
  if (st?.state !== "delayed" || !st.estimated_departure) return null;
  return el("div", { class: "small badge warn" }, `Now expected to leave ${when(st.estimated_departure, seg.origin)}`);
}

function renderTrip(trip, statuses) {
  $("greeting").textContent = `${trip.member.given_name}'s trip to ${city(trip.segments.at(-1).destination)}`;
  $("tier").textContent = `${trip.member.tier} card`;
  $("itinerary").replaceChildren(...trip.segments.map((s) => el("li", {},
    el("div", { class: "row" }, el("strong", {}, `${s.flight_no}  ${city(s.origin)} to ${city(s.destination)}`),
      statusBadge(s, statuses)),
    el("div", { class: "muted small" }, `Departs ${when(s.departs, s.origin)} · arrives ${when(s.arrives, s.destination)}` +
      (s.booking_ref ? ` · ref ${s.booking_ref}` : "")),
    expected(s, statuses))));
  $("hotels").replaceChildren(...trip.hotels.map((h) => el("div", { class: "hotel" },
    el("strong", {}, h.name),
    el("div", { class: "muted small" }, `${day(h.check_in)} to ${day(h.check_out)} · ref ${h.booking_ref}` +
      (h.late_arrival ? ` · late arrival ${when(h.late_arrival, h.airport)}` : "")))));
}

const HEADLINES = {
  resolved: "You're rebooked", needs_approval: "Your approval is needed",
  escalated: "A travel specialist has your case", kept: "Staying on your delayed flight", rebooking: "Rebooking now", detected: "Disruption detected",
};

function renderCase(c) {
  for (const id of ["alert", "options-card", "timeline-card"]) $(id).hidden = !c;
  if (!c) return;
  const alert = $("alert");
  alert.className = `alert ${c.status}`;
  alert.replaceChildren(...[
    el("h2", {}, HEADLINES[c.status]),
    el("p", {}, c.disruption.detail + "."),
    c.reason && el("p", { class: "muted" }, c.reason),
    ...c.hotel_actions.map((t) => el("p", {}, t)),
    c.status === "resolved" && el("p", {}, c.member_cost ? `You pay ${money(c.member_cost)}.` : "No cost to you."),
    c.status === "needs_approval" && el("p", {}, "Nothing is booked yet. Pick an option below."),
    c.status === "escalated" && el("p", {}, "Your current booking is unchanged."),
  ].filter(Boolean));

  const open = ["resolved", "needs_approval", "kept"].includes(c.status);
  const list = showAll ? c.options : c.options.slice(0, 4);
  $("options-card").hidden = !c.options.length;
  $("options").replaceChildren(...list.map((e) => {
    const o = e.option, first = o.segments[0], last = o.segments.at(-1);
    const chosen = o.id === c.chosen_option_id;
    const gone = new Date(first.departs) <= new Date();
    return el("div", { class: "option" },
      el("div", { class: "row" },
        el("strong", {}, o.segments.map((s) => s.flight_no).join(" + ")),
        el("span", { class: `badge ${chosen ? "good" : e.violations.length ? "warn" : ""}` },
          chosen ? "Your booking" : e.violations.length ? "Outside card limits" : "Covered")),
      el("div", { class: "small" }, `${when(first.departs, first.origin)} to ${when(last.arrives, last.destination)} · ` +
        `${o.segments.length === 1 ? "non-stop" : "via " + city(first.destination)} · fare difference ${money(o.price)}`),
      e.violations.length > 0 && el("div", { class: "muted small" }, e.violations.join("; ")),
      !chosen && open && e.approvable && !gone && el("button", {
        onclick: (ev) => { ev.target.disabled = true; post(`/api/cases/${c.id}/choose`, { option_id: o.id }); },
      }, e.violations.length ? "Approve this option" : "Switch to this"));
  }), ...(c.options.length > list.length
    ? [el("button", { onclick: () => { showAll = true; refresh(true); } }, `Show all ${c.options.length}`)] : []));

  $("timeline").replaceChildren(...c.timeline.map((t) => el("li", {},
    el("time", {}, new Date(t.at).toLocaleTimeString("en-GB")), el("span", {}, t.text))));
}

async function refresh(force = false) {
  let state;
  try {
    state = await (await fetch("/api/state")).json();
  } catch {
    $("error").textContent = "Can't reach the concierge. Retrying.";
    return;
  }
  const snapshot = JSON.stringify(state);
  if (!force && snapshot === lastRendered) return;
  lastRendered = snapshot;
  airports = state.airports;
  const trip = state.trips[0];
  renderTrip(trip, state.statuses);
  renderCase(state.cases.filter((c) => c.trip_id === trip.id).at(-1));
  const inbox = state.notifications.filter((n) => n.channel !== "email");
  $("messages").replaceChildren(...(inbox.length ? inbox.map((n) => el("div", { class: "message" },
    el("div", { class: "row" }, el("strong", {}, n.title),
      el("span", { class: `badge ${n.delivered ? "" : "bad"}` },
        (n.channel === "sms" ? "Text message" : "In app") + (n.delivered ? "" : " (failed)"))),
    el("p", { class: "small" }, n.body))) : [el("p", { class: "muted" }, "No messages yet.")]));
  $("demo").hidden = !Object.keys(state.scenarios).length;
  $("scenarios").replaceChildren(
    ...Object.entries(state.scenarios).map(([key, label]) => el("button", { onclick: () => post(`/api/demo/${key}`) }, label)),
    el("button", { onclick: () => post("/api/demo/reset") }, "Reset"));
  $("modes").textContent = "Connected: " + Object.entries(state.modes).map(([k, v]) => `${k} ${v}`).join(", ");
}

refresh();
setInterval(refresh, 2000);
