"use client";

import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, RotateCcw, Users, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useNotice } from "@/components/providers";
import { API_URL, request } from "@/lib/api";
import type { FaceLibraryItem } from "@/components/face-library-panel";

type SelectionFace = {
  face_id: string;
  name?: string;
  country?: string;
  gender?: string;
  age_group?: string;
  source?: string;
  image_url: string;
};

type AssetFaceSelection = {
  asset_id: string;
  asset_type: string;
  task_id: string;
  mode: "auto_new" | "library";
  face_ids: string[];
  faces: SelectionFace[];
  version?: string | null;
  updated_at?: string | null;
};

export function AssetFaceSelector({
  assetId,
  assetType,
  assetCountry,
}: {
  assetId: string;
  assetType: string;
  assetCountry?: string;
}) {
  const client = useQueryClient();
  const notice = useNotice();
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [pickedIds, setPickedIds] = useState<string[]>([]);
  const [error, setError] = useState("");

  const selectionQuery = useQuery({
    queryKey: ["asset-face-selection", assetId],
    queryFn: ({ signal }) => request<AssetFaceSelection>(`/api/faceswap/assets/${encodeURIComponent(assetId)}/face-selection`, { signal }, 15000),
    retry: false,
  });

  const libraryQuery = useQuery({
    queryKey: ["face-library-enabled-picker"],
    queryFn: ({ signal }) => request<{ items: FaceLibraryItem[]; total: number }>("/api/faceswap/library?enabled=true", { signal }, 20000),
    enabled: open,
    retry: false,
  });

  useEffect(() => {
    if (open && selectionQuery.data) {
      setPickedIds(selectionQuery.data.face_ids || []);
      setError("");
    }
  }, [open, selectionQuery.data]);

  const saveMutation = useMutation({
    mutationFn: (faceIds: string[]) =>
      request<AssetFaceSelection>(`/api/faceswap/assets/${encodeURIComponent(assetId)}/face-selection`, {
        method: "PUT",
        body: JSON.stringify({ face_ids: faceIds }),
      }),
    onSuccess: async saved => {
      setError("");
      await Promise.all([
        client.invalidateQueries({ queryKey: ["asset-face-selection", assetId] }),
        client.invalidateQueries({ queryKey: ["asset-face-selection"] }),
        client.invalidateQueries({ queryKey: ["faceswap-task", saved.task_id] }),
      ]);
      setOpen(false);
      if (saved.mode === "library") {
        notice(
          assetType === "person"
            ? `已保存 ${saved.face_ids.length} 张人脸；点击「进入背景合成」将直接复用纯人像抠像并换脸合成（无需重新抠像）`
            : `已保存 ${saved.face_ids.length} 张人脸；点击「一键抠像与背景合成」将按所选人脸合成`,
        );
      } else {
        notice("已保存默认策略：每条合成视频自动生成全新人脸，不复用人脸库");
      }
    },
    onError: err => setError(err instanceof Error ? err.message : "保存人脸选择失败"),
  });

  function toggleFace(faceId: string) {
    setPickedIds(current => (current.includes(faceId) ? current.filter(id => id !== faceId) : [...current, faceId]));
  }

  const current = selectionQuery.data;
  const libraryItems = (libraryQuery.data?.items ?? []).filter(item => {
    if (!search.trim()) return true;
    const hay = `${item.name} ${item.country} ${item.gender} ${item.age_group} ${(item.tags || []).join(" ")}`.toLowerCase();
    return hay.includes(search.trim().toLowerCase());
  });

  return (
    <div className="w-full space-y-2 border-t pt-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2 text-[10px] text-muted-foreground">
          {current?.mode === "library" && current.faces.length > 0 ? (
            <>
              <div className="flex -space-x-1.5">
                {current.faces.slice(0, 3).map(face => (
                  <picture key={face.face_id}>
                    <img
                      src={`${API_URL}${face.image_url}`}
                      alt={face.name || face.face_id}
                      className="h-5 w-5 rounded-full border bg-muted object-cover"
                    />
                  </picture>
                ))}
              </div>
              <span className="truncate font-medium text-foreground">
                已选 {current.faces.length} 张人脸库
                {current.faces.length > 0 ? `（${current.faces.map(f => f.name || f.face_id).slice(0, 2).join("、")}${current.faces.length > 2 ? "…" : ""}）` : ""}
              </span>
            </>
          ) : (
            <span>人脸策略：默认每次自动生成新人脸</span>
          )}
        </div>
        <Button type="button" size="sm" variant="outline" aria-label={`选择人脸 ${assetId}`} onClick={() => setOpen(true)}>
          <Users size={12} />
          选择人脸
        </Button>
      </div>

      {open && (
        <div role="dialog" aria-modal="true" aria-label="选择人脸库素材" className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4">
          <div className="flex max-h-[85vh] w-full max-w-3xl flex-col overflow-hidden rounded-xl border bg-background shadow-xl">
            <div className="flex items-start justify-between gap-4 border-b px-5 py-4">
              <div>
                <h3 className="text-sm font-semibold">选择人脸库素材（{assetType === "person" ? "纯人像免重抠" : "原始视频"}）</h3>
                <p className="mt-1 text-xs leading-5 text-muted-foreground">
                  {assetType === "person"
                    ? "保存后点击卡片的「进入背景合成」，将跳过剪映抠像，直接用选中人脸与各背景合成。"
                    : "保存后点击卡片的「一键抠像与背景合成」，完成一次剪映抠像后按选中人脸逐条合成背景。"}
                  {" "}未勾选任何人脸时，默认每条视频生成全新人脸（绝不复用人脸库）。
                </p>
              </div>
              <Button type="button" size="sm" variant="ghost" aria-label="关闭选择人脸弹窗" onClick={() => setOpen(false)}>
                <X size={14} />
              </Button>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 border-b bg-muted/20 px-5 py-3">
              <Input
                className="w-64"
                placeholder={`搜索人脸（当前视频国家：${assetCountry || "不限"}）`}
                value={search}
                onChange={e => setSearch(e.target.value)}
              />
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="text-muted-foreground">已选 {pickedIds.length} 张{pickedIds.length > 0 ? "（按序号轮流分配给各背景）" : "（当前为默认生成新人脸）"}</span>
                {pickedIds.length > 0 && (
                  <Button type="button" size="sm" variant="ghost" onClick={() => setPickedIds([])}>
                    <RotateCcw size={12} />
                    清空恢复默认新人脸
                  </Button>
                )}
              </div>
            </div>

            <div className="flex-1 overflow-y-auto p-5">
              {error && <p role="alert" className="mb-3 text-xs text-red-600">{error}</p>}
              {libraryQuery.isPending ? (
                <p className="text-xs text-muted-foreground">正在加载启用中的人脸库…</p>
              ) : libraryQuery.isError ? (
                <p className="text-xs text-red-600">加载人脸库失败：{libraryQuery.error.message}</p>
              ) : libraryItems.length === 0 ? (
                <p className="text-xs text-muted-foreground">暂无可用的已启用人脸。请先前往「素材库 → 人脸库」上传或 AI 生成人脸；也可以直接清空并保存以默认自动生成新人脸。</p>
              ) : (
                <div className="grid gap-3 sm:grid-cols-3 md:grid-cols-4">
                  {libraryItems.map(item => {
                    const orderIdx = pickedIds.indexOf(item.face_id);
                    const checked = orderIdx !== -1;
                    return (
                      <button
                        type="button"
                        key={item.face_id}
                        onClick={() => toggleFace(item.face_id)}
                        className={`relative rounded-xl border p-2 text-left transition-colors ${checked ? "border-foreground bg-muted/40 ring-1 ring-foreground" : "hover:bg-muted/30"}`}
                      >
                        <div className="relative overflow-hidden rounded-lg bg-muted">
                          <picture>
                            <img src={`${API_URL}${item.image_url}`} alt={item.name} className="aspect-square w-full object-cover" />
                          </picture>
                          {checked && (
                            <span className="absolute right-2 top-2 inline-flex h-5 items-center gap-1 rounded-full bg-foreground px-2 text-[10px] font-medium text-background">
                              <Check size={10} />#{orderIdx + 1}
                            </span>
                          )}
                        </div>
                        <p className="mt-2 truncate text-xs font-medium">{item.name}</p>
                        <p className="truncate text-[10px] text-muted-foreground">
                          {[item.country || "不限", item.gender, item.age_group].join(" · ")}
                        </p>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="flex flex-wrap items-center justify-end gap-2 border-t px-5 py-3">
              <Button type="button" size="sm" variant="ghost" onClick={() => setOpen(false)}>取消</Button>
              <Button
                type="button"
                size="sm"
                disabled={saveMutation.isPending}
                onClick={() => saveMutation.mutate(pickedIds)}
              >
                {saveMutation.isPending ? "保存中…" : "保存人脸选择"}
              </Button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
