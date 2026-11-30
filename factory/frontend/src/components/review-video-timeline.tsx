"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { ChevronLeft, ChevronRight, Film } from "lucide-react";
import { StatusBadge } from "@/components/factory-ui";
import { API_URL } from "@/lib/api";
import { durationLabel, type Asset, type Review, type Task } from "@/lib/types";

function ReviewThumbnail({ asset, name }: { asset?: Asset; name: string }) {
  const ref = useRef<HTMLDivElement>(null);
  const [nearby, setNearby] = useState(false);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const node = ref.current;
    if (!node) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) { setNearby(true); observer.disconnect(); }
    }, { root: node.closest("[data-review-timeline-track]"), rootMargin: "0px 200px" });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  const available = asset && asset.registry_status !== "missing" && asset.status !== "MEDIA_DELETED" && asset.type !== "source_candidate";
  const thumbnail = asset?.thumbnail && !asset.thumbnail.startsWith("/mock/") ? asset.thumbnail : "";
  const url = asset ? `${API_URL}/api/assets/${encodeURIComponent(asset.id)}/${asset.type === "person" ? "preview?channel=black" : "content"}` : "";
  return <div ref={ref} className="relative aspect-video overflow-hidden rounded-md bg-neutral-950">
    {nearby && available && !failed ? thumbnail || asset.type === "background" ?
      <picture><img src={thumbnail || url} alt={name} loading="lazy" className="h-full w-full object-contain" onError={() => setFailed(true)} /></picture> :
      <video aria-label={`${name}：缩略图`} src={url} muted playsInline preload="metadata" tabIndex={-1} className="pointer-events-none h-full w-full object-contain" onError={() => setFailed(true)} /> :
      <div className="flex h-full items-center justify-center text-neutral-400"><Film size={22} aria-hidden="true" /><span className="sr-only">{failed ? "缩略图不可用" : "视频缩略图"}</span></div>}
    {!!asset?.duration && <span className="absolute bottom-1.5 right-1.5 rounded bg-black/75 px-1.5 py-0.5 text-[10px] tabular-nums text-white">{durationLabel(asset.duration)}</span>}
  </div>;
}

export function ReviewVideoTimeline({ reviews, selectedId, assets, tasks, onSelect, disabled = false }: {
  reviews: Review[]; selectedId: string; assets: Asset[]; tasks: Task[]; onSelect: (id: string) => void; disabled?: boolean;
}) {
  const track = useRef<HTMLDivElement>(null);
  const [scroll, setScroll] = useState({ left: 0, max: 0 });
  const assetMap = useMemo(() => new Map(assets.map(asset => [asset.id, asset])), [assets]);
  const taskMap = useMemo(() => new Map(tasks.map(task => [task.id, task])), [tasks]);
  const selectedIndex = reviews.findIndex(review => review.id === selectedId);
  useEffect(() => {
    const node = track.current;
    if (!node) return;
    const sync = () => setScroll({ left: node.scrollLeft, max: Math.max(0, node.scrollWidth - node.clientWidth) });
    const resize = new ResizeObserver(sync);
    resize.observe(node);
    if (node.firstElementChild) resize.observe(node.firstElementChild);
    node.addEventListener("scroll", sync, { passive: true });
    sync();
    return () => { resize.disconnect(); node.removeEventListener("scroll", sync); };
  }, [reviews.length]);
  useEffect(() => {
    const node = track.current;
    const card = node?.querySelector<HTMLElement>('[aria-pressed="true"]');
    if (!node || !card) return;
    const viewport = node.getBoundingClientRect();
    const box = card.getBoundingClientRect();
    if (box.left < viewport.left || box.right > viewport.right) node.scrollLeft += box.left - viewport.left - (node.clientWidth - box.width) / 2;
  }, [selectedId, reviews.length]);
  function move(index: number, focus = false) {
    const next = reviews[Math.max(0, Math.min(reviews.length - 1, index))];
    if (!next || disabled) return;
    onSelect(next.id);
    if (focus) track.current?.querySelectorAll<HTMLButtonElement>("[data-review-card]")[reviews.indexOf(next)]?.focus({ preventScroll: true });
  }
  return <section aria-label="视频选择时间轴" className="min-w-0 max-w-full rounded-xl border bg-card p-4 sm:p-5">
    <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
      <div><h2 className="text-sm font-semibold">视频选择</h2><p className="mt-1 text-[11px] text-muted-foreground">{selectedIndex + 1} / {reviews.length} 条审核记录 · 左右键切换，拖动下方滚动条浏览</p></div>
      <div className="flex gap-1">
        <button type="button" aria-label="上一条视频" disabled={disabled || selectedIndex <= 0} onClick={() => move(selectedIndex - 1)} className="rounded-md border p-2 disabled:opacity-30"><ChevronLeft size={15} /></button>
        <button type="button" aria-label="下一条视频" disabled={disabled || selectedIndex >= reviews.length - 1} onClick={() => move(selectedIndex + 1)} className="rounded-md border p-2 disabled:opacity-30"><ChevronRight size={15} /></button>
      </div>
    </div>
    <div ref={track} data-review-timeline-track className="review-video-track min-w-0 max-w-full overflow-x-auto overscroll-x-contain pb-3" role="group" aria-label="审核视频缩略图">
      <div className="flex w-max gap-3 p-1">{reviews.map((review, index) => {
        const asset = assetMap.get(review.asset_id);
        const name = asset?.name || taskMap.get(review.task_id)?.keyword || review.task_id;
        const active = review.id === selectedId;
        return <button key={review.id} type="button" data-review-card data-review-id={review.id} data-asset-id={review.asset_id} title={`${name}\n${review.id}`} aria-label={`选择视频 ${index + 1}：${name}`} aria-pressed={active} disabled={disabled}
          tabIndex={active ? 0 : -1} onClick={() => onSelect(review.id)} onKeyDown={event => {
            const destination = event.key === "ArrowRight" ? index + 1 : event.key === "ArrowLeft" ? index - 1 : event.key === "Home" ? 0 : event.key === "End" ? reviews.length - 1 : null;
            if (destination !== null) { event.preventDefault(); event.stopPropagation(); move(destination, true); }
          }} className={`w-40 shrink-0 rounded-lg border-2 p-2 text-left transition-colors sm:w-44 ${active ? "border-foreground bg-muted/40" : "border-transparent hover:bg-muted/30"}`}>
          <ReviewThumbnail key={asset?.id || review.id} asset={asset} name={name} />
          <p className="mt-2 truncate text-xs font-medium" title={name}>{name}</p>
          <div className="mt-2 flex items-center justify-between gap-1"><StatusBadge status={review.status} /><span className="text-[10px] tabular-nums text-muted-foreground">{String(index + 1).padStart(2, "0")}</span></div>
        </button>;
      })}</div>
    </div>
    <label className="mt-2 flex items-center gap-3 text-[10px] text-muted-foreground"><span className="shrink-0">拖动浏览</span><input type="range" aria-label="视频时间轴滚动条" min={0} max={Math.max(1, scroll.max)} step={1} value={scroll.left} disabled={!scroll.max} onChange={event => { if (track.current) track.current.scrollLeft = Number(event.target.value); }} className="h-5 min-w-0 flex-1 accent-neutral-600" /></label>
  </section>;
}
