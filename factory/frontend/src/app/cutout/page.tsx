"use client";

import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { redirect, useSearchParams } from "next/navigation";
import { useTheme } from "next-themes";
import { PageHeading } from "@/components/factory-ui";

const WORKBENCH = "/videofusion/cutout.html?view=queue";

function CutoutWorkbench() {
  const frame = useRef<HTMLIFrameElement>(null);
  const { resolvedTheme } = useTheme();
  const applyTheme = useCallback(() => {
    const root = frame.current?.contentDocument?.documentElement;
    if (root && resolvedTheme) root.dataset.theme = resolvedTheme;
  }, [resolvedTheme]);
  const [worker, setWorker] = useState<"checking" | "ready" | "waiting">("checking");

  useEffect(applyTheme, [applyTheme]);

  useEffect(() => {
    const abort = new AbortController();
    let workerPending = false;
    const poll = async () => {
      if (!workerPending) {
        workerPending = true;
        void fetch("/videofusion/api/health", { signal: abort.signal, cache: "no-store" }).then(async result => {
          const value = result.ok ? await result.json() : null;
          if (!abort.signal.aborted) {
            // The embedded service has exactly one production path: Jianying
            // fine matting through the local UI RPA.  Do not treat an old GRU
            // or RVM health response as a usable workbench merely because it
            // answers HTTP.
            const workbenchAvailable = value?.ok === true
              && value.cutout_only === true
              && value.engine?.id === "jianying-ui-rpa"
              && value.engine?.automatic_matting_mode === "jianying-fine"
              && value.engine?.fallback_allowed === false;
            setWorker(workbenchAvailable ? "ready" : "waiting");
          }
        }).catch(() => {
          if (!abort.signal.aborted) setWorker("waiting");
        }).finally(() => { workerPending = false; });
      }
    };
    void poll();
    const timer = setInterval(poll, 4000);
    return () => { abort.abort(); clearInterval(timer); };
  }, []);

  return <>
    <PageHeading title="人像抠像" description="查看已核验原始视频与本地剪映精细抠像服务状态。"/>
    {worker === "ready" ?
      <iframe ref={frame} title="VideoFusion 人像抠像队列" src={WORKBENCH} onLoad={applyTheme}
        className="block min-h-[48rem] w-full rounded-xl border bg-background" />
      : <p role="status" className="rounded-xl border p-6 text-sm text-muted-foreground">{worker === "checking" ? "正在连接 VideoFusion 本地抠像服务…" : "VideoFusion 本地抠像服务暂未就绪，正在重新连接。"}</p>}
  </>;
}

function CutoutRoute() {
  const video = useSearchParams().get("video");
  if (video && /^\d{1,30}$/.test(video)) redirect(`/review?video=${encodeURIComponent(video)}`);
  return <CutoutWorkbench/>;
}

export default function Page() {
  return <Suspense fallback={<p role="status" className="text-sm text-muted-foreground">正在加载人像抠像工作台…</p>}>
    <CutoutRoute/>
  </Suspense>;
}
