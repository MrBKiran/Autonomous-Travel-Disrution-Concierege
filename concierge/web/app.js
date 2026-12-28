"use strict";
// Supplier and member data is untrusted, so every value is set with textContent.

const $ = (id) => document.getElementById(id);
let role = null;
let state = null;
let airports = {};
let currency = "USD";
let lastRendered = "";
let profileLoaded = false;
const keep = { allOptions: new Set(), nights: {}, hotels: {}, notes: {}, open: new Set() };

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (k === "class") node.className = v;
    else if (v !== false && v !== null && v !== undefined) node.setAttribute(k, v);
  }
  node.append(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
  return node;
}

/** A button for anything that spends money or removes something: tap twice. */
function sure(label, action, cls = "") {
  const button = el("button", { class: cls, type: "button" }, label);
  let armed = false;
  button.addEventListener("click", async () => {
    if (!armed) {
      armed = true;
      button.textContent = `Tap again to ${label.toLowerCase()}`;
      setTimeout(() => { armed = false; button.textContent = label; }, 4000);
      return;
    }
    button.disabled = true;
    await action();
    button.disabled = false;
    armed = false;
    button.textContent = label;
  });
  return button;
}

const city = (code) => airports[code]?.city ?? code;
const when = (iso, code) => new Intl.DateTimeFormat("en-GB", {
  timeZone: airports[code]?.tz, weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit",
}).format(new Date(iso));
const stamp = (iso) => new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })
  .format(new Date(iso));
const day = (isoDate) => new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short", timeZone: "UTC" })
  .format(new Date(isoDate));
const money = (n, code = currency) => new Intl.NumberFormat("en-US", {
  style: "currency", currency: code, maximumFractionDigits: 0 }).format(n);
const sameTime = (a, b) => new Date(a).getTime() === new Date(b).getTime();

function say(error, notice = "") {
  $("error").textContent = error;
  $("notice").textContent = notice;
  if (error || notice) window.scrollTo({ top: 0, behavior: "smooth" });
}

function explain(detail) {
  if (Array.isArray(detail)) return detail.map((d) => `${d.loc?.at(-1)}: ${d.msg.replace("Value error, ", "")}`).join(". ");
  return detail ?? "Something went wrong";
}

