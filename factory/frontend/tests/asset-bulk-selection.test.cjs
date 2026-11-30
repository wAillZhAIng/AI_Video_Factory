// UNIT_ONLY. Local component/query contracts; no network, real media or deletion.
/* eslint-disable @typescript-eslint/no-require-imports -- CommonJS harness transpiles application TSX. */
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const { QueryClient, QueryObserver } = require("@tanstack/react-query");

function load(filename, mocks) {
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, "..", filename), "utf8"), { fileName: filename,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true } }).outputText;
  const loadedModule = { exports: {} };
  new Function("require", "module", "exports", code)(name => Object.hasOwn(mocks, name) ? mocks[name] : require(name), loadedModule, loadedModule.exports);
  return loadedModule.exports;
}
const empty = () => null;
const children = props => React.createElement("div", null, props.title, props.description, props.children);
const label = value => Array.isArray(value) ? value.map(label).join("") : React.isValidElement(value) ? label(value.props.children) : typeof value === "string" ? value : "";
const sources = Array.from({ length: 21 }, (_, index) => ({ id: `UNIT_SOURCE_${String(index).padStart(2, "0")}`, task_id: `UNIT_TASK_${index}`,
  name: `UNIT_ONLY_${index}.mp4`, type: "source", status: "downloaded", registry_status: "registered", country: "MX", keyword: "UNIT_KEYWORD",
  storage_path: `/UNIT_ONLY/${index}.mp4`, size: 100, duration: 1, legacy_reference: {} }));

function harness({ mediaError = false, recordsError = false, cachedRecords = true, selected = [] } = {}) {
  let cursor = 0;
  const values = ["production", "all", "", selected, [], []], queries = [], calls = [], dialogs = [], inputs = [], buttons = [], refetches = {};
  const family = { requested_asset_ids: sources.map(item => item.id).sort(), expanded_asset_ids: sources.map(item => item.id).sort(),
    can_delete: true, fingerprint: "f".repeat(64) };
  const request = async (url, options, timeoutMs) => { calls.push({ url, options, timeoutMs });
    if (url.endsWith("family-deletion-plan")) return family;
    if (url.includes("media-status")) return [];
    if (url.includes("storage-usage")) return { logical_bytes: 1, allocated_bytes: 1, file_count: 1, disk_free_bytes: 1 };
    return sources; };
  const common = { "@/lib/api": { API_URL: "https://UNIT_ONLY.invalid", request }, "@/components/ui/button": { Button: props => {
    buttons.push(props); return React.createElement("button", { disabled: props.disabled }, props.children); } },
    "@/components/ui/dialog": Object.fromEntries(["Dialog", "DialogContent", "DialogDescription", "DialogHeader", "DialogTitle"].map(name => [name, children])),
    "lucide-react": { Trash2: empty, RefreshCw: empty, Search: empty } };
  const deletion = load("src/components/asset-deletion.tsx", { ...common,
    "@tanstack/react-query": { useQuery: empty, useQueryClient: empty } });
  const queryMock = options => {
    queries.push(options);
    const key = options.queryKey[0], error = key === "asset-media-status" && mediaError || key === "asset-registry" && recordsError;
    const data = key === "asset-registry" ? cachedRecords ? sources : undefined
      : key === "asset-media-status" ? sources.map(item => ({ asset_id: item.id, available: true, preview_available: true }))
      : key === "asset-storage-usage" ? { logical_bytes: 1, allocated_bytes: 1, file_count: 21, disk_free_bytes: 1 }
      : undefined;
    return { data, error: error ? new Error("UNIT_STATUS_TIMEOUT") : null, isError: !!error, isPending: false, isFetching: false,
      refetch: async () => { refetches[key] = (refetches[key] || 0) + 1;
        return options.queryFn({ signal: new AbortController().signal }); } };
  };
  const mocks = { ...common,
    react: { ...React, useState: initial => { const index = cursor++; if (!(index in values)) values[index] = initial;
      return [values[index], update => { values[index] = typeof update === "function" ? update(values[index]) : update; }]; } },
    "next/link": props => React.createElement("a", { href: props.href }, props.children),
    "@tanstack/react-query": { useQuery: queryMock },
    "@/components/ui/input": { Input: empty },
    "@/components/factory-ui": Object.fromEntries(["PageHeading", "Panel", "StatusBadge", "EmptyState"].map(name => [name, children])),
    "@/components/asset-local-file": { AssetLocalFile: empty },
    "@/components/asset-workflow-start": { AssetWorkflowStart: empty },
    "@/components/person-version-actions": { PersonVersionActions: empty },
    "@/components/asset-deletion": { ...deletion, AssetFamilyDeletionPreview: empty, AssetDeletionDialog: props => { dialogs.push(props); return null; } },
    "@/lib/types": { durationLabel: () => "UNIT_DURATION" },
  };
  const Page = load("src/app/assets/page.tsx", mocks).default;
  function walk(value) { if (Array.isArray(value)) value.forEach(walk); else if (React.isValidElement(value)) {
    if (value.type === "input") inputs.push(value.props);
    walk(value.props.children);
  } }
  // The raw page tree exposes checkbox handlers; SSR also renders card/error text and dialog props.
  const h = { values, queries, calls, dialogs, inputs, buttons, refetches, common, deletion,
    render() { cursor = 0; for (const rows of [queries, dialogs, inputs, buttons]) rows.length = 0;
      const tree = Page(); walk(tree); h.html = renderToStaticMarkup(tree); return h; },
    input(name) { return inputs.find(input => input["aria-label"] === name); },
    query(name) { return queries.find(query => query.queryKey[0] === name); },
    batch() { return dialogs.find(dialog => dialog.label === "删除选中及关联"); },
  };
  return h.render();
}

