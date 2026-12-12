"use client";

import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Panel } from "@/components/factory-ui";
import { Button } from "@/components/ui/button";
import { ApiRequestError, request } from "@/lib/api";
import type { Asset, QualityAssessment, Review, Task } from "@/lib/types";

type Handoff = {status?: string; run_id?: string; person_asset_id?: string};
type ManualPersonReview = {review_id?:string;person_asset_id?:string;person_sha256?:string;alpha_sha256?:string;manifest_sha256?:string;source_asset_id?:string;source_sha256?:string};
type AiJob = {run_id?: string; status?: string; outputs?: {person_asset_id?: string}; person_handoff?: unknown};
type SerialItem = {task_id: string; person_asset_id: string; status: string; message?: string};
type SerialQueue = {status: "NONE" | "ACTIVE" | "COMPLETED" | "CANCELLED"; queue_id?: string; request_id?: string | null; task_ids?: string[]; active_task_id?: string | null; items?: SerialItem[]; message: string};
type SerialResponse = {accepted: boolean; queue_id?: string; task_ids?: string[]; active_task_id?: string | null; status?: string; message: string};
type Candidate = {task: Task; personId: string; verified: boolean; reason: string};

// This is only a conservative display hint. The server must verify the complete
// source, person, quality, watermark and receipt identity again on submission.
export function serialPersonCandidates(tasks: Task[], assets: Asset[], reviews: Review[], qualities: QualityAssessment[], personReviewRequired = true): Candidate[] {
  return tasks.flatMap(task => {
    if(task.execution_mode!=="integration" || ["CANCELLED","REJECTED","QUARANTINED"].includes(task.status)) return [];
    const production=task.context.production as {current_person_asset_id?:string;asset_family_deleted?:unknown;ai_person_handoff?:Handoff;manual_person_review?:ManualPersonReview;rejected_review?:{asset_id?:string}}|undefined;
    if(!production || production.asset_family_deleted || !production.current_person_asset_id) return [];
    const person=assets.find(asset=>asset.id===production.current_person_asset_id && asset.task_id===task.id && asset.type==="person"
      && asset.registry_status==="registered" && !["failed","rejected"].includes(asset.status.toLowerCase())
      && !asset.legacy_reference?.superseded_by_person_asset_id && asset.legacy_reference?.execution_scope!=="TECHNICAL_VALIDATION");
    if(!person) return [];
    const jobs=Array.isArray(task.context.ai_cutout_jobs) ? task.context.ai_cutout_jobs as AiJob[] : [];
    const latest=jobs.at(-1), marker=production.ai_person_handoff;
    const recentReview=reviews.filter(row=>row.task_id===task.id && row.asset_id===person.id).map((row,index)=>({row,index})).sort((a,b)=>{
      const key=(row:Review)=>{const created=String((row as Review & {created_at?:string}).created_at || "").replace(/\D/g,"").slice(0,20);const parts=(row.id || "").split("-");return created || (/^\d+$/.test(parts[1] || "") ? parts[1] : "");};
      return key(a.row).localeCompare(key(b.row)) || a.index-b.index;
    }).at(-1)?.row;
    const hasMarker=!!marker && Object.keys(marker).length>0;
    const manual=production.manual_person_review, manualForPerson=manual?.person_asset_id===person.id;
    const rejected=production.rejected_review?.asset_id===person.id || recentReview?.status==="rejected";
    const aiReady=!manualForPerson && !rejected && hasMarker && ["PENDING","ENQUEUED"].includes(marker?.status || "") && !!latest && latest.status==="PERSON_READY" && !!latest.run_id && !!latest.person_handoff
      && latest.outputs?.person_asset_id===person.id && marker?.person_asset_id===person.id && marker?.run_id===latest.run_id;
    const ref=person.legacy_reference;
    const source=assets.find(asset=>asset.id===manual?.source_asset_id && asset.task_id===task.id && asset.type==="source" && asset.registry_status==="registered");
    const explicitManual=!rejected && !!manual?.review_id && manual.review_id===recentReview?.id && recentReview?.status==="approved"
      && person.status==="approved" && manual.person_asset_id===person.id && !!manual.person_sha256 && manual.person_sha256===person.sha256
      && !!manual.alpha_sha256 && manual.alpha_sha256===ref?.alpha_sha256 && !!manual.manifest_sha256 && manual.manifest_sha256===ref?.manifest_sha256
      && !!manual.source_sha256 && manual.source_sha256===source?.sha256 && manual.source_asset_id===ref?.source_asset_id && manual.source_sha256===ref?.source_sha256;
    const recentQuality=qualities.filter(row=>row.task_id===task.id && row.asset_id===person.id).at(-1);
    const manuallyApproved=!manualForPerson && !hasMarker && !rejected && (recentReview?.status==="approved"
      || (!recentReview && !personReviewRequired && recentQuality?.status==="PASS"));
    return [{task,personId:person.id,verified:explicitManual || aiReady || manuallyApproved,
      reason:explicitManual?"当前人物已人工采纳（不代表 AI 通过），提交时重新核验":aiReady?"AI 人物已记录通过，提交时重新核验":manuallyApproved?"人物审核已记录通过，提交时重新核验":"尚无当前人物通过记录"}];
  });
}

