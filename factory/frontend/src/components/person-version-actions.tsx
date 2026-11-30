"use client";

import Link from "next/link";
import { useLayoutEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { AssetPreview } from "@/components/production-ui";
import { ApiRequestError, decidePersonVersion, personReviewReadError, readPersonVersionContext, type PersonVersionContext, type PersonVersionDecision, type PersonVersionDecisionInput } from "@/lib/api";
import type { Asset, ProductionQueue, Review, Task } from "@/lib/types";

export type PersonVersionActionsProps = {
  asset: Asset;
  task?: Task;
  review?: Review;
  assets?: Asset[];
  disabled?: boolean;
  continueProduction?: boolean;
  onChanged?: () => void | Promise<unknown>;
  onAdopted?: (asset: Asset) => void | Promise<void>;
  className?: string;
};

type TaskDetail = PersonVersionContext;
type Decision = PersonVersionDecision;
type Confirmation = { assetId: string; taskId: string; pointer: string | null; fingerprint: string; reviewId?: string; reviewStatus?: string; continueProduction: boolean };

function production(task?: Task): Record<string, unknown> {
  const value = task?.context?.production;
  return value && typeof value === "object" ? value as Record<string, unknown> : {};
}
function pointer(task: Task): string | null | undefined {
  const value = production(task).current_person_asset_id;
  return value == null ? null : typeof value === "string" && value ? value : undefined;
}
function fingerprint(asset: Asset) {
  return JSON.stringify([asset.id, asset.task_id, asset.status, asset.sha256, asset.version, asset.registry_status, asset.legacy_reference]);
}
function boundReview(detail: TaskDetail, assetId: string, supplied?: Review) {
  if (supplied) return detail.reviews.find(row => row.id === supplied.id && row.task_id === detail.task.id && row.asset_id === assetId);
  const records = production(detail.task).manual_person_reviews as Record<string, { review_id?: string }> | undefined;
  const legacy = production(detail.task).manual_person_review as { person_asset_id?: string; review_id?: string } | undefined;
  const id = records?.[assetId]?.review_id || (legacy?.person_asset_id === assetId ? legacy.review_id : undefined);
  const rows = detail.reviews.filter(row => row.task_id === detail.task.id && row.asset_id === assetId);
  return id ? rows.find(row => row.id === id) : rows.at(-1);
}
function sourceFor(asset: Asset, assets: Asset[]) {
  const ref = asset.legacy_reference;
  const matches = assets.filter(row => row.type === "source" && row.task_id === asset.task_id && row.registry_status === "registered" && row.legacy_reference?.execution_scope !== "TECHNICAL_VALIDATION" && !["rejected", "failed", "media_deleted"].includes(row.status.toLowerCase()) && row.sha256 && row.sha256 === ref?.source_sha256);
  // An explicit but missing/tampered ID must never fall back to another source's hash.
  return ref && "source_asset_id" in ref ? matches.find(row => row.id === ref.source_asset_id) : matches.length === 1 ? matches[0] : undefined;
}
function unavailable(asset: Asset, detail: TaskDetail | undefined, queue: ProductionQueue | undefined, review?: Review) {
  if (!detail || !queue || !Array.isArray(detail.runs) || !Array.isArray(detail.assets) || !Array.isArray(detail.reviews)) return "正在核对所属任务、执行记录和生产队列；核对完成前不能提交。";
  const task = detail.task;
  if (!task || task.id !== asset.task_id || task.execution_mode !== "integration") return "人物所属真实任务身份未确认，不能提交。";
  if (pointer(task) === undefined) return "当前人物指针格式未知，请先核对任务。";
  const selected = detail.assets.find(row => row.id === asset.id && row.task_id === task.id && row.type === "person");
  if (!selected || fingerprint(selected) !== fingerprint(asset)) return "所选人物记录已变化，请刷新素材后重新核对。";
  if (detail.blocked_reason) return detail.blocked_reason;
  if (asset.registry_status !== "registered" || asset.legacy_reference?.execution_scope === "TECHNICAL_VALIDATION" || asset.legacy_reference?.superseded_by_person_asset_id || !["ready", "approved", "rejected"].includes(asset.status.toLowerCase())) return "此人物不是可保留的已登记真实版本。";
  const state = task.status.toUpperCase();
  if (["RUNNING", "QUEUED", "COLLECTING", "VERIFYING", "PAUSED", "CANCELLED", "SKIPPED", "REJECTED", "QUARANTINED"].includes(state) || ["pause", "cancel"].includes(String(production(task).requested_action))) return `任务当前为 ${state} 或存在暂停/取消请求，不能改用人物版本。`;
  if (detail.runs.some(run => run.task_id === task.id && ["queued", "running", "verifying"].includes(run.status.toLowerCase()))) return "所属任务仍有执行中的运行，请等待结束。";
  const inQueue = queue.task_ids?.includes(task.id) || queue.items?.some(item => item.task_id === task.id) || queue.active_task_id === task.id;
  if (inQueue && ["RUNNING", "QUEUED", "PAUSED", "ACTIVE", "VERIFYING"].includes(queue.status.toUpperCase())) return "所属任务仍在运行或暂停的生产队列中，请先结束或取消队列。";
  const serial = task.context?.person_serial_queues;
  if (Array.isArray(serial) && serial.some(group => group?.status === "ACTIVE" && group.items?.slice(group.cursor || 0).some((item: { task_id?: string }) => item.task_id === task.id))) return "所属任务仍在人物串行队列中。";
  const wait = production(task).waiting as { reason?: string } | undefined;
  const checks = production(task).ai_composition_checks;
  if (["UNKNOWN_EXTERNAL_REQUEST", "UNKNOWN_EXTERNAL_RESULT"].includes(wait?.reason || "") || detail.runs.some(run => run.task_id === task.id && ["UNKNOWN_EXTERNAL_REQUEST", "UNKNOWN_EXTERNAL_RESULT"].includes(run.error_code || "")) || Array.isArray(checks) && checks.some(check => ["STARTED", "UNKNOWN"].includes(check?.status))) return "外部请求结果尚未确认；请先核对原请求，不会自动重试。";
  if (!sourceFor(asset, detail.assets)) return "无法确认此人物版本唯一绑定的原片身份。";
  if (review && (review.task_id !== task.id || review.asset_id !== asset.id || !boundReview(detail, asset.id, review))) return "传入审核记录不属于此精确人物版本，不能提交。";
  return "";
}

export function PersonVersionActions({ asset, task, review, assets = [], disabled = false, continueProduction = false, onChanged, onAdopted, className }: PersonVersionActionsProps) {
  const client = useQueryClient();
  const [open, setOpen] = useState(false);
  const [checking, setChecking] = useState(false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [warning, setWarning] = useState("");
  const [confirmation, setConfirmation] = useState<Confirmation>();
  const [result, setResult] = useState<Decision>();
  const [uncertain, setUncertain] = useState(false);
  const lock = useRef(false);
  const writing = useRef(false);
  const unknown = useRef(false);
  const confirmed = useRef<Confirmation | undefined>(undefined);
  const session = useRef(0);
  const contextKey = ["person-version-context", asset.id];
  const detail = useQuery({ queryKey: contextKey, enabled: open && asset.type === "person", queryFn: ({ signal }) => readPersonVersionContext(asset.id, signal), retry: false, staleTime: 5000, refetchInterval: false, refetchOnWindowFocus: false });
  const live = useRef({ asset, review, disabled, continueProduction });
  useLayoutEffect(() => { live.current = { asset, review, disabled, continueProduction }; }, [asset, review, disabled, continueProduction]);
  const owner = detail.data?.task?.id === asset.task_id ? detail.data.task : task?.id === asset.task_id ? task : undefined;
  const selectedReview = detail.data ? boundReview(detail.data, asset.id, review) : review;
  const source = sourceFor(asset, detail.data?.assets || assets);
  const current = owner ? pointer(owner) : undefined;
  const blocked = disabled ? "当前入口暂不可提交。" : detail.isError ? personReviewReadError(detail.error) : unavailable(asset, detail.data, detail.data?.queue, review);
  const stale = confirmation && (confirmation.assetId !== asset.id || confirmation.pointer !== current || confirmation.fingerprint !== fingerprint(asset) || confirmation.reviewId !== selectedReview?.id || confirmation.reviewStatus !== selectedReview?.status || confirmation.continueProduction !== continueProduction);

  async function prepare() {
    if (lock.current || unknown.current) return;
    const token = ++session.current;
    const selected = live.current.asset;
    confirmed.current = undefined;
    setConfirmation(undefined);
    setResult(undefined);
    setError("");
    setWarning("");
    setChecking(true);
    try {
      const fresh = await detail.refetch({ cancelRefetch: false });
      if (token !== session.current || live.current.asset.id !== selected.id || live.current.asset.task_id !== selected.task_id) return;
      if (fresh.isError) throw new Error(personReviewReadError(fresh.error));
      const reason = unavailable(selected, fresh.data, fresh.data?.queue, live.current.review);
      if (reason || live.current.disabled) throw new Error(reason || "当前入口暂不可提交。");
      const row = boundReview(fresh.data!, selected.id, live.current.review);
      const value: Confirmation = { assetId: selected.id, taskId: selected.task_id, pointer: pointer(fresh.data!.task)!, fingerprint: fingerprint(selected), reviewId: row?.id, reviewStatus: row?.status, continueProduction: live.current.continueProduction };
      confirmed.current = value;
      setConfirmation(value);
    } catch (cause) {
      if (token === session.current) setError(cause instanceof Error ? cause.message : "无法核对人物版本。");
    } finally {
      if (token === session.current) setChecking(false);
    }
  }

  function close() {
    if (writing.current) return;
    session.current++;
    confirmed.current = undefined;
    setConfirmation(undefined);
    setChecking(false);
    setOpen(false);
    void client.cancelQueries({ queryKey: contextKey, exact: true });
  }

  async function decide(action: "approve" | "reject") {
    // Ref ownership also rejects a handler captured before a newer confirmation.
    const selected = live.current.asset;
    if (lock.current || unknown.current || !confirmation || confirmed.current !== confirmation || disabled || live.current.disabled || blocked || stale || checking || result) return;
    if (selected.id !== confirmation.assetId || selected.task_id !== confirmation.taskId || fingerprint(selected) !== confirmation.fingerprint || live.current.continueProduction !== confirmation.continueProduction) return;
    const status = selectedReview?.status?.toLowerCase();
    if (action === "approve" && (selected.status.toLowerCase() === "rejected" || status === "rejected") || action === "reject" && status === "approved") return;
    lock.current = true;
    const token = session.current;
    setChecking(true);
    setError("");
    setWarning("");
    let submitted = false;
    let saved: Decision | undefined;
    try {
      const fresh = await detail.refetch({ cancelRefetch: false });
      if (token !== session.current) return;
      if (fresh.isError) throw new Error(personReviewReadError(fresh.error));
      const reason = unavailable(selected, fresh.data, fresh.data?.queue, live.current.review);
      if (reason) throw new Error(reason);
      const row = boundReview(fresh.data!, selected.id, live.current.review);
      const continuationChanged = live.current.continueProduction !== confirmation.continueProduction;
      if (confirmed.current !== confirmation || live.current.disabled || live.current.asset.id !== selected.id || fingerprint(live.current.asset) !== confirmation.fingerprint || pointer(fresh.data!.task) !== confirmation.pointer || row?.id !== confirmation.reviewId || row?.status !== confirmation.reviewStatus || continuationChanged) {
        confirmed.current = undefined;
        setConfirmation(undefined);
        throw new Error(continuationChanged ? "接续生产选项已变化。请重新核对后确认。" : "当前人物指针或审核状态已变化；未提交。请重新核对后明确确认。");
      }
      // Consume before awaiting POST: no duplicate click or stale closure may reuse it.
      confirmed.current = undefined;
      submitted = true;
      writing.current = true;
      setChecking(false);
      setBusy(true);
      const willContinue = action === "approve" && confirmation.continueProduction;
      const input: PersonVersionDecisionInput = { action, expected_current_person_asset_id: confirmation.pointer, note: note.trim(), ...(confirmation.reviewId ? { review_id: confirmation.reviewId } : {}) };
      if (action === "approve") input.confirmed_person_review = true;
      if (willContinue) input.continue_production = true;
      const receipt = await decidePersonVersion(selected.id, input);
      const expectedStatus = action === "approve" ? "approved" : "rejected";
      const expectedPointer = action === "approve" ? selected.id : confirmation.pointer;
      const automaticStatusRoutes = [`/compose?task=${selected.task_id}`, `/compose?task=${encodeURIComponent(selected.task_id)}`];
      const queueId = receipt?.person_serial_queue_id;
      const validRoute = willContinue
        ? receipt?.route === `/background?task=${encodeURIComponent(selected.task_id)}` && typeof queueId === "string" && !!queueId.trim()
        : queueId === undefined && automaticStatusRoutes.includes(receipt?.route ?? "");
      if (!receipt || receipt.task_id !== selected.task_id || receipt.asset_id !== selected.id || typeof receipt.review_id !== "string" || !receipt.review_id || confirmation.reviewId && receipt.review_id !== confirmation.reviewId || receipt.status !== expectedStatus || receipt.current_person_asset_id !== expectedPointer || !validRoute) throw new Error("审核回执身份与当前人物版本不一致。");
      saved = receipt;
      setResult(receipt);
    } catch (cause) {
      if (token !== session.current) return;
      const message = cause instanceof Error ? cause.message : "人物审核失败。";
      if (submitted && !(cause instanceof ApiRequestError && cause.status >= 400 && cause.status < 500 && cause.status !== 408)) {
        unknown.current = true;
        setUncertain(true);
        setError(`${message} 提交结果未确认；请只读刷新原任务核对，不会自动或重复提交。`);
      } else {
        confirmed.current = undefined;
        setConfirmation(undefined);
        setError(`${message}${submitted ? " 请重新核对后再确认。" : ""}`);
      }
    } finally {
      if (!submitted) {
        lock.current = false;
        if (token === session.current) setChecking(false);
      }
    }
    // A failed cache refresh or picker callback is not an uncertain submission.
    if (saved) {
      const receipt = saved;
      const queries = ["factory", "assets", "asset-registry", "asset-record", "task-detail", "person-version-context"];
      if (receipt.person_serial_queue_id) queries.push("person-serial-queue", "production-queue");
      const updates = await Promise.allSettled([
        ...queries.map(key => client.invalidateQueries({ queryKey: [key] })),
        Promise.resolve().then(() => onChanged?.()),
      ]);
      if (updates.some(update => update.status === "rejected")) setWarning("审核已保存；部分界面刷新失败，请只读刷新查看，勿重复提交。");
      if (receipt.status === "approved" && onAdopted) {
        try { await onAdopted({ ...selected, status: "approved" }); }
        catch { setWarning("审核与采用已保存；素材选择回调失败，请重新打开素材页或查看自动合成状态，勿重复提交。"); }
      }
    }
    lock.current = false;
    writing.current = false;
    setBusy(false);
  }

  if (asset.type !== "person") return null;
  const cannotApprove = asset.status.toLowerCase() === "rejected" || selectedReview?.status.toLowerCase() === "rejected";
  const cannotReject = selectedReview?.status.toLowerCase() === "approved";
  return <div className={className}>
    <Button size="sm" variant="outline" disabled={disabled || asset.registry_status !== "registered" || asset.legacy_reference?.execution_scope === "TECHNICAL_VALIDATION"} aria-label={`审核并采用人物版本 ${asset.id}`} onClick={() => { setOpen(true); setNote(""); void prepare(); }}>审核 / 采用此版本</Button>
    <Dialog open={open} onOpenChange={value => { if (value) setOpen(true); else close(); }}>
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-4xl">
        <DialogHeader><DialogTitle>审核并采用此精确人物版本</DialogTitle><DialogDescription>{continueProduction
          ? "请实际检查 RGB 与 Alpha。确认通过会采用此版本并登记到背景生产队列。需要付费的步骤须通过独立费用许可检查，首条成片仍须审核。"
          : "请实际检查 RGB 与 Alpha 后再明确确认。打开、预览或选择不会批准；仅保存人物版本结论，不启动生产或付费流程，也不代表 AI 质检或最终成片通过。"}</DialogDescription></DialogHeader>
        <dl className="grid gap-3 break-all text-xs sm:grid-cols-2">
          <div><dt className="text-muted-foreground">本次人物资产 ID / 版本</dt><dd className="mt-1 font-mono">{asset.id} · {asset.version != null ? `v${asset.version}` : "版本号未登记（以资产 ID 为准）"}</dd></div>
          <div><dt className="text-muted-foreground">所属任务</dt><dd className="mt-1 font-mono">{asset.task_id} · {owner?.status || "尚未读取"}</dd></div>
          <div><dt className="text-muted-foreground">当前采用的人物 / 本版本状态</dt><dd className="mt-1 font-mono">{current === undefined ? "尚未确认" : current || "未采用人物"} · {current === asset.id ? "当前版本" : "非当前版本"} · {asset.status} / {selectedReview?.status || "尚无审核记录（确认时创建）"}</dd></div>
          <div><dt className="text-muted-foreground">绑定原片身份</dt><dd className="mt-1 font-mono">{source?.id || String(asset.legacy_reference?.source_asset_id || "未确认唯一原片")}<br/>SHA-256: {source?.sha256 || String(asset.legacy_reference?.source_sha256 || "未登记")}</dd></div>
        </dl>
        <div className="grid gap-4 sm:grid-cols-2"><div><p className="mb-2 text-xs font-medium">此版本 RGB · 黑底预览</p><AssetPreview asset={asset} channel="black" label={`${asset.id} RGB 实际预览`}/></div><div><p className="mb-2 text-xs font-medium">此版本 Alpha</p><AssetPreview asset={asset} channel="alpha" label={`${asset.id} Alpha 实际预览`}/></div></div>
        <label className="grid gap-2 text-xs">审核说明（可选）<Textarea aria-label="人物版本审核说明" maxLength={2000} value={note} disabled={busy || !!result || uncertain} onChange={event => setNote(event.target.value)} placeholder="记录此精确版本的人工检查结论，不替代 AI 或成片审核"/></label>
        {(checking || blocked || stale) && !result && (checking || stale || blocked !== error) && <p role="status" className="text-xs leading-6 text-muted-foreground">{checking ? "正在只读核对所属任务与当前指针…" : stale ? "当前版本或审核状态已变化，请重新核对后明确确认。" : blocked}</p>}
        {error && <p role="alert" className="text-xs leading-6 text-red-600 dark:text-red-400">{error}</p>}
        {warning && <p role="status" className="text-xs leading-6 text-amber-700 dark:text-amber-400">{warning}</p>}
        {result ? <div role="status" className="space-y-3 rounded-lg border p-4 text-xs">
          <p>{result.status === "rejected" ? "此精确人物版本已拒绝。未切换到其他版本，未启动生产。" : result.person_serial_queue_id
            ? "此版本的人工审核和采用已保存，已登记到背景生产队列。请在工作台查看排队、费用许可和执行状态。"
            : "此精确人物版本的人工审核与版本采用已保存。未启动任何生产或付费流程。"}</p>
          <p className="break-all font-mono">{result.asset_id} · {result.review_id} · {result.status}</p>
          {result.status === "approved" && (result.person_serial_queue_id ? <>
            <p className="break-all font-mono">人物串行队列 {result.person_serial_queue_id}</p>
            <Link href={result.route} prefetch={false} className="inline-block underline underline-offset-4">查看背景生产工作台</Link>
          </> : <Link href={`/compose?task=${encodeURIComponent(result.task_id)}`} className="inline-block underline underline-offset-4">查看自动合成状态</Link>)}
        </div> : <div className="flex flex-wrap gap-2">
          <Button variant="outline" disabled={busy || checking} onClick={() => { if (unknown.current) { void detail.refetch({ cancelRefetch: false }).then(fresh => { if (fresh.isError) setError(personReviewReadError(fresh.error)); else setWarning("已只读刷新人物审核上下文；原提交结果仍需核对，此入口不会再次提交。"); }); } else void prepare(); }}>重新核对（只读）</Button>
          <Button variant="outline" disabled={busy || checking || !!blocked || !!stale || !confirmation || cannotReject || uncertain} onClick={() => void decide("reject")}>拒绝此版本</Button>
          <Button disabled={busy || checking || !!blocked || !!stale || !confirmation || cannotApprove || uncertain} onClick={() => void decide("approve")}>{busy ? "正在保存…" : continueProduction ? "确认通过并接续背景生产" : "确认人工审核通过并采用此版本"}</Button>
        </div>}
        <Button variant="ghost" disabled={busy} onClick={close}>关闭</Button>
      </DialogContent>
    </Dialog>
  </div>;
}
