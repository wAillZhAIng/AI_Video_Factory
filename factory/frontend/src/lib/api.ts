"use client";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { usePathname } from "next/navigation";
import { useNotice } from "@/components/providers";
import { taskSchema, type ActionResponse, type Asset, type FactoryState, type Readiness, type ProcessingRun, type ProductionQueue, type Review, type Task } from "./types";
export const API_URL = (process.env.NEXT_PUBLIC_API_URL || "/factory-api").replace(/\/$/, "");
export function productionSocketUrl(apiBase: string, path: string, pageUrl: string) {
  const url = new URL(apiBase.replace(/\/$/, "") + path, pageUrl);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url.href;
}
export function hasAiEntrySourceAdmission(task:Task|undefined,source:Asset|undefined):boolean {
  if(!task || !source || source.type!=="source" || source.registry_status!=="registered"
    || source.task_id!==task.id || source.legacy_reference?.execution_scope==="TECHNICAL_VALIDATION"
    || !source.sha256 || !/^[a-f0-9]{64}$/i.test(source.sha256)
    || task.collector_result?.watermark_detected===true)return false;
  const records=task.context.ai_source_admissions;
  if(!Array.isArray(records))return false;
  return records.some((value:unknown)=>{
    if(!value || typeof value!=="object")return false;
    const record=value as Record<string,unknown>;
    return record.status==="APPROVED" && record.kind==="USER_AI_ENTRY"
      && record.basis==="ai_entry_operator_consent" && record.policy==="ai-entry-source-admission-v1"
      && record.operator_assertion===true && record.ai_visual_pass===false && record.full_playback_observed===false
      && record.task_id===task.id && record.source_asset_id===source.id && record.source_sha256===source.sha256
      && typeof record.ai_run_id==="string" && !!record.ai_run_id && ["local","cloud"].includes(String(record.provider));
  });
}
export class ApiRequestError extends Error {
  constructor(public status:number,public detail:unknown) {
    const data=detail&&typeof detail==="object"?detail as {message?:string;code?:string;checks?:Readiness["checks"]}:null;
    const validation=Array.isArray(detail)?detail.map(item=>{const row=item as {loc?:(string|number)[];msg?:string};return [row.loc?.filter(part=>part!=="body").join("."),row.msg].filter(Boolean).join("：");}).join("；"):"";
    const failures=(data?.checks || []).filter(check=>check.required!==false&&check.status!=="READY"&&check.ok!==true);
    const reason=failures.map(check=>`${check.name}：${check.message || check.error || check.error_code || check.status}`).join("；");
    super([typeof detail==="string"?detail:validation || [data?.code,data?.message].filter(Boolean).join("：") || `请求失败 (${status})`,reason].filter(Boolean).join(" · "));
    this.name="ApiRequestError";
  }
}
async function requestJson<T>(url:string,options?:RequestInit,timeoutMs?:number|null):Promise<T> {
  let signal=options?.signal;
  if(timeoutMs===undefined)signal ||= AbortSignal.timeout(10000);
  else if(timeoutMs!==null)signal=AbortSignal.any([AbortSignal.timeout(timeoutMs),...(signal?[signal]:[])]);
  const response=await fetch(url,{...options,headers:{...(options?.body instanceof FormData?{}:{"Content-Type":"application/json"}),...options?.headers},signal});
  if(!response.ok){const body=await response.json().catch(()=>({detail:"请求失败"}));throw new ApiRequestError(response.status,body.detail);}
  return response.json() as Promise<T>;
}
export function request<T>(path:string,options?:RequestInit,timeoutMs?:number):Promise<T> {
  return requestJson<T>(API_URL+path,options,timeoutMs);
}
export const REVIEW_QUEUE_BACKEND_NOT_LOADED = "运行中的后端尚未加载审核排队接口。请待后端更新后重新读取排队状态。";
export function reviewProductionQueuePath(taskId:string) {
  return `/api/review-production-queue/tasks/${encodeURIComponent(taskId)}`;
}
export async function readReviewProductionQueue<T extends {task_id:string}>(taskId:string,signal?:AbortSignal):Promise<T|null> {
  try {
    const receipt=await request<T>(reviewProductionQueuePath(taskId),{signal},30000);
    if(receipt?.task_id!==taskId)throw new Error("排队回执与当前任务不一致");
    return receipt;
  } catch(error) {
    if(error instanceof ApiRequestError && error.status===404) {
      const {detail}=error;
      const code=detail && typeof detail==="object" && "code" in detail ? detail.code : detail;
      if(code==="REVIEW_QUEUE_ENTRY_NOT_FOUND")return null;
      if(detail==="Not Found")throw new Error(REVIEW_QUEUE_BACKEND_NOT_LOADED);
    }
    throw error;
  }
}
export type PersonVersionContext = {task:Task;assets:Asset[];reviews:Review[];runs:ProcessingRun[];queue:ProductionQueue;blocked_reason?:string};
export type PersonVersionDecision = {task_id:string;asset_id:string;review_id:string;status:"approved"|"rejected";current_person_asset_id:string|null;route:string;person_serial_queue_id?:string};
export type PersonVersionDecisionInput = {action:"approve"|"reject";expected_current_person_asset_id:string|null;review_id?:string;note?:string;confirmed_person_review?:true;continue_production?:true};
async function personVersionRequest<T>(url:string,options:RequestInit,timeoutMs?:number|null):Promise<T> {
  try {return await requestJson<T>(url,options,timeoutMs);}
  catch(error) {
    if(error instanceof ApiRequestError && error.status===404 && error.detail==="Not Found") {
      throw new ApiRequestError(404,{code:"PERSON_REVIEW_BACKEND_NOT_LOADED",message:"运行中的后端尚未加载人物版本审核接口；未执行此操作。请先由管理员加载当前后端代码，再重新核对；不会改走旧审核或自动生产接口。"});
    }
    throw error;
  }
}
export function readPersonVersionContext(assetId:string,signal?:AbortSignal) {
  const id=encodeURIComponent(assetId);
  const url=API_URL==="/factory-api" ? `/api/person-version-context/${id}` : `${API_URL}/api/assets/${id}/person-version-context`;
  return personVersionRequest<PersonVersionContext>(url,{signal,cache:"no-store"},null);
}
export function decidePersonVersion(assetId:string,input:PersonVersionDecisionInput) {
  return personVersionRequest<PersonVersionDecision>(`${API_URL}/api/assets/${encodeURIComponent(assetId)}/person-version-decision`,{
    method:"POST",body:JSON.stringify(input),signal:AbortSignal.timeout(120000)});
}
export function personReviewReadError(error:unknown) {
  const name=error instanceof Error?error.name:"";
  const reason=name==="TimeoutError"?"读取人物审核上下文超时":name==="AbortError"?"读取人物审核上下文被取消":error instanceof Error?error.message:"读取人物审核上下文失败";
  return `${reason.replace(/[。；]+$/, "")}；未提交审核。可重新核对（只读），不会自动重发决定。`;
}
export type CollectorStartResult = {started:boolean;status?:string;message:string;batch_id?:string;queued_task_ids?:string[];
  start_error?:{error_code?:string;message?:string;checks?:Readiness["checks"]}};
