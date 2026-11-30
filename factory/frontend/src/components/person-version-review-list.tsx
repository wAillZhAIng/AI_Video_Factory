"use client";

import Link from "next/link";
import { AssetPreview } from "@/components/production-ui";
import { PersonVersionActions } from "@/components/person-version-actions";
import { StatusBadge } from "@/components/factory-ui";
import { timeLabel, type Asset, type ProcessingRun, type Review, type Task } from "@/lib/types";

export function PersonVersionReviewList({tasks,assets,reviews,runs=[],taskId,filter="pending",disabled=false,onChanged}:{
  tasks:Task[];assets:Asset[];reviews:Review[];runs?:ProcessingRun[];taskId?:string|null;filter?:string;disabled?:boolean;onChanged?:()=>void|Promise<unknown>;
}) {
  const people=assets.flatMap(person=>{
    const task=tasks.find(item=>item.id===person.task_id && item.execution_mode==="integration");
    if(!task || taskId && task.id!==taskId || person.type!=="person" || person.registry_status!=="registered"
      || person.legacy_reference?.execution_scope==="TECHNICAL_VALIDATION" || person.legacy_reference?.superseded_by_person_asset_id
      || ["DELETED","MEDIA_DELETED","FAILED"].includes(person.status.toUpperCase()))return [];
    const review=reviews.filter(item=>item.task_id===task.id && item.asset_id===person.id).at(-1);
    const status=review?.status.toLowerCase() || (person.status.toLowerCase()==="rejected"?"rejected":"pending");
    if(filter!=="all" && (filter==="pending"?["approved","rejected","processing","processed"].includes(status):status!==filter))return [];
    return [{task,person,review,status}];
  });
  if(!people.length)return null;
  return <section aria-label="逐版本人像审核" className="mb-6 rounded-xl border p-4">
    <h2 className="text-sm font-semibold">人像版本审核 · {people.length} 个版本</h2>
    <p className="mt-2 text-xs leading-6 text-muted-foreground">每个窗口对应一份独立 RGB / Alpha。可在这里审核，也可在素材库直接确认采用；只有明确确认后才切换用于合成的版本。尚无审核记录的版本会在提交决定时保存真实记录，不代表 AI 或最终成片已通过。</p>
    <div className="mt-4 grid gap-4 sm:grid-cols-2 xl:grid-cols-3">{people.map(({task,person,review,status})=>{
      const current=(task.context.production as {current_person_asset_id?:string}|undefined)?.current_person_asset_id===person.id;
      const busy=runs.some(run=>run.task_id===task.id && ["running","queued","verifying"].includes(run.status.toLowerCase()));
      return <article key={person.id} data-person-version-id={person.id} className="min-w-0 space-y-3 rounded-lg border p-3">
        <div className="flex flex-wrap items-center justify-between gap-2"><p className="text-xs font-medium">{task.keyword || person.name} · {current?"当前版本":"保留版本"}</p><StatusBadge status={status}/></div>
        <AssetPreview asset={person}/>
        <p className="break-all text-xs">{person.name} · {timeLabel(person.created_at)}</p>
        <p className="break-all font-mono text-[10px] text-muted-foreground">{person.id}</p>
        <p className="text-xs text-muted-foreground">{review?`审核记录：${review.id}`:"待本人审核 · 尚无已保存的审核记录"}</p>
        <div className="flex flex-wrap items-center gap-3"><PersonVersionActions asset={person} task={task} review={review} assets={assets} disabled={disabled || busy} onChanged={onChanged}/><Link className="text-xs underline underline-offset-4" href={`/assets/${encodeURIComponent(person.id)}`}>查看版本详情</Link></div>
      </article>;
    })}</div>
  </section>;
}
