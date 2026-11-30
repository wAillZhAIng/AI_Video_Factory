"use client";

import Link from "next/link";
import { useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ArrowDown, Copy, Play } from "lucide-react";
import { Button, buttonVariants } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Field, Panel, ProgressBar, StatusBadge } from "@/components/factory-ui";
import { AssetPreview, RunLogDrawer } from "@/components/production-ui";
import { useNotice } from "@/components/providers";
import { ApiRequestError, request, useFactory, useProductionQueue, useProductionReadiness, useProductionRepairPlan } from "@/lib/api";
import { durationLabel, type Asset, type IssueSegment, type Prompt, type Task } from "@/lib/types";
import { resolveIssueSegment } from "@/lib/issue-segments";
import { display } from "@/components/integration-collector";

type ProductionContext = {
  current_person_asset_id?:string;
  requested_stage?:string;
  requested_action?:string;
  requested_prompt_id?:string;
  active_prompt_id?:string;
  active_stage?:string;
  active_run_id?:string;
  waiting?:{reason:string;stage:string;message:string;resume?:string};
  results?:Record<string,{status?:string;run_id?:string;error_code?:string;error_message?:string}>;
  one_click_repair?:{known_bug_id?:string;known_bug_title?:string;message?:string;checked_at?:string;action?:string;run_id?:string;status?:string;accepted?:boolean};
  first_composition?:{
    status?:string;stage?:string;prompt_id?:string;error_code?:string;
    human_review?:string;person_asset_id?:string;composition_asset_id?:string;composition_sha256?:string;
    composition_review_mode?:string;policy_id?:string;full_decode_verified?:boolean;geometry_status?:string;
    person_quality_acceptance?:string;person_quality_review_id?:string;
  };
  videofusion_policy?:{
    schema?:string;composition_review?:string;handoff_id?:string;person_asset_id?:string;person_review_id?:string;
  };
  background_sequence_failure?:{stage?:string;prompt_id?:string;error_code?:string};
  background_skips?:Record<string,{run_id?:string;ordinal?:number;person_asset_id?:string}>;
  ai_person_handoff?:{status?:string;batch_id?:string};
  manual_person_review?:{mode?:string;review_id?:string;person_asset_id?:string;person_sha256?:string;
    alpha_sha256?:string;manifest_sha256?:string;source_asset_id?:string;source_sha256?:string};
  existing_background_adoption?:{status?:string;decision?:string;authority?:string;
    binding?:{task_id?:string;prompt_id?:string;run_id?:string};
    resolution?:{original_run_id?:string;image_asset_id?:string;image_sha256?:string}};
};

const automaticFirstWait="后台核验 BG01 成片后自动推进 BG02–BG20";
type VideoFusionPolicy=NonNullable<ProductionContext["videofusion_policy"]>;

function isVideoFusionPolicy(policy?:ProductionContext["videofusion_policy"]):policy is VideoFusionPolicy {
  return policy?.schema==="factory.videofusion-policy.v1" || policy?.schema==="factory.videofusion-policy.v2";
}

function usesVideoFusionComposition(production?:ProductionContext, person?:Asset) {
  const currentPersonId=production?.current_person_asset_id;
  const policy=production?.videofusion_policy;
  return !!currentPersonId && (person?.id===currentPersonId && person.source_system==="VideoFusionStudio"
    || isVideoFusionPolicy(policy) && policy.person_asset_id===currentPersonId);
}

function hasVerifiedVideoFusionFirstComposition(production?:ProductionContext) {
  const first=production?.first_composition;
  const policy=production?.videofusion_policy;
  const qualityPass=first?.status==="PASS" && first.geometry_status==="PASS";
  return isVideoFusionPolicy(policy)
    && policy.composition_review==="AUTOMATIC_AFTER_QUALITY_PASS"
    && !!policy.handoff_id && first?.policy_id===policy.handoff_id
    && !!policy.person_asset_id && policy.person_asset_id===first.person_asset_id
    && policy.person_asset_id===production?.current_person_asset_id
    && first.composition_review_mode==="AUTOMATIC_POLICY" && first.human_review==="NOT_REQUIRED"
    && first.full_decode_verified===true && !!first.composition_asset_id && !!first.composition_sha256
    && production?.waiting?.reason!=="VIDEOFUSION_COMPOSITION_EVIDENCE_CHANGED"
    && qualityPass;
}

