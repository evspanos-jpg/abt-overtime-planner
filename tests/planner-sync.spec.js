const path = require("node:path");
const { test, expect } = require("@playwright/test");

test.use({ timezoneId: "America/New_York" });

const APP = "file:///" + path.resolve(__dirname, "..", "index.html").replaceAll("\\", "/");
const FEED = "https://calendar.google.com/calendar/ical/test/basic.ics";
const ev = (id, day, from, to, extra = {}) => ({
  id, summary: "SWAN LAKE", location: "Studio 5", description: "Pianist: Spanos",
  start: { dateTime: `2027-02-${day}T${from}:00` }, end: { dateTime: `2027-02-${day}T${to}:00` }, ...extra
});

async function open(page, feed) {
  const requests = [];
  page.on("dialog", dialog => dialog.accept());
  await page.route("**/gcal/ics-pull**", route => {
    requests.push(route.request());
    return route.fulfill({ contentType: "application/json", body: JSON.stringify({ calendar: "Spanos Rehearsal schedule", ...feed }) });
  });
  await page.goto(APP);
  await page.evaluate(url => {
    selectedWeekStartKey = "2027-02-01"; monthAnchorDate = new Date(2027, 1, 1);
    monthEvents = {}; weekData = emptyWeekData();
    document.getElementById("gcalIcsUrl").value = url;
    gcalSaveIcsUrl();
    setPlannerView("week");
  }, FEED);
  return requests;
}
const sync = page => page.evaluate(() => gcalIcsPull(false, true));
const blocks = page => page.evaluate(() => Object.entries(monthEvents).sort()
  .flatMap(([day, list]) => list.map(b => `${day} ${b.start} ${b.dur} ${b.title}`)));

test("sync follows moved and canceled rehearsals, before and after a reload", async ({ page }) => {
  const feed = { events: [ev("a", "02", "11:00", "12:00"), ev("b", "03", "11:00", "12:00"), ev("c", "15", "11:00", "12:00"), ev("d", "04", "11:00", "12:00")] };
  const requests = await open(page, feed);
  await sync(page);
  expect(await blocks(page)).toHaveLength(4);
  expect(requests[0].method()).toBe("POST");
  expect(requests[0].url()).not.toContain("calendar.google.com");

  await page.reload();
  feed.events = [ev("a", "02", "14:00", "16:00"), ev("c", "16", "11:00", "12:00"), ev("d", "04", "11:00", "12:00", { summary: "CANCELED - SWAN LAKE" })];
  await sync(page);
  const expected = ["2027-02-02 14 2 SWAN LAKE", "2027-02-16 11 1 SWAN LAKE"];
  expect(await blocks(page)).toEqual(expected);
  await sync(page);
  expect(await blocks(page)).toEqual(expected);

  await page.evaluate(() => undoLastChange());
  expect(await blocks(page)).toHaveLength(4);
});

test("sync never overwrites the user's own corrections", async ({ page }) => {
  const feed = { events: [ev("a", "02", "11:00", "12:00"), ev("b", "03", "11:00", "12:00"), ev("n", "04", "11:00", "12:00")] };
  await open(page, feed);
  await sync(page);
  await page.evaluate(() => {
    weekData.tue[0].dur = 1.5; weekData.wed[0].dur = 1.5; weekData.thu[0].description = "ran late";
    renderWeek();
  });
  await sync(page);
  feed.events = [ev("a", "02", "13:00", "14:00"), ev("n", "04", "12:00", "13:00")];
  await sync(page);
  expect(await blocks(page)).toEqual(["2027-02-02 11 1.5 SWAN LAKE", "2027-02-03 11 1.5 SWAN LAKE", "2027-02-04 11 1 SWAN LAKE"]);
  expect(await page.locator("#gcalSyncResult").textContent()).toContain("Kept your edits on 3 rehearsals");
});

test("an empty feed removes nothing, and a new address for the calendar changes nothing", async ({ page }) => {
  const feed = { events: [ev("a", "02", "11:00", "12:00")] };
  await open(page, feed);
  await sync(page);
  // As saved by the previous version, with a calendar tag before the "#".
  await page.evaluate(() => { weekData.tue[0].gcalSync = "abc123" + weekData.tue[0].gcalSync; renderWeek(); });
  await page.evaluate(() => { document.getElementById("gcalIcsUrl").value += "?other"; });
  await sync(page);
  expect(await page.locator("#gcalSyncResult").textContent()).toContain("No new matching events");
  feed.events = [];
  await sync(page);
  expect(await blocks(page)).toHaveLength(1);
});

test("sync from month and day views keeps every day", async ({ page }) => {
  const feed = { events: [ev("a", "02", "11:00", "12:00")] };
  await open(page, feed);
  await sync(page);
  for (const [view, id, day] of [["month", "m", "05"], ["day", "x", "06"]]) {
    await page.evaluate(v => setPlannerView(v), view);
    feed.events.push(ev(id, day, "11:00", "12:00"));
    await sync(page);
  }
  expect(await blocks(page)).toHaveLength(3);
});

test("undo in day view keeps the days that are not on screen", async ({ page }) => {
  await open(page, { events: [] });
  const counts = await page.evaluate(() => {
    weekData = emptyWeekData();
    weekData.mon = [{ start: 11, dur: 2, title: "A" }];
    weekData.wed = [{ start: 12, dur: 3, title: "B" }];
    currentDay = "mon";
    renderWeek();
    setPlannerView("day");
    pushUndoState();
    undoLastChange();
    return DAY_ORDER.map(day => weekData[day].length);
  });
  expect(counts).toEqual([1, 0, 1, 0, 0, 0, 0]);
});

