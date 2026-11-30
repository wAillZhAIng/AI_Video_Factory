// UNIT_ONLY component/handler contracts. No browser, real media, approvals or paid requests.
/* eslint-disable @typescript-eslint/no-require-imports -- Match the existing Node transpile harness. */
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const ts = require("typescript");
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");

function load(file, mocks) {
  const code = ts.transpileModule(fs.readFileSync(path.join(__dirname, "..", file), "utf8"), { fileName: file,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022, jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true } }).outputText;
  const result = { exports: {} };
  new Function("require", "module", "exports", code)(name => Object.hasOwn(mocks, name) ? mocks[name] : require(name), result, result.exports);
  return result.exports;
}
const children = props => React.createElement("div", null, props.children);
const text = value => Array.isArray(value) ? value.map(text).join("") : React.isValidElement(value) ? text(value.props.children) : value == null ? "" : String(value);
function elements(value, rows = []) {
  if (Array.isArray(value)) value.forEach(item => elements(item, rows));
  else if (React.isValidElement(value)) { rows.push(value); elements(value.props.children, rows); }
  return rows;
}
async function settle() { await new Promise(resolve => setImmediate(resolve)); }

function harness(options = {}) {
  const source = { id: "unit-source", task_id: "unit-task", type: "source", registry_status: "registered", sha256: "a".repeat(64), status: "READY" };
  const asset = { id: "unit-person-v2", task_id: "unit-task", type: "person", registry_status: "registered", sha256: "b".repeat(64), status: "READY", version: 2,
    legacy_reference: { source_asset_id: source.id, source_sha256: source.sha256, alpha_sha256: "c".repeat(64), manifest_sha256: "d".repeat(64) } };
  const task = { id: "unit-task", execution_mode: "integration", status: "WAITING_REVIEW", context: { production: { current_person_asset_id: "unit-person-v1" } } };
  const detail = { task, assets: [source, asset], reviews: [], runs: [] };
  const scenario = { detail, queue: { status: "IDLE", items: [], task_ids: [] }, ...options };
  const calls = [], queries = [], invalidations = [], adopted = [], changed = [], state = [], refs = [], cancellations = [];
  const reads = new Set();
  let cursor = 0, refCursor = 0;
  class ApiRequestError extends Error { constructor(status, message) { super(message); this.status = status; } }
  const request = async (url, init = {}) => {
    calls.push({ url, init, body: init.body ? JSON.parse(init.body) : undefined });
    if (init.method !== "POST") {
      if (scenario.readHook) await scenario.readHook(init.signal);
      if (scenario.readError) throw scenario.readError instanceof Error ? scenario.readError : new Error("UNIT_READ_FAILED");
      return { ...scenario.detail, queue: scenario.queue };
    }
    if (scenario.postHook) await scenario.postHook();
    if (scenario.postError) throw scenario.postError;
    const body = JSON.parse(init.body);
    return { task_id: asset.task_id, asset_id: asset.id, review_id: body.review_id || "unit-created-review", status: body.action === "approve" ? "approved" : "rejected",
      current_person_asset_id: body.action === "approve" ? asset.id : body.expected_current_person_asset_id, route: "/compose?task=unit-task", ...scenario.response };
  };
  const mocks = {
    react: { ...React, useLayoutEffect: effect => effect(),
      useState: initial => { const index = cursor++; if (!(index in state)) state[index] = initial; return [state[index], value => { state[index] = typeof value === "function" ? value(state[index]) : value; }]; },
      useRef: initial => { const index = refCursor++; if (!(index in refs)) refs[index] = { current: initial }; return refs[index]; },
    },
    "@tanstack/react-query": {
      useQuery: query => { queries.push(query); const value = { ...scenario.detail, queue: scenario.queue };
        return { data: scenario.noCache ? undefined : value, isError: !!scenario.queryError, error: scenario.queryError, refetch: async options => {
          assert.deepEqual(options, { cancelRefetch: false });
          if (scenario.beforeRead) scenario.beforeRead(query.queryKey[0]);
          const controller=new AbortController();
          reads.add(controller);
          try { return { data: await query.queryFn({ signal: controller.signal }), isError: false }; }
          catch (error) { return { isError: true, error }; }
          finally { reads.delete(controller); }
        } };
      },
      useQueryClient: () => ({ cancelQueries: async key => { cancellations.push(key); for(const controller of reads) controller.abort(); }, invalidateQueries: async key => { invalidations.push(key); if (scenario.invalidateError) throw new Error("UNIT_REFRESH_FAILED"); } }),
    },
    "next/link": props => React.createElement("a", { href: props.href }, props.children),
    "@/components/ui/button": { Button: props => React.createElement("button", { disabled: props.disabled }, props.children) },
    "@/components/ui/textarea": { Textarea: props => React.createElement("textarea", { value: props.value, readOnly: true }) },
    "@/components/ui/dialog": { Dialog: props => props.open ? children(props) : null,
      ...Object.fromEntries(["DialogContent", "DialogDescription", "DialogHeader", "DialogTitle"].map(name => [name, children])) },
    "@/components/production-ui": { AssetPreview: props => React.createElement("div", { "data-asset": props.asset.id, "data-channel": props.channel }, props.label) },
    "@/lib/api": { ApiRequestError,
      readPersonVersionContext: (id, signal) => request(`/api/assets/${encodeURIComponent(id)}/person-version-context`, { signal }),
      decidePersonVersion: (id, input) => request(`/api/assets/${encodeURIComponent(id)}/person-version-decision`, { method: "POST", body: JSON.stringify(input) }),
      personReviewReadError: error => `${error instanceof Error ? error.message : "读取人物审核上下文失败"}；未提交审核。可重新核对（只读），不会自动重发决定。`,
    },
  };
  const { PersonVersionActions } = load("src/components/person-version-actions.tsx", mocks);
  const props = { asset, onChanged: async () => { changed.push(asset.id); if (scenario.changedError) throw new Error("UNIT_CHANGED_FAILED"); },
    onAdopted: async selected => { adopted.push(selected); if (scenario.adoptedError) throw new Error("UNIT_PICKER_FAILED"); } };
  const h = { asset, source, task, detail, scenario, props, calls, queries, invalidations, cancellations, adopted, changed, state, refs, ApiRequestError,
    render() { cursor = 0; refCursor = 0; queries.length = 0; h.tree = PersonVersionActions(props); h.elements = elements(h.tree); h.html = renderToStaticMarkup(h.tree); return h; },
    button(label) { const row = h.elements.find(row => typeof row.props.onClick === "function" && text(row.props.children) === label); assert.ok(row, "Missing actual component button " + label); return row.props; },
    posts() { return calls.filter(call => call.init.method === "POST"); },
    async open() { h.button("审核 / 采用此版本").onClick(); await settle(); h.render(); return h; },
    async click(label) { h.button(label).onClick(); await settle(); h.render(); return h; },
  };
  return h.render();
}
const approve = "确认人工审核通过并采用此版本";
const approveAndContinue = "确认通过并接续背景生产";

