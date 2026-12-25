"use strict";

const assert = require("assert");
const path = require("path");
const logic = require(path.join(__dirname, "..", "..", "dashboard", "fleet_logic.js"));

const stale = {
    device_id: "ve30-smoke",
    online: false,
    timestamp: "2026-09-16T12:00:00Z",
    received_at: "2026-09-16T12:00:00Z",
};
assert.strictEqual(logic.resolveFleetOnline({ online: false }, stale, false), false);
assert.strictEqual(
    logic.resolveFleetOnline({ online: false }, { ...stale, timestamp: new Date().toISOString() }, false),
    false
);
assert.strictEqual(logic.resolveFleetOnline({}, { timestamp: new Date().toISOString() }, false), false);
assert.strictEqual(logic.resolveFleetOnline({}, { timestamp: new Date().toISOString() }, true), true);
assert.strictEqual(logic.resolveFleetOnline({}, stale, true), false);
assert.strictEqual(logic.resolveFleetOnline({}, { online: true }, false), true);

assert.strictEqual(logic.isSyntheticDevice({ device_id: "ve30-smoke" }), true);
assert.strictEqual(logic.isSyntheticDevice({ device_id: "VE30-PROBE-001" }), true);
assert.strictEqual(logic.isSyntheticDevice({ device_id: "VE30-TIMECHECK" }), true);
assert.strictEqual(logic.isSyntheticDevice({ patient_id: "smoke-pr14" }), true);
assert.strictEqual(logic.isSyntheticDevice({ device_id: "VE30-AA:BB:CC:DD:EE:FF", patient_id: "PAT-KEEP" }), false);

assert.strictEqual(logic.formatSteps(null), "—");
assert.strictEqual(logic.formatSteps(undefined), "—");
assert.strictEqual(logic.formatSteps(1678), Number(1678).toLocaleString("pt-BR"));
assert.strictEqual(logic.formatBloodPressure(null, 76), "—");
assert.strictEqual(logic.formatBloodPressure(118, 76), "118/76");

const kept = logic.carryLastActivity(
    { steps: 1678, blood_pressure_sys: 118, blood_pressure_dia: 76, last_steps_at: "t1", last_bp_at: "t1" },
    { heart_rate: 90, steps: null, blood_pressure_sys: null, blood_pressure_dia: null }
);
assert.strictEqual(kept.steps, 1678);
assert.strictEqual(kept.blood_pressure_sys, 118);
assert.strictEqual(kept.blood_pressure_dia, 76);
assert.strictEqual(kept.last_steps_at, "t1");
assert.strictEqual(kept.last_bp_at, "t1");

const empty = logic.carryLastActivity(null, { heart_rate: 72 });
assert.strictEqual(empty.steps, null);
assert.strictEqual(empty.blood_pressure_sys, null);
assert.strictEqual(empty.spo2, null);

const keptSpo2 = logic.carryLastActivity(
    { spo2: 97, last_spo2_at: "t-spo2", steps: 10 },
    { heart_rate: 88, spo2: null, steps: 12 }
);
assert.strictEqual(keptSpo2.spo2, 97);
assert.strictEqual(keptSpo2.last_spo2_at, "t-spo2");
assert.strictEqual(keptSpo2.steps, 12);

const ignoredOutOfRange = logic.carryLastActivity(
    { spo2: 97 },
    { heart_rate: 80, spo2: 0 }
);
assert.strictEqual(ignoredOutOfRange.spo2, 97);

// Bateria do relógio: 0 vale, lixo não, e a última leitura válida acompanha frames sem ela.
assert.strictEqual(logic.formatBattery(63), "63%");
assert.strictEqual(logic.formatBattery(0), "0%");
assert.strictEqual(logic.formatBattery(null), "—");
assert.strictEqual(logic.formatBattery(101), "—");
assert.strictEqual(logic.formatBattery(true), "—");
const keptBattery = logic.carryLastActivity({ watch_battery_pct: 41, watch_battery_at: "t0" }, { received_at: "t1" });
assert.strictEqual(keptBattery.watch_battery_pct, 41);
assert.strictEqual(keptBattery.watch_battery_at, "t0");
assert.strictEqual(logic.carryLastActivity({}, { received_at: "t1" }).watch_battery_pct, null);

const fromTop = logic.batteryFromFrame({ watch_battery_pct: 63, watch_battery_at: "t-bat", received_at: "t1" });
assert.strictEqual(fromTop.present, true);
assert.strictEqual(fromTop.watch_battery_pct, 63);
assert.strictEqual(fromTop.watch_battery_at, "t-bat");
const fromExtra = logic.batteryFromFrame({ extra: { watch_battery_pct: 0 }, received_at: "t2" });
assert.strictEqual(fromExtra.present, true);
assert.strictEqual(fromExtra.watch_battery_pct, 0);
assert.strictEqual(fromExtra.watch_battery_at, "t2");
const fromRaw = logic.batteryFromFrame({ raw_telemetry: { watch_battery_pct: 19 }, timestamp: "t3" });
assert.strictEqual(fromRaw.watch_battery_pct, 19);
const absent = logic.batteryFromFrame({ received_at: "t4" });
assert.strictEqual(absent.present, false);
assert.strictEqual(absent.watch_battery_pct, null);
const keptLive = logic.carryLastActivity(
    { watch_battery_pct: 41, watch_battery_at: "t0" },
    { received_at: "t5" }
);
assert.strictEqual(keptLive.watch_battery_pct, 41);
const updatedLive = logic.carryLastActivity(
    { watch_battery_pct: 41, watch_battery_at: "t0" },
    { received_at: "t6", watch_battery_pct: 18, watch_battery_at: "t6" }
);
assert.strictEqual(updatedLive.watch_battery_pct, 18);
assert.strictEqual(updatedLive.watch_battery_at, "t6");

console.log("ok fleet_logic.js");
