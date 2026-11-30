// UNIT_ONLY deletion-preview contracts. No browser, network, or filesystem mutation.
/* eslint-disable @typescript-eslint/no-require-imports -- CommonJS harness transpiles the component. */
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

function load(filename, mocks) {
  const source = fs.readFileSync(path.join(__dirname, "..", filename), "utf8");
  const code = ts.transpileModule(source, { fileName: filename, compilerOptions: {
    module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX,
    esModuleInterop: true,
  } }).outputText;
  const loaded = { exports: {} };
  new Function("require", "module", "exports", code)(name => Object.hasOwn(mocks, name) ? mocks[name] : require(name), loaded, loaded.exports);
  return loaded.exports;
}

const empty = () => null;
const children = props => React.createElement("div", null, props.title, props.description, props.action, props.children);
const deletion = load("src/components/asset-deletion.tsx", {
  "@tanstack/react-query": { useQuery: empty, useQueryClient: empty },
  "lucide-react": { Trash2: empty },
  "@/components/ui/button": { Button: children },
  "@/components/ui/dialog": Object.fromEntries(["Dialog", "DialogContent", "DialogDescription", "DialogHeader", "DialogTitle"].map(name => [name, children])),
  "@/lib/api": { request: () => { throw new Error("UNIT_ONLY: no real request allowed"); } },
});

function stalePlan() {
  const assets = ["UNIT_STALE_A", "UNIT_STALE_B"].map(id => ({
    id, task_id: "UNIT_TASK", type: "source", registry_status: "registered", name: "UNIT_IDENTICAL_NAME.mp4",
    keyword: "UNIT_SAME_KEYWORD", status: "downloaded", country: "MX", external_path: "/UNIT_ONLY/SHARED.mp4",
    storage_path: "/UNIT_ONLY/SHARED.mp4", legacy_reference: {}, width: 10, height: 20, fps: 1, duration: 1,
    codec: "UNIT_CODEC", created_at: "2026-11-01T00:00:00Z",
  }));
  return { requested_asset_ids: ["UNIT_STALE_A"], expanded_asset_ids: ["UNIT_STALE_A", "UNIT_STALE_B"], assets,
    edges: [], references: [], records: [], record_actions: {}, affected_task_ids: ["UNIT_TASK_A", "UNIT_TASK_B"],
    remaining_external_media: [], published_anchor_ids: [], file_count: 0, bytes_to_release: 0,
    allocated_bytes_reclaim_estimate: 0, retained_shared_bytes: 0, retained_identity_mismatch_bytes: 100,
    can_delete: true, reasons: [], warnings: ["KEEP_IDENTITY_MISMATCH_FILE"], requires_impact_confirmation: true,
    fingerprint: "a".repeat(64), files: [{ path: "/UNIT_ONLY/SHARED.mp4", exists: true, size: 100, allocated_bytes: 4096,
      link_count: 1, shared: false, action: "KEEP_IDENTITY_MISMATCH_FILE", external_registered_media: true,
      actual_sha256: "f".repeat(64), recorded_sha256s: ["a".repeat(64), "b".repeat(64)],
      recorded_asset_sha256s: [{ asset_id: "UNIT_STALE_A", sha256: "a".repeat(64) }, { asset_id: "UNIT_STALE_B", sha256: "b".repeat(64) }] }] };
}

test("identity-mismatched external media is visibly retained, never mislabeled as deleted", () => {
  const html = renderToStaticMarkup(React.createElement(deletion.AssetFamilyDeletionPreview, { plan: stalePlan() }));
  for (const text of ["保留身份变化文件", "外部文件 · 本次保留", "当前文件 SHA-256", "失效登记 SHA-256",
    "f".repeat(64), "a".repeat(64), "b".repeat(64), "UNIT_STALE_A", "UNIT_STALE_B", "不计入释放空间", "待删除文件 0 个"])
    assert.ok(html.includes(text), text);
  assert.ok(!html.includes("将真实删除"));
  assert.ok(!html.includes("删除文件 · 外部"));
});

test("shared external media remains a retention item", () => {
  const plan = stalePlan();
  plan.files = [{ ...plan.files[0], action: "KEEP_SHARED", shared: true }];
  const html = renderToStaticMarkup(React.createElement(deletion.AssetFamilyDeletionPreview, { plan }));
  assert.ok(html.includes("保留共享文件"));
  assert.ok(html.includes("外部文件 · 本次保留"));
  assert.ok(!html.includes("将真实删除"));
});

test("retention receipt distinguishes verified preservation from a failed verification", () => {
  const base = { asset_id: "UNIT_STALE_A", status: "DELETED", record_deleted: true, deleted_asset_ids: ["UNIT_STALE_A", "UNIT_STALE_B"],
    released_bytes: 0, original_files_absent: true, retained_identity_mismatch_bytes: 100,
    preserved_identity_mismatch_files: [{ path: "/UNIT_ONLY/SHARED.mp4", actual_sha256: "f".repeat(64), preserved: true }] };
  const ok = renderToStaticMarkup(React.createElement(deletion.AssetDeletionReceipt, { result: { ...base, identity_mismatch_files_preserved: true } }));
  assert.ok(ok.includes("已删登记及关联；身份变化原文件已核实保留"));
  assert.ok(ok.includes("待删文件路径：已核实不存在"));
  assert.ok(ok.includes("f".repeat(64)));
  const failed = renderToStaticMarkup(React.createElement(deletion.AssetDeletionReceipt, { result: { ...base, identity_mismatch_files_preserved: false,
    preserved_identity_mismatch_files: [{ ...base.preserved_identity_mismatch_files[0], preserved: false }] } }));
  assert.ok(failed.includes("保留核验失败"));
  assert.ok(!failed.includes("身份变化原文件已核实保留"));
});