test("render and dialog opening never submit; exact RGB, Alpha, version and source identity are shown", async () => {
  const h = harness();
  assert.equal(h.calls.length, 0);
  assert.ok(h.queries.every(query => query.enabled === false && query.retry === false));
  await h.open();
  assert.deepEqual(h.calls.map(call => call.url), ["/api/assets/unit-person-v2/person-version-context"]);
  for (const value of [h.asset.id, "v2", h.source.id, h.source.sha256, "非当前版本", "不启动生产或付费流程"]) assert.ok(h.html.includes(value), value);
  assert.match(h.html, /data-channel="black"/); assert.match(h.html, /data-channel="alpha"/);
  assert.equal(h.posts().length, 0);
  assert.equal(h.button(approve).disabled, false);
  assert.deepEqual(h.queries.map(query => query.queryKey), [["person-version-context", "unit-person-v2"]]);
});

for(const when of ["opening read","confirmation preflight"])test(`closing cancels a pending ${when} without a decision`,async()=>{
  const h=harness();
  if(when==="confirmation preflight")await h.open();
  h.scenario.readHook=signal=>new Promise((_,reject)=>signal.addEventListener("abort",()=>reject(signal.reason),{once:true}));
  h.button(when==="opening read"?"审核 / 采用此版本":approve).onClick();
  await settle();h.render();
  assert.equal(h.button("关闭").disabled,false);
  assert.match(h.html,/正在只读核对/);
  const read=h.calls.at(-1);
  await h.click("关闭");
  assert.equal(read.init.signal.aborted,true);
  assert.deepEqual(h.cancellations,[{queryKey:["person-version-context","unit-person-v2"],exact:true}]);
  assert.equal(h.posts().length,0);
  assert.doesNotMatch(h.html,/审核并采用此精确人物版本/);
});