function AutomaticProductionControl({task,factory,onRepaired,backgroundWorkbench=false,readOnly=false}:{task:Task;factory:ReturnType<typeof useFactory>;onRepaired?:()=>void;backgroundWorkbench?:boolean;readOnly?:boolean}) {
  const queue=useProductionQueue();
  const notice=useNotice();
  const [repairing,setRepairing]=useState(false);
  const [reconciling,setReconciling]=useState(false);
  const [repairUncertainTask,setRepairUncertainTask]=useState<string>();
  const repairGuard=useRef<{busy:boolean;taskId?:string;uncertain?:boolean}>({busy:false});
  const production=task.context.production as ProductionContext | undefined;
  const runs=factory.data?.runs.filter(run=>run.task_id===task.id) || [];
  const active=runs.find(run=>["queued","running"].includes(run.status));
  const failedRun=[...runs].filter(run=>run.status.toLowerCase()==="failed" || run.status==="waiting_review" && ["prompt","background"].includes(run.stage) && ["EXTERNAL_AUTHORIZATION_REQUIRED","EXTERNAL_TASK_NOT_AUTHORIZED","EXTERNAL_BUDGET_EXHAUSTED"].includes(run.error_code || "")).sort((a,b)=>String(a.finished_at || a.created_at).localeCompare(String(b.finished_at || b.created_at))).at(-1);
  const backgroundRepair=true;
  const backgroundStage=[task.current_stage,production?.waiting?.stage,production?.requested_stage].some(stage=>stage==="prompt" || stage==="background");
  const acceptedPerson=factory.data?.assets.find(asset=>asset.id===production?.current_person_asset_id && asset.task_id===task.id && asset.type==="person");
  const videoFusionComposition=usesVideoFusionComposition(production,acceptedPerson);
  const firstReleased=hasVerifiedVideoFusionFirstComposition(production);
  const backgroundDiagnostic=videoFusionComposition || firstReleased || backgroundWorkbench && backgroundStage;
  const queued=queue.data?.items?.find(item=>item.task_id===task.id && ["QUEUED","RUNNING"].includes(item.status));
  const paused=queue.data?.status==="PAUSED" && !!queued && !active;
  const waiting=production?.waiting;
  // A confirmed queued task already disables this button; keep diagnosis idle
  // while its existing queue and Run hooks continue reporting actual progress.
  const repairDiagnosticsPaused=queue.isSuccess && !queue.isError && !!queued
    && ["QUEUED","RUNNING"].includes(queue.data?.status || "")
    && ["QUEUED","RUNNING"].includes(task.status) && !waiting
    && !["pause","cancel","stop"].includes(production?.requested_action || "");
  const repairPlanQuery=useProductionRepairPlan(task.id, !repairDiagnosticsPaused && (!!failedRun || backgroundDiagnostic || backgroundStage),backgroundWorkbench);
  const repairPlan={...repairPlanQuery,data:repairDiagnosticsPaused?undefined:repairPlanQuery.data};
  const fallbackRepairPlan=(()=>{
    if(repairDiagnosticsPaused || !failedRun)return undefined;
    if(failedRun.stage==="background" || failedRun.stage==="prompt")
      return {status:"WAITING_MANUAL",can_auto_repair:false,action:"CONFIRM_EXTERNAL",task_id:task.id,stage:failedRun.stage,run_id:failedRun.id,error_code:failedRun.error_code,error_message:failedRun.error_message,message:"外部提示词/图片请求状态需先核实；不会自动重发或重复计费。"};
    if(failedRun.stage==="quality")
      return {status:"REVIEW_REQUIRED",can_auto_repair:false,action:"OPEN_REVIEW",task_id:task.id,stage:failedRun.stage,run_id:failedRun.id,error_code:failedRun.error_code,error_message:failedRun.error_message,message:"质量检测发现真实几何或时序问题；请在审核工作台处理异常区间。"};
    return undefined;
  })();
  const effectiveRepairPlan=repairPlan.data || fallbackRepairPlan;
  // Presentation only: a failed read cannot replace a verified current
  // production state with a stale diagnosis.
  // Saved background evidence selects this message, never media/quality READY.
  const recordedBackground=factory.data?.assets.some(asset=>asset.task_id===task.id && asset.type==="background"
    && asset.registry_status==="registered" && asset.status==="READY" && !!asset.sha256
    && runs.some(run=>run.id===asset.legacy_reference?.processing_run_id && run.stage==="background" && run.status==="success"));
  const unreadableProductionDiagnosis=repairPlan.isError && (videoFusionComposition || firstReleased)
    && (["QUEUED","RUNNING"].includes(task.status) || !!queued
      || !!active && ["prompt","background","compose"].includes(active.stage) || !!recordedBackground);
  const receiptRepair=effectiveRepairPlan?.action==="RESTORE_EXTERNAL_WAIT";
  const continuationRepair=effectiveRepairPlan?.action==="CONTINUE_APPROVED_BACKGROUNDS";
  const skippedRunIds=new Set(Object.values(production?.background_skips ?? {}).map(row=>row.run_id));
  const unknown=runs.some(run=>run.error_code==="UNKNOWN_EXTERNAL_REQUEST" && !skippedRunIds.has(run.id));
  const repairUncertain=repairUncertainTask===task.id;
  const priorRepairReceipt=production?.one_click_repair;
  // A matching saved record is informative, but lacks a client operation ID.
  // It cannot prove a timed-out POST ended or authorize the same lookup again.
  const visibleUncertainReceipt=repairUncertain && priorRepairReceipt?.action==="RECOVER_BOUND_BACKGROUND"
    && priorRepairReceipt.action===effectiveRepairPlan?.action && !!priorRepairReceipt.run_id
    && priorRepairReceipt.run_id===effectiveRepairPlan?.run_id && priorRepairReceipt.status==="WAITING_MANUAL"
    && priorRepairReceipt.accepted===false && !!priorRepairReceipt.checked_at && !!priorRepairReceipt.message
    ? priorRepairReceipt : undefined;
  const unifiedRepair=backgroundRepair && (backgroundStage || receiptRepair || continuationRepair || backgroundWorkbench && (!!failedRun || videoFusionComposition || firstReleased));
  const diagnosisUnavailable=!repairDiagnosticsPaused && unifiedRepair && (!repairPlan.data || repairPlan.data.task_id!==task.id || repairPlan.isError);
  const assetFamilyDeleted=!!production && !!(production as ProductionContext & {asset_family_deleted?: unknown}).asset_family_deleted;
  const reviewGate=!!waiting && ["PERSON_QUALITY_REVIEW_REQUIRED","FIRST_COMPOSITION_REVIEW_REQUIRED","SOURCE_WATERMARK_REVIEW_REQUIRED"].includes(waiting.reason);
  const repairPending=!!failedRun && !effectiveRepairPlan && !repairPlan.isError;
  const externalFailureFallback=!repairPlan.data && !!failedRun && (failedRun.stage==="prompt" || (failedRun.stage==="background" &&
    (failedRun.provider==="BackgroundRPAAdapter" || failedRun.error_code==="LEGACY_STAGE_FAILED" || failedRun.error_code==="UNKNOWN_EXTERNAL_REQUEST")));
  const manualPersonSerial=effectiveRepairPlan?.action==="OPEN_PERSON_SERIAL_QUEUE";
  const externalRepairHold=effectiveRepairPlan?.status==="WAITING_MANUAL" && !manualPersonSerial || externalFailureFallback;
  const reviewRepairHold=effectiveRepairPlan?.status==="REVIEW_REQUIRED";
  const queueRepairHold=effectiveRepairPlan?.status==="WAITING_QUEUE";
  const blocked=task.status==="REJECTED" || task.status==="CANCELLED" || assetFamilyDeleted || unknown || reviewGate || manualPersonSerial || externalRepairHold || reviewRepairHold || queueRepairHold || repairPending;
  const working=repairing || factory.working || !!active || !!queued && !paused;
  const orphanedRunning=task.status==="RUNNING" && !active && !queued;
  const queueBusy=queue.isLoading || ["QUEUED","RUNNING","PAUSED"].includes(queue.data?.status || "");
  const canReconcile=!manualPersonSerial && externalRepairHold && !task.status.match(/^(CANCELLED|REJECTED|QUARANTINED|SKIPPED)$/) && !assetFamilyDeleted;
  const status=active?"RUNNING":waiting?(reviewGate?"WAITING_REVIEW":"WAITING_MANUAL"):paused?"PAUSED":queued?"QUEUED":orphanedRunning?"WAITING_MANUAL":task.status;
  const retryStage=failedRun?.stage || production?.requested_stage;
  const retryPromptId=production?.requested_prompt_id || production?.active_prompt_id;
  // A historical Factory cutout/person run must never be retried from this
  // workbench.  The only executable cutout path is the embedded Jianying
  // queue; retain historical status for diagnosis but fail closed here.
  const jianyingQueueRequired=["cutout","person"].includes(retryStage || "");
  async function repairBackground() {
    if(repairDiagnosticsPaused || repairing || active || repairGuard.current.busy || diagnosisUnavailable || repairUncertain
      || repairGuard.current.taskId===task.id && repairGuard.current.uncertain)return;
    repairGuard.current={busy:true,taskId:task.id};
    setRepairing(true);
    let submissionConfirmed=false;
    try {
      let originalRunId=effectiveRepairPlan?.run_id;
      let checkedAction=effectiveRepairPlan?.action;
      if(checkedAction==="SKIP_INTERRUPTED_BACKGROUND" && !originalRunId) {
        notice("未核对当前中断编号，请刷新任务状态。");return;
      }
      const result=await request<{message:string;action?:string}>(
        "/api/production/repair?task_id="+encodeURIComponent(task.id)
          +(checkedAction==="SKIP_INTERRUPTED_BACKGROUND" && originalRunId ? "&expected_skip_run_id="+encodeURIComponent(originalRunId) : "")
          +(repairPlan.data?.probe_recheck_of ? "&expected_probe_recheck="+encodeURIComponent(repairPlan.data.probe_recheck_of) : ""),{method:"POST",signal:AbortSignal.timeout(120000)});
      submissionConfirmed=true;
      notice(result.message);
      try {
        const [refreshedFactory,refreshedPlan]=await Promise.all([factory.refresh(),repairPlan.refetch()]);
        if(refreshedFactory.isError || refreshedPlan.isError) throw new Error("任务状态或修复方案读取失败");
      } catch {
        notice("修复回执已收到，但任务状态刷新失败；请只读刷新任务状态。");
      }
      onRepaired?.();
      if(result.action==="OPEN_REVIEW")notice("自动 Alpha 质量门禁尚未通过；请在剪映队列查看当前任务，系统不会改走其他抠像路径。");
    } catch(error) {
      if(submissionConfirmed) {
        notice("修复回执已收到，但页面更新失败；请只读刷新任务状态。");
      } else if(!(error instanceof ApiRequestError) || error.status>=500) {
        repairGuard.current.uncertain=true;setRepairUncertainTask(task.id);
        notice("一键修复结果尚未确认；请刷新原任务状态，不会自动重复提交。");
      } else notice(error instanceof Error?error.message:"一键修复失败；已保留原任务和回执");
    }
    finally {repairGuard.current.busy=false;setRepairing(false);}
  }
  async function refreshRepairState() {
    if(repairGuard.current.busy)return;
    repairGuard.current.busy=true;setRepairing(true);
    try {
      const [refreshedFactory,refreshedPlan]=await Promise.all([factory.refresh(),repairPlan.refetch()]);
      if(refreshedFactory.isError || refreshedPlan.isError)
        throw new Error("任务状态或修复方案读取失败；保留原等待状态，未重新提交。");
      repairGuard.current.uncertain=false;setRepairUncertainTask(undefined);
      notice("已只读刷新任务与修复方案；未重复提交结果未知的修复。");
    } catch(error) {notice(error instanceof Error?error.message:"原任务状态未确认");}
    finally {repairGuard.current.busy=false;setRepairing(false);}
  }
  async function repairProduction() {
    if (jianyingQueueRequired) {
      notice("旧抠像阶段已退役；请在剪映精细抠像队列核对或恢复，未提交 Factory 重试。");
      return;
    }
    if (!effectiveRepairPlan?.can_auto_repair) return;
    setRepairing(true);
    try {
      if (!repairPlan.data) {
        await factory.act("production.retry",task.id,{task_ids:[task.id],stage:effectiveRepairPlan.stage});
        notice("已提交本地失败阶段修复；等待正式队列安全边界执行");
      } else {
        const recheck=repairPlan.data.probe_recheck_of;
        const result=await request<{message?:string;status?:string}>(`/api/production/repair?task_id=${encodeURIComponent(task.id)}${recheck?`&expected_probe_recheck=${encodeURIComponent(recheck)}`:""}`,{method:"POST",signal:AbortSignal.timeout(120000)});
        notice(result.message || "已提交失败阶段修复");
      }
      await factory.refresh();
    } catch(error) {
      notice(error instanceof Error ? error.message : "一键修复失败");
    } finally { setRepairing(false); }
  }
  async function reconcileExternal() {
    if (!canReconcile || reconciling) return;
    setReconciling(true);
    try {
      const result=await request<{message?:string;accepted?:boolean;status?:string}>(`/api/production/reconcile?task_id=${encodeURIComponent(task.id)}`,{method:"POST",signal:AbortSignal.timeout(120000)});
      notice(result.message || (result.accepted ? "已核实外部结果并继续生产" : queueBusy ? "队列仍在运行；未提交请求，空闲后可继续核对" : "外部结果仍需人工处理"));
      await factory.refresh();
    } catch(error) {
      notice(error instanceof Error ? error.message : "外部结果核对失败");
    } finally { setReconciling(false); }
  }
  function continueProduction() {
    if(jianyingQueueRequired) {
      notice("抠像只能在剪映精细抠像队列恢复；未提交旧 Factory 重试。");
      return;
    }
    if(manualPersonSerial)return;
    if(receiptRepair || continuationRepair) { void repairProduction(); return; }
    if(paused)return factory.act("production.resume",task.id,{batch_id:queue.data?.batch_id});
    if(task.status==="FAILED") {
      if(effectiveRepairPlan?.can_auto_repair) { void repairProduction(); return; }
      return factory.act("production.retry",task.id,{task_ids:[task.id],...(retryStage?{stage:retryStage}:{}),...(retryPromptId && ["background","compose"].includes(retryStage || "")?{prompt_id:retryPromptId}:{})});
    }
    return factory.act(production?"production.continue":"production.start",task.id,{task_ids:[task.id]});
  }
  if(readOnly)return <div className="rounded-lg border p-4" aria-label="自动生产进度">
    <div className="flex flex-wrap items-center justify-between gap-3"><p className="text-xs font-medium">自动生产线</p><StatusBadge status={status}/></div>
    <p className="mt-3 text-[11px] leading-6 text-muted-foreground">{waiting?.message || (task.status==="REJECTED"?"当前任务已拒绝，后续生产已停止。":active?`正在执行 ${active.stage}，完成后自动进入下一阶段。`:queued?"已进入串行生产队列，无需逐阶段点击。":orphanedRunning?"当前没有活动生产进程；请核验已有回执，不会自动重发未知请求。":"自动队列会复用已完成的 RGB / Alpha、提示词与背景继续推进。")}</p>
    {waiting&&<><p className="mt-2 break-words font-mono text-[9px] text-muted-foreground">{waiting.reason} · 下一步 {waiting.stage}</p><p className="mt-2 text-[10px] leading-5 text-muted-foreground">{waiting.resume || "前置条件处理后继续此任务；已有核验资产保留。"}</p></>}
    {effectiveRepairPlan&&effectiveRepairPlan.status!=="NONE"&&effectiveRepairPlan.status!=="RUNNING"&&<div className="mt-3 rounded-lg border border-dashed p-3" role="status"><p className="text-[10px] font-medium">失败诊断 · {effectiveRepairPlan.status}</p><p className="mt-1 text-[10px] leading-5 text-muted-foreground">{effectiveRepairPlan.message}</p></div>}
    <div className="mt-4 flex flex-wrap items-center gap-2"><p className="text-[10px] text-muted-foreground">此页面仅展示自动队列状态；不会从这里提交恢复、重试或修复请求。</p><Link href={`/tasks/${task.id}`} className={buttonVariants({variant:"outline",size:"sm"})}>任务详情</Link>{(jianyingQueueRequired || reviewGate || task.status==="WAITING_REVIEW" || reviewRepairHold)&&<Link href="/videofusion/cutout.html?view=queue" className={buttonVariants({variant:"outline",size:"sm"})}>查看剪映队列</Link>}</div>
    <p className="mt-3 text-[10px] leading-5 text-muted-foreground">仅剪映精细抠像可通过此工作台进入后续流程：真实 Alpha 质量门禁通过后，后台复用绑定的 RGB / Alpha 自动生成并合成 BG01–BG20，并将已核验成片按月归档。未通过门禁不会进入背景队列。</p>
    {queue.isError&&<p role="alert" className="mt-2 text-xs text-red-600">队列状态读取失败：{queue.error.message}</p>}
  </div>;
  return <div className="rounded-lg border p-4" aria-label="自动生产进度">
    <div className="flex flex-wrap items-center justify-between gap-3"><p className="text-xs font-medium">自动生产线</p><StatusBadge status={status}/></div>
    <p className="mt-3 text-[11px] leading-6 text-muted-foreground">{waiting?.message || (task.status==="REJECTED"?"当前任务已拒绝，后续生产已停止。":active?`正在执行 ${active.stage}，完成后自动进入下一阶段。`:queued?"已进入串行生产队列，无需逐阶段点击。":orphanedRunning?"当前没有活动生产进程；请核验已有回执，不会自动重发未知请求。":"一次开始，自动复用已完成的采集、下载、RGB / Alpha、提示词与背景。")}</p>
    {waiting&&<><p className="mt-2 break-words font-mono text-[9px] text-muted-foreground">{waiting.reason} · 下一步 {waiting.stage}</p><p className="mt-2 text-[10px] leading-5 text-muted-foreground">{waiting.resume || "前置条件处理后继续此任务；已有核验资产保留。"}</p></>}
    {assetFamilyDeleted&&<p role="alert" className="mt-3 text-[10px] text-red-600">素材家族已明确删除：不会重新生成已删除媒体，请创建新任务。</p>}
    {task.status==="CANCELLED"&&<p role="alert" className="mt-3 text-[10px] text-red-600">任务已取消：不会从背景工作台重新提交生产。</p>}
    {unknown&&<p role="alert" className="mt-3 text-[10px] text-red-600">UNKNOWN_EXTERNAL_REQUEST：先确认外部请求是否完成，不能自动重复计费。</p>}
    <div className="mt-4 flex flex-wrap gap-2"><Button disabled={jianyingQueueRequired || working || diagnosisUnavailable || repairUncertain || (unifiedRepair ? !!task.status.match(/^(CANCELLED|REJECTED|QUARANTINED|SKIPPED|COMPLETED)$/) || assetFamilyDeleted : blocked && !canReconcile)} onClick={unifiedRepair?repairBackground:canReconcile && !effectiveRepairPlan?.can_auto_repair?reconcileExternal:continueProduction}><Play size={13}/>{jianyingQueueRequired?"请在剪映队列恢复":working?"生产中…":unifiedRepair?"一键修复":manualPersonSerial?"等待自动生产队列":continuationRepair?"一键修复 / 继续剩余背景":receiptRepair?"一键修复 / 核验等待状态":canReconcile && !effectiveRepairPlan?.can_auto_repair?(reconciling?"核对中…":"一键修复 / 核对外部结果"):paused?"恢复生产队列":task.status==="FAILED"?(effectiveRepairPlan?.can_auto_repair?"一键修复失败阶段":effectiveRepairPlan?.status==="WAITING_QUEUE"?"等待队列空闲":effectiveRepairPlan?.status==="WAITING_MANUAL"?"等待外部核对":effectiveRepairPlan?.status==="REVIEW_REQUIRED"?"等待剪映质量门禁":"等待诊断"):production?"继续自动生产":"开始自动生产"}</Button>{canReconcile&&effectiveRepairPlan?.can_auto_repair&&!receiptRepair&&!unifiedRepair&&!jianyingQueueRequired&&<Button variant="outline" disabled={working || reconciling} onClick={reconcileExternal}>{reconciling?"正在核对…":queueBusy?"队列运行中 · 仅核对":"核对外部结果并继续"}</Button>}<Link href={`/tasks/${task.id}`} className={buttonVariants({variant:"outline",size:"sm"})}>任务详情</Link>{(jianyingQueueRequired || reviewGate || task.status==="WAITING_REVIEW" || reviewRepairHold)&&<Link href="/videofusion/cutout.html?view=queue" className={buttonVariants({variant:"outline",size:"sm"})}>查看剪映队列</Link>}</div>
    {repairUncertain&&<Button variant="outline" size="sm" disabled={working} onClick={()=>void refreshRepairState()}>刷新任务状态</Button>}
    {repairUncertain&&<p role="alert" className="mt-2 text-xs text-amber-700">修复提交结果尚未确认；只刷新原任务，不自动重发。</p>}
    {visibleUncertainReceipt&&<p role="status" className="mt-2 text-xs text-amber-700">当前核查记录（同一原 Run，不代表本次提交已确认）：{visibleUncertainReceipt.message}</p>}
    {unreadableProductionDiagnosis&&!diagnosisUnavailable&&<p className="mt-3 text-xs" role="status">生产诊断暂不可读取；保留已采纳人像，已有队列保持原状态。</p>}
    {diagnosisUnavailable&&<div className="mt-3 space-y-2 text-xs" role={repairPlan.isError?"alert":"status"}><p>{unreadableProductionDiagnosis?"生产诊断暂不可读取；保留已采纳人像，已有队列保持原状态。":repairPlan.isError?`修复方案读取失败：${repairPlan.error?.message || "连接未确认"}`:repairPlan.data?"修复方案与当前任务不一致，请重新读取。":"正在读取修复方案；确认前不会提交生产请求。"}</p><Button variant="outline" size="sm" disabled={repairPlan.isFetching} onClick={()=>void repairPlan.refetch()}>重新读取修复方案</Button></div>}
    {unifiedRepair&&!unreadableProductionDiagnosis&&repairPlan.data?.known_bug_id&&<p className="mt-3 text-xs leading-6" role="status">历史故障匹配：{repairPlan.data.known_bug_title} · {repairPlan.data.known_bug_id}。处理方式：{repairPlan.data.repair_strategy}</p>}
    {unifiedRepair&&!repairDiagnosticsPaused&&!unreadableProductionDiagnosis&&production?.one_click_repair&&<p className="mt-2 text-xs leading-6" role="status">上次一键修复：{production.one_click_repair.message}</p>}
    {!unreadableProductionDiagnosis&&effectiveRepairPlan&&effectiveRepairPlan.status!=="NONE"&&effectiveRepairPlan.status!=="RUNNING"&&<div className="mt-4 rounded-lg border border-dashed p-3" role="status"><p className="text-[10px] font-medium">失败诊断 · {effectiveRepairPlan.status}</p><p className="mt-1 text-[10px] leading-5 text-muted-foreground">{effectiveRepairPlan.message}</p>{effectiveRepairPlan.run_id&&<p className="mt-1 break-all font-mono text-[9px] text-muted-foreground">Run：{effectiveRepairPlan.run_id}{effectiveRepairPlan.error_code?` · ${effectiveRepairPlan.error_code}`:""}</p>}{effectiveRepairPlan.status==="WAITING_MANUAL"&&!manualPersonSerial&&<><p className="mt-1 text-[10px] text-red-600">请先核对外部对话/图片回执；系统不会重复发送或重复计费。</p>{canReconcile&&<p className="mt-2 text-[10px] text-muted-foreground">“一键修复”自动匹配历史故障并核验原回执与当前授权；条件满足后续跑，结果未知时保留等待。</p>}</>}{effectiveRepairPlan.status==="REVIEW_REQUIRED"&&<Link href="/videofusion/cutout.html?view=queue" className="mt-2 inline-block text-[10px] underline underline-offset-4">查看剪映质量门禁</Link>}</div>}
    <p className="mt-3 text-[10px] leading-5 text-muted-foreground">仅剪映精细抠像可通过此工作台进入后续流程：真实 Alpha 质量门禁通过后，后台复用绑定的 RGB / Alpha 自动生成并合成 BG01–BG20，并将已核验成片按月归档。未通过门禁不会进入背景队列。</p>
    {queue.isError&&<p role="alert" className="mt-2 text-xs text-red-600">队列状态读取失败：{queue.error.message}</p>}
  </div>;
}

