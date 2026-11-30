// UNIT_ONLY regression boundary for the Jianying-only production control.
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../src/components/real-workbench.tsx"), "utf8");

test("automatic production control has no legacy local or AI cutout request path", () => {
  for (const retired of [
    "/api/local-cutout",
    "/api/ai-cutout",
    "FactoryAICutout",
    "LegacyComfyUIAdapter",
    "REPAIR_AI_CUTOUT",
    "RESUME_AI_PERSON_HANDOFF",
    "REPAIR_AI_COMPOSITION_PIXELS",
    "production.resume_cutout",
  ]) assert.equal(source.includes(retired), false, retired);
  assert.match(source, /仅剪映精细抠像可通过此工作台进入后续流程/);
  assert.match(source, /const jianyingQueueRequired=\["cutout","person"\]\.includes\(retryStage \|\| ""\)/);
  assert.match(source, /旧抠像阶段已退役；请在剪映精细抠像队列核对或恢复/);
});

test("VideoFusion v1 and v2 policies both require automatic Alpha-gated composition", () => {
  assert.match(source, /factory\.videofusion-policy\.v1/);
  assert.match(source, /factory\.videofusion-policy\.v2/);
  assert.match(source, /AUTOMATIC_AFTER_QUALITY_PASS/);
  assert.doesNotMatch(source, /AUTOMATIC_AFTER_VERIFIED_PERSON_APPROVAL/);
});
