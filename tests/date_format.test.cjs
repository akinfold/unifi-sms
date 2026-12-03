const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

process.env.TZ = "America/Los_Angeles";
const source = readFileSync(join(__dirname, "../inbox/static/inbox/date_format.js"), "utf8");
const time = {dateTime: "2026-12-03T00:05:07Z"};
const dates = runInNewContext(`${source}\nuiDates;`, {document: {querySelectorAll: () => [time]}});

test("timestamps include local date and 24-hour time with seconds", () => {
  assert.equal(dates.dateTime("2026-12-03T00:05:07Z"), "02.12.2026 16:05:07");
  assert.equal(dates.dateTime("2026-12-03T08:00:00Z"), "03.12.2026 00:00:00");
  assert.equal(time.textContent, "02.12.2026 16:05:07");
  assert.equal(dates.dateTime(null), "");
  assert.equal(dates.dateTime("invalid"), "");
});

test("calendar dates and months retain their original UTC buckets", () => {
  assert.equal(dates.calendarDate("2026-12-03"), "03.12.2026");
  assert.equal(dates.calendarDate("2026-12"), "12.2026");
  assert.equal(dates.parseCalendarDate(" 29.02.2024 "), "2024-02-29");
  assert.equal(dates.parseCalendarDate("29.02.2026"), "");
  assert.equal(dates.parseCalendarDate("31.04.2026"), "");
  assert.equal(dates.parseCalendarDate("12/03/2026"), "");
});
