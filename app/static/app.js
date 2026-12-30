// The page works without this script: every button is in a form that reloads
// the page. With it, the page has the map, switching does not reload, and a
// city can be compared with the current one first.

import { createMap } from "./map.js";
import { METRICS } from "./metrics.js";

const JSON_ONLY = { Accept: "application/json" };
const SORTS = {
  who: (a, b) => a.label.localeCompare(b.label),
  load: bestFirst(METRICS.load.score),
  free: bestFirst(METRICS.free.score),
  room: bestFirst(METRICS.room.score, METRICS.free.score),
  users: bestFirst((city) => city.users),
};

const element = (id) => document.getElementById(id);
const banner = element("banner");
const autofix = element("autofix");
const past = element("history");
const compare = element("compare");
const picks = element("picks");
const table = document.querySelector("#cities table");
const cities = table ? [...table.tBodies[0].rows].map(readCity) : [];

let map = null;
let metric = "load";
let here = cities.find((city) => city.row.hasAttribute("aria-current")) ?? null;
let picked = null;
// What had the focus before the comparison opened.
let opener = null;
let busy = false;
// Counted up when something changes, so an answer that was asked for before
// the change is not shown after it.
let switches = 0;
let edits = 0;
let unanswered = 0;
let saving = Promise.resolve();

if (table) {
  setUpList();
  createMap(element("map"), cities, pick).then(
    (created) => {
      map = created;
      map.shade(metric);
      map.setCurrent(here);
      map.setPicked(picked);
    },
    () => {
      element("map").hidden = true;
    },
  );
}
setUpAutofix();
element("compare-close").addEventListener("click", closeCompare);
element("compare-go").addEventListener("click", () => switchTo(picked));
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && picked) {
    closeCompare();
  }
});
if (!element("exit").textContent) {
  element("exit").textContent = "Checking exit IP…";
}
loadStatus();
setInterval(loadAutofix, 30000);

function readCity(row) {
  const { country, city, label, code, load, free, room, servers, users } = row.dataset;
  const text = (name) => row.querySelector(`.${name} .value`).textContent;
  return {
    row,
    id: `${code}/${city}`,
    country,
    city,
    label,
    code,
    load: load === "" ? null : Number(load),
    free: free === "" ? null : Number(free),
    room: room === "" ? null : Number(room),
    servers: Number(servers),
    users: Number(users),
    text: { load: text("load"), free: text("free"), room: text("room") },
  };
}

function bestFirst(score, thenScore = () => 0) {
  return (a, b) => compareNumbers(score(b), score(a)) || compareNumbers(thenScore(b), thenScore(a));
}