export function IssueTimeline({segments,duration,fps,onSeek,onSelect}:{segments:IssueSegment[];duration:number;fps?:number;onSeek?:(seconds:number)=>void;onSelect?:(segment:IssueSegment)=>void}) {
  const validDuration=Number.isFinite(duration)&&duration>0?duration:0;
  const entries=segments.map(segment=>({segment,...resolveIssueSegment(segment,fps)}));
  function select(entry:typeof entries[number]){if(entry.start===null && !entry.frameRange)return;if(entry.start!==null)onSeek?.(entry.start);onSelect?.(entry.segment);}
  return <><div className="relative h-11 overflow-hidden rounded-lg border bg-muted/30" aria-label="异常区间时间轴">{Array.from({length:11},(_,index)=><span key={index} className="absolute inset-y-0 border-l" style={{left:`${index*10}%`}}/>)}{entries.map((entry,index)=>entry.start!==null && entry.end!==null && validDuration>0?<button key={index} title={`${entry.label} ${entry.segment.issue || entry.segment.type || ""}`} aria-label={`查看异常区间 ${entry.label}`} onClick={()=>select(entry)} className="absolute inset-y-1 min-w-1 rounded border border-red-500/40 bg-red-500/20" style={{left:`${Math.min(100,entry.start/validDuration*100)}%`,width:`${Math.max(0,Math.min(100,entry.end/validDuration*100)-Math.min(100,entry.start/validDuration*100))}%`}} />:null)}</div><div className="mt-2 flex justify-between font-mono text-[9px] text-muted-foreground"><span>00:00</span><span>{validDuration?durationLabel(validDuration):"时长未知"}</span></div><div className="mt-4 grid gap-2 sm:grid-cols-2">{entries.map((entry,index)=><button key={index} disabled={entry.start===null && !entry.frameRange} onClick={()=>select(entry)} className="rounded-lg border px-4 py-3 text-left text-[11px] disabled:opacity-50"><span className="tabular-nums text-muted-foreground">{entry.label}</span><span className="ml-3 text-red-600 dark:text-red-400">{entry.segment.issue || entry.segment.type}</span>{entry.segment.message&&<p className="mt-1 text-[10px] text-muted-foreground">{entry.segment.message}</p>}</button>)}</div>{!segments.length&&<p className="mt-3 text-xs text-muted-foreground">暂无已记录的异常区间。</p>}</>;
}

