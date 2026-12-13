"use strict";

const byId = id => document.getElementById(id);
const events = byId("events");
const older = byId("older");
const follow = byId("follow");
const stream = byId("stream");
const statusLine = byId("log-status");
const endpoint = document.querySelector(".logs").dataset.entries;
const rowLimit = 500;
let trimmed = false;
let following = true, timer, controller, newest, oldest, hasOlder = false;

function node(tag, value) {
  const item = document.createElement(tag);
  item.textContent = value;
  return item;
}

function row(entry) {
  const details = document.createElement("details");
  const header = document.createElement("summary");
  const fields = entry.fields || {};
  const name = [entry.action, fields.method, fields.route, fields.status_code, fields.outcome].filter(Boolean).join(" ");
  const time = node("time", entry.timestamp.replace("T", " ").slice(0, 23) + "Z");
  time.dateTime = entry.timestamp;
  header.append(time, node("strong", name), node("code", entry.request_id));
  details.append(header, node("pre", JSON.stringify(entry, null, 2)));
  details.className = entry.stream;
  details.dataset.cursor = entry.event_id;
  if (fields.route === "logs/entries/") details.dataset.viewer = "true";
  return details;
}

function filter() {
  const query = byId("filter").value.trim().toLowerCase();
  let count = 0;
  for (const item of events.children) {
    item.hidden = Boolean(item.dataset.viewer && byId("quiet").checked) ||
      Boolean(query && !item.textContent.toLowerCase().includes(query));
    if (!item.hidden) count++;
  }
  byId("log-empty").hidden = count > 0;
}

function setStatus(message, failed = false) {
  statusLine.classList.toggle("failed", failed);
  statusLine.textContent = message;
}

function schedule(delay = 2000) {
  clearTimeout(timer);
  if (following && !document.hidden) timer = setTimeout(() => read("after"), delay);
}

async function read(direction) {
  if (controller) return;
  clearTimeout(timer);
  const task = controller = new AbortController();
  const url = new URL(endpoint, location.href);
  url.searchParams.set("stream", stream.value);
  const cursor = direction === "before" ? oldest : newest;
  if (cursor) url.searchParams.set(direction, cursor);
  older.disabled = true;
  let delay = 2000;
  try {
    const response = await fetch(url, {cache: "no-store", signal: task.signal});
    if (response.status === 403) {
      following = false;
      location.assign("/login/");
      return;
    }
    if (!response.ok) throw new Error();
    const page = await response.json();
    if (task !== controller) return;
    const items = page.entries.map(row);
    if (!cursor || direction === "before") {
      events.append(...items);
      hasOlder = page.has_more;
      while (events.childElementCount > rowLimit) {
        events.firstElementChild.remove();
        trimmed = true;
      }
    } else {
      events.prepend(...items);
      if (page.has_more) delay = 100;
      while (events.childElementCount > rowLimit) {
        events.lastElementChild.remove();
        hasOlder = true;
      }
    }
    newest = events.firstElementChild?.dataset.cursor;
    oldest = events.lastElementChild?.dataset.cursor;
    older.hidden = !hasOlder;
    setStatus(following ? "Live · Newest first" : "Paused · Newest first");
    filter();
  } catch (error) {
    if (task !== controller || error.name === "AbortError") return;
    setStatus(following ? "Could not load events. Retrying…" : "Could not load events. Resume to retry.", true);
    delay = 5000;
  } finally {
    if (task === controller) {
      controller = null;
      older.disabled = false;
      schedule(delay);
    }
  }
}

function pause() {
  following = false;
  clearTimeout(timer);
  controller?.abort();
  controller = null;
  older.disabled = false;
  follow.textContent = "Resume";
  setStatus("Paused · Newest first");
}

function start() {
  controller?.abort();
  controller = null;
  if (trimmed) {
    events.replaceChildren();
    newest = oldest = undefined;
    trimmed = false;
  }
  following = true;
  follow.textContent = "Pause";
  read("after");
}

stream.addEventListener("change", () => {
  pause();
  events.replaceChildren();
  newest = oldest = undefined;
  older.hidden = byId("log-empty").hidden = true;
  byId("hide-self").hidden = stream.value !== "access";
  setStatus("Loading events…");
  start();
});
byId("filter").addEventListener("input", filter);
byId("quiet").addEventListener("change", filter);
follow.addEventListener("click", () => following ? pause() : start());
older.addEventListener("click", () => { pause(); read("before"); });
document.addEventListener("visibilitychange", () => schedule(0));
start();