const itemLabels:Record<string,string>={WAITING_TURN:"等待上一条完成",RUNNING:"正在生产",WAITING_REVIEW:"等待审核",WAITING_MANUAL:"等待处理",FAILED:"失败，需一键修复",PAUSED:"已暂停",COMPLETED:"20 条已完成"};

export function PersonSerialQueue({task, tasks, assets, reviews, qualities, personReviewRequired=true}: {task:Task;tasks:Task[];assets:Asset[];reviews:Review[];qualities:QualityAssessment[];personReviewRequired?:boolean}) {
  const candidates=serialPersonCandidates(tasks,assets,reviews,qualities,personReviewRequired);
  const [first,setFirst]=useState("");
  const [second,setSecond]=useState("");
  const [working,setWorking]=useState(false);
  const [message,setMessage]=useState("");
  const [submissionState,setSubmissionState]=useState<"none" | "unknown" | "accepted">("none");
  const [cancelState,setCancelState]=useState<"none" | "unknown" | "accepted">("none");
  const [storedRequestId,setStoredRequestId]=useState("");
  const guard=useRef(false);
  const cancelGuard=useRef(false);
  const key=`factory-person-serial-unknown:${first}:${second}`;
  const scope=first || task.id;
  const queue=useQuery({queryKey:["person-serial-queue",scope],queryFn:()=>request<SerialQueue>(`/api/production/person-serial-queue?task_id=${encodeURIComponent(scope)}`,{signal:AbortSignal.timeout(30000)}),retry:false,refetchInterval:15000,refetchIntervalInBackground:false});
  useEffect(()=>{
    if(!first || !second) {setSubmissionState("none");setStoredRequestId("");return;}
    try {const [saved,id]=String(window.sessionStorage.getItem(key) || "").split(":");setSubmissionState(saved==="unknown" ? "unknown" : saved==="accepted" ? "accepted" : "none");setStoredRequestId(id || "");} catch {setSubmissionState("none");setStoredRequestId("");}
  },[first,second,key]);
  const queueData=queue.data;
  useEffect(()=>{
    const data=queueData;
    if(submissionState!=="unknown" || !storedRequestId || !data?.queue_id || data.request_id!==storedRequestId
      || data.task_ids?.length!==2 || data.task_ids[0]!==first || data.task_ids[1]!==second) return;
    try {
      // Only the exact persisted request and ordered task pair can clear uncertainty.
      if(window.sessionStorage.getItem(key)!==`unknown:${storedRequestId}`) return;
      window.sessionStorage.setItem(key,`accepted:${storedRequestId}`);
      setSubmissionState("accepted");
      setMessage("已核对原请求，串行队列已登记；不会重复提交。");
    } catch { /* Retain unknown if the identity lock cannot be persisted. */ }
  },[queueData,submissionState,storedRequestId,first,second,key]);
  useEffect(()=>{
    const data=queueData;
    if(!data?.queue_id) {setCancelState("none");return;}
    const cancelKey=`factory-person-serial-cancel:${data.queue_id}`;
    try {
      if(data.status==="CANCELLED") {
        window.sessionStorage.removeItem(cancelKey);
        setCancelState("none");
        if(submissionState==="accepted" && !!storedRequestId && data.request_id===storedRequestId && data.task_ids?.[0]===first && data.task_ids?.[1]===second) {
          window.sessionStorage.removeItem(key);setSubmissionState("none");setStoredRequestId("");
        }
      } else {
        const saved=window.sessionStorage.getItem(cancelKey);
        setCancelState(saved==="unknown" ? "unknown" : saved==="accepted" ? "accepted" : "none");
      }
    } catch { /* No persisted state is changed when storage is unavailable. */ }
  },[queueData,first,second,key,submissionState,storedRequestId]);
  const firstOk=candidates.some(row=>row.task.id===first && row.verified);
  const secondOk=candidates.some(row=>row.task.id===second && row.verified);
  const active=queue.data?.status==="ACTIVE";
  const alreadyCompleted=queue.data?.status==="COMPLETED" && queue.data.task_ids?.[0]===first && queue.data.task_ids?.[1]===second;
  const disabled=working || submissionState!=="none" || queue.isError || !queue.data || active || !!alreadyCompleted || !firstOk || !secondOk || first===second;
  async function start(reconcile=false) {
    if(guard.current || (reconcile ? working || submissionState!=="unknown" || !storedRequestId : disabled))return;
    try {if(!reconcile && window.sessionStorage.getItem(key)){setMessage("此组合已提交或结果未确认，请先核对队列状态。");return;}} catch {setMessage("无法保存请求标识，未提交队列。请检查浏览器存储设置。");return;}
    guard.current=true;setWorking(true);setMessage("");let sent=false;
    try {
      // Never treat READY files or the client-side hint as acceptance.
      const current=await queue.refetch();
      if(current.isError || !current.data || (!reconcile && current.data.status==="ACTIVE")) {setMessage(current.data?.message || "无法核实现有队列，请稍后重新查询。");return;}
      const requestId=reconcile ? storedRequestId : window.crypto.randomUUID();
      if(!reconcile) {try {window.sessionStorage.setItem(key,`unknown:${requestId}`);} catch {setMessage("无法保存请求标识，未提交队列。请检查浏览器存储设置。");return;}setStoredRequestId(requestId);}
      sent=true;
      const response=await request<SerialResponse>("/api/production/person-serial-queue",{
        method:"POST",body:JSON.stringify({task_ids:[first,second],request_id:requestId}),signal:AbortSignal.timeout(180000),
      });
      if(response.accepted){setSubmissionState("accepted");try {window.sessionStorage.setItem(key,`accepted:${requestId}`);} catch {/* In-memory lock remains. */}}
      setMessage(response.message || (response.accepted?"已登记串行队列。":"未启动串行队列。"));
      await queue.refetch();
    } catch(error) {
      const knownRejection=error instanceof ApiRequestError && error.status>=400 && error.status<500;
      if(sent && (!knownRejection || reconcile)){setSubmissionState("unknown");} else if(sent) {try {window.sessionStorage.removeItem(key);} catch {/* Keep the conservative lock. */}setSubmissionState("none");setStoredRequestId("");}
      setMessage(knownRejection ? error.message : sent ? "提交结果未确认。请先核对队列状态，系统不会自动再次提交。" : "无法核验队列状态，未提交新请求。");
      await queue.refetch();
    } finally {setWorking(false);guard.current=false;}
  }
  async function cancel(reconcile=false) {
    const expectedQueue=queue.data?.queue_id;
    if(working || cancelGuard.current || (!reconcile && cancelState!=="none") || !expectedQueue || queue.data?.status!=="ACTIVE") return;
    const cancelKey=`factory-person-serial-cancel:${expectedQueue}`;
    try {if(!reconcile && window.sessionStorage.getItem(cancelKey)){setMessage("上次取消结果未确认，请先查询队列状态。");return;}} catch { /* The in-memory guard remains. */ }
    cancelGuard.current=true;setWorking(true);setMessage("");
    try {
      const fresh=await queue.refetch();
      if(fresh.isError || fresh.data?.status!=="ACTIVE" || fresh.data.queue_id!==expectedQueue) {
        setMessage(fresh.data?.message || "队列状态已变化，请重新查询。");return;
      }
      const result=await request<SerialResponse>(`/api/production/person-serial-queue/${encodeURIComponent(expectedQueue)}/cancel`,{
        method:"POST",signal:AbortSignal.timeout(30000),
      });
      if(result.accepted && result.status==="CANCELLED") {
        setCancelState("accepted");try {window.sessionStorage.setItem(cancelKey,"accepted");} catch { /* In-memory lock remains. */ }
      }
      setMessage(result.message || (result.accepted ? "串行队列已取消。" : "未取消串行队列。"));
      await queue.refetch();
    } catch(error) {
      const knownRejection=error instanceof ApiRequestError && error.status>=400 && error.status<500;
      if(!knownRejection) {setCancelState("unknown");try {window.sessionStorage.setItem(cancelKey,"unknown");} catch { /* In-memory lock remains. */ }}
      setMessage(knownRejection ? error.message : "取消结果未确认。请先查询队列状态，系统不会自动再次提交。");
      await queue.refetch();
    } finally {setWorking(false);cancelGuard.current=false;}
  }
  const option=(row:Candidate)=><option key={row.task.id} value={row.task.id} disabled={!row.verified}>{row.task.keyword} · {row.task.id} · {row.reason}</option>;
  return <Panel title="双人像串行生产" description="第一条完成 20 个背景及合成后，自动开始第二条；首条成片仍需人工审核。">
    <p className="text-xs text-muted-foreground">仅登记两个不同的已通过人像；文件 READY 不代表人物审核通过。后台会重新核验身份、原片水印和准入条件；原片水印未确认时不能自动生产。</p>
    <div className="mt-4 grid gap-3 md:grid-cols-2">
      <label className="grid gap-1 text-xs">第一条人像<select aria-label="第一条人像" className="min-h-10 w-full rounded-md border bg-background px-2" value={first} onChange={event=>setFirst(event.target.value)} disabled={working || active}><option value="">请选择第一条</option>{candidates.map(option)}</select></label>
      <label className="grid gap-1 text-xs">第二条人像<select aria-label="第二条人像" className="min-h-10 w-full rounded-md border bg-background px-2" value={second} onChange={event=>setSecond(event.target.value)} disabled={working || active}><option value="">请选择第二条</option>{candidates.map(option)}</select></label>
    </div>
    {!candidates.some(row=>row.verified) && <p className="mt-2 text-xs text-muted-foreground">当前没有记录为通过的人像，请先在任务详情核对。</p>}
    <div className="mt-4 flex flex-wrap gap-2"><Button onClick={()=>start()} disabled={disabled}>{working?"正在核验人物素材并登记…":"开始串行生产"}</Button>
      <Button variant="outline" onClick={()=>void queue.refetch()} disabled={working || queue.isFetching}>查询队列状态</Button>
      {submissionState==="unknown" && storedRequestId && <Button variant="outline" onClick={()=>start(true)} disabled={working || queue.isError}>核对并重试创建</Button>}
      {active && <Button variant="outline" onClick={()=>cancel()} disabled={working || cancelState!=="none" || !queue.data?.queue_id}>取消串行队列</Button>}
      {active && cancelState!=="none" && <Button variant="outline" onClick={()=>cancel(true)} disabled={working || !queue.data?.queue_id}>核对并重试取消</Button>}</div>
    {queue.isError && <p role="alert" className="mt-2 text-xs text-destructive">无法读取队列，未启动新任务。</p>}
    {cancelState==="unknown" && <p role="alert" className="mt-2 text-xs text-destructive">取消结果未确认，请查询队列状态；不会自动再次提交。</p>}
    {cancelState==="accepted" && active && <p role="status" className="mt-2 text-xs">取消已提交，正在等待队列状态确认。</p>}
    {submissionState==="unknown" && <p role="alert" className="mt-2 text-xs text-destructive">上次提交结果未确认，请先核对后台队列，不能自动重发。</p>}
    {submissionState==="accepted" && !active && <p role="status" className="mt-2 text-xs">已提交，请查看队列状态；不会重复提交。</p>}
    {message && <p role="status" className="mt-2 text-xs">{message}</p>}
    {queue.data && queue.data.status!=="NONE" && <div className="mt-4 rounded-md border p-3 text-xs" aria-label="串行队列状态">
      <p>{queue.data.status==="CANCELLED" ? "串行队列已取消，已生成的素材和任务保留。" : queue.data.message}</p><ol className="mt-2 grid gap-1">{queue.data.items?.map((item,index)=><li key={`${item.task_id}-${index}`}>{index+1}. {item.task_id} · {queue.data?.status==="CANCELLED" ? (item.status==="COMPLETED" ? "已完成，素材保留" : "队列已取消（素材保留）") : itemLabels[item.status] || item.status}{item.message?` · ${item.message}`:""}</li>)}</ol>
    </div>}
  </Panel>;
}