function BackgroundWorkbench({task,factory,readiness}:{task:Task;factory:ReturnType<typeof useFactory>;readiness:ReturnType<typeof useProductionReadiness>}) {
  const [repairRevision,setRepairRevision]=useState(0);
  const backgroundContext=(task.context.local_cutout as {background_context?:{country:string;keyword:string;product_id:string}} | undefined)?.background_context;
  const promptReadiness=useProductionReadiness("prompt",task.id);
  const media=useQuery({queryKey:["asset-media-status","production",task.id],queryFn:({signal})=>request<{asset_id:string;available:boolean;preview_available:boolean;status:string}[]>(`/api/assets/media-status?scope=production&task_id=${encodeURIComponent(task.id)}`,{signal},10000),retry:false,refetchInterval:["RUNNING","QUEUED"].includes(task.status)?5000:30000});
  const notice=useNotice();
  const [selectedPrompt,setSelectedPrompt]=useState("");
  const assets=factory.data?.assets.filter(asset=>asset.task_id===task.id && asset.legacy_reference?.execution_scope!=="TECHNICAL_VALIDATION") || [];
  const source=assets.filter(asset=>asset.type==="source" && asset.registry_status==="registered" && !["failed","rejected","FAILED","REJECTED"].includes(asset.status)).at(-1);
  const production=task.context.production as ProductionContext | undefined;
  const persons=assets.filter(asset=>asset.type==="person" && asset.registry_status==="registered" && !asset.legacy_reference?.superseded_by_person_asset_id);
  const person=persons.find(asset=>asset.id===production?.current_person_asset_id) || persons.at(-1);
  const backgrounds=assets.filter(asset=>asset.type==="background");
  const promptMap=new Map<number,Prompt>();
  for(const item of factory.data?.prompts || [])if(item.task_id===task.id && item.ordinal && item.ordinal>=1 && item.ordinal<=20 && item.status!=="MOCK")promptMap.set(item.ordinal,item);
  const prompts=[...promptMap.values()].sort((a,b)=>(a.ordinal || 0)-(b.ordinal || 0));
  const prompt=prompts.find(item=>item.id===selectedPrompt) || prompts[0];
  const runs=factory.data?.runs.filter(run=>run.task_id===task.id && ["background","prompt"].includes(run.stage)) || [];
  const promptRun=runs.filter(run=>run.stage==="prompt").at(-1);
  const activeRuns=factory.data?.runs.filter(run=>run.task_id===task.id && ["queued","running"].includes(run.status)) || [];
  const busy=factory.working || activeRuns.length>0;
  const skipRecords=Object.values(production?.background_skips ?? {});
  const unknown=factory.data?.runs.find(run=>run.task_id===task.id && run.error_code==="UNKNOWN_EXTERNAL_REQUEST" && !skipRecords.some(skip=>skip.run_id===run.id));
  const taskRejected=task.status==="REJECTED";
  const taskCancelled=task.status==="CANCELLED";
  const assetFamilyDeleted=!!(production as ProductionContext & {asset_family_deleted?: unknown} | undefined)?.asset_family_deleted;
  const first=production?.first_composition;
  const videoFusionComposition=usesVideoFusionComposition(production,person);
  const firstReleased=hasVerifiedVideoFusionFirstComposition(production);
  function fileStatus(asset:Asset) {
    if(media.isPending || media.isError)return "UNKNOWN";
    const value=media.data?.find(item=>item.asset_id===asset.id);
    if(!value)return "UNKNOWN";
    return asset.registry_status==="registered" && value.available && value.preview_available?"READY":"OUTPUT_NOT_FOUND";
  }
  function slot(item?:Prompt) {
    const history=item?backgrounds.filter(asset=>asset.legacy_reference?.prompt_id===item.id):[];
    const asset=history.at(-1);
    const result=item?production?.results?.[`background:${item.id}`]:undefined;
    const error=item?factory.data?.errors.filter(error=>error.task_id===task.id && error.stage==="background" && error.details?.prompt_id===item.id).at(-1):undefined;
    const active=item && production?.active_stage==="background" && production.active_prompt_id===item.id?activeRuns.find(run=>run.id===production.active_run_id && run.stage==="background"):undefined;
    const linkedRuns=runs.filter(run=>run.stage==="background" && (run.id===result?.run_id || run.id===error?.details?.run_id || history.some(asset=>asset.legacy_reference?.processing_run_id===run.id) || run.id===active?.id));
    const run=linkedRuns.at(-1);
    const mediaStatus=asset?fileStatus(asset):undefined;
    const ready=mediaStatus==="READY" && asset?.status==="READY";
    let status="WAITING";
    if(item && production?.background_skips?.[item.id]?.person_asset_id===person?.id && production?.background_skips?.[item.id])status="已跳过";
    else if(active)status=active.status==="queued"?"QUEUED":"RUNNING";
    else if(run?.error_code==="UNKNOWN_EXTERNAL_REQUEST")status="REVIEW";
    else if(run && run.id===result?.run_id && ["WAITING_MANUAL","WAITING_REVIEW","UNKNOWN","NOT_CONNECTED"].includes(result?.status || ""))status=result?.status==="WAITING_MANUAL"?"WAITING_MANUAL":"REVIEW";
    else if(run?.status==="failed" || run?.status==="cancelled")status="FAILED";
    else if(ready)status="READY";
    else if(asset)status=mediaStatus==="READY"?asset.status:mediaStatus || "UNKNOWN";
    else if(result?.status==="READY")status=media.isPending || media.isError?"UNKNOWN":"OUTPUT_NOT_FOUND";
    else if(item?.status && item.status!=="READY")status=["FAILED","failed"].includes(item.status)?"FAILED":"REVIEW";
    return {asset,run,linkedRuns,status,ready,result,mediaStatus};
  }
  const selected=slot(prompt);
  const selectedRuns=selected.linkedRuns;
  const personQuality=(factory.data?.quality_assessments || []).filter(row=>row.task_id===task.id && row.asset_id===person?.id)
    .sort((a,b)=>String(a.created_at).localeCompare(String(b.created_at))).at(-1);
  const cutoutFailure=factory.data?.runs.filter(run=>run.task_id===task.id && run.stage==="cutout" && run.status==="failed").at(-1);
  const personQualityFailed=personQuality?.status==="FAIL";
  const backgroundBlocked=assetFamilyDeleted?"素材家族已明确删除；不会重新生成已删除媒体，请创建新任务":taskCancelled?"任务已取消；不会在背景工作台重复执行":taskRejected?"原片已被拒绝，不能启动后续生产":unknown?"UNKNOWN_EXTERNAL_REQUEST：请先人工确认外部结果":cutoutFailure?`剪映精细抠像尚未通过：${cutoutFailure.error_code || cutoutFailure.error_message || "请检查当前人物"}；请先在剪映队列修复并重新质检`:personQualityFailed?"当前人像 Alpha 质检未通过；请先在剪映队列修复":!person?"等待剪映精细抠像生成并核验 RGB + Alpha 母资产":!prompt || prompt.status!=="READY"?"等待生产线保存当前任务的真实提示词":(prompt.ordinal || 1)>1 && !firstReleased?automaticFirstWait:!readiness.data?.ready?"ChatGPT / RPA 尚未就绪；准备完成后继续自动生产":"";
  // Presentation only: the original UNKNOWN and every operation guard above
  // remain unchanged. Explain the one exact error replaced by an adopted image.
  const adopted=production?.existing_background_adoption;
  const adoptedRunId=adopted?.binding?.run_id;
  const selectedAdoptionReady=adopted?.status==="CONSUMED" && adopted.decision==="ADOPT_EXISTING_IMAGE"
    && adopted.authority==="EXPLICIT_USER_CHOICE" && adopted.binding?.task_id===task.id
    && !!prompt && adopted.binding.prompt_id===prompt.id && !!adoptedRunId
    && adopted.resolution?.original_run_id===adoptedRunId && selected.ready && !!selected.asset
    && selected.asset.registry_status==="registered" && selected.asset.status==="READY"
    && selected.asset.source_system==="MANUAL_EXTERNAL_RETRY" && selected.asset.legacy_reference?.prompt_id===prompt.id
    && adopted.resolution.image_asset_id===selected.asset.id && !!selected.asset.sha256
    && adopted.resolution.image_sha256===selected.asset.sha256;
  const selectedHistoricalFailure=selectedAdoptionReady && selected.result?.run_id===adoptedRunId && !!selected.result?.error_code;
  const otherUnknownForDisplay=factory.data?.runs.some(run=>run.task_id===task.id && run.id!==adoptedRunId
    && (run.error_code?.startsWith("UNKNOWN_EXTERNAL") || ["UNKNOWN","OUTCOME_UNKNOWN","UNKNOWN_EXTERNAL_REQUEST","UNKNOWN_EXTERNAL_RESULT"].includes(run.status.toUpperCase())));
  const historicalConfirmationOnly=selectedHistoricalFailure && unknown?.id===adoptedRunId && !otherUnknownForDisplay;
  const selectedBackgroundNotice=selected.ready && (!backgroundBlocked || backgroundBlocked.startsWith("ChatGPT / RPA 尚未就绪")
    || historicalConfirmationOnly && backgroundBlocked==="UNKNOWN_EXTERNAL_REQUEST：请先人工确认外部结果")
    ? "当前编号复用已登记背景图片；以下连接检查仅用于后续背景生成。":backgroundBlocked;
  async function copyPrompt(){if(!prompt)return;try{await navigator.clipboard.writeText(`${prompt.prompt}\n\nNegative Prompt:\n${prompt.negative_prompt}`);notice("正负提示词已复制");}catch{notice("请在文本框中选择提示词复制");}}
  function dependencies(check:ReturnType<typeof useProductionReadiness>,label:string) {
    return <div className="mt-5 border-t pt-4"><div className="flex items-center justify-between gap-3"><p className="text-[10px] font-medium">{label}</p><Button size="sm" variant="ghost" disabled={check.isFetching} onClick={()=>check.check()}>{check.isFetching?"检查中…":"检查连接"}</Button></div>{check.isPending?<p role="status" className="text-[10px] text-muted-foreground">正在读取真实依赖状态…</p>:check.isError?<p role="alert" className="text-[10px] text-red-600">{check.error.message}</p>:<div className="mt-3 space-y-2">{check.data.checks.filter(item=>item.required!==false).map(item=><div key={item.name} className="flex flex-wrap justify-between gap-2 text-[10px]"><span>{item.name}</span><span>{item.status}</span>{item.message&&<p className="w-full break-words leading-5 text-muted-foreground">{item.message}</p>}</div>)}</div>}</div>;
  }
  return <div className="space-y-6">
    <AutomaticProductionControl task={task} factory={factory} backgroundWorkbench onRepaired={()=>setRepairRevision(value=>value+1)}/>
    <div className="grid items-start gap-7 xl:grid-cols-2">
      <Panel title="纯人像视频" description={`${backgroundContext?.country || task.country} · ${backgroundContext?.keyword || task.keyword} · REAL`}><AssetPreview key={repairRevision} asset={person || source}/><p className="mt-4 break-all text-[10px] text-muted-foreground">{person?`${cutoutFailure || personQualityFailed ? "当前母资产（尚未通过 Alpha 质检）" : "当前母资产"} ${person.id}`:"纯人像未产出时展示原片；不会以原片登记为 Person Asset。"}</p>{person&&<p className="mt-2 text-[10px] text-muted-foreground">当前版本由剪映精细抠像回执与 Alpha 质量门禁确定。<Link href={`/videofusion/cutout.html?view=queue`} className="ml-1 underline underline-offset-4">查看剪映队列</Link></p>}</Panel>
      <div className="space-y-6">
        <Panel title="背景生成器" action={<RunLogDrawer runs={runs}/>}>
          <div className="grid gap-4 sm:grid-cols-2"><Field label="国家"><Input readOnly value={backgroundContext?.country || task.country}/></Field><Field label="产品"><Input readOnly value={factory.data?.products.find(product=>product.id===(backgroundContext?.product_id || task.product_id))?.name || backgroundContext?.keyword || task.keyword}/></Field><Field label="场景 · 已保存提示词"><Input readOnly value={prompt?.scene_type || "尚未保存场景"}/></Field><Field label="画面比例 · 已保存提示词"><Input readOnly value={prompt?.aspect_ratio || "UNKNOWN"}/></Field></div>
          <p className="mt-4 text-[10px] leading-5 text-muted-foreground">只读显示任务与已保存 Prompt；生成沿用现有生产配置，不在此修改旧配置。</p>
          <div className="mt-5 flex flex-wrap items-center gap-3"><StatusBadge status={promptRun?.status || "WAITING"}/><p className="text-[10px] text-muted-foreground">提示词由生产线自动生成与复用，无需单独启动。</p></div>
          <p className="mt-3 text-[10px] leading-5 text-muted-foreground">可能调用已配置的付费 API；结果未确认时不会自动重复提交。</p>
          {dependencies(promptReadiness,"提示词依赖 · 不检查 RPA")}
        </Panel>
        <Panel title="提示词" description={`${prompts.length} / 20 组已保存 · 每组独立关联背景`} action={<Button size="sm" variant="ghost" disabled={!prompt} title={!prompt?"还没有实际提示词可复制":"复制当前编号的正负提示词"} onClick={copyPrompt}><Copy size={13}/>复制</Button>}>
          <select aria-label="选择背景提示词" className="mb-4 h-9 w-full rounded-lg border bg-background px-3 text-xs" value={prompt?.id || ""} onChange={event=>setSelectedPrompt(event.target.value)}>{!prompts.length&&<option value="">等待真实提示词</option>}{prompts.map(item=><option key={item.id} value={item.id}>Prompt {String(item.ordinal).padStart(2,"0")} · {item.status || "UNKNOWN"}</option>)}</select>
          <Field label="Prompt"><Textarea rows={5} readOnly value={prompt?.prompt || ""} placeholder="未生成实际提示词，不显示示例正文"/></Field><div className="mt-4"><Field label="Negative Prompt"><Textarea rows={3} readOnly value={prompt?.negative_prompt || ""}/></Field></div>{prompt?.error&&<p className="mt-3 text-xs text-red-600">{prompt.error}</p>}
          <div className="mt-5 grid grid-cols-4 gap-2 sm:grid-cols-5" aria-label="20 个背景编号状态">{Array.from({length:20},(_,index)=>{const item=promptMap.get(index+1);const current=slot(item);return <button key={index+1} aria-pressed={item?.id===prompt?.id && !!item} disabled={!item} title={!item?"该编号尚未保存真实提示词":`Prompt ${index+1}：${item.status || "UNKNOWN"}；背景：${current.status}`} onClick={()=>item&&setSelectedPrompt(item.id)} className={`min-w-0 rounded-lg border p-2 text-left text-[9px] disabled:opacity-50 ${item?.id===prompt?.id && item?"border-foreground":""}`}><span className="font-mono">{String(index+1).padStart(2,"0")}</span><span className="mt-1 block break-words text-muted-foreground">{current.status}</span></button>;})}</div>
          <p className="mt-3 text-[10px] leading-5 text-muted-foreground">READY 对应已核验的背景文件。{automaticFirstWait}。</p>
        </Panel>
      </div>
    </div>
    <Panel title="自动背景队列" description="每个 Prompt 的背景由同一自动 ChatGPT / RPA 队列独立保存，不覆盖历史。" action={<RunLogDrawer runs={selectedRuns} label="当前背景日志"/>}>
      <div className="rounded-lg border p-4 text-xs"><p>ChatGPT / RPA · AUTOMATIC</p><p className="mt-2 text-[9px] text-muted-foreground">剪映精细抠像与 Alpha 门禁通过后由后台队列消费；不提供手动背景上传或本地替代 Provider。</p></div>
      <div className="mt-5 flex flex-wrap items-center justify-between gap-4 border-t pt-5"><div><StatusBadge status={selected.status}/><p className="mt-2 text-[10px] text-muted-foreground">{prompt?`背景 ${String(prompt.ordinal).padStart(2,"0")} · 保留自动请求、领取、响应与背景文件记录`:"先保存当前任务的真实提示词，再由自动队列生成背景"}</p>{selected.run&&<p className="mt-2 break-all font-mono text-[9px] text-muted-foreground">Run: {selected.run.id}</p>}{selected.result?.error_code&&<p role={selectedHistoricalFailure?"status":"alert"} className={`mt-2 break-words text-[10px] ${selectedHistoricalFailure?"text-muted-foreground":"text-red-600"}`}>{selectedHistoricalFailure&&<>原生成失败（历史保留），当前复用本人采纳图片。 </>}{selected.result.error_code} · {selected.result.error_message}</p>}</div>
        {selected.status==="FAILED"?<Button disabled={busy || !!backgroundBlocked} title={backgroundBlocked || "只恢复已核对的自动背景阶段；不会改走手动上传或本地 Provider"} onClick={()=>factory.act("production.retry",task.id,{task_ids:[task.id],stage:"background",prompt_id:prompt?.id})}>恢复自动背景 {String(prompt?.ordinal || 1).padStart(2,"0")}</Button>:<p className="text-[10px] text-muted-foreground">由后台 Job 自动消费提示词，无需逐张点击生成。</p>}
      </div>
      <p className="mt-3 text-[10px] leading-5 text-muted-foreground">{selectedBackgroundNotice || `${automaticFirstWait}。可能消耗图片额度；UNKNOWN 请求不重交。`}</p>{dependencies(readiness,selected.ready?"后续背景生成依赖 · ChatGPT / RPA":"背景依赖 · ChatGPT / RPA")}
      {selected.asset&&<div className="mt-5 border-t pt-5">{selected.mediaStatus==="READY"?<AssetPreview asset={selected.asset} label={`背景 ${prompt?.ordinal || ""}`}/>:<p role="status" className="text-xs text-muted-foreground">{selected.mediaStatus==="UNKNOWN"?"媒体状态 UNKNOWN：尚未完成真实文件核验":"OUTPUT_NOT_FOUND：媒体不存在或与登记记录不一致"}</p>}<Link href={`/assets/${selected.asset.id}`} className="mt-3 block break-all text-[10px] underline underline-offset-4">查看当前背景资产 {selected.asset.id}</Link></div>}
    </Panel>
    <Panel title="背景历史" description={`${backgrounds.length} 张独立背景资产`} action={<Button size="sm" variant="ghost" disabled={factory.isFetching || media.isFetching} onClick={()=>{void factory.refresh();void media.refetch();}}>刷新资产</Button>}><div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">{backgrounds.map(asset=><Link key={asset.id} href={`/assets/${asset.id}`} className="rounded-lg border p-3"><p className="text-xs font-medium">{asset.name}</p><p className="mt-2 text-[10px] text-muted-foreground">{asset.width} × {asset.height} · v{asset.version || asset.legacy_reference?.version as number || 1}</p>{asset.source_system==="ManualUpload"&&<p className="mt-2 text-[9px] text-muted-foreground">历史手动上传背景（已退役 · 只读）</p>}<p className="mt-2 break-all text-[9px] text-muted-foreground">{asset.id}</p><div className="mt-3"><StatusBadge status={fileStatus(asset)==="READY"?asset.status:fileStatus(asset)}/></div></Link>)}</div>{!backgrounds.length&&<p className="text-xs text-muted-foreground">尚无背景图片。真实自动生成完成并核验后显示；不会创建假背景资产。</p>}{media.isError&&<p role="alert" className="mt-3 text-xs text-red-600">媒体核验失败：{media.error.message}；不使用数据库记录替代文件证据。</p>}</Panel>
  </div>;
}

