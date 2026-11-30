import { get } from "node:http";
import { Readable } from "node:stream";

export const dynamic = "force-dynamic";
export const runtime = "nodejs";

export async function GET(request: Request, { params }: { params: Promise<{ assetId: string }> }) {
  const backend = new URL(process.env.FACTORY_API_ORIGIN || "http://127.0.0.1:8000");
  if (!["127.0.0.1", "localhost"].includes(backend.hostname) || backend.protocol !== "http:"
    || backend.username || backend.password || backend.pathname !== "/" || backend.search || backend.hash) {
    throw new Error("FACTORY_API_ORIGIN must be a local HTTP origin");
  }

  const { assetId } = await params;
  const url = new URL(`/api/assets/${encodeURIComponent(assetId)}/person-version-context`, backend);
  try {
    return await new Promise<Response>((resolve, reject) => {
      // This one read bypasses the generic rewrite proxy's deadline. A caller's
      // cancellation still closes the upstream HTTP request.
      const upstream = get(url, { agent: false, signal: request.signal }, response => {
        const status = response.statusCode ?? 502;
        const body = [204, 205, 304].includes(status) ? null : Readable.toWeb(response) as ReadableStream<Uint8Array>;
        resolve(new Response(body, { status, headers: {
          "cache-control": "no-store",
          "content-type": response.headers["content-type"] ?? "application/json",
        } }));
      });
      upstream.once("error", reject);
    });
  } catch (error) {
    if (request.signal.aborted) throw error;
    return Response.json({ detail: "PERSON_REVIEW_BACKEND_UNAVAILABLE：无法读取本机人物审核接口" },
      { status: 502, headers: { "cache-control": "no-store" } });
  }
}
