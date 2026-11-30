const workerPort = Number(process.env.VIDEOFUSION_PORT || "8765");
if (!Number.isInteger(workerPort) || workerPort < 1024 || workerPort > 65535) {
  throw new Error("VIDEOFUSION_PORT must be between 1024 and 65535");
}
const WORKER_ORIGIN = `http://127.0.0.1:${workerPort}`;
const STATIC = new Set(["cutout.html", "cutout.css", "cutout.js"]);
const READ_API = new Set(["api/health", "api/handoff", "api/matting-queue"]);
const PREVIEW = /^api\/jobs\/[a-f0-9]{32}\/preview$/;
const DIRECT_OPEN_DRAFT_RECEIPT_V3 = "direct-open-draft-receipt-v3";
const QUEUE_ACTION = /^api\/matting-queue\/[a-f0-9]{32}\/(retry-export|resume-import|retry-direct-open-draft-receipt-v3)$/;
const JOB_ID = /^[a-f0-9]{32}$/;
const JSON_LIMIT = 8192;
const EMBED_STYLES = `
body[data-studio-view] > main > header { display: none; }
body[data-studio-view="queue"] #queue button[data-queue-id] { display: none; }
`;

type Context = { params: Promise<{ path: string[] }> };

function isLocalHost(host: string | null): host is string {
  return host !== null && /^(?:127\.0\.0\.1|localhost)(?::[1-9][0-9]{0,4})?$/.test(host);
}

function failure(error: string, status: number) {
  return Response.json({ error }, { status, headers: { "Cache-Control": "no-store" } });
}

async function jsonBody(request: Request, limit: number): Promise<Record<string, unknown>> {
  const contentType = request.headers.get("content-type")?.split(";")[0].trim().toLowerCase();
  if (contentType !== "application/json" || !request.body) throw Error();
  const reader = request.body.getReader();
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let bytes = 0;
  let text = "";
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      bytes += value.byteLength;
      if (bytes > limit) {
        void reader.cancel().catch(() => {});
        throw Error();
      }
      text += decoder.decode(value, { stream: true });
    }
    const parsed = JSON.parse(text + decoder.decode());
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw Error();
    return parsed;
  } finally {
    reader.releaseLock();
  }
}

function onlyKeys(value: unknown, keys: string[]): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    && Object.keys(value).every(key => keys.includes(key));
}

function validJob(value: unknown): value is string {
  return typeof value === "string" && JOB_ID.test(value);
}

async function forward(request: Request, ctx: Context, method: "GET" | "POST") {
  const host = request.headers.get("host");
  if (!isLocalHost(host) || request.headers.get("sec-fetch-site") === "cross-site") {
    return failure("仅允许本机工作台访问抠像服务。", 403);
  }
  const { path } = await ctx.params;
  if (path.some(part => !/^[a-zA-Z0-9_.-]+$/.test(part) || part === "." || part === "..")) {
    return failure("抠像工作台接口不存在。", 404);
  }
  const key = path.join("/");
  const target = new URL("/" + key, WORKER_ORIGIN);
  const headers = new Headers();
  let body: string | undefined;
  if (method === "POST") {
    const action = QUEUE_ACTION.exec(key)?.[1];
    if (key !== "api/matting" && !action) {
      return failure("抠像工作台接口不存在。", 404);
    }
    if (request.headers.get("origin") !== "http://" + host) {
      return failure("仅允许当前工作台提交请求。", 403);
    }
    try {
      const input = await jsonBody(request, JSON_LIMIT);
      if (key === "api/matting") {
        if (!onlyKeys(input, ["id", "automated_handoff"]) || !validJob(input.id)
          || input.automated_handoff !== true) throw Error();
        body = JSON.stringify({ id: input.id, automated_handoff: true });
      } else if (action === "retry-export") {
        if (!onlyKeys(input, ["job_id"]) || !validJob(input.job_id)) throw Error();
        body = JSON.stringify({ job_id: input.job_id });
      } else if (action === "resume-import") {
        if (!onlyKeys(input, ["job_id", "automated_handoff"])
          || !validJob(input.job_id) || input.automated_handoff !== true) throw Error();
        body = JSON.stringify({ job_id: input.job_id, automated_handoff: true });
      } else if (action === "retry-direct-open-draft-receipt-v3") {
        if (!onlyKeys(input, ["job_id", "automated_handoff", "import_strategy_revision"])
          || !validJob(input.job_id) || input.automated_handoff !== true
          || input.import_strategy_revision !== DIRECT_OPEN_DRAFT_RECEIPT_V3) throw Error();
        body = JSON.stringify({
          job_id: input.job_id,
          automated_handoff: true,
          import_strategy_revision: DIRECT_OPEN_DRAFT_RECEIPT_V3,
        });
      } else {
        throw Error();
      }
    } catch {
      return failure("VideoFusion 抠像或审核请求格式无效。", 400);
    }
    headers.set("Origin", WORKER_ORIGIN);
    headers.set("Content-Type", "application/json");
  } else {
    if (PREVIEW.test(key)) {
      const mode = new URL(request.url).searchParams.get("mode");
      if (mode !== "black" && mode !== "mask") return failure("预览模式无效。", 400);
      target.searchParams.set("mode", mode);
      const range = request.headers.get("range");
      if (range) {
        if (!/^bytes=(?:[0-9]+-[0-9]*|-[0-9]+)$/.test(range)) return failure("预览范围无效。", 416);
        headers.set("Range", range);
      }
    } else if (!STATIC.has(key) && !READ_API.has(key)) {
      return failure("抠像工作台接口不存在。", 404);
    }
  }

  try {
    const upstream = await fetch(target, {
      method, headers, body, cache: "no-store", redirect: "error", signal: request.signal,
    });
    const responseHeaders = new Headers({
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; media-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'",
      "X-Frame-Options": "SAMEORIGIN",
    });
    for (const name of ["content-type", "accept-ranges", "content-range", "content-length"]) {
      const value = upstream.headers.get(name);
      if (value) responseHeaders.set(name, value);
    }
    if (upstream.ok && key === "api/handoff") {
      const list = await upstream.json();
      if (!Array.isArray(list?.media)) return failure("VideoFusion 素材列表格式无效。", 502);
      const media = list.media.map((row: { video_id?: string; name?: string }) =>
        typeof row?.video_id === "string" && /^[0-9]{1,30}$/.test(row.video_id)
          ? { ...row, name: `视频 ${row.video_id}` }
          : row);
      responseHeaders.delete("content-length");
      return Response.json({ ...list, media }, { headers: responseHeaders });
    }
    if (upstream.ok && key === "cutout.html") {
      const view = new URL(request.url).searchParams.get("view");
      if (view === "queue") {
        responseHeaders.delete("content-length");
        return new Response((await upstream.text()).replace("<body>", `<body data-studio-view="${view}">`), { headers: responseHeaders });
      }
    }
    if (upstream.ok && key === "cutout.css") {
      responseHeaders.delete("content-length");
      return new Response((await upstream.text()) + EMBED_STYLES, { headers: responseHeaders });
    }
    return new Response(upstream.body, { status: upstream.status, headers: responseHeaders });
  } catch {
    return failure(method === "POST" ? "无法确认请求结果，请刷新队列核对。" : "本地 VideoFusion 抠像服务暂未就绪。", 503);
  }
}

export function GET(request: Request, ctx: Context) {
  return forward(request, ctx, "GET");
}

export function POST(request: Request, ctx: Context) {
  return forward(request, ctx, "POST");
}
