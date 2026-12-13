const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { setImmediate } = require("node:timers/promises");
const { runInNewContext } = require("node:vm");

const source = readFileSync(join(__dirname, "../inbox/static/inbox/app.js"), "utf8");
const init = source.slice(0, source.indexOf('byId("refresh-phone").addEventListener'));

function page(state, modelError = false) {
  const elements = {};
  const calls = [];
  let balance = {enabled: true, amount: "20", currency: "EUR"};
  const getElementById = id => elements[id] ||= {classList: {toggle() {}, add() {}}};
  const context = {
    document: {getElementById, querySelector: () => ({value: "test-csrf"})},
    uiDates: {dateTime: value => value},
    clearTimeout() {}, setTimeout() {},
    async fetch(url, options) {
      calls.push({url, options});
      const phone = {state, numbers: ["saved"]};
      if (url === "/api/phone/refresh/") {
        return {ok: true, json: async () => ({...phone, state: "queued"})};
      }
      return {ok: true, json: async () => ({
        state: "ok", phone, device: {error: modelError}, balance,
      })};
    },
  };
  runInNewContext(init, context);
  return {
    calls, elements,
    async status(next, nextBalance) {
      if (nextBalance) balance = nextBalance;
      if (next) { state = next; modelError = false; }
      await context.syncStatus();
      await setImmediate();
      assert.equal(elements.alert, undefined);
    },
  };
}

test("each opening retries a saved device error once and updates in place", async () => {
  for (const [state, model] of [["error", false], ["ok", true]]) {
    const {calls, elements, status} = page(state, model);
    await status();
    assert.equal(elements["refresh-phone"].disabled, true);
    assert.equal(elements["home-balance-amount"].textContent, "20 EUR");
    await status("error");
    await status("error");
    const posts = calls.filter(call => call.options.method === "POST");
    assert.equal(posts.length, 1);
    assert.equal(posts[0].url, "/api/phone/refresh/");
    assert.equal(posts[0].options.headers["X-CSRFToken"], "test-csrf");
    await status("ok");
    assert.match(elements["phone-detail"].textContent, /every hour/);
    assert.equal(elements["refresh-phone"].disabled, false);
  }
});

test("healthy, queued and unconfigured devices do not cause duplicate requests", async () => {
  for (const state of ["ok", "queued", "refreshing", "unconfigured"]) {
    const {calls, status} = page(state, state !== "ok");
    await status();
    await status("error");
    assert.ok(calls.every(call => call.url === "/api/status/"));
  }
});

test("the balance has its own check time and cannot clear a SIM number error", async () => {
  const {elements, status} = page("error");
  await status();
  await status("error");
  assert.match(elements["home-balance-time"].textContent, /Awaiting the first check/);
  const warning = elements["phone-detail"].textContent;
  assert.match(warning, /SIM phone number/);
  await status("error", {enabled: true, amount: "12", currency: "EUR", checked_at: "2026-01-03T10:00:00Z"});
  assert.equal(elements["home-balance-time"].textContent, "Last checked 2026-01-03T10:00:00Z");
  assert.equal(elements["home-balance-amount"].textContent, "12 EUR");
  assert.equal(elements["phone-detail"].textContent, warning);
  await status("ok", {enabled: false});
  assert.equal(elements["home-balance"].hidden, true);
  assert.match(elements["phone-detail"].textContent, /every hour/);
});
