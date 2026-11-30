"use client";

import { Suspense, useCallback, useEffect, useRef } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { useTheme } from "next-themes";
import { RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";
import { EmptyState, FactoryGuard, PageHeading, Panel, StatusBadge } from "@/components/factory-ui";
import { useFactory } from "@/lib/api";

function JianyingQueueFrame() {
  const frame = useRef<HTMLIFrameElement>(null);
  const observer = useRef<ResizeObserver | null>(null);
  const { resolvedTheme } = useTheme();
  const applyTheme = useCallback(() => {
    const root = frame.current?.contentDocument?.documentElement;
    if (root && resolvedTheme) root.dataset.theme = resolvedTheme;
  }, [resolvedTheme]);

  useEffect(applyTheme, [applyTheme]);
  useEffect(() => () => observer.current?.disconnect(), []);

  function syncFrame() {
    observer.current?.disconnect();
    const iframe = frame.current;
    const content = iframe?.contentDocument?.querySelector("main");
    if (!iframe || !content) return;
    applyTheme();
    const resize = () => { iframe.style.height = `${Math.ceil(content.getBoundingClientRect().height) + 2}px`; };
    observer.current = new ResizeObserver(resize);
    observer.current.observe(content);
    resize();
  }

  return <iframe ref={frame} src="/videofusion/cutout.html?view=queue" title="剪映精细抠像队列"
    onLoad={syncFrame} className="block min-h-64 w-full rounded-xl border bg-background"/>;
}

function ReadOnlyReviewRecords() {
  const factory = useFactory();
  const query = useSearchParams();
  const requestedTaskId = query.get("task");
  const tasks = (factory.data?.tasks || []).filter(task => task.execution_mode === "integration");
  const taskIds = new Set(tasks.map(task => task.id));
  const reviews = (factory.data?.reviews || [])
    .filter(review => taskIds.has(review.task_id) && (!requestedTaskId || review.task_id === requestedTaskId))
    .sort((left, right) => right.id.localeCompare(left.id));
  const assets = new Map((factory.data?.assets || []).map(asset => [asset.id, asset]));
  const tasksById = new Map(tasks.map(task => [task.id, task]));

  return <FactoryGuard factory={factory}>
    <Panel title="只读审核记录" description="这里保留真实水印、Alpha 与成片质量记录；不提供旧本地/云端抠像或人工重提交流程。"
      action={<Button variant="outline" size="sm" disabled={factory.isFetching} onClick={() => void factory.refresh()}><RefreshCw size={13}/>刷新</Button>}>
      {requestedTaskId && !tasksById.has(requestedTaskId) && <p role="alert" className="mb-4 text-xs text-red-600">未找到该正常生产任务；不会切换到其他历史任务。</p>}
      {!reviews.length ? <EmptyState title="没有可显示的审核记录" description="剪映精细抠像会先通过真实 Alpha 质量门禁，结果与队列状态请在剪映工作台查看。"/> :
        <div className="space-y-3">
          {reviews.map(review => {
            const task = tasksById.get(review.task_id);
            const asset = assets.get(review.asset_id);
            const watermark = review.issues.includes("WATERMARK_UNVERIFIED");
            return <article key={review.id} className="rounded-lg border p-4 text-xs">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <p className="font-medium">{task?.country || "UNKNOWN"} · {task?.keyword || review.task_id}</p>
                  <p className="mt-1 break-all text-[10px] text-muted-foreground">{review.id} · {review.asset_id}</p>
                </div>
                <StatusBadge status={review.status}/>
              </div>
              <p className="mt-3 leading-6">{watermark ? "原片水印审核记录" : "质量或成片审核记录"}：{review.issues.length ? review.issues.join(" / ") : "未记录异常代码"}</p>
              {review.note && <p className="mt-2 leading-6 text-muted-foreground">备注：{review.note}</p>}
              <div className="mt-3 flex flex-wrap gap-x-4 gap-y-2 text-[10px]">
                {asset && <Link className="underline underline-offset-4" href={`/assets/${asset.id}`}>查看已登记素材（{asset.type}）</Link>}
                {task && <Link className="underline underline-offset-4" href={`/tasks/${task.id}`}>查看任务与运行记录</Link>}
              </div>
            </article>;
          })}
        </div>}
    </Panel>
  </FactoryGuard>;
}

function ReviewRoute() {
  const query = useSearchParams();
  const records = query.get("tab") === "records" || query.has("task") || query.has("review");
  return <>
    <PageHeading title="审核中心" description={records ? "查看真实审核记录；记录只读，不会重新触发抠像。" : "查看嵌入式剪映精细抠像队列与中断恢复状态。"}/>
    <nav className="mb-6 flex flex-wrap gap-2" aria-label="审核类型">
      <Link href="/review" aria-current={records ? undefined : "page"} className={`rounded-md px-3 py-2 text-sm ${records ? "border" : "bg-primary text-primary-foreground"}`}>剪映抠像队列</Link>
      <Link href="/review?tab=records" aria-current={records ? "page" : undefined} className={`rounded-md px-3 py-2 text-sm ${records ? "bg-primary text-primary-foreground" : "border"}`}>只读审核记录</Link>
    </nav>
    {records ? <ReadOnlyReviewRecords/> : <JianyingQueueFrame/>}
  </>;
}

export default function ReviewPage() {
  return <Suspense fallback={<div className="h-80 animate-pulse rounded-xl bg-muted" aria-label="正在加载审核中心"/>}><ReviewRoute/></Suspense>;
}