export type CollectorBatchResult = CollectorStartResult & {created:{task_id:string}[];rejected:{index:number;error:string}[]};
export type ProductionRepairPlan = {known_bug_id?:string;known_bug_title?:string;repair_strategy?:string;status:string;can_auto_repair:boolean;action:string;task_id:string;stage?:string;run_id?:string;probe_recheck_of?:string;
  error_code?:string;error_message?:string;message:string;paid_request?:boolean;new_version?:boolean;prompt_id?:string;person_asset_id?:string;composition_asset_id?:string;
  issue_segments?:Record<string,unknown>[];accepted?:boolean;batch_id?:string;pid?:number;termination_signal?:number;
  stdout_log_path?:string;stderr_log_path?:string};
export async function readCollectorStart(taskIds:string[]):Promise<CollectorStartResult> {
  try {
    const [tasks,queue]=await Promise.all([
      request<Task[]>("/api/tasks",{signal:AbortSignal.timeout(30000)}),
      request<ProductionQueue>("/api/production/queue",{signal:AbortSignal.timeout(30000)})]);
    const verified=[...new Set(taskIds)].filter(id=>{
      const task=tasks.find(row=>row.id===id);
      const intent=task?.context.collector_start_intent as {status?:string;stage?:string;batch_id?:string}|undefined;
      const production=task?.context.production as {batch_id?:string;requested_stage?:string}|undefined;
      return task?.execution_mode==="integration" && task.status!=="CREATED" && intent?.status==="QUEUED"
        && intent.stage==="collector" && !!queue.batch_id && intent.batch_id===queue.batch_id
        && production?.batch_id===queue.batch_id && production.requested_stage==="collector"
        && queue.items?.some(item=>item.task_id===id);
    });
    if(taskIds.length && verified.length===new Set(taskIds).size) {
      return {started:true,status:queue.status,batch_id:queue.batch_id,queued_task_ids:verified,
        message:queue.status==="PAUSED"?"已只读核实原任务进入 PAUSED 队列；需点击继续后执行，未重复提交采集请求。":
          `已只读核实原采集队列 ${queue.status}；原任务保留，未重复提交采集请求。`};
    }
  } catch { /* Readback cannot authorize a second submission. */ }
  return {started:false,status:"UNKNOWN",message:"采集提交结果未确认；请核对原任务和队列，不要重复点击开始。系统未重发请求。"};
}
export async function startCreatedCollection(taskIds:string[]):Promise<CollectorStartResult> {
  try {
    return await request<CollectorStartResult>("/api/collector/start-created",{
      method:"POST",body:JSON.stringify({task_ids:taskIds}),signal:AbortSignal.timeout(120000)});
  } catch(error) {
    if(error instanceof ApiRequestError)throw error;
    return readCollectorStart(taskIds);
  }
}
export async function createCollectorBatch(input:{rules:unknown;start_collection:boolean;rows:unknown[]}):Promise<CollectorBatchResult> {
  try {
    return await request<CollectorBatchResult>("/api/collector/create-batch",{
      method:"POST",body:JSON.stringify(input),signal:AbortSignal.timeout(120000)});
  } catch(error) {
    if(error instanceof ApiRequestError)throw error;
    return {created:[],rejected:[],started:false,status:"UNKNOWN",message:"创建请求结果未确认；请查看刷新后的原任务列表，勿重复创建。系统未自动创建第二批，也未根据关键词猜测 Task 身份。"};
  }
}
export type SourceReviewRecovery = {status:string;message?:string;review_id?:string;task_id?:string;asset_id?:string;review_status?:string;scope?:string};
export async function readSourceReviewRecovery(taskId:string,source:Asset):Promise<SourceReviewRecovery> {
  try {
    const detail=await request<{task:Task;assets:Asset[];reviews:Review[]}>(`/api/tasks/${encodeURIComponent(taskId)}`,{signal:AbortSignal.timeout(30000)});
    const asset=detail.assets.find(item=>item.id===source.id && item.task_id===taskId && item.type==="source"
      && item.registry_status==="registered" && !!source.sha256 && item.sha256===source.sha256);
    const records=detail.task.context.source_watermark_reviews as {review_id:string;asset_id:string;status:string;evidence?:{source_asset_id?:string;source_sha256?:string}}[]|undefined;
    const review=detail.reviews.find(item=>item.task_id===taskId && item.asset_id===source.id && item.status==="pending"
      && item.issues.includes("WATERMARK_UNVERIFIED") && records?.some(record=>record.review_id===item.id && record.asset_id===source.id
        && record.status==="pending" && record.evidence?.source_asset_id===source.id && record.evidence.source_sha256===source.sha256));
    if(detail.task.id===taskId && asset && review) return {status:"WAITING_REVIEW",review_status:"pending",review_id:review.id,
      task_id:taskId,asset_id:source.id,scope:"SOURCE_WATERMARK_ONLY",message:"已只读核实原片待审核记录；未重提核验请求，尚未批准或启动生产。"};
  } catch { /* Preserve unknown submission until the same-source pending review exists. */ }
  return {status:"UNKNOWN",message:"原片审核恢复响应未确认；请只读核对原任务，勿重复提交。未批准原片，也未重发请求。"};
}
export async function restoreSourceReview(taskId:string,source:Asset):Promise<SourceReviewRecovery> {
  try {
    const result=await request<SourceReviewRecovery>(`/api/collector/tasks/${encodeURIComponent(taskId)}/source-review`,{
      method:"POST",body:JSON.stringify({}),signal:AbortSignal.timeout(120000)});
    if(result.task_id===taskId && result.asset_id===source.id && result.review_id && result.scope==="SOURCE_WATERMARK_ONLY"
      && result.status==="WAITING_REVIEW" && result.review_status==="pending") return result;
  } catch(error) {
    if(error instanceof ApiRequestError && error.status<500 && error.status!==408)throw error;
  }
  return readSourceReviewRecovery(taskId,source);
}
export async function submitFactoryAction(input:{action:string;entity_id?:string;task_id?:string;payload?:unknown}):Promise<ActionResponse> {
  try {
    return await request<ActionResponse>("/api/actions",{method:"POST",body:JSON.stringify(input),
      ...(input.action==="production.resume" || input.action.startsWith("review.")?{signal:AbortSignal.timeout(120000)}:{})});
  } catch(error) {
    if(input.action!=="production.resume" || error instanceof ApiRequestError)throw error;
    const payload=input.payload && typeof input.payload==="object"?input.payload as {batch_id?:string}:undefined;
    if(payload?.batch_id) {
      try {
        const queue=await request<ProductionQueue>("/api/production/queue",{signal:AbortSignal.timeout(120000)});
        if(queue.batch_id===payload.batch_id && ["QUEUED","RUNNING","COMPLETED","COMPLETED_WITH_ERRORS"].includes(queue.status)) {
          return {accepted:true,status:queue.status,message:`响应未及时返回，已只读核实原队列 ${queue.status}；未重复提交恢复请求。`};
        }
      } catch { /* Keep the submitted request unconfirmed; never retry the POST. */ }
    }
    return {accepted:false,status:"UNKNOWN",message:"恢复请求响应未确认；可能仍在核验。请查看原队列和运行记录，不要重复点击恢复；系统未重发请求。"};
  }
}
export function useFactory(scopeOverride?: "production" | "history" | "technical") {
  const client=useQueryClient();const notify=useNotice();
  const pathname=usePathname();
  const scope=scopeOverride || (pathname==="/publish" || pathname.startsWith("/publish/") ? "raw" : "production");
  const query=useQuery({queryKey:["factory",scope],queryFn:async({signal})=>{const data=await request<FactoryState>("/api/state?scope="+scope,{signal},120000);return {...data,tasks:data.tasks.map(task=>taskSchema.parse(task))};},retry:false,refetchInterval:30000});
  const mutation=useMutation({mutationFn:(input:{action:string;entity_id?:string;task_id?:string;payload?:unknown})=>submitFactoryAction(input),onSuccess:async(result)=>{notify(result.message || "操作已提交");await client.invalidateQueries({queryKey:["factory"]});await client.invalidateQueries({queryKey:["production-queue"]});},onError:(error)=>notify(error.message)});
  async function act(action:string,entity_id?:string,payload:unknown={}) {
    if(query.isError || query.isPending || !query.data){notify("生产状态尚未确认，请刷新成功后再执行操作；未提交请求。");return null;}
    const linkedTaskId = query.data?.tasks.find(task=>task.id===entity_id)?.id
      || query.data?.assets.find(asset=>asset.id===entity_id)?.task_id
      || query.data?.reviews.find(review=>review.id===entity_id)?.task_id
      || query.data?.prompts.find(prompt=>prompt.id===entity_id)?.task_id
      || query.data?.collector.find(row=>row.id===entity_id)?.last_task_id
      || query.data?.publishing.find(item=>item.id===entity_id)?.task_id;
    const realTask=query.data?.tasks.find(task=>task.id===linkedTaskId&&task.execution_mode==="integration");
    if(realTask&&!action.startsWith("production.")&&!action.startsWith("review.")&&!["start_collection","retry_collection","resume_collection","cancel_collection"].includes(action)){
      notify("请使用生产流程操作此真实任务；未连接的 Mock 操作不能更新真实结果。");
      return null;
    }
    try{return await mutation.mutateAsync({action,entity_id,payload});}catch{return null;}
  }
  return {...query,act,working:!!(mutation.isPending || query.isError || query.isPending),refresh:()=>query.refetch()};
}
export function useCollectorRules() {
  return useQuery({queryKey:["collector-rules"],queryFn:({signal})=>request<Record<string,unknown>>("/api/integrations/collector/rules",{signal},10000),retry:false});
}
export function useAppMode() {
  return useQuery({queryKey:["health"],queryFn:({signal})=>request<{app_mode:string;publishing_backend?:string;publishing_production_readiness?:string}>("/api/health",{signal},10000),retry:false,refetchInterval:10000});
}
export function useProductionReadiness(stage?:string,taskId?:string) {
  const client=useQueryClient();const notify=useNotice();
  const params=new URLSearchParams();if(stage)params.set("stage",stage);if(taskId)params.set("task_id",taskId);
  const path="/api/production/readiness?"+params.toString();const key=["production-readiness",stage || "all",taskId || ""];
  const query=useQuery({queryKey:key,queryFn:({signal})=>request<Readiness>(path,{signal},30000),retry:false,refetchInterval:30000});
  const mutation=useMutation({mutationFn:()=>request<Readiness>(path+"&refresh=true",{signal:AbortSignal.timeout(30000)}),onSuccess:data=>client.setQueryData(key,data),onError:error=>notify(error.message)});
  return {...query,isFetching:query.isFetching || mutation.isPending,check:()=>mutation.mutate()};
}
export function useProductionQueue() {return useQuery({queryKey:["production-queue"],queryFn:({signal})=>request<ProductionQueue>("/api/production/queue",{signal},10000),retry:false,refetchInterval:30000});}
export function useProductionRepairPlan(taskId:string, enabled:boolean|((plan:ProductionRepairPlan|undefined)=>boolean)=true, skipInterruptedBackground=false) {
  const allowed=(plan:ProductionRepairPlan|undefined)=>typeof enabled==="function"?enabled(plan):enabled;
  return useQuery({queryKey:["production-repair-plan",taskId,skipInterruptedBackground],queryFn:({signal})=>request<ProductionRepairPlan>(`/api/production/repair-plan?task_id=${encodeURIComponent(taskId)}${skipInterruptedBackground?"&skip_interrupted_background=true":""}`,{signal},120000),
    enabled:query=>allowed(query.state.data), retry:false,
    refetchInterval:query=>allowed(query.state.data)?query.state.data?.status==="RUNNING"?5000:30000:false});
}
export async function collectionDryRun(taskId:string) {
  return request<Record<string,unknown>>("/api/integrations/collector/dry-run?task_id="+encodeURIComponent(taskId));
}
export function useProductionEvents(taskId?:string){
  const client=useQueryClient();
  useEffect(() => {
    const url = productionSocketUrl(API_URL, taskId ? "/ws/tasks/" + encodeURIComponent(taskId) : "/ws/production", window.location.href);
    let socket: WebSocket | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    let disposed = false;
    let delay = 500;
    let refreshPending = false;
    function scheduleRefresh() {
      refreshPending = true;
      if (disposed || document.visibilityState !== "visible" || refreshTimer !== undefined) return;
      refreshTimer = setTimeout(() => {
        refreshTimer = undefined;
        if (disposed || document.visibilityState !== "visible") return;
        refreshPending = false;
        // A production event must not restart an already-running state read.
        void client.invalidateQueries({ queryKey: ["factory"] }, { cancelRefetch: false });
        void client.invalidateQueries({ queryKey: ["production-queue"] }, { cancelRefetch: false });
      }, 2000);
    }
    function onVisibilityChange() {
      if (refreshPending && document.visibilityState === "visible") scheduleRefresh();
    }
    document.addEventListener("visibilitychange", onVisibilityChange);
    function connect() {
      if (disposed) return;
      const active = new WebSocket(url);
      socket = active;
      active.onopen = () => { if (disposed) active.close(); else delay = 500; };
      active.onmessage = message => {
        if (disposed) return;
        try { if (JSON.parse(message.data).type === "heartbeat") return; } catch { return; }
        scheduleRefresh();
      };
      active.onclose = () => {
        if (disposed) return;
        timer = setTimeout(connect, delay);
        delay = Math.min(delay * 2, 5000);
      };
    }
    timer = setTimeout(connect, 0);
    return () => {
      disposed = true;
      clearTimeout(timer);
      clearTimeout(refreshTimer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
      if (socket?.readyState === WebSocket.OPEN) socket.close();
    };
  }, [client, taskId]);
}
export function downloadJson(name:string,data:unknown) {const a=document.createElement("a");a.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:"application/json"}));a.download=name;a.click();URL.revokeObjectURL(a.href);}
