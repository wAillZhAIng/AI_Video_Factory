"use client";

import { Suspense, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { EmptyState, FactoryGuard, PageHeading, TaskPicker } from "@/components/factory-ui";
import { ModelApiConfig } from "@/components/model-api-config";
import { RealWorkbench } from "@/components/real-workbench";
import { request, useFactory } from "@/lib/api";
import type { Asset, Task } from "@/lib/types";

const TERMINAL_TASKS = new Set(["CANCELLED", "REJECTED", "QUARANTINED"]);
type BackgroundSerialQueue = {
  status: string;
  active_task_id?: string | null;
  items?: {task_id: string; status: string}[];
  error_code?: string | null;
  message?: string;
};

function backgroundTaskEligible(task: Task, assets: Asset[]) {
  if (task.execution_mode !== "integration" || TERMINAL_TASKS.has(task.status)) return false;
  const production = task.context.production as {asset_family_deleted?: unknown; current_person_asset_id?: string} | undefined;
  if (production?.asset_family_deleted) return false;
  // Visibility is not approval: the workbench still displays and enforces the
  // current run, quality and review gates before any background work.
  return assets.some(asset => asset.task_id === task.id && asset.type === "person"
    && asset.registry_status === "registered" && !["failed", "rejected", "FAILED", "REJECTED"].includes(asset.status)
    && !asset.legacy_reference?.superseded_by_person_asset_id
    && asset.legacy_reference?.execution_scope !== "TECHNICAL_VALIDATION"
    && (!production?.current_person_asset_id || asset.id === production.current_person_asset_id));
}

function Workbench() {
  const factory = useFactory();
  const serial = useQuery({
    queryKey: ["person-serial-queue", "background-current"],
    queryFn: ({signal}) => request<BackgroundSerialQueue>("/api/production/person-serial-queue", {signal}, 30000),
    refetchInterval: 15000,
    retry: false,
  });
  const query = useSearchParams();
  // null follows the URL; an empty selection returns to following the live queue.
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const allTasks = factory.data?.tasks.filter(task => task.execution_mode === "integration") || [];
  const tasks = allTasks.filter(task => backgroundTaskEligible(task, factory.data?.assets || []));
  const requested = selectedId ?? query.get("task");
  const queue = serial.data?.status === "ACTIVE" ? serial.data : undefined;
  const activeId = queue?.active_task_id;
  const activeTask = allTasks.find(item => item.id === activeId);
  const activeVideoId = activeTask?.collector_result?.video_id;
  const waitingCount = queue?.items?.filter(item => item.status === "WAITING_TURN").length ?? 0;
  const displayId = requested || activeId;
  const displayTask = allTasks.find(item => item.id === displayId);
  const task = displayId ? tasks.find(item => item.id === displayId) : serial.isPending ? undefined : tasks[0];
  const unavailableReason = displayTask && !task
    ? displayTask.context.production && (displayTask.context.production as {asset_family_deleted?: unknown}).asset_family_deleted
      ? "素材家族已明确删除；原任务仅保留审计记录，不能重新生成背景。"
      : TERMINAL_TASKS.has(displayTask.status)
        ? `任务当前状态为 ${displayTask.status}，不会在背景工作台重复执行。`
        : "当前任务尚未登记可用的人像母资产；请在任务详情查看它实际停留的阶段。"
    : "";
  return <>
    <PageHeading eyebrow="BACKGROUND WORKBENCH" title="背景工作台" description="生产线按当前任务的审核规则自动生成提示词与背景，按编号显示进度。">
      {task && <TaskPicker tasks={tasks} value={task.id} onChange={setSelectedId} />}
      <ModelApiConfig scope="background" />
    </PageHeading>
    <FactoryGuard factory={factory}>
      {serial.isError && <p role="status" className="text-sm text-muted-foreground">暂时无法刷新后台生产队列。</p>}
      {activeId && <aside aria-label="自动生产队列" className="mb-4 rounded-lg border bg-card px-4 py-3 text-sm">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-1">
          <p><strong>{serial.isError ? "上次读取的队首" : "当前生产队首"}：</strong>
            <Link href={`/tasks/${activeId}`} className="underline underline-offset-4">{activeTask ? `${activeTask.country} · ${activeTask.keyword} · ${typeof activeVideoId === "string" && activeVideoId ? `视频 ${activeVideoId}` : activeId.slice(-8)}` : activeId}</Link>
          </p>
          <p className="text-muted-foreground">后续排队：{waitingCount} 条</p>
          {requested && <button type="button" onClick={() => setSelectedId("")} className="underline underline-offset-4">{requested === activeId ? "自动跟随队首" : "切换到队首任务并自动跟随"}</button>}
        </div>
        {queue?.error_code && <p role="status" className="mt-2 break-words">
          <strong>等待原因：</strong>{queue.message} <code className="text-xs">{queue.error_code}</code>
        </p>}
      </aside>}
      {task ? <RealWorkbench key={task.id} kind="background" task={task} factory={factory}/>
        : unavailableReason && displayTask ? <EmptyState title="当前任务不能进入背景工作台" description={unavailableReason}><Link href={`/tasks/${displayTask.id}`} className="text-xs underline underline-offset-4">查看任务详情</Link></EmptyState>
        : !requested && (activeId || serial.isPending) ? <p role="status" className="text-sm text-muted-foreground">{activeId ? "队首已确定，正在同步任务详情。" : "正在读取后台生产队列…"}</p>
        : <EmptyState title="还没有可生成背景的任务" description="已登记当前人像的任务会显示在这里；生成背景仍需通过当前任务的质量和审核检查。"><Link href="/collector" className="text-xs underline underline-offset-4">新建采集任务</Link></EmptyState>}
    </FactoryGuard>
  </>;
}

export default function Page() {
  return <Suspense fallback={<p className="text-xs text-muted-foreground">正在加载工作台…</p>}><Workbench/></Suspense>;
}