function CompositionWorkbench({task,factory,readOnly=false}:{task:Task;factory:ReturnType<typeof useFactory>;readOnly?:boolean}) {
  const [selectedOrdinal,setSelectedOrdinal]=useState(1);
  const production=task.context.production as ProductionContext | undefined;
  const assets=factory.data?.assets.filter(asset=>asset.task_id===task.id && asset.registry_status==="registered" && asset.legacy_reference?.execution_scope!=="TECHNICAL_VALIDATION") || [];
  const person=assets.find(asset=>asset.id===production?.current_person_asset_id && asset.type==="person");
  const videoFusionComposition=usesVideoFusionComposition(production,person);
  const first=production?.first_composition;
  const firstReleased=hasVerifiedVideoFusionFirstComposition(production);
  const source=assets.filter(asset=>asset.type==="source").at(-1);
  const promptMap=new Map<number,Prompt>();
  for(const prompt of factory.data?.prompts || [])if(prompt.task_id===task.id && prompt.ordinal && prompt.status!=="MOCK")promptMap.set(prompt.ordinal,prompt);
  const runs=factory.data?.runs.filter(run=>run.task_id===task.id && ["compose","quality"].includes(run.stage)) || [];
  const media=useQuery({queryKey:["asset-media-status","production",task.id],queryFn:({signal})=>request<{asset_id:string;available:boolean;preview_available:boolean;status:string}[]>(`/api/assets/media-status?scope=production&task_id=${encodeURIComponent(task.id)}`,{signal},10000),retry:false,refetchInterval:["RUNNING","QUEUED"].includes(task.status)?5000:30000});
  function slot(ordinal:number) {
    const prompt=promptMap.get(ordinal);
    const backgrounds=assets.filter(asset=>asset.type==="background" && prompt && asset.legacy_reference?.prompt_id===prompt.id);
    const background=backgrounds.at(-1);
    const history=assets.filter(asset=>asset.type==="compose" && prompt && asset.legacy_reference?.prompt_id===prompt.id);
    const composition=history.filter(asset=>asset.legacy_reference?.person_asset_id===person?.id && asset.legacy_reference?.background_asset_id===background?.id).at(-1);
    const result=prompt?production?.results?.[`compose:${prompt.id}`]:undefined;
    const error=prompt?factory.data?.errors.filter(item=>item.task_id===task.id && item.stage==="compose" && item.details?.prompt_id===prompt.id).at(-1):undefined;
    const active=prompt && production?.active_stage==="compose" && production.active_prompt_id===prompt.id?runs.find(run=>run.id===production.active_run_id && run.stage==="compose" && ["queued","running"].includes(run.status)):undefined;
    const linkedRuns=runs.filter(run=>run.stage==="compose" && (run.id===composition?.legacy_reference?.processing_run_id || run.id===result?.run_id || run.id===error?.details?.run_id || run.id===active?.id));
    const run=linkedRuns.at(-1);
    const file=composition?media.data?.find(item=>item.asset_id===composition.id):undefined;
    const quality=factory.data?.quality_assessments?.filter(item=>item.asset_id===composition?.id).at(-1);
    const productionFailure=ordinal===1 && first?.status==="BLOCKED"?first:production?.background_sequence_failure;
    const verificationError=videoFusionComposition && !!prompt && productionFailure?.prompt_id===prompt.id
      && ["compose","quality"].includes(productionFailure.stage || "") && ["FAILED","WAITING_MANUAL","WAITING_REVIEW"].includes(task.status)
      ? productionFailure.error_code : undefined;
    const automaticReady=!!composition && composition.source_system==="VideoFusion Studio" && composition.status==="READY"
      && !!composition.sha256 && !!composition.legacy_reference?.manifest_sha256 && firstReleased
      && (ordinal===1?first?.composition_asset_id===composition.id && first.composition_sha256===composition.sha256
        :linkedRuns.some(item=>item.id===composition.legacy_reference?.processing_run_id && item.status==="success"));
    let status="WAITING";
    if(active)status=active.status==="queued"?"QUEUED":"RUNNING";
    else if(composition && (media.isPending || media.isError))status="UNKNOWN";
    else if(composition && (!file?.available || !file.preview_available))status="OUTPUT_NOT_FOUND";
    else if(composition && quality?.status==="FAIL")status="QUALITY_FAIL";
    else if(composition && verificationError)status="FAILED";
    else if(composition)status=automaticReady?"READY":"等待自动核验";
    else if(run?.error_code==="UNKNOWN_EXTERNAL_REQUEST")status="REVIEW";
    else if(run?.status==="failed" || run?.status==="cancelled")status="FAILED";
    else if(history.length)status="STALE_INPUT_VERSION";
    else if(result && result.status!=="READY")status=result.status || "UNKNOWN";
    return {prompt,person,background,composition,linkedRuns,run,quality,status,file,verificationError};
  }
  const selected=slot(selectedOrdinal);
  const composition=selected.composition;
  const completed=Array.from({length:20},(_,index)=>slot(index+1)).filter(item=>item.status==="READY");
  const busy=factory.working || factory.data?.runs.some(run=>run.task_id===task.id && ["queued","running"].includes(run.status));
  const waitingForFirst=selectedOrdinal>1 && !firstReleased;
  return <div className="space-y-6">
    <AutomaticProductionControl task={task} factory={factory} readOnly={readOnly}/>
    <div className="grid gap-7 xl:grid-cols-[minmax(0,1fr)_320px]">
      <div className="space-y-6"><Panel title="合成输入" description="只读复用已登记 RGB + Alpha；合成不会重新运行抠像" action={<RunLogDrawer runs={selected.linkedRuns}/>}> 
        <div className="grid gap-5 sm:grid-cols-2"><div><p className="mb-3 text-xs">Person Video</p><AssetPreview asset={person}/><p className="mt-3 break-all font-mono text-[9px] text-muted-foreground">{person?.id || "等待当前母资产"}</p></div><div><p className="mb-3 text-xs">Background {String(selectedOrdinal).padStart(2,"0")}</p><AssetPreview asset={selected.background}/><p className="mt-3 break-all font-mono text-[9px] text-muted-foreground">{selected.background?.id || "等待真实背景"}</p></div></div>
        <p className="mt-5 flex items-center justify-center gap-2 border-t pt-4 text-xs text-muted-foreground"><ArrowDown size={14}/>复用同一母资产并保留原音轨</p>
      </Panel><Panel title={`合成成片 ${String(selectedOrdinal).padStart(2,"0")}`} action={<StatusBadge status={selected.status}/>}>
        {selected.file?.available && selected.file.preview_available?<AssetPreview asset={composition}/>:<p role="status" className="rounded-lg border p-6 text-xs leading-6 text-muted-foreground">{composition?selected.status:"本编号尚无当前 RGB / Alpha 与背景对应的真实成片；不展示历史版本充当本次结果。"}</p>}
        {composition&&<Link href={`/assets/${composition.id}`} className="mt-4 block break-all text-xs underline underline-offset-4">查看成片、Run、ffprobe、Hash 与资产溯源 · {composition.id}</Link>}
        <div className="mt-5 space-y-2 border-t pt-4 text-[10px] text-muted-foreground"><p>成片验收：{selected.status==="READY"?"自动核验通过":selected.status}</p><p className="break-all">Run：{selected.run?.id || "尚未执行"}</p><p className="break-all">成片清单 SHA-256：{String(composition?.legacy_reference?.manifest_sha256 || "UNKNOWN")}</p><p className="break-all">Composition SHA-256：{composition?.sha256 || "UNKNOWN"}</p></div>
        {selected.run?.error_code&&<p role="alert" className="mt-4 text-xs leading-6 text-red-600">{selected.run.error_code} · {selected.run.error_message}</p>}
        {selected.verificationError && selected.verificationError!==selected.run?.error_code&&<p role="alert" className="mt-4 text-xs leading-6 text-red-600">{selected.verificationError}</p>}
        {selected.status==="FAILED"&&!readOnly&&<Button className="mt-4" variant="outline" disabled={!!busy || !selected.prompt || !person || !selected.background || waitingForFirst} title={waitingForFirst?automaticFirstWait:"只重试本编号合成，保存新版本，复用当前母资产与背景"} onClick={()=>factory.act("production.retry",task.id,{task_ids:[task.id],stage:"compose",person_asset_id:person?.id,prompt_id:selected.prompt?.id})}>重试失败成片 {String(selectedOrdinal).padStart(2,"0")}</Button>}
        {selected.status==="FAILED"&&readOnly&&<p role="status" className="mt-4 text-xs text-muted-foreground">自动队列会依据真实修复计划继续；此状态页不会重复提交合成请求。</p>}
      </Panel></div>
      <aside className="space-y-6"><Panel title="VideoFusion Studio 合成"><p className="text-xs leading-6 text-muted-foreground">运行参数、输入身份及音视频时序核验记录保存在成片清单中。</p></Panel><Panel title="输出规格"><p className="text-2xl font-medium">{composition?`${composition.width} × ${composition.height}`:"等待实际成片"}</p><dl className="mt-5 space-y-3 text-xs">{[["原始 FPS",source?.fps || "UNKNOWN"],["输出 FPS",composition?.fps || "UNKNOWN"],["实际编码",composition?.codec || "UNKNOWN"],["实际时长",composition?`${composition.duration}s`:"UNKNOWN"],["实际帧数",composition?.probe_metadata?.frame_count ?? "UNKNOWN"]].map(([label,value])=><div key={String(label)} className="flex justify-between gap-3"><dt>{String(label)}</dt><dd>{String(value)}</dd></div>)}</dl><p className="mt-4 text-[10px] leading-5 text-muted-foreground">尺寸与帧率来自真实 ffprobe，未生成前不声明固定输出结果。</p></Panel></aside>
    </div>
    <Panel title="20 条合成队列" description={`${completed.length} / 20 条成片已核验；${automaticFirstWait}`}>
      <div className="grid grid-cols-2 gap-3 sm:grid-cols-4 lg:grid-cols-5" aria-label="20 条成片编号状态">{Array.from({length:20},(_,index)=>{const item=slot(index+1);return <button key={index+1} aria-pressed={selectedOrdinal===index+1} onClick={()=>setSelectedOrdinal(index+1)} className={`rounded-lg border p-3 text-left text-xs ${selectedOrdinal===index+1?"border-foreground":""}`}><span className="font-mono">{String(index+1).padStart(2,"0")}</span><span className="mt-2 block break-words text-[9px] text-muted-foreground">{item.status}</span></button>;})}</div>
      <p className="mt-4 break-all text-[10px] leading-5 text-muted-foreground">当前 PersonAsset：{person?.id || "未产出"}。{completed.length} 条当前成片均明确关联该母资产；更改 Alpha 后旧成片保留，但不会算作当前版本完成。</p>
      {media.isError&&<p role="alert" className="mt-3 text-xs text-red-600">媒体核验失败：{media.error.message}</p>}
    </Panel>
  </div>;
}