async function api(method, url, body) {
  const res = await fetch(url, {
    method,
    headers: { "Content-Type": "application/json", "X-Requested-With": "concierge" },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401 && url !== "/api/login") signedOut();
  if (!res.ok) throw new Error(explain(data.detail));
  return data;
}

/** Run a change, show what went wrong, then redraw. */
async function act(method, url, body, done = "") {
  say("");
  try {
    const result = await api(method, url, body);
    if (done) say("", done);
    await refresh(true);
    return result;
  } catch (err) {
    say(err.message);
    await refresh(true);
    return null;
  }
}

// ----- member: trips -----
const findStatus = (seg) => state.statuses.find((s) => s.flight_no === seg.flight_no && sameTime(s.departs, seg.departs));

function statusBadge(seg) {
  const st = findStatus(seg);
  if (!st || st.state === "scheduled") {
    return new Date(seg.departs) < new Date() ? el("span", { class: "badge" }, "Departed")
      : el("span", { class: "badge good" }, "No problems reported");
  }
  const kind = st.state === "cancelled" ? "bad" : "warn";
  return el("span", { class: `badge ${kind}` }, st.state[0].toUpperCase() + st.state.slice(1));
}

function legRow(seg) {
  const st = findStatus(seg);
  return el("li", {},
    el("div", { class: "row" }, el("strong", {}, `${seg.flight_no}  ${city(seg.origin)} to ${city(seg.destination)}`), statusBadge(seg)),
    el("div", { class: "muted small" }, `Departs ${when(seg.departs, seg.origin)} · arrives ${when(seg.arrives, seg.destination)}` +
      (seg.booking_ref ? ` · ref ${seg.booking_ref}` : "")),
    st?.state === "delayed" && st.estimated_departure &&
      el("div", { class: "small badge warn" }, `Now expected to leave ${when(st.estimated_departure, seg.origin)}`));
}

const HEADLINES = {
  resolved: "You're rebooked", needs_approval: "Your approval is needed", closed: "Handled by our travel desk",
  escalated: "A travel specialist has your case", kept: "Staying on your delayed flight",
  rebooking: "Rebooking now", detected: "Disruption detected",
};

function caseView(c) {
  const canChoose = ["resolved", "needs_approval", "kept"].includes(c.status);
  const all = keep.allOptions.has(c.id);
  const list = all ? c.options : c.options.slice(0, 4);
  return [
    el("div", { class: `alert ${c.status}`, "aria-live": "polite" },
      el("h2", {}, HEADLINES[c.status]),
      el("p", {}, c.disruption.detail + "."),
      c.reason && el("p", { class: "muted" }, c.reason),
      c.member_actions.map((t) => el("p", { class: "todo" }, "To do: " + t)),
      c.hotel_actions.map((t) => el("p", {}, t)),
      c.status === "resolved" && el("p", {}, c.member_cost ? `You pay ${money(c.member_cost)}.` : "No cost to you."),
      c.status === "needs_approval" && el("p", {}, "Nothing is booked yet. Pick an option below."),
      c.status === "escalated" && el("p", {}, "We will contact you. Your booking has not been changed by us since this alert.")),
    c.options.length > 0 && c.status !== "closed" && el("div", { class: "card" },
      el("h2", {}, "Rebooking options"),
      list.map((e) => {
        const o = e.option, first = o.segments[0], last = o.segments.at(-1);
        const chosen = o.id === c.chosen_option_id;
        const recommended = !chosen && c.status === "needs_approval" && o.id === c.recommended_option_id;
        const gone = new Date(first.departs) <= new Date();
        return el("div", { class: "option" },
          el("div", { class: "row" },
            el("strong", {}, o.segments.map((s) => s.flight_no).join(" + ")),
            el("span", { class: `badge ${chosen || recommended ? "good" : e.violations.length ? "warn" : ""}` },
              chosen ? "Your booking" : recommended ? "Recommended" : e.violations.length ? "Outside card limits" : "Within card limits")),
          el("div", { class: "small" }, `${when(first.departs, first.origin)} to ${when(last.arrives, last.destination)} · ` +
            `${o.segments.length === 1 ? "non-stop" : "via " + city(first.destination)} · ` +
            (o.fare !== null && o.fare !== o.price ? `${money(o.price)} extra (fare ${money(o.fare)})` : `${money(o.price)} extra`)),
          e.violations.length > 0 && el("div", { class: "muted small" }, e.violations.join("; ")),
          !chosen && canChoose && e.approvable && !gone &&
            sure(c.chosen_option_id ? "Switch to this" : "Book this",
              () => act("POST", `/api/cases/${c.id}/choose`, { option_id: o.id }), "primary"));
      }),
      c.options.length > list.length && el("button", { onclick: () => { keep.allOptions.add(c.id); render(); } },
        `Show all ${c.options.length}`)),
    el("details", { class: "card", open: keep.open.has(c.id), ontoggle: (ev) => toggle(c.id, ev.target.open) },
      el("summary", {}, "What the concierge did"),
      el("ol", { class: "timeline" }, c.timeline.map((t) => el("li", {}, el("time", {}, stamp(t.at)), el("span", {}, t.text))))),
  ];
}

const toggle = (key, open) => (open ? keep.open.add(key) : keep.open.delete(key));

function hotelSearch(trip) {
  const found = keep.hotels[trip.id];
  const input = el("input", { type: "number", min: 1, max: 30, value: keep.nights[trip.id] ?? 1,
    "aria-label": "Nights", oninput: (ev) => { keep.nights[trip.id] = ev.target.value; } });
  return el("div", { class: "hotel-search" },
    el("div", { class: "row left" }, "Nights", input,
      el("button", { type: "button", onclick: async () => {
        const rooms = await act("POST", `/api/trips/${trip.id}/hotels/search`, { nights: Number(input.value) });
        if (rooms) { keep.hotels[trip.id] = rooms; render(); }
      } }, `Find hotels in ${city(trip.segments.at(-1).destination)}`)),
    found && (found.length ? found.map((r) => el("div", { class: "option" },
      el("div", { class: "row" }, el("strong", {}, r.offer.name), el("span", {}, `${money(r.offer.nightly_rate)} a night`)),
      el("div", { class: "muted small" }, `Check in ${day(r.check_in)} · ${r.offer.refundable ? "free cancellation" : "non-refundable"}`),
      sure("Book room", async () => {
        if (await act("POST", "/api/hotels/book", { quote_id: r.quote_id }, "Room booked.")) { delete keep.hotels[trip.id]; render(); }
      }))) : el("p", { class: "muted" }, "No rooms within your card limit.")));
}

function tripView(trip) {
  const ours = trip.source === "booked";
  const current = state.cases.filter((c) => c.trip_id === trip.id).at(-1);
  const started = new Date(trip.segments[0].departs) <= new Date();
  const over = new Date(trip.segments.at(-1).arrives) <= new Date();
  return el("article", {},
    current ? caseView(current) : null,
    el("div", { class: "card" },
      el("div", { class: "row" }, el("h2", {}, `Trip to ${city(trip.segments.at(-1).destination)}`),
        el("span", { class: "badge" }, ours ? "Booked here" : "Booked elsewhere")),
      el("ol", { class: "legs" }, trip.segments.map(legRow)),
      trip.hotels.map((h) => el("div", { class: "hotel" }, el("strong", {}, h.name),
        el("div", { class: "muted small" }, `${day(h.check_in)} to ${day(h.check_out)} · ref ${h.booking_ref}` +
          (h.late_arrival ? ` · late arrival ${when(h.late_arrival, h.airport)}` : "")))),
      !over && hotelSearch(trip),
      ours && !started && sure("Cancel trip", () => act("POST", `/api/trips/${trip.id}/cancel`, null, "Trip cancelled."), "quiet"),
      (!ours || over) && sure("Stop watching", () => act("DELETE", `/api/trips/${trip.id}`), "quiet")));
}

function renderMember() {
  currency = state.currency;
  $("greeting").textContent = `Hello, ${state.member.given_name || state.member.name}`;
  $("tier").textContent = `${state.member.tier} card`;
  $("tier").hidden = false;
  const trips = [...state.trips].sort((a, b) => new Date(a.segments[0].departs) - new Date(b.segments[0].departs));
  $("trips").replaceChildren(...(trips.length ? trips.map(tripView)
    : [el("p", { class: "card muted" }, "No trips yet. Book a flight, or add one you booked elsewhere.")]));
  const inbox = state.notifications.filter((n) => n.channel === "app");
  $("messages").replaceChildren(...(inbox.length ? inbox.map((n) => el("div", { class: "message" },
    el("div", { class: "row" }, el("strong", {}, n.title), el("time", { class: "muted small" }, stamp(n.at))),
    el("p", { class: "small" }, n.body))) : [el("p", { class: "muted" }, "No messages yet.")]));
  $("charges").replaceChildren(...(state.charges.length ? state.charges.map((c) => el("div", { class: "message" },
    el("div", { class: "row" }, el("span", {}, c.description), el("strong", {}, money(c.amount, c.currency))),
    c.covered !== 0 && el("div", { class: "muted small" }, `Card benefit: ${money(c.covered, c.currency)}`)))
    : [el("p", { class: "muted" }, "Nothing to bill.")]));
  if (!profileLoaded) {
    for (const field of $("profile").elements) if (field.name) field.value = state.member[field.name] ?? "";
    profileLoaded = true;
  }
  $("demo").hidden = !Object.keys(state.scenarios).length;
  $("scenarios").replaceChildren(
    ...Object.entries(state.scenarios).map(([key, label]) => el("button", {
      type: "button", onclick: () => act("POST", `/api/demo/${key}?external=${$("external").checked}`) }, label)),
    sure("Reset demo", () => act("POST", "/api/demo/reset"), "quiet"));
}

// ----- travel desk -----
function renderDesk() {
  $("greeting").textContent = "Travel desk";
  $("tier").hidden = true;
  $("queue").replaceChildren(...(state.cases.length ? state.cases.map(({ case: c, member }) => el("div", { class: "option" },
    el("div", { class: "row" }, el("strong", {}, member?.name ?? c.member_id), el("span", { class: "badge warn" }, c.status.replace("_", " "))),
    el("div", { class: "small" }, member ? `${member.tier} card · ${member.phone} · ${member.email}` : ""),
    el("p", {}, c.disruption.detail),
    el("ul", {}, c.follow_ups.map((f) => el("li", {}, f))),
    el("details", { open: keep.open.has(c.id), ontoggle: (ev) => toggle(c.id, ev.target.open) }, el("summary", {}, "History"),
      el("ol", { class: "timeline" }, c.timeline.map((t) => el("li", {}, el("time", {}, stamp(t.at)), el("span", {}, t.text))))),
    el("div", { class: "row left" },
      el("input", { placeholder: "What you did", value: keep.notes[c.id] ?? "",
        oninput: (ev) => { keep.notes[c.id] = ev.target.value; } }),
      el("button", { type: "button", onclick: () => act("POST", `/api/desk/cases/${c.id}/close`, { note: keep.notes[c.id] ?? "" }) },
        "Close case")))) : [el("p", { class: "muted" }, "Nothing waiting.")]));
  $("unconfirmed").replaceChildren(...(state.unconfirmed.length ? state.unconfirmed.map((a) => el("div", { class: "option" },
    el("div", {}, a.description), el("div", { class: "muted small" }, stamp(a.at)),
    sure("Mark as checked", () => act("POST", "/api/desk/actions/reviewed", { option_id: `${a.kind}:${a.key}` }))))
    : [el("p", { class: "muted" }, "None.")]));
  $("members").replaceChildren(...state.members.map((m) => el("div", { class: "message" },
    el("strong", {}, m.name), el("div", { class: "muted small" }, `${m.tier} card · ${m.email} · ${m.phone}`))));
}

// ----- shell -----
function render() {
  if (!state) return;
  if (role === "member") renderMember(); else renderDesk();
  $("modes").textContent = "Connections: " + Object.entries(state.modes).map(([k, v]) => `${k} ${v}`).join(", ");
}

async function refresh(force = false) {
  if (!role) return;
  let next;
  try {
    next = await api("GET", role === "member" ? "/api/state" : "/api/desk");
  } catch (err) {
    if (role) say(`Can't reach the concierge. ${err.message}`);
    return;
  }
  const snapshot = JSON.stringify(next);
  if (!force && snapshot === lastRendered) return;
  lastRendered = snapshot;
  state = next;
  Object.assign(airports, next.airports);
  render();
}

function signedOut() {
  if (!role && !$("login").hidden) return;
  role = state = null;
  profileLoaded = false;
  lastRendered = "";
  Object.assign(keep, { allOptions: new Set(), nights: {}, hotels: {}, notes: {}, open: new Set() });
  for (const id of ["trips", "results", "messages", "charges", "queue", "unconfirmed", "members"]) $(id).replaceChildren();
  $("greeting").textContent = "Sign in";
  $("modes").textContent = "";
  for (const id of ["member", "desk", "tier", "signout"]) $(id).hidden = true;
  $("login").hidden = false;
}

async function signedIn() {
  const me = await api("GET", "/api/me");
  role = me.role;
  $("login").hidden = true;
  $("login").reset();
  $("signout").hidden = false;
  $("member").hidden = role !== "member";
  $("desk").hidden = role === "member";
  if (role === "member") showTab("trips");
  await refresh(true);
}

function showTab(name) {
  for (const button of $("tabs").children) button.classList.toggle("active", button.dataset.tab === name);
  for (const panel of document.querySelectorAll("[data-panel]")) panel.hidden = panel.dataset.panel !== name;
}

const values = (form) => Object.fromEntries(new FormData(form));

function onSubmit(id, handler) {
  $(id).addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.submitter;
    if (button) button.disabled = true;
    say("");
    try {
      await handler(event.target);
    } catch (err) {
      say(err.message);
    }
    if (button) button.disabled = false;
  });
}