// Subtracting would give NaN for two cities whose numbers are both unknown.
function compareNumbers(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

// --- The list ---

function setUpList() {
  for (const name of Object.keys(SORTS)) {
    const header = table.tHead.querySelector(`.${name}`);
    const button = document.createElement("button");
    button.type = "button";
    button.append(...header.childNodes, icon("up"), icon("down"));
    button.addEventListener("click", () => sortBy(name, header.ariaSort === firstDirection(name)));
    header.append(button);
  }
  for (const city of cities) {
    const label = city.row.querySelector(".pick");
    const button = document.createElement("button");
    button.type = "button";
    button.className = "pick";
    button.append(...label.childNodes);
    label.replaceWith(button);

    city.row.addEventListener("click", (event) => {
      if (event.target.closest(".pick") || !event.target.closest("button, label")) {
        pick(city);
      }
    });
    city.row.addEventListener("pointerenter", () => map?.setHovered(city));
    city.row.addEventListener("pointerleave", () => map?.setHovered(null));
    city.row.querySelector("form").addEventListener("submit", (event) => {
      event.preventDefault();
      switchTo(city);
    });
    tickOf(city)?.addEventListener("change", (event) => {
      showTick(city);
      const change = tickChange(event.target);
      saving = saving.then(() => saveTick(event.target, change));
    });
  }
  for (const button of element("metric").children) {
    button.addEventListener("click", () => showMetric(button.value));
  }
}

function firstDirection(name) {
  return name === "who" || name === "load" ? "ascending" : "descending";
}

function sortBy(name, reversed = false) {
  for (const header of table.tHead.querySelectorAll("th")) {
    header.ariaSort = null;
  }
  const first = firstDirection(name);
  const other = first === "ascending" ? "descending" : "ascending";
  table.tHead.querySelector(`.${name}`).ariaSort = reversed ? other : first;
  const sorted = [...cities].sort(SORTS[name]);
  table.tBodies[0].append(...(reversed ? sorted.reverse() : sorted).map((city) => city.row));
}

function showMetric(name) {
  metric = name;
  for (const button of element("metric").children) {
    button.ariaPressed = String(button.value === name);
  }
  table.dataset.metric = name;
  sortBy(name);
  map?.shade(name);
}

function setHere(city) {
  here?.row.removeAttribute("aria-current");
  city?.row.setAttribute("aria-current", "true");
  here = city;
  element("flag").replaceChildren(...(city ? [flagOf(city)] : []));
  element("numbers").hidden = !city;
  for (const name of Object.keys(METRICS)) {
    element("numbers").querySelector(`.${name}`).textContent = city ? city.text[name] : "";
  }
  map?.setCurrent(city);
  if (picked) {
    showComparison();
  }
}

// --- Comparing a city with the current one ---

function pick(city) {
  if (busy) {
    return;
  }
  if (compare.hidden) {
    opener = document.activeElement;
  }
  picked = city;
  showComparison();
  compare.hidden = false;
  map?.setPicked(city);
  element("compare-place").focus();
}

function showComparison() {
  const city = picked;
  element("compare-flag").replaceChildren(flagOf(city));
  element("compare-place").textContent = city.label;
  element("compare-country").textContent = city.country;
  element("compare-name").textContent = city.label;
  element("compare-go").textContent = `Switch to ${city.label}`;
  element("compare-go").hidden = city === here;
  compare.classList.toggle("alone", !here || city === here);
  for (const [name, { level, score }] of Object.entries(METRICS)) {
    const row = compare.querySelector(`tr.${name}`);
    const better = here && level(here) !== null && score(city) > score(here);
    row.querySelector(".was").textContent = here?.text[name] ?? "";
    row.querySelector(".new").replaceChildren(city.text[name], ...(better ? [betterMark()] : []));
  }
  showTick(city);
}

function closeCompare() {
  picked = null;
  compare.hidden = true;
  map?.setPicked(null);
  // A switch scrolls to the top of the page, so the focus must not pull it back.
  opener?.focus({ preventScroll: busy });
}

function betterMark() {
  const mark = document.createElement("span");
  mark.className = "better";
  mark.role = "img";
  mark.ariaLabel = "better";
  mark.append(icon("check"));
  return mark;
}

// --- Switching ---

// Answers true when the page now shows the city that is in use.
async function loadStatus() {
  const seen = switches;
  let status;
  try {
    status = await answer("/status");
  } catch {
    status = { ok: false };
  }
  if (seen !== switches || busy) {
    return false;
  }
  if (!status.ok) {
    showExit(null, status.detail || "Couldn't read the exit IP.");
    return false;
  }
  if (banner.dataset.kind === "busy") {
    banner.hidden = true;
  }
  if (status.switching) {
    setTimeout(loadStatus, 5000);
    if (banner.hidden) {
      showBanner("A switch is still running…", "busy");
    }
  }
  if (status.warning && banner.hidden) {
    showBanner(status.warning, "warn");
  }
  // When no city is saved, only this answer knows which server Gluetun picked.
  showPlace(status.label && status.country ? status.label : status.place, status.label ? status.country : "");
  showNote(status.note);
  const city = status.matched ? cities.find((one) => one.country === status.country && one.city === status.city) : null;
  if ((city ?? null) !== here) {
    setHere(city ?? null);
  }
  showExit(status.exit_ip, status.exit_ip ? status.exit_label : status.exit_detail);
  return true;
}

async function switchTo(city) {
  if (busy || city === here) {
    return;
  }
  const form = city.row.querySelector("form");
  const button = form.querySelector("button");
  busy = true;
  switches += 1;
  if (picked) {
    closeCompare();
  }
  setSwitchesDisabled(true);
  button.textContent = "Switching…";
  showBanner(`Switching to ${city.label}. This usually takes under a minute.`, "busy");
  window.scrollTo({ top: 0 });

  try {
    const result = await send("/switch", formOf(form));
    if (result.ok || result.env_updated) {
      setHere(city);
      showPlace(city.label, city.country);
      showNote(null);
      loadHistory();
    }
    if (!result.ok) {
      showBanner(result.detail || "The switch failed.", "error");
      return;
    }
    showExit(result.exit_ip, result.exit_ip ? result.exit_label : result.detail);
    if (result.detail) {
      showBanner(result.detail, result.unchanged ? "ok" : "warn");
    } else {
      showBanner(result.exit_ip ? `Switched. Your exit IP is now ${result.exit_ip}.` : "Switched.", "ok");
    }
  } catch {
    showBanner("The connection dropped before the switch answered. Reload the page to see where you are.", "error");
  } finally {
    busy = false;
    button.textContent = "Switch";
    setSwitchesDisabled(false);
  }
}

function setSwitchesDisabled(disabled) {
  for (const button of document.querySelectorAll(".switch button")) {
    button.disabled = disabled;
  }
}

function showPlace(name, country) {
  element("place").textContent = name;
  element("country").textContent = country;
}

function showNote(text) {
  element("place-note").hidden = !text;
  element("place-note").textContent = text ?? "";
}

function showBanner(text, kind) {
  banner.hidden = false;
  banner.dataset.kind = kind;
  banner.querySelector("span").textContent = text;
}

function showExit(ip, text) {
  element("exit").textContent = ip ? [`Exit ${ip}`, text].filter(Boolean).join(" · ") : text || "Exit IP unavailable.";
}

// --- Auto-fix ---

function setUpAutofix() {
  const toggle = autofix.querySelector(".toggle");
  toggle?.form.addEventListener("submit", async (event) => {
    event.preventDefault();
    // A disabled button is left out of a form, so the form is read first.
    const change = changeAutofix("/autofix", formOf(toggle.form));
    toggle.disabled = true;
    try {
      await change;
    } catch {
      showBanner(`Auto-fix is still ${toggle.value === "true" ? "off" : "on"}. Reload the page and try again.`, "error");
    } finally {
      toggle.disabled = false;
    }
  });
  element("compare-tick")?.addEventListener("change", () => tickOf(picked).click());
}

function tickOf(city) {
  return city.row.querySelector(".tick input");
}

function showTick(city) {
  if (city === picked && tickOf(city)) {
    element("compare-tick").checked = tickOf(city).checked;
  }
}

function tickChange(tick) {
  const change = new FormData();
  change.set("csrf_token", picks.elements.csrf_token.value);
  change.set("city", tick.value);
  change.set("allowed", tick.checked);
  return change;
}

async function saveTick(tick, change) {
  try {
    await changeAutofix("/autofix/city", change);
  } catch {
    tick.checked = !tick.checked;
    if (picked) {
      showTick(picked);
    }
    showBanner("That tick was not saved. Reload the page and try again.", "error");
  }
}

async function changeAutofix(url, form) {
  edits += 1;
  unanswered += 1;
  try {
    const state = await send(url, form);
    if (!state.ok) {
      throw new Error(state.detail);
    }
    showAutofix(state);
  } finally {
    unanswered -= 1;
  }
}

// Things happen while the page is just sitting there. A new line in the
// history can mean a new city, so that is updated too.
async function loadAutofix() {
  if (busy || unanswered || document.hidden) {
    return;
  }
  const seen = edits;
  let state;
  try {
    state = await answer("/autofix");
  } catch {
    // The next check is 30 seconds away. Keep the last text until then.
    return;
  }
  if (seen !== edits || !state.ok) {
    return;
  }
  showAutofix(state);
  for (const city of cities) {
    if (tickOf(city)) {
      tickOf(city).checked = state.cities.includes(tickOf(city).value);
      showTick(city);
    }
  }
  if (state.latest !== past.dataset.latest && !busy && (await loadStatus())) {
    await loadHistory();
  }
}

// The server writes the history, so new lines come from a fresh copy of the page.
async function loadHistory() {
  let fresh;
  try {
    const page = await (await fetch("/")).text();
    fresh = new DOMParser().parseFromString(page, "text/html").getElementById("history");
  } catch {
    // The next check sees that it is still behind.
  }
  if (!fresh) {
    return;
  }
  const open = past.querySelector("details")?.open;
  past.replaceChildren(...fresh.childNodes);
  past.dataset.latest = fresh.dataset.latest;
  if (open && past.querySelector("details")) {
    past.querySelector("details").open = true;
  }
}

function showAutofix(state) {
  const status = element("autofix-status");
  status.hidden = !state.on;
  status.dataset.kind = state.mood;
  status.querySelector("span").textContent = state.status;
  const toggle = autofix.querySelector(".toggle");
  if (toggle) {
    toggle.ariaChecked = String(state.on);
    toggle.value = String(!state.on);
    element("plan").textContent = state.plan;
  }
}

// --- Talking to the server ---

function send(url, form) {
  return answer(url, { method: "POST", body: form });
}

// The toggle's value is on its button, and a button only counts when it is named here.
function formOf(form) {
  return new FormData(form, form.querySelector("button"));
}

async function answer(url, options) {
  const response = await fetch(url, { ...options, headers: JSON_ONLY });
  if (response.status === 401) {
    window.location.assign("/login");
    // The page is on its way out, so whoever asked waits until it is gone.
    return new Promise(() => {});
  }
  return response.json();
}

// --- Pieces of the page that are already in it ---

function flagOf(city) {
  return city.row.querySelector(".flag").cloneNode(true);
}

function icon(name) {
  const copy = document.querySelector("#banner .check").cloneNode(true);
  const use = copy.querySelector("use");
  use.setAttribute("href", use.getAttribute("href").replace("#check", `#${name}`));
  copy.setAttribute("class", `icon ${name}`);
  return copy;
}