test("missing-review approval confirms the exact historical version and current pointer, then offers automatic composition status", async () => {
  const h = harness(); await h.open(); await h.click(approve);
  assert.equal(h.posts().length, 1);
  const call = h.posts()[0];
  assert.equal(call.url, "/api/assets/unit-person-v2/person-version-decision");
  assert.deepEqual(call.body, { action: "approve", expected_current_person_asset_id: "unit-person-v1", note: "", confirmed_person_review: true });
  assert.equal(h.adopted.length, 1); assert.equal(h.adopted[0].id, h.asset.id); assert.equal(h.adopted[0].status, "approved");
  assert.equal(h.changed.length, 1);
  for (const key of ["factory", "assets", "asset-registry", "asset-record", "task-detail", "person-version-context"]) assert.ok(h.invalidations.some(row => row.queryKey[0] === key), key);
  assert.match(h.html, /href="\/compose\?task=unit-task"/);
  assert.doesNotMatch(h.html, /href="\/review/);
  assert.equal(h.calls.some(call => /start-production|\/api\/actions/.test(call.url)), false);
});

test("opted-in approval saves the exact decision and displays its background queue receipt", async () => {
  const h = harness({ response: { route: "/background?task=unit-task", person_serial_queue_id: "unit-person-queue" } });
  h.props.continueProduction = true;
  h.render(); await h.open();
  assert.match(h.html, /独立费用许可检查/);
  assert.match(h.html, /首条成片仍须审核/);
  assert.equal(h.posts().length, 0);
  const click = h.button(approveAndContinue).onClick;
  click(); click(); await settle(); h.render();
  assert.deepEqual(h.posts().map(call => call.body), [{ action: "approve", expected_current_person_asset_id: "unit-person-v1",
    note: "", confirmed_person_review: true, continue_production: true }]);
  assert.match(h.html, /已登记到背景生产队列/);
  assert.match(h.html, /人物串行队列 unit-person-queue/);
  assert.match(h.html, /href="\/background\?task=unit-task"/);
  assert.doesNotMatch(h.html, /查看自动合成状态|已启动/);
  assert.ok(h.invalidations.some(row => row.queryKey[0] === "person-serial-queue"));
});

test("rejecting from the production entry saves only rejection", async () => {
  const h = harness(); h.props.continueProduction = true; h.render(); await h.open();
  await h.click("拒绝此版本");
  assert.deepEqual(h.posts().map(call => call.body), [{ action: "reject", expected_current_person_asset_id: "unit-person-v1", note: "" }]);
  assert.match(h.html, /此精确人物版本已拒绝/);
  assert.doesNotMatch(h.html, /查看背景生产工作台/);
});

test("a non-continuation caller treats an unexpected production queue receipt as uncertain", async () => {
  const h = harness({ response: { person_serial_queue_id: "unexpected-queue" } });
  await h.open(); await h.click(approve);
  assert.equal(Object.hasOwn(h.posts()[0].body, "continue_production"), false);
  assert.match(h.html, /提交结果未确认/);
  assert.doesNotMatch(h.html, /查看背景生产工作台|查看自动合成状态/);
  assert.equal(h.adopted.length, 0);
});

for (const [name, response] of [
  ["missing queue", { route: "/background?task=unit-task" }],
  ["blank queue", { route: "/background?task=unit-task", person_serial_queue_id: " " }],
  ["foreign task route", { route: "/background?task=another-task", person_serial_queue_id: "unit-person-queue" }],
  ["automatic-status receipt", { route: "/compose?task=unit-task" }],
]) test(`opted-in approval treats ${name} as uncertain and locks the submission`, async () => {
  const h = harness({ response }); h.props.continueProduction = true; h.render(); await h.open();
  const click = h.button(approveAndContinue).onClick;
  click(); await settle(); click(); await settle(); h.render();
  assert.equal(h.posts().length, 1);
  assert.match(h.html, /提交结果未确认/);
  assert.doesNotMatch(h.html, /查看背景生产工作台|查看自动合成状态/);
  assert.equal(h.adopted.length, 0);
});

test("changing production intent during the final preflight invalidates the earlier confirmation", async () => {
  const h = harness(); h.props.continueProduction = true; h.render(); await h.open();
  h.scenario.beforeRead = () => { h.props.continueProduction = false; h.render(); };
  await h.click(approveAndContinue);
  assert.equal(h.posts().length, 0);
  assert.match(h.html, /接续生产选项已变化/);
  assert.equal(h.button(approve).disabled, true);
});

test("no existing person pointer is sent as required explicit null", async () => {
  const h = harness(); delete h.task.context.production.current_person_asset_id;
  h.render(); await h.open(); await h.click(approve);
  assert.equal(Object.hasOwn(h.posts()[0].body, "expected_current_person_asset_id"), true);
  assert.equal(h.posts()[0].body.expected_current_person_asset_id, null);
});

test("an existing ordinary review is bound exactly and a reject never adopts", async () => {
  const h = harness(); const review = { id: "ordinary-review", task_id: h.task.id, asset_id: h.asset.id, status: "pending" };
  h.detail.reviews.push(review); h.props.review = review;
  h.render(); await h.open();
  const textarea = h.elements.find(row => row.props["aria-label"] === "人物版本审核说明");
  textarea.props.onChange({ target: { value: "  UNIT_ONLY bad edge  " } }); h.render();
  await h.click("拒绝此版本");
  assert.deepEqual(h.posts()[0].body, { action: "reject", expected_current_person_asset_id: "unit-person-v1", note: "UNIT_ONLY bad edge", review_id: review.id });
  assert.equal(h.adopted.length, 0); assert.match(h.html, /此精确人物版本已拒绝/); assert.doesNotMatch(h.html, /查看自动合成状态/);
});

test("synchronous duplicate clicks and a consumed success closure submit once", async () => {
  const h = harness(); await h.open();
  const click = h.button(approve).onClick;
  click(); click(); await settle(); click(); await settle(); h.render();
  assert.equal(h.posts().length, 1);
});

test("fresh task detail is authoritative over a stale supplied task", async () => {
  const h = harness(); h.props.task = { ...h.task, context: { production: { current_person_asset_id: "stale-pointer" } } };
  h.render(); await h.open(); await h.click(approve);
  assert.equal(h.posts()[0].body.expected_current_person_asset_id, "unit-person-v1");
});

test("pointer changes in preflight reject the old confirmation, including old handler after reconfirmation", async () => {
  const h = harness(); await h.open(); const old = h.button(approve).onClick;
  h.task.context.production.current_person_asset_id = "newly-selected-person";
  old(); await settle(); h.render();
  assert.equal(h.posts().length, 0); assert.match(h.html, /指针或审核状态已变化/);
  await h.click("重新核对（只读）");
  old(); await settle(); assert.equal(h.posts().length, 0);
  await h.click(approve); assert.equal(h.posts().length, 1);
  assert.equal(h.posts()[0].body.expected_current_person_asset_id, "newly-selected-person");
});

for (const [name, change] of [
  ["cross-owner serial queue block from compact context", h => { h.detail.blocked_reason = "PERSON_REVIEW_TASK_BUSY：所属任务仍在人物串行队列中"; }],
  ["active run", h => h.detail.runs.push({ task_id: h.task.id, status: "verifying" })],
  ["paused task", h => { h.task.status = "PAUSED"; }],
  ["cancelled task", h => { h.task.status = "CANCELLED"; }],
  ["queued task", h => { h.task.status = "QUEUED"; }],
  ["pause request", h => { h.task.context.production.requested_action = "pause"; }],
  ["paused owner queue", h => { h.scenario.queue = { status: "PAUSED", task_ids: [h.task.id] }; }],
  ["unknown external request", h => { h.task.context.production.waiting = { reason: "UNKNOWN_EXTERNAL_REQUEST" }; }],
  ["source identity missing", h => { h.detail.assets = [h.asset]; }],
  ["foreign review", h => { h.props.review = { id: "foreign", task_id: "other", asset_id: h.asset.id, status: "pending" }; }],
  ["foreign owner detail", h => { h.scenario.detail = { ...h.detail, task: { ...h.task, id: "other" } }; }],
  ["unregistered person", h => { h.asset.registry_status = "unverified"; }],
  ["technical person", h => { h.asset.legacy_reference.execution_scope = "TECHNICAL_VALIDATION"; }],
  ["superseded person", h => { h.asset.legacy_reference.superseded_by_person_asset_id = "other"; }],
  ["disabled caller", h => { h.props.disabled = true; }],
  ["failed latest read", h => { h.scenario.readError = true; }],
]) test(`${name} cannot post even when its handler is called directly`, async () => {
  const h = harness(); change(h); h.render(); await h.open();
  assert.equal(h.button(approve).disabled, true);
  h.button(approve).onClick(); await settle(); assert.equal(h.posts().length, 0);
});

for (const [name, change, allowed] of [
  ["legacy source hash uniquely binds one registered source", h => { delete h.asset.legacy_reference.source_asset_id; }, true],
  ["explicit missing source never hash-falls back", h => { h.asset.legacy_reference.source_asset_id = "missing-explicit-source"; }, false],
  ["explicit empty source never hash-falls back", h => { h.asset.legacy_reference.source_asset_id = ""; }, false],
  ["ambiguous legacy source hash is blocked", h => { delete h.asset.legacy_reference.source_asset_id; h.detail.assets.push({ ...h.source, id: "duplicate-source" }); }, false],
  ["explicit valid source can disambiguate same-hash sources", h => { h.detail.assets.push({ ...h.source, id: "duplicate-source" }); }, true],
  ["an unregistered hash match cannot supply source identity", h => { h.source.registry_status = "unverified"; }, false],
  ["a technical hash match cannot supply source identity", h => { h.source.legacy_reference = { execution_scope: "TECHNICAL_VALIDATION" }; }, false],
]) test(name, async () => {
  const h = harness(); change(h); h.render(); await h.open();
  assert.equal(h.button(approve).disabled, !allowed);
  await h.click(approve); assert.equal(h.posts().length, allowed ? 1 : 0);
});

test("a running unrelated task queue does not block this owner", async () => {
  const h = harness({ queue: { status: "RUNNING", task_ids: ["other-task"], items: [{ task_id: "other-task" }] } });
  await h.open(); await h.click(approve); assert.equal(h.posts().length, 1);
});

for (const response of [{ asset_id: "foreign" }, { task_id: "foreign" }, { review_id: "foreign" }, { status: "rejected" }, { current_person_asset_id: "foreign" }, { route: "/review" }]) test(`mismatched receipt ${JSON.stringify(response)} locks uncertain submission`, async () => {
  const h = harness({ response }); const review = { id: "bound-review", task_id: h.task.id, asset_id: h.asset.id, status: "pending" };
  h.detail.reviews.push(review); h.props.review = review; h.render(); await h.open();
  const old = h.button(approve).onClick; old(); await settle(); old(); await settle(); h.render();
  assert.equal(h.posts().length, 1); assert.equal(h.adopted.length, 0); assert.equal(h.changed.length, 0);
  assert.match(h.html, /提交结果未确认/);
});

test("network uncertainty survives closing and reopening; read-only refresh never resubmits", async () => {
  const h = harness({ postError: new Error("UNIT_NETWORK_LOST") }); await h.open(); await h.click(approve);
  assert.match(h.html, /不会自动或重复提交/); assert.equal(h.button(approve).disabled, true);
  await h.click("关闭"); await h.open(); await h.click(approve); await h.click("重新核对（只读）");
  assert.equal(h.posts().length, 1); assert.equal(h.adopted.length, 0);
  assert.match(h.html, /只读刷新人物审核上下文/);
});

for (const status of [408, 500]) test(`HTTP ${status} is uncertain; even an old closure cannot resubmit`, async () => {
  const h = harness(); h.scenario.postError = new h.ApiRequestError(status, "UNIT_SERVER_FAILURE");
  await h.open(); const click = h.button(approve).onClick;
  click(); await settle(); click(); await settle(); h.render();
  assert.equal(h.posts().length, 1); assert.match(h.html, /提交结果未确认/);
  await h.click("重新核对（只读）"); assert.equal(h.posts().length, 1);
  assert.ok(h.calls.filter(call => call.init.method !== "POST").every(call => call.url.endsWith("/person-version-context")));
});

test("definitive 409 requires fresh explicit confirmation, not automatic retry", async () => {
  const h = harness(); h.scenario.postError = new h.ApiRequestError(409, "CURRENT_VERSION_CHANGED");
  await h.open(); await h.click(approve); assert.equal(h.posts().length, 1);
  assert.match(h.html, /CURRENT_VERSION_CHANGED/); assert.doesNotMatch(h.html, /提交结果未确认/);
  await h.click(approve); assert.equal(h.posts().length, 1);
});

for (const failure of ["changedError", "adoptedError", "invalidateError"]) test(`${failure} after verified save is not reported as uncertain submission`, async () => {
  const h = harness({ [failure]: true }); await h.open(); await h.click(approve);
  assert.equal(h.posts().length, 1); assert.equal(h.adopted.length, 1);
  assert.match(h.html, /已保存/); assert.match(h.html, /勿重复提交/); assert.doesNotMatch(h.html, /提交结果未确认/);
  assert.match(h.html, /查看自动合成状态/);
});

test("already approved review cannot be rejected and rejected review cannot be approved", async () => {
  for (const status of ["approved", "rejected"]) {
    const h = harness(); h.detail.reviews.push({ id: "decided", task_id: h.task.id, asset_id: h.asset.id, status }); h.render(); await h.open();
    const name = status === "approved" ? "拒绝此版本" : approve;
    assert.equal(h.button(name).disabled, true); await h.click(name); assert.equal(h.posts().length, 0);
  }
});
