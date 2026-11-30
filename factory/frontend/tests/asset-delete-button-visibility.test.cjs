// UNIT_ONLY deletion dialog states. No backend, browser or media deletion.
/* eslint-disable @typescript-eslint/no-require-imports -- CommonJS harness transpiles application TSX. */
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

const root = { id: "UNIT_SELECTED_SOURCE", task_id: "UNIT_TASK", type: "source", name: "UNIT_ONLY_SELECTED.mp4",
  storage_path: "/UNIT_ONLY/selected.mp4", status: "downloaded", registry_status: "registered" };
const plan = { requested_asset_ids: [root.id], expanded_asset_ids: [root.id], assets: [root], edges: [], references: [], files: [],
  file_count: 0, bytes_to_release: 0, records: [], record_actions: {}, affected_task_ids: [root.task_id],
  remaining_external_media: [], published_anchor_ids: [], allocated_bytes_reclaim_estimate: 0, retained_shared_bytes: 0,
  can_delete: true, reasons: [], warnings: [], requires_impact_confirmation: true, fingerprint: "a".repeat(64) };
const children = props => React.createElement("div", null, props.children);
const empty = () => null;
const label = value => Array.isArray(value) ? value.map(label).join("") : React.isValidElement(value) ? label(value.props.children) : typeof value === "string" ? value : "";
function elements(value, rows = []) {
  if (Array.isArray(value)) value.forEach(item => elements(item, rows));
  else if (React.isValidElement(value)) { rows.push(value); elements(value.props.children, rows); }
  return rows;
}
function harness(config = {}) {
  const calls = [], queries = [], callbacks = [];
  const values = [true, config.confirmed || "", false, "", config.results || [], [root]];
  let cursor = 0, refetches = 0;
  const mocks = {
    react: { ...React, useState: initial => { const index = cursor++; if (!(index in values)) values[index] = initial;
      return [values[index], update => { values[index] = typeof update === "function" ? update(values[index]) : update; }]; } },
    "@tanstack/react-query": { useQuery: options => { queries.push(options); return {
      data: Object.hasOwn(config, "plan") ? config.plan : plan, isPending: !!config.pending, isFetching: !!config.fetching,
      isError: !!config.queryError, error: config.queryError, refetch: async () => { refetches++; },
    }; }, useQueryClient: () => ({ invalidateQueries: async () => {}, cancelQueries: async () => {} }) },
    "lucide-react": { Trash2: empty }, "@/components/ui/button": { Button: children },
    "@/components/ui/dialog": Object.fromEntries(["Dialog", "DialogContent", "DialogDescription", "DialogHeader", "DialogTitle"].map(name => [name, children])),
    "@/lib/api": { request: async (url, options) => { calls.push({ url, options }); if (config.requestError) throw config.requestError;
      return { status: "DELETED", record_deleted: true, deleted_asset_ids: [root.id], audit_id: "UNIT_DELETE_AUDIT", original_files_absent: true }; } },
  };
  const filename = "src/components/asset-deletion.tsx";
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, "..", filename), "utf8"), { fileName: filename,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true } }).outputText;
  const loadedModule = { exports: {} };
  new Function("require", "module", "exports", code)(name => Object.hasOwn(mocks, name) ? mocks[name] : require(name), loadedModule, loadedModule.exports);
  const h = { calls, queries, callbacks, values,
    render() { cursor = 0; h.tree = loadedModule.exports.AssetDeletionDialog({ assets: [root], onDeleted: results => callbacks.push(results) });
      h.elements = elements(h.tree); h.html = renderToStaticMarkup(h.tree); return h; },
    button(text) { return h.elements.find(row => row.type === children && label(row.props.children) === text); },
    input(text) { return h.elements.find(row => row.props["aria-label"] === text); },
    get refetches() { return refetches; } };
  return h.render();
}

test("pending plan visibly keeps a disabled delete button, manual selection and an accurate waiting reason", () => {
  const h = harness({ plan: undefined, pending: true, fetching: true });
  const button = h.button("核对中，暂不可删除");
  assert.ok(button);
  assert.equal(button.props.disabled, true);
  assert.equal(button.props.onClick, undefined);
  assert.ok(button.props.title.includes("核对完成前无法删除"));
  assert.ok(h.html.includes(root.id));
  assert.ok(h.html.includes(root.name));
  assert.equal(h.button("重新检查").props.disabled, true);
  assert.equal(h.button("关闭").props.disabled, false);
  assert.equal(h.calls.length, 0);
});

