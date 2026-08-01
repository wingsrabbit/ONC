import assert from "node:assert/strict";
import test from "node:test";

import {
  MIB_PER_SECOND_TO_MBPS,
  formatTrafficRate,
  mibPerSecondToMbps,
  trafficDisplayUnit,
} from "../frontend/src/traffic.js";


test("converts legacy MiB/s to decimal Mbps exactly", () => {
  assert.equal(MIB_PER_SECOND_TO_MBPS, 8.388608);
  assert.equal(mibPerSecondToMbps(1), 8.388608);
  assert.equal(formatTrafficRate(1), "8.39 Mbps");
  assert.equal(formatTrafficRate(85), "713.03 Mbps");
});

test("uses SI bit-rate units at each magnitude", () => {
  assert.equal(formatTrafficRate(1 / (1024 * 1024)), "8 bps");
  assert.equal(formatTrafficRate(1 / 1024), "8.2 Kbps");
  assert.equal(formatTrafficRate(125), "1.05 Gbps");
  assert.equal(formatTrafficRate(null), "—");
  assert.equal(formatTrafficRate(undefined), "—");
  assert.equal(formatTrafficRate(-1), "0 bps");
});

test("chart unit and scale use the same exact conversion", () => {
  const bps = trafficDisplayUnit([1 / (1024 * 1024)]);
  assert.equal(bps.unit, "bps");
  assert.equal(Math.round((1 / (1024 * 1024)) * bps.scale), 8);

  const kbps = trafficDisplayUnit([1 / 1024]);
  assert.equal(kbps.unit, "Kbps");
  assert.equal(((1 / 1024) * kbps.scale).toFixed(1), "8.2");

  const mbps = trafficDisplayUnit([0, 1]);
  assert.equal(mbps.unit, "Mbps");
  assert.equal(mbps.scale, 8.388608);
  assert.equal(1 * mbps.scale, mibPerSecondToMbps(1));

  const gbps = trafficDisplayUnit([125]);
  assert.equal(gbps.unit, "Gbps");
  assert.ok(Math.abs(gbps.scale - 0.008388608) < 1e-15);
});
