const assert = require("node:assert/strict");
const test = require("node:test");
const { GET, POST } = require("../src/app/videofusion/[...path]/route.ts");

const origin = "http://127.0.0.1:3000";
const worker = "http://127.0.0.1:8765";
const jobId = "0".repeat(32);
const entryId = "1".repeat(32);
const ctx = key => ({ params: Promise.resolve({ path: key.split("/") }) });

function request(key, { host = "127.0.0.1:3000", headers = {}, ...options } = {}) {
  return new Request(origin + "/videofusion/" + key, {
    ...options,
    headers: { host, ...headers },
  });
}

function submit(key, data, actualOrigin = origin) {
  return request(key, {
    method: "POST",
    headers: { Origin: actualOrigin, "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
}

test("only the local automatic-cutout workbench can reach the worker", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response());
  assert.equal((await GET(request("index.html"), ctx("index.html"))).status, 404);
  assert.equal((await GET(request(`api/jobs/${jobId}/download`), ctx(`api/jobs/${jobId}/download`))).status, 404);
  assert.equal((await GET(request("cutout.html", { host: "external.test" }), ctx("cutout.html"))).status, 403);
  assert.equal((await GET(request("api/handoff", { headers: { "Sec-Fetch-Site": "cross-site" } }), ctx("api/handoff"))).status, 403);
  assert.equal((await POST(submit("api/render", {}), ctx("api/render"))).status, 404);
  assert.equal((await POST(submit("api/matting", { id: jobId }, "https://external.test"), ctx("api/matting"))).status, 403);
  assert.equal((await POST(submit("api/matting", { id: jobId, notes: "not allowed" }), ctx("api/matting"))).status, 400);
  assert.equal(fetch.mock.callCount(), 0);
});

test("automatic enqueue and explicit import recoveries bind exact jobs", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  const resume = `api/matting-queue/${entryId}/resume-import`;
  const namedPanel = `api/matting-queue/${entryId}/retry-import-via-panel`;
  const directRecovery = `api/matting-queue/${entryId}/retry-direct-open-draft-receipt-v3`;
  const recoveryBody = {
    job_id: jobId,
    automated_handoff: true,
    import_strategy_revision: "direct-open-draft-receipt-v3",
  };

  assert.equal((await POST(submit("api/matting", { id: jobId, automated_handoff: true }), ctx("api/matting"))).status, 200);
  assert.equal((await POST(submit(resume, { job_id: jobId }), ctx(resume))).status, 400);
  assert.equal((await POST(submit(resume, { job_id: jobId, automated_handoff: true }), ctx(resume))).status, 200);
  assert.equal((await POST(submit(namedPanel, { job_id: jobId, automated_handoff: true }), ctx(namedPanel))).status, 404);
  for (const data of [
    { job_id: jobId, automated_handoff: true },
    { ...recoveryBody, import_strategy_revision: "direct-open-draft-receipt-v2" },
    { ...recoveryBody, automated_handoff: false },
    { ...recoveryBody, job_id: "invalid-job" },
    { ...recoveryBody, options: {} },
  ]) {
    assert.equal((await POST(submit(directRecovery, data), ctx(directRecovery))).status, 400);
  }
  assert.equal((await POST(submit(directRecovery, recoveryBody), ctx(directRecovery))).status, 200);

  const calls = fetch.mock.calls.map(call => call.arguments);
  assert.equal(calls.length, 3);
  assert.equal(calls[0][0].origin, worker);
  assert.equal(calls[0][1].headers.get("Origin"), worker);
  assert.deepEqual(JSON.parse(calls[0][1].body), { id: jobId, automated_handoff: true });
  assert.deepEqual(JSON.parse(calls[1][1].body), { job_id: jobId, automated_handoff: true });
  assert.equal(calls[2][0].href, worker + "/" + directRecovery);
  assert.deepEqual(JSON.parse(calls[2][1].body), recoveryBody);
});

