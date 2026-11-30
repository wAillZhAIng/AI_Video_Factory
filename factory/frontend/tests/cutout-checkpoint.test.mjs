import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const directory = path.dirname(fileURLToPath(import.meta.url));

test("task detail never revives a legacy cutout executor or retry path", () => {
  const source = fs.readFileSync(path.join(directory, "../src/components/integration-task-detail.tsx"), "utf8");
  for (const retired of ["LegacyComfyUIAdapter", "LegacyComposeAdapter", "production.resume_cutout", "production.retry", "本地 Run"]) {
    assert.doesNotMatch(source, new RegExp(retired.replaceAll(".", "\\.")));
  }
  assert.match(source, /查看剪映精细抠像队列/);
  assert.match(source, /href="\/cutout"/);
});

test("cutout, person, and quality work is surfaced through the Jianying queue", () => {
  const source = fs.readFileSync(path.join(directory, "../src/components/integration-task-detail.tsx"), "utf8");
  assert.match(source, /const cutoutNeedsQueue=\["cutout","person","quality"\]\.includes\(task\.current_stage\)/);
  assert.match(source, /抠像仅由嵌入式剪映精细队列执行/);
});