test("timeout shows a disabled delete button and explicit read-only recheck without a delete request", async () => {
  for (const cachedPlan of [undefined, plan]) {
    const h = harness({ plan: cachedPlan, confirmed: plan.fingerprint, queryError: new Error("UNIT_SIGNAL_TIMED_OUT") });
    const button = h.button("核对失败，暂不可删除");
    assert.ok(button);
    assert.equal(button.props.disabled, true);
    assert.equal(button.props.onClick, undefined);
    assert.ok(h.html.includes("UNIT_SIGNAL_TIMED_OUT"));
    assert.ok(h.html.includes("尚未提交删除"));
    assert.equal(h.input("确认永久删除媒体"), undefined, "a failed refresh cannot authorize an old cached plan");
    assert.equal(h.button("重新检查").props.disabled, false);
    await h.button("重新检查").props.onClick();
    assert.equal(h.refetches, 1);
    assert.equal(h.calls.length, 0);
  }
});

test("protected plan shows its delete button and exact protection reason while retaining all guards", () => {
  const h = harness({ plan: { ...plan, can_delete: false, reasons: ["RUNNING", "MEDIA_IDENTITY_MISMATCH"] }, confirmed: plan.fingerprint });
  const button = h.button("保护未通过，暂不可删除");
  assert.ok(button);
  assert.equal(button.props.disabled, true);
  assert.equal(button.props.onClick, undefined);
  assert.ok(button.props.title.includes("相关任务正在运行"));
  assert.ok(button.props.title.includes("MEDIA_IDENTITY_MISMATCH"));
  assert.equal(h.input("确认永久删除媒体"), undefined);
  assert.equal(h.button("重新检查").props.disabled, false);
  assert.equal(h.calls.length, 0);
});

test("ready deletion still requires the current plan fingerprint and cannot run while refetching", async () => {
  for (const confirmed of ["", "b".repeat(64)]) {
    const h = harness({ confirmed });
    const button = h.button("确认联动删除 1 项");
    assert.ok(button);
    assert.equal(button.props.disabled, true);
    assert.ok(button.props.title.includes("计划指纹一致"));
    await button.props.onClick();
    assert.equal(h.calls.length, 0);
    h.input("确认永久删除媒体").props.onChange({ target: { checked: true } });
    h.render();
    assert.equal(h.button("确认联动删除 1 项").props.disabled, false);
  }
  const refreshing = harness({ confirmed: plan.fingerprint, fetching: true });
  assert.equal(refreshing.button("确认联动删除 1 项").props.disabled, true);
  assert.ok(refreshing.button("确认联动删除 1 项").props.title.includes("正在核对"));
  await refreshing.button("确认联动删除 1 项").props.onClick();
  assert.equal(refreshing.calls.length, 0);
});

test("confirmed success sends once and removes duplicate delete actions after showing its receipt", async () => {
  const h = harness({ confirmed: plan.fingerprint });
  await h.button("确认联动删除 1 项").props.onClick();
  h.render();
  assert.equal(h.calls.length, 1);
  assert.equal(h.calls[0].url, "/api/assets/family-delete");
  assert.equal(JSON.parse(h.calls[0].options.body).fingerprint, plan.fingerprint);
  assert.equal(h.button("确认联动删除 1 项"), undefined);
  assert.equal(h.button("核对失败，暂不可删除"), undefined);
  assert.ok(h.html.includes("UNIT_DELETE_AUDIT"));
});

test("unknown deletion result remains visible and rendering or read-only recheck never resubmits deletion", async () => {
  const config = { confirmed: plan.fingerprint, requestError: new TypeError("UNIT_NETWORK_RESULT_UNKNOWN") };
  const h = harness(config);
  await h.button("确认联动删除 1 项").props.onClick();
  config.queryError = new Error("UNIT_RECHECK_TIMEOUT");
  h.render(); h.render();
  assert.ok(h.html.includes("UNIT_NETWORK_RESULT_UNKNOWN"), "the original mutation error remains visible during a failed plan refresh");
  assert.equal(h.button("核对失败，暂不可删除").props.disabled, true);
  assert.equal(h.calls.length, 1);
  await h.button("重新检查").props.onClick();
  assert.equal(h.calls.length, 1);
  assert.equal(h.refetches, 2);
  assert.deepEqual(h.callbacks, []);
});
