"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";
import { PlayCircle, Repeat2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useNotice } from "@/components/providers";
import { ApiRequestError, request } from "@/lib/api";

type StartResult = {
  task_id: string;
  asset_id: string;
  accepted?: boolean;
  route?: string;
  status?: string;
  message: string;
};

type WorkflowFeedback = { message: string; error?: boolean; route?: string };

function localRoute(value: string | undefined) {
  if (!value?.startsWith("/") || !URL.canParse(value, window.location.origin)) return undefined;
  const url = new URL(value, window.location.origin);
  if (url.origin !== window.location.origin || url.pathname.startsWith("//")) return undefined;
  return url.pathname + url.search + url.hash;
}

export function AssetWorkflowStart({assetId, assetType, registryStatus, executionScope}:{assetId:string;assetType:string;registryStatus?:string|null;executionScope?:string|null}) {
  const router = useRouter();
  const notice = useNotice();
  const inFlight = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [feedback, setFeedback] = useState<WorkflowFeedback>();
  useEffect(() => () => inFlight.current?.abort(), []);

  async function start(endpoint: "start-production" | "start-fission" = "start-production") {
    if (inFlight.current) return;
    const controller = new AbortController();
    inFlight.current = controller;
    setBusy(true);
    setFeedback(undefined);
    try {
      const result = await request<StartResult>(`/api/assets/${encodeURIComponent(assetId)}/${endpoint}`, {
        method: "POST",
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (result.asset_id !== assetId || !result.task_id || !result.message) {
        setFeedback({ error: true, message: "未能核对启动回执，请先查看这条素材的任务状态。" });
        return;
      }
      const route = localRoute(result.route);
      if (result.status === "BLOCKED") {
        setFeedback({ route, message: result.message });
        return;
      }
      const destination = route || (result.accepted === true ? `/tasks/${encodeURIComponent(result.task_id)}` : undefined);
      const message = endpoint === "start-production" && result.status === "COMPLETED"
        ? `${result.message} 如需免重抠继续生成 20 组全新背景 + 20 张全新人脸，请点击「新一轮裂变」。`
        : result.message;
      setFeedback({ route: destination, message });
      if (destination) {
        notice(message);
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        setFeedback({
          error: true,
          message: error instanceof ApiRequestError ? error.message : "启动请求结果未确认，请先查看这条素材的任务状态。",
        });
      }
    } finally {
      inFlight.current = null;
      setBusy(false);
    }
  }

  if (!(["source", "person"] as string[]).includes(assetType) || registryStatus !== "registered" || executionScope === "TECHNICAL_VALIDATION") return null;
  const label = assetType === "person" ? "进入背景合成" : "一键抠像与背景合成";
  return <div className="max-w-full space-y-1">
    <div className="flex flex-wrap items-center gap-1.5">
      <Button type="button" size="sm" variant="outline" disabled={busy} aria-label={`${label} ${assetId}`}
        title={assetType === "source" ? "手动选用该原片并进入精细抠像" : undefined} onClick={() => void start("start-production")}>
        <PlayCircle size={13}/>{busy ? "正在确认任务状态…" : label}
      </Button>
      <Button type="button" size="sm" variant="outline" disabled={busy} aria-label={`新一轮裂变 ${assetId}`}
        title="免重抠复用已有纯人像，重新生成 20 组全新背景 + 20 张全新人脸" onClick={() => void start("start-fission")}>
        <Repeat2 size={13}/>新一轮裂变
      </Button>
    </div>
    <div aria-live="polite" aria-atomic="true" className={`max-w-sm break-words text-xs ${feedback?.error ? "text-red-600 dark:text-red-400" : "text-muted-foreground"}`}>
      {busy ? "正在确认这条素材的入队结果。" : feedback?.message}
    </div>
    {feedback?.route && <Link href={feedback.route} className="text-xs underline underline-offset-2">查看当前流程</Link>}
  </div>;
}