test("saved times are exact to the minute, so pay does not depend on the start time", async ({ page }) => {
  await open(page, { events: [] });
  const wrong = await page.evaluate(() => {
    const save = list => sanitizePlannerBlocks(JSON.parse(JSON.stringify(list)));
    const old = value => Math.round(value * 100) / 100;
    let bad = 0;
    for (let s = 600; s <= 660; s += 5) for (let d = 30; d <= 240; d += 5) for (let g = 5; g <= 90; g += 5) {
      const make = f => [{ start: f(s / 60), dur: f(d / 60), title: "A" }, { start: f((s + d + g) / 60), dur: 2, title: "B" }];
      const reference = calculateDailyPay([{ start: 10, dur: d / 60 }, { start: 10 + (d + g) / 60, dur: 2 }]);
      // Both newly saved blocks and ones saved by older versions must agree.
      for (const f of [x => x, old]) if (Math.abs(calculateDailyPay(save(make(f))) - reference) > 0.001) bad++;
    }
    return bad;
  });
  expect(wrong).toBe(0);
});

test("canceled events in an imported file are skipped", async ({ page }) => {
  await open(page, { events: [] });
  const vevent = (uid, day, extra) => `BEGIN:VEVENT\nUID:${uid}\nDTSTART:202702${day}T110000\nDTEND:202702${day}T120000\n${extra}\nEND:VEVENT\n`;
  await page.locator("#fileInput").setInputFiles({
    name: "r.ics", mimeType: "text/calendar",
    buffer: Buffer.from("BEGIN:VCALENDAR\n" + vevent("1", "02", "SUMMARY:SYLVIA") +
      vevent("2", "03", "STATUS:CANCELLED\nSUMMARY:SYLVIA") + vevent("3", "04", "SUMMARY:CANCELED - SYLVIA") + "END:VCALENDAR")
  });
  await expect.poll(() => blocks(page)).toEqual(["2027-02-02 11 1 SYLVIA"]);
});

test("imported recurring series respects COUNT, alternate weeks and daylight saving", async ({ page }) => {
  await open(page, { events: [] });
  const vevent = (uid, day, rule) => `BEGIN:VEVENT\nUID:${uid}\nDTSTART:2027${day}T110000\nDTEND:2027${day}T120000\nSUMMARY:${uid}\n${rule}END:VEVENT\n`;
  await page.locator("#fileInput").setInputFiles({
    name: "r.ics", mimeType: "text/calendar",
    buffer: Buffer.from("BEGIN:VCALENDAR\n" + vevent("SYLVIA", "0310", "") +
      vevent("GISELLE", "0215", "RRULE:FREQ=WEEKLY;COUNT=4\n") +
      vevent("JEWELS", "0303", "RRULE:FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE\n") + "END:VCALENDAR")
  });
  await expect.poll(() => blocks(page)).toEqual([
    "2027-03-01 11 1 GISELLE", "2027-03-03 11 1 JEWELS", "2027-03-08 11 1 GISELLE", "2027-03-10 11 1 SYLVIA",
    "2027-03-15 11 1 JEWELS", "2027-03-17 11 1 JEWELS", "2027-03-29 11 1 JEWELS", "2027-03-31 11 1 JEWELS"]);
});

test("only the Spanos rehearsal calendar syncs", async ({ page }) => {
  const feed = { events: [ev("a", "02", "11:00", "12:00", { summary: "PETITE MORT", description: "Staff: Jaffe" })] };
  await open(page, feed);
  for (const name of ["Evangelos Spanos", "evspanos@gmail.com", "ABT Music Calendar", ""]) {
    feed.calendar = name;
    await sync(page);
    expect(await blocks(page)).toHaveLength(0);
    expect(await page.locator("#gcalSyncResult").textContent()).toContain("Nothing synced");
  }
  feed.calendar = "Spanos Rehearsal schedule";
  await sync(page);
  expect(await blocks(page)).toHaveLength(1);
});

test("remove other events keeps rehearsals and corrections", async ({ page }) => {
  const feed = { events: [ev("a", "02", "11:00", "12:00"), ev("b", "16", "11:00", "12:00")] };
  await open(page, feed);
  await sync(page);
  await page.evaluate(() => {
    weekData.tue[0].dur = 2;                                                       // corrected after syncing
    weekData.wed.push({ start: 15, dur: 1, title: "Dentist" });                    // from another calendar
    renderWeek();
    monthEvents["2027-02-16"].push({ start: 13, dur: 1, title: "SWAN LAKE" });     // corrected in the old version
    monthEvents["2027-01-05"] = [{ start: 12, dur: 1, title: "Lunch" }];
  });
  const kept = ["2027-02-02 11 2 SWAN LAKE", "2027-02-16 11 1 SWAN LAKE", "2027-02-16 13 1 SWAN LAKE"];

  feed.calendar = "Evangelos Spanos";
  await page.evaluate(() => removeOtherEvents());
  expect(await blocks(page)).toHaveLength(5);                                      // wrong calendar: untouched

  feed.calendar = "Spanos Rehearsal schedule";
  await page.evaluate(() => removeOtherEvents());
  expect(await blocks(page)).toEqual(kept);
  expect(await page.locator("#gcalSyncResult").textContent()).toMatch(/Removed 2 other events.*Kept 1/);
  await page.reload();
  expect(await blocks(page)).toEqual(kept);
});

test("removing other events can be undone", async ({ page }) => {
  await open(page, { events: [ev("a", "02", "11:00", "12:00")] });
  await page.evaluate(() => { weekData.wed.push({ start: 15, dur: 1, title: "Dentist" }); renderWeek(); });
  await page.evaluate(async () => { await removeOtherEvents(); });
  expect(await blocks(page)).toHaveLength(1);
  await page.evaluate(() => undoLastChange());
  expect(await blocks(page)).toHaveLength(2);
});
