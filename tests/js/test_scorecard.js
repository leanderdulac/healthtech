"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");

const html = fs.readFileSync(path.join(__dirname, "..", "..", "dashboard", "index.html"), "utf8");
assert.ok(html.includes('data-tab="scorecard"'));
assert.ok(html.includes('id="view-scorecard"'));
assert.ok(html.includes("scorecard.js"));
assert.ok(html.includes("sem nome, telefone ou identificador de paciente") || html.includes("Sem nome, telefone ou identificador de paciente"));

const js = fs.readFileSync(path.join(__dirname, "..", "..", "dashboard", "scorecard.js"), "utf8");
assert.ok(js.includes("/api/v1/ops/scorecard"));
assert.ok(js.includes("MOTION_ARTIFACT") || js.includes("Artefato de movimento"));
console.log("scorecard dashboard markup ok");