test("checking 21 source cards makes no family-plan request and does not invent linked counts", () => {
  const h = harness(), client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  try {
    for (const source of sources) {
      h.input("选择素材 " + source.id).onChange({ target: { checked: true } });
      h.render();
      const query = h.query("asset-family-deletion-plan");
      assert.equal(query.enabled, false);
      const observer = new QueryObserver(client, query), unsubscribe = observer.subscribe(() => {});
      unsubscribe(); observer.destroy();
    }
    assert.equal(h.calls.length, 0);
    assert.deepEqual(h.batch().assets.map(item => item.id), sources.map(item => item.id));
    assert.equal(h.values[3].length, 21);
    assert.ok(h.html.includes("手动选择 21 项"));
    assert.ok(h.html.includes("关联在删除前核对"));
    assert.ok(!h.html.includes("上次核对联动"));
  } finally { client.clear(); }
});

test("opening the batch dialog starts one shared cancellable plan for all 21 exact root IDs", async () => {
  const h = harness({ selected: sources.map(item => item.id) });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity } } });
  const pageObserver = new QueryObserver(client, h.query("asset-family-deletion-plan"));
  const pageUnsubscribe = pageObserver.subscribe(() => {});
  const state = [true, "", false, "", [], h.batch().assets]; let cursor = 0, dialogQuery;
  const dialogModule = load("src/components/asset-deletion.tsx", { ...h.common,
    react: { ...React, useState: initial => { const index = cursor++; if (!(index in state)) state[index] = initial; return [state[index], () => {}]; } },
    "@tanstack/react-query": { useQuery: options => { dialogQuery = options; return { isPending: true, isFetching: true }; }, useQueryClient: () => client },
  });
  dialogModule.AssetDeletionDialog({ assets: h.batch().assets });
  const dialogObserver = new QueryObserver(client, dialogQuery), dialogUnsubscribe = dialogObserver.subscribe(() => {});
  try {
    await new Promise(resolve => setImmediate(resolve));
    assert.deepEqual(dialogQuery.queryKey, h.query("asset-family-deletion-plan").queryKey);
    assert.equal(dialogQuery.enabled, true);
    assert.equal(dialogQuery.retry, false);
    assert.equal(h.calls.length, 1);
    assert.equal(h.calls[0].url, "/api/assets/family-deletion-plan");
    assert.equal(h.calls[0].timeoutMs, 120000);
    assert.ok(h.calls[0].options.signal instanceof AbortSignal);
    assert.deepEqual(JSON.parse(h.calls[0].options.body), { asset_ids: sources.map(item => item.id).sort(), scope: "production" });
  } finally { pageUnsubscribe(); dialogUnsubscribe(); pageObserver.destroy(); dialogObserver.destroy(); client.clear(); }
});

test("media or cached-registry refresh failures keep all 21 cards, selections and the deletion entry", () => {
  for (const errors of [{ mediaError: true }, { mediaError: true, recordsError: true }]) {
    const h = harness({ ...errors, selected: sources.map(item => item.id) });
    assert.equal(h.inputs.filter(input => input["aria-label"]?.startsWith("选择素材 ")).length, 21);
    assert.ok(sources.every(source => h.input("选择素材 " + source.id).checked));
    assert.equal(h.batch().assets.length, 21);
    assert.ok(h.html.includes("素材列表和选择已保留"));
    assert.ok(h.html.includes("媒体状态暂不可用 · 可继续选择并核对删除"));
    if (errors.recordsError) assert.ok(h.html.includes("当前显示上次读取的列表"));
    const media = h.query("asset-media-status");
    assert.equal(media.retry, false);
    assert.equal(media.refetchInterval({ state: { error: new Error("UNIT") } }), false);
    assert.equal(media.refetchOnWindowFocus, false);
    assert.equal(media.refetchOnReconnect, false);
    assert.equal(h.calls.length, 0);
  }
});

test("asset GETs consume cancellation and a deadline; global refresh never queues a family or global-protection plan", async () => {
  const h = harness({ selected: sources.map(item => item.id) });
  for (const key of ["asset-registry", "asset-media-status", "asset-storage-usage"]) {
    const query = h.query(key), controller = new AbortController();
    assert.equal(query.retry, false);
    await query.queryFn({ signal: controller.signal });
    const call = h.calls.at(-1);
    assert.equal(call.options.signal, controller.signal);
    assert.equal(call.timeoutMs, 120000);
    assert.equal(call.options.method, undefined);
  }
  h.buttons.find(button => label(button.children) === "刷新素材").onClick();
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(h.refetches, { "asset-registry": 1, "asset-media-status": 1, "asset-storage-usage": 1 });
  assert.ok(!h.calls.some(call => call.url.includes("family-deletion-plan") || call.url.includes("deletion-status")));
});