export function RealWorkbench({kind,task,factory,readOnly=false}:{kind:"cutout"|"background"|"compose";task:Task;factory:ReturnType<typeof useFactory>;readOnly?:boolean}) {
  const readiness=useProductionReadiness(kind,task.id);
  const [selectedPerson,setSelectedPerson]=useState("");
  const [cutoutChannel,setCutoutChannel]=useState("source");const video=useRef<HTMLVideoElement>(null);const [playbackTime,setPlaybackTime]=useState(0);
  const assets=factory.data?.assets.filter(asset=>asset.task_id===task.id) || [];
  const source=assets.find(asset=>asset.type==="source");const persons=assets.filter(asset=>asset.type==="person");const currentPersonId=(task.context.production as Record<string,unknown> | undefined)?.current_person_asset_id;const person=persons.find(asset=>asset.id===(selectedPerson || currentPersonId)) || persons.at(-1);
  const composition=assets.filter(asset=>["compose","final"].includes(asset.type) && asset.legacy_reference?.person_asset_id===person?.id && !asset.legacy_reference?.superseded_by_person_asset_id).at(-1);
  const runs=factory.data?.runs.filter(run=>run.task_id===task.id && (run.stage===kind || (kind==="cutout" && run.stage==="quality") || (kind==="background" && run.stage==="prompt"))) || [];
  const quality=factory.data?.quality_assessments?.filter(item=>item.asset_id===(person?.id || composition?.id)).at(-1);
  const busy=factory.working || factory.data?.runs.some(run=>run.task_id===task.id && ["queued","running"].includes(run.status));
  const boundary=readiness.data?.checks.find(check=>check.error_code==="CUTOUT_OUTPUT_BOUNDARY");
  const operationReady=readiness.data?.ready;
  const blocked=boundary?`CUTOUT_OUTPUT_BOUNDARY：${boundary.message}`:!source?"等待核验后的原始视频资产":!operationReady?"当前操作依赖尚未就绪，请查看生产就绪状态":"";
  if(kind==="cutout") {
    const preview=cutoutChannel==="source"?source:cutoutChannel==="composite"?composition:person;
    const cutoutRun=runs.filter(item=>item.stage==="cutout").at(-1);
    let origin=person;
    const visited=new Set<string>();
    while(origin?.legacy_reference?.parent_person_asset_id && !visited.has(origin.id)) {
      visited.add(origin.id);
      origin=persons.find(asset=>asset.id===origin?.legacy_reference?.parent_person_asset_id);
    }
    const originRun=runs.find(run=>run.stage==="cutout" && run.id===origin?.legacy_reference?.processing_run_id);
    const displayedRun=cutoutRun && ["running","queued"].includes(cutoutRun.status)?cutoutRun:originRun || cutoutRun;
    const cutoutStatus=displayedRun?.status || (operationReady?"pending":"not_connected");
    const cutoutProgress=cutoutStatus==="success"?100:displayedRun?.progress || 0;
    return <div className="space-y-6"><Panel title="剪映精细抠像队列" description="此页面只展示输出；原片入队、精细抠像、10 分钟后导出和 Alpha 门禁都由嵌入式 VideoFusion 队列执行。"><Link href="/videofusion/cutout.html?view=queue" className={buttonVariants({variant:"outline"})}>打开剪映队列</Link></Panel><div className="grid items-start gap-7 lg:grid-cols-[minmax(0,1fr)_340px]">
      <Panel title="视频检查" description={`${task.country} · ${task.keyword} · REAL`} action={<RunLogDrawer runs={runs}/>}>
        <div className="mb-5 flex flex-wrap items-center justify-between gap-3"><div role="tablist" aria-label="抠像预览通道" className="flex gap-1">{[["source","原视频"],["alpha","Alpha"],["black","Person"],["composite","合成预览"]].map(([value,label])=><button key={value} role="tab" aria-selected={cutoutChannel===value} disabled={value==="source"?!source:value==="composite"?!composition:!person} title={value==="composite"&&!composition?"尚未生成真实合成资产":value!=="source"&&!person?"等待独立 RGB + Alpha 母资产":label} onClick={()=>setCutoutChannel(value)} className={`rounded-lg px-3 py-2 text-xs disabled:opacity-40 ${cutoutChannel===value?"bg-muted font-medium":"text-muted-foreground"}`}>{label}</button>)}</div>
          <select aria-label="选择纯人像版本" className="rounded-lg border bg-background p-2 text-xs" value={person?.id || ""} onChange={event=>setSelectedPerson(event.target.value)}>{!persons.length&&<option value="">尚无 Person 版本</option>}{persons.map((asset,index)=><option key={asset.id} value={asset.id}>Person v{asset.version || asset.legacy_reference?.version as number || index+1} · {asset.status}</option>)}</select>
        </div>
        <AssetPreview asset={preview} label={`抠像${cutoutChannel}预览`} channel={cutoutChannel==="alpha"?"alpha":"black"} videoRef={video} startAt={playbackTime} onTimeUpdate={setPlaybackTime}/>
        <p className="mt-4 text-[10px] text-muted-foreground">{source?`原始 ${source.width} × ${source.height} · ${source.fps} FPS · ${source.codec}`:"原始规格 UNKNOWN"}</p>
        {person&&<p className="mt-2 break-all text-[10px] text-muted-foreground">母资产 {person.id} · 独立 RGB + Alpha；黑底视频仅用于预览。</p>}
      </Panel>
      <aside className="space-y-6"><Panel title="剪映精细抠像状态" description="REAL · 嵌入式 VideoFusion 队列"><div className="space-y-5">{["剪映智能抠像 · 精细","自动 Alpha 质量门禁"].map(name=><div key={name} className="flex items-center justify-between"><span className="text-xs">{name}</span><StatusBadge status={cutoutStatus}/></div>)}</div><div className="mt-5 border-t pt-5"><p className="mb-3 text-[10px] text-muted-foreground">{cutoutProgress.toFixed(1)}%</p><ProgressBar value={cutoutProgress}/></div>
        {person&&<p className="mt-3 text-[10px] leading-5 text-muted-foreground">显示当前母资产来源的真实抠像执行；修复版本继续复用该 RGB，质量结论见下方检测。</p>}
        {cutoutRun && displayedRun?.id!==cutoutRun.id&&<p className="mt-2 text-[10px] leading-5 text-muted-foreground">最近重新抠像：{cutoutRun.error_code==="PROCESS_CANCELLED"?"已取消":cutoutRun.status}，历史 Run 保留，未替换当前母资产。</p>}
        {blocked&&<p className="mt-3 break-words text-[10px] leading-5 text-muted-foreground">{blocked}</p>}
        <p className="mt-3 text-[10px] leading-5 text-muted-foreground">只有剪映导出的 RGB + Alpha 通过真实质量门禁后，后台才会继续背景与合成；此页面不会启动其他抠像器或局部修补器。</p>
      </Panel><Panel title="自动 Alpha 质量检查" description="导出后由队列自动验证，不可从此页面绕过或改走其他抠像路径"><StatusBadge status={quality?.status || "UNKNOWN"}/><div className="mt-4 space-y-4">{[["Quality Score",quality?.quality_score],["Mask Area",quality?.metrics.mask_area_mean],["Temporal Stability",quality?.metrics.temporal_stability],["Person Presence",quality?.metrics.person_presence_ratio],["Body Integrity（几何）",quality?.metrics.body_integrity_proxy_min],["Edge Stability",quality?.metrics.edge_stability],["Hole Ratio",quality?.metrics.hole_ratio_max],["Flicker",(quality?.metrics.issue_frame_ratios as Record<string,unknown> | undefined)?.MASK_FLICKER]].map(([label,value])=><div key={String(label)} className="flex justify-between gap-3 text-xs"><span className="text-muted-foreground">{String(label)}</span><span>{display(value)}</span></div>)}</div></Panel></aside>
    </div><Panel title="异常时间轴" description="只显示自动 Alpha 门禁记录的区间；异常需在剪映队列中重新导入处理。"><IssueTimeline segments={quality?.issue_segments || []} duration={person?.duration || source?.duration || 0} onSeek={seconds=>{setPlaybackTime(seconds);if(video.current)video.current.currentTime=seconds;}}/>
      <div className="mt-5 flex flex-wrap gap-2"><Link href="/videofusion/cutout.html?view=queue" className={buttonVariants({variant:"outline"})}>查看剪映队列</Link></div><p className="mt-3 text-[10px] text-muted-foreground">此页面不提供旧本地模型、局部遮罩或人工采用入口。</p>
    </Panel></div>;
  }
  if(kind==="background")return <BackgroundWorkbench task={task} factory={factory} readiness={readiness}/>;
  return <CompositionWorkbench task={task} factory={factory} readOnly={readOnly}/>;
}