test("export retry permits only the exact job reference", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () =>
    Response.json({ handoff_status: "EXPORT_PENDING" }, { status: 202 }));
  const retry = `api/matting-queue/${entryId}/retry-export`;

  assert.equal((await POST(submit(retry, { job_id: jobId, automated_handoff: true }), ctx(retry))).status, 400);
  const response = await POST(submit(retry, { job_id: jobId }), ctx(retry));
  assert.equal(response.status, 202);
  assert.equal((await response.json()).handoff_status, "EXPORT_PENDING");
  assert.deepEqual(JSON.parse(fetch.mock.calls[0].arguments[1].body), { job_id: jobId });
});

test("Alpha preview preserves byte ranges and never redirects", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => new Response("slice", {
    status: 206,
    headers: {
      "Content-Type": "video/mp4",
      "Accept-Ranges": "bytes",
      "Content-Range": "bytes 0-4/9",
    },
  }));
  const preview = `api/jobs/${jobId}/preview`;
  const response = await GET(request(`${preview}?mode=mask`, { headers: { Range: "bytes=0-4" } }), ctx(preview));
  assert.equal(response.status, 206);
  assert.equal(response.headers.get("content-range"), "bytes 0-4/9");
  assert.equal(await response.text(), "slice");
  assert.equal(fetch.mock.calls[0].arguments[0].href, worker + "/" + preview + "?mode=mask");
  assert.equal(fetch.mock.calls[0].arguments[1].headers.get("range"), "bytes=0-4");
  assert.equal(fetch.mock.calls[0].arguments[1].redirect, "error");
  const original = await GET(request(`${preview}?mode=source`, { headers: { Range: "bytes=0-4" } }), ctx(preview));
  assert.equal(original.status, 400);
  assert.equal(fetch.mock.callCount(), 1);
});

test("handoff labels distinguish source files with identical filenames", async t => {
  const source = { id: jobId, name: "Original.mp4", video_id: "7707088904997915917", handoff_id: "handoff" };
  const other = { id: entryId, name: "Original.mp4" };
  t.mock.method(globalThis, "fetch", async () => Response.json({ media: [source, other] }));
  const response = await GET(request("api/handoff"), ctx("api/handoff"));
  assert.deepEqual((await response.json()).media, [{ ...source, name: "视频 7707088904997915917" }, other]);
});

test("legacy review, repair, and alternate-engine routes cannot reach the worker", async t => {
  const fetch = t.mock.method(globalThis, "fetch", async () => Response.json({ ok: true }));
  for (const mode of ["local-ai", "smart", "smart-fine", "chroma", "brush", "local-guided", "jianying-chroma", "jianying-basic"]) {
    assert.equal((await POST(submit("api/matting", {
      id: jobId,
      automated_handoff: true,
      options: { mode },
    }), ctx("api/matting"))).status, 400);
  }
  assert.equal((await POST(submit("api/matting", { id: jobId }), ctx("api/matting"))).status, 400);
  for (const action of ["approve", "repair", "adopt"]) {
    const path = `api/matting-queue/${entryId}/${action}`;
    assert.equal((await POST(submit(path, { job_id: jobId }), ctx(path))).status, 404);
  }
  assert.equal((await POST(submit("api/matting-custom", { job_id: jobId }), ctx("api/matting-custom"))).status, 404);
  assert.equal(fetch.mock.callCount(), 0);
});

test("embedded workbench applies the restricted layout only to the queue", async t => {
  t.mock.method(globalThis, "fetch", async target => {
    if (target.pathname.endsWith("cutout.css")) {
      return new Response("body { color: black; }", { headers: { "Content-Type": "text/css" } });
    }
    return new Response("<body><main></main></body>", { headers: { "Content-Type": "text/html" } });
  });
  const queue = await GET(request("cutout.html?view=queue"), ctx("cutout.html"));
  assert.match(await queue.text(), /data-studio-view="queue"/);
  const review = await GET(request("cutout.html?view=review"), ctx("cutout.html"));
  assert.doesNotMatch(await review.text(), /data-studio-view=/);
  const css = await GET(request("cutout.css"), ctx("cutout.css"));
  const cssText = await css.text();
  assert.match(cssText, /data-studio-view="queue"/);
  assert.doesNotMatch(cssText, /data-studio-view="review"/);
});