function addLeg() {
  if ($("legs").children.length >= 6) return;
  const n = $("legs").children.length + 1;
  const field = (label, name, attrs) => el("label", {}, label, el("input", { "data-name": name, required: true, ...attrs }));
  $("legs").append(el("fieldset", {}, el("legend", {}, `Flight ${n}`), el("div", { class: "fields" },
    field("Flight number", "flight_no", { placeholder: "EK565" }),
    field("From", "origin", { placeholder: "BLR", maxlength: 3 }),
    field("To", "destination", { placeholder: "DXB", maxlength: 3 }),
    field("Departs", "departs", { type: "datetime-local" }),
    field("Arrives", "arrives", { type: "datetime-local" }),
    field("Booking reference", "booking_ref", { required: false }))));
}

onSubmit("login", async (form) => {
  await api("POST", "/api/login", values(form));
  await signedIn();
});

onSubmit("search", async (form) => {
  $("results").replaceChildren(el("p", { class: "card muted" }, "Searching..."));
  let found;
  try {
    found = await api("POST", "/api/flights/search", values(form));
  } catch (err) {
    $("results").replaceChildren();
    throw err;
  }
  await refresh(true);
  for (const r of found) Object.assign(airports, r.airports);
  $("results").replaceChildren(...(found.length ? found.map((r) => {
    const first = r.option.segments[0], last = r.option.segments.at(-1);
    return el("div", { class: "card" },
      el("div", { class: "row" }, el("strong", {}, r.option.segments.map((s) => s.flight_no).join(" + ")),
        el("strong", {}, money(r.option.price))),
      el("div", { class: "small" }, `${when(first.departs, first.origin)} to ${when(last.arrives, last.destination)} · ` +
        (r.option.segments.length === 1 ? "non-stop" : `via ${city(first.destination)}`)),
      sure("Buy ticket", async () => {
        if (await act("POST", "/api/flights/book", { quote_id: r.quote_id }, "Booked. We are now watching this trip.")) {
          $("results").replaceChildren();
          showTab("trips");
        }
      }, "primary"));
  }) : [el("p", { class: "card muted" }, "No flights within your card limit on that day.")]));
});

