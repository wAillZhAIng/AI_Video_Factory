"use client";

import { Suspense, useState } from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { EmptyState, FactoryGuard, PageHeading, TaskPicker } from "@/components/factory-ui";
import { RealWorkbench } from "@/components/real-workbench";
import { useFactory } from "@/lib/api";

function Workbench() {
  const factory = useFactory();
  const query = useSearchParams();
  const router = useRouter();
  const [selectedId, setSelectedId] = useState("");
  const tasks = factory.data?.tasks.filter(task => task.execution_mode === "integration") || [];
  const requested = selectedId || query.get("task");
  const task = tasks.find(item => item.id === requested) || tasks.find(item => item.current_stage === "compose") || tasks[0];
  function selectTask(taskId: string) {
    setSelectedId(taskId);
    router.replace(`/compose?task=${encodeURIComponent(taskId)}`, { scroll: false });
  }
  return <>
    <PageHeading eyebrow="AUTOMATIC COMPOSITION" title="自动合成状态" description="只读展示已登记人物的背景生成、合成和真实执行记录；生产由自动队列推进。">
      {task && <TaskPicker tasks={tasks} value={task.id} onChange={selectTask} />}
    </PageHeading>
    <FactoryGuard factory={factory}>
      {task ? <RealWorkbench key={task.id} kind="compose" task={task} factory={factory} readOnly/> : <EmptyState title="还没有可合成的真实任务" description="等待自动抠像、背景生成或合成队列产生真实任务；这里不会创建示例任务或替代素材。"><Link href="/collector" className="text-xs underline underline-offset-4">查看任务创建入口</Link></EmptyState>}
    </FactoryGuard>
  </>;
}

export default function Page() {
  return <Suspense fallback={<p className="text-xs text-muted-foreground">正在加载工作台…</p>}><Workbench/></Suspense>;
}
