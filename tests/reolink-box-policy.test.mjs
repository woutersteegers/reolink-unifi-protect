import assert from "node:assert/strict";
import test from "node:test";

import { createBoxReporter, ReolinkBoxPolicy } from "../deploy/ai-sidecar/box-policy.mjs";

const unrestricted = { objectTypes: null, zones: null, excludeZones: null };
const zone = { id: "4", polygon: [[300, 200], [600, 200], [600, 700], [300, 700]], objectTypes: ["person"] };
const person = { type: "person", confidence: 0.9, coord: [400, 300, 100, 400] };
const cat = { type: "animal", confidence: 0.33, coord: [577, 600, 110, 90] };

test("always-on sender applies classes, confidence, inclusion and exclusion zones", () => {
  const filter = new ReolinkBoxPolicy(false, { AI_MIN_MOVEMENT: "0", AI_CONFIDENCE_OVERRIDES: "animal=0.3" });
  const settings = { objectTypes: ["person"], zones: [zone], excludeZones: [] };
  const result = filter.filter([person], settings);
  assert.equal(result[0].confidence, 0.9);
  assert.deepEqual(result[0].zones, ["4"]);
  assert.equal(result[0].track_id, 1);
  assert.deepEqual(filter.filter([{ ...person, confidence: 0.4 }], settings), []);
  assert.deepEqual(filter.filter([{ ...person, confidence: 0 }], settings), []);
  assert.deepEqual(filter.filter([{ ...person, coord: [10, 10, 10, 10] }], settings), []);
  assert.deepEqual(filter.filter([person], { ...settings, objectTypes: ["vehicle"] }), []);
  assert.deepEqual(filter.filter([person], { ...settings, excludeZones: [zone] }), []);
  assert.equal(filter.filter([cat], unrestricted)[0].confidence, 0.33);
});

test("stationary jitter stays suppressed and real movement latches", () => {
  const filter = new ReolinkBoxPolicy(false);
  let now = 1_000;
  const send = coord => filter.filter([{ ...person, coord }], unrestricted, now += 400);
  const steady = [805, 923, 34, 74];
  for (let i = 0; i < 20; i++) {
    for (const coord of [steady, steady, [804, 923, 75, 74], steady, [795, 895, 47, 102]]) {
      assert.deepEqual(send(coord), []);
    }
  }
  const walk = [[300, 500, 40, 120], [315, 500, 40, 120], [330, 500, 40, 120]];
  assert.deepEqual(send(walk[0]), []);
  assert.deepEqual(send(walk[1]), []);
  const [box] = send(walk[2]);
  assert.ok(box.track_id);
  for (let i = 0; i < 20; i++) assert.equal(send(walk[2])[0].track_id, box.track_id);
});

test("on-demand keeps low-confidence camera events and stable tracker IDs", () => {
  const filter = new ReolinkBoxPolicy(true);
  const ids = [577, 645, 789].map(x => filter.filter(
    [{ ...cat, coord: [x, 600, 110, 90] }], unrestricted,
  )[0].track_id);
  assert.equal(new Set(ids).size, 1);
  const two = filter.filter([
    { ...cat, coord: [100, 600, 100, 90] },
    { ...cat, coord: [800, 600, 100, 90] },
  ], unrestricted);
  assert.notEqual(two[0].track_id, two[1].track_id);
  assert.deepEqual(filter.filter([{ ...cat, confidence: 0.1 }], unrestricted), []);
});

test("reporter refreshes settings and keeps the last settings during a brief outage", async t => {
  let now = 1_000;
  let settings = unrestricted;
  let reads = 0;
  const reports = [];
  t.mock.method(Date, "now", () => now);
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (String(url).endsWith("/settings?effective=1")) {
      reads++;
      if (!settings) throw new Error("temporary settings outage");
      return { ok: true, json: async () => settings };
    }
    assert.equal(String(url), "http://127.0.0.1:8099/detections");
    reports.push(JSON.parse(options.body).boxes);
    return { ok: true };
  });

  const report = createBoxReporter("http://127.0.0.1:8099/detections", false, { AI_MIN_MOVEMENT: "0" });
  await report([person]);
  now += 400;
  await report([person]);
  assert.equal(reads, 1);
  assert.equal(reports[0][0].track_id, reports[1][0].track_id);

  now += 1_000;
  settings = { ...unrestricted, objectTypes: [] };
  await report([person]);
  now += 1_000;
  settings = null;
  await report([person]);
  assert.equal(reads, 3);
  assert.deepEqual(reports.slice(2), [[], []]);
});