onSubmit("add", async (form) => {
  const flights = [...$("legs").children].map((leg) =>
    Object.fromEntries([...leg.querySelectorAll("input")].map((i) => [i.dataset.name, i.value])));
  const f = values(form);
  const hotels = f.hotel_name ? [{ name: f.hotel_name, airport: flights.at(-1).destination,
    check_in: f.check_in, check_out: f.check_out, booking_ref: f.hotel_ref }] : [];
  await api("POST", "/api/trips", { flights, hotels });
  form.reset();
  $("legs").replaceChildren();
  addLeg();
  showTab("trips");
  say("", "We are now watching this trip.");
  await refresh(true);
});

onSubmit("profile", async (form) => {
  await api("PUT", "/api/profile", values(form));
  profileLoaded = false;
  say("", "Saved.");
  await refresh(true);
});

onSubmit("password", async (form) => {
  await api("POST", "/api/password", values(form));
  form.reset();
  signedOut();
  say("", "Password changed. Sign in again.");
});

onSubmit("new-member", async (form) => {
  await api("POST", "/api/desk/members", values(form));
  form.reset();
  say("", "Member added. Give them the temporary password and ask them to change it.");
  await refresh(true);
});

$("add-leg").addEventListener("click", addLeg);
$("tabs").addEventListener("click", (e) => { if (e.target.dataset.tab) { say(""); showTab(e.target.dataset.tab); } });
$("signout").addEventListener("click", async () => { await api("POST", "/api/logout").catch(() => {}); signedOut(); });

addLeg();
signedIn().catch(signedOut);
setInterval(() => refresh(), 3000);
