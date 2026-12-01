"use client";

import { useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, RefreshCw, Sparkles, Trash2, Upload } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { EmptyState, Field, Panel, StatusBadge } from "@/components/factory-ui";
import { useNotice } from "@/components/providers";
import { API_URL, request } from "@/lib/api";

export type FaceLibraryItem = {
  face_id: string;
  name: string;
  country: string;
  gender: string;
  age_group: string;
  source: "manual_upload" | "ai_generated" | string;
  enabled: boolean;
  tags?: string[];
  use_count?: number;
  created_at?: string;
  image_url: string;
};

type LibraryResponse = { items: FaceLibraryItem[]; total: number };
type FaceSwapStatus = { enabled: boolean; ready: boolean; message: string; library_count?: number };

export function FaceLibraryPanel() {
  const client = useQueryClient();
  const notice = useNotice();
  const [filterQ, setFilterQ] = useState("");
  const [filterGender, setFilterGender] = useState("");
  const [filterAge, setFilterAge] = useState("");
  const [filterEnabled, setFilterEnabled] = useState("all");

  // Manual upload state
  const [uploadFile, setUploadFile] = useState<File | null>(null);
  const [uploadName, setUploadName] = useState("");
  const [uploadCountry, setUploadCountry] = useState("");
  const [uploadGender, setUploadGender] = useState("");
  const [uploadAge, setUploadAge] = useState("");
  const [uploadTags, setUploadTags] = useState("");
  const [uploadKey, setUploadKey] = useState(0);

  // AI generation state
  const [genCountry, setGenCountry] = useState("US");
  const [genGender, setGenGender] = useState<"female" | "male">("female");
  const [genAge, setGenAge] = useState<"20s" | "30s" | "40s+">("20s");
  const [genCount, setGenCount] = useState(2);
  const [genPrefix, setGenPrefix] = useState("");
  const [genStyle, setGenStyle] = useState("");

  const [error, setError] = useState("");

  const statusQuery = useQuery({
    queryKey: ["faceswap-status"],
    queryFn: () => request<FaceSwapStatus>("/api/faceswap/status"),
    retry: false,
  });

  const queryParams = new URLSearchParams();
  if (filterGender) queryParams.set("gender", filterGender);
  if (filterAge) queryParams.set("age_group", filterAge);
  if (filterEnabled === "enabled") queryParams.set("enabled", "true");
  if (filterEnabled === "disabled") queryParams.set("enabled", "false");
  if (filterQ.trim()) queryParams.set("q", filterQ.trim());

  const libraryQuery = useQuery({
    queryKey: ["face-library", filterGender, filterAge, filterEnabled, filterQ.trim()],
    queryFn: ({ signal }) => request<LibraryResponse>(`/api/faceswap/library?${queryParams.toString()}`, { signal }, 30000),
    retry: false,
  });

  async function refreshAll() {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["face-library"] }),
      client.invalidateQueries({ queryKey: ["faceswap-status"] }),
      client.invalidateQueries({ queryKey: ["asset-face-selection"] }),
    ]);
  }

  const uploadMutation = useMutation({
    mutationFn: async () => {
      if (!uploadFile) throw new Error("请先选择要上传的人脸图片（支持 PNG/JPG/WEBP）");
      const form = new FormData();
      form.append("file", uploadFile);
      form.append("name", uploadName.trim());
      form.append("country", uploadCountry.trim());
      if (uploadGender) form.append("gender", uploadGender);
      if (uploadAge) form.append("age_group", uploadAge);
      form.append("tags", uploadTags.trim());
      return request<FaceLibraryItem>("/api/faceswap/library/upload", { method: "POST", body: form }, 120000);
    },
    onSuccess: async item => {
      setError("");
      setUploadFile(null);
      setUploadName("");
      setUploadTags("");
      setUploadKey(k => k + 1);
      await refreshAll();
      notice(`已录入人脸库：${item.name}`);
    },
    onError: err => setError(err instanceof Error ? err.message : "上传失败"),
  });

  const generateMutation = useMutation({
    mutationFn: () =>
      request<{ created: FaceLibraryItem[]; count: number }>(
        "/api/faceswap/library/generate",
        {
          method: "POST",
          body: JSON.stringify({
            country: genCountry.trim(),
            gender: genGender,
            age_group: genAge,
            count: Math.max(1, Math.min(20, Number(genCount) || 1)),
            style_prompt: genStyle.trim(),
            name_prefix: genPrefix.trim(),
          }),
        },
        600000,
      ),
    onSuccess: async data => {
      setError("");
      await refreshAll();
      notice(`已 AI 生成并入库 ${data.count} 张人脸`);
    },
    onError: err => setError(err instanceof Error ? err.message : "AI 生成失败"),
  });

  const toggleMutation = useMutation({
    mutationFn: ({ faceId, enabled }: { faceId: string; enabled: boolean }) =>
      request<FaceLibraryItem>(`/api/faceswap/library/${encodeURIComponent(faceId)}`, {
        method: "PATCH",
        body: JSON.stringify({ enabled }),
      }),
    onSuccess: async () => {
      setError("");
      await refreshAll();
    },
    onError: err => setError(err instanceof Error ? err.message : "更新失败"),
  });

  const deleteMutation = useMutation({
    mutationFn: (faceId: string) =>
      request<{ deleted: boolean; face_id: string }>(`/api/faceswap/library/${encodeURIComponent(faceId)}`, {
        method: "DELETE",
      }),
    onSuccess: async () => {
      setError("");
      await refreshAll();
      notice("已从人脸库删除该人脸");
    },
    onError: err => setError(err instanceof Error ? err.message : "删除失败"),
  });

  function onUploadSubmit(event: FormEvent) {
    event.preventDefault();
    uploadMutation.mutate();
  }

  function onGenerateSubmit(event: FormEvent) {
    event.preventDefault();
    generateMutation.mutate();
  }

  const items = libraryQuery.data?.items ?? [];
  const busy = uploadMutation.isPending || generateMutation.isPending;

  return (
    <div className="space-y-6">
      <div className="rounded-xl border bg-muted/20 p-4 text-xs leading-6 text-muted-foreground">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <p className="font-medium text-foreground">人脸库（手动上传 + 本地 AI 生成）</p>
            <p>
              在此入库的人脸仅在「原始视频」或「纯人像」卡片点击「选择人脸 → 保存人脸选择」后才会被使用；
              <span className="font-medium text-foreground">未人工选择人脸的视频，默认每次自动生成全新人脸，绝不复用人脸库已有素材。</span>
            </p>
          </div>
          {statusQuery.data && <StatusBadge status={statusQuery.data.ready ? "READY" : "WAITING_MANUAL"} />}
        </div>
      </div>

      {error && (
        <p role="alert" className="rounded-lg border border-red-500/40 bg-red-500/10 px-4 py-3 text-xs text-red-600 dark:text-red-400">
          {error}
        </p>
      )}

      <div className="grid gap-6 lg:grid-cols-2">
        <Panel title="手动上传人脸" description="上传正面清晰单人照片（PNG/JPG/WEBP），自动提取人脸特征并校验清晰度。">
          <form onSubmit={onUploadSubmit} className="space-y-4">
            <Field label="选择人脸照片" hint="建议正面半身/大头清晰照片，无墨镜遮挡">
              <input
                key={uploadKey}
                type="file"
                accept=".png,.jpg,.jpeg,.webp,image/png,image/jpeg,image/webp"
                aria-label="上传人脸图片"
                className="block w-full text-xs file:mr-3 file:rounded-md file:border file:bg-background file:px-3 file:py-1.5 file:text-xs"
                onChange={event => setUploadFile(event.target.files?.[0] ?? null)}
              />
            </Field>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="名称（可选）">
                <Input value={uploadName} onChange={e => setUploadName(e.target.value)} placeholder="如：美国女主播-A1" />
              </Field>
              <Field label="适用国家/地区">
                <Input value={uploadCountry} onChange={e => setUploadCountry(e.target.value)} placeholder="如：US / UK / DE" />
              </Field>
              <Field label="性别（留空自动识别）">
                <select aria-label="上传性别" className="h-9 w-full rounded-md border bg-background px-3 text-xs" value={uploadGender} onChange={e => setUploadGender(e.target.value)}>
                  <option value="">自动识别</option>
                  <option value="female">female（女性）</option>
                  <option value="male">male（男性）</option>
                </select>
              </Field>
              <Field label="年龄段（留空自动识别）">
                <select aria-label="上传年龄段" className="h-9 w-full rounded-md border bg-background px-3 text-xs" value={uploadAge} onChange={e => setUploadAge(e.target.value)}>
                  <option value="">自动识别</option>
                  <option value="20s">20s</option>
                  <option value="30s">30s</option>
                  <option value="40s+">40s+</option>
                </select>
              </Field>
            </div>
            <Field label="标签（逗号分隔，可选）">
              <Input value={uploadTags} onChange={e => setUploadTags(e.target.value)} placeholder="如：欧美, 清晰, 带货" />
            </Field>
            <Button type="submit" size="sm" disabled={busy || !uploadFile}>
              <Upload size={13} />
              {uploadMutation.isPending ? "正在检测并入库…" : "上传并入库"}
            </Button>
          </form>
        </Panel>

        <Panel title="本地 AI 生成人脸" description="调用本机 mflux 生成高差异、无重复的真实感人像并自动提取特征入库。">
          <form onSubmit={onGenerateSubmit} className="space-y-4">
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="国家/地区风格">
                <Input value={genCountry} onChange={e => setGenCountry(e.target.value)} placeholder="US / UK / JP / DE" />
              </Field>
              <Field label="生成数量（1–20）">
                <Input type="number" min={1} max={20} value={genCount} onChange={e => setGenCount(Number(e.target.value))} />
              </Field>
              <Field label="性别">
                <select aria-label="生成性别" className="h-9 w-full rounded-md border bg-background px-3 text-xs" value={genGender} onChange={e => setGenGender(e.target.value as "female" | "male")}>
                  <option value="female">female（女性）</option>
                  <option value="male">male（男性）</option>
                </select>
              </Field>
              <Field label="年龄段">
                <select aria-label="生成年龄段" className="h-9 w-full rounded-md border bg-background px-3 text-xs" value={genAge} onChange={e => setGenAge(e.target.value as "20s" | "30s" | "40s+")}>
                  <option value="20s">20s</option>
                  <option value="30s">30s</option>
                  <option value="40s+">40s+</option>
                </select>
              </Field>
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="名称前缀（可选）">
                <Input value={genPrefix} onChange={e => setGenPrefix(e.target.value)} placeholder="如：欧美达人" />
              </Field>
              <Field label="外貌补充描述（可选）">
                <Input value={genStyle} onChange={e => setGenStyle(e.target.value)} placeholder="如：warm smile, short bob hair" />
              </Field>
            </div>
            <Button type="submit" size="sm" disabled={busy || !statusQuery.data?.ready}>
              <Sparkles size={13} />
              {generateMutation.isPending ? "正在本地 AI 生成中…" : "生成并入库"}
            </Button>
          </form>
        </Panel>
      </div>

      <Panel
        title={`已入库人脸（${libraryQuery.data?.total ?? 0}）`}
        description="启用中的人脸可在原始视频与纯人像卡片中被选中绑定。"
        action={
          <Button variant="outline" size="sm" disabled={libraryQuery.isFetching} onClick={() => void libraryQuery.refetch()}>
            <RefreshCw size={13} />刷新人脸库
          </Button>
        }
      >
        <div className="mb-5 flex flex-wrap items-center gap-3">
          <Input
            aria-label="筛选人脸名称或国家"
            className="w-56"
            placeholder="搜索名称、国家、标签…"
            value={filterQ}
            onChange={e => setFilterQ(e.target.value)}
          />
          <select aria-label="筛选性别" className="h-9 rounded-md border bg-background px-3 text-xs" value={filterGender} onChange={e => setFilterGender(e.target.value)}>
            <option value="">全部性别</option>
            <option value="female">female</option>
            <option value="male">male</option>
          </select>
          <select aria-label="筛选年龄" className="h-9 rounded-md border bg-background px-3 text-xs" value={filterAge} onChange={e => setFilterAge(e.target.value)}>
            <option value="">全部年龄</option>
            <option value="20s">20s</option>
            <option value="30s">30s</option>
            <option value="40s+">40s+</option>
          </select>
          <select aria-label="筛选启用状态" className="h-9 rounded-md border bg-background px-3 text-xs" value={filterEnabled} onChange={e => setFilterEnabled(e.target.value)}>
            <option value="all">全部状态</option>
            <option value="enabled">仅启用</option>
            <option value="disabled">已停用</option>
          </select>
        </div>

        {libraryQuery.isPending ? (
          <p className="text-xs text-muted-foreground">正在加载人脸库…</p>
        ) : libraryQuery.isError ? (
          <p role="alert" className="text-xs text-red-600">读取人脸库失败：{libraryQuery.error.message}</p>
        ) : items.length === 0 ? (
          <EmptyState
            title="人脸库暂无匹配人脸"
            description="可使用上方「手动上传人脸」或「本地 AI 生成人脸」添加；未人工选脸时，生产流程默认自动生成全新人脸。"
          />
        ) : (
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
            {items.map(item => (
              <div key={item.face_id} className="overflow-hidden rounded-xl border bg-card p-3">
                <div className="relative overflow-hidden rounded-lg bg-muted">
                  <picture>
                    <img
                      src={`${API_URL}${item.image_url}`}
                      alt={item.name}
                      className={`aspect-square w-full object-cover ${item.enabled ? "" : "opacity-45 grayscale"}`}
                    />
                  </picture>
                  <span className="absolute left-2 top-2 rounded bg-background/90 px-2 py-0.5 text-[10px]">
                    {item.source === "upload" || item.source === "manual_upload" ? "手动上传" : "AI生成"}
                  </span>
                  <span className="absolute right-2 top-2 rounded bg-background/90 px-2 py-0.5 text-[10px]">
                    {item.enabled ? "启用" : "已停用"}
                  </span>
                </div>
                <div className="mt-3 space-y-1">
                  <p className="truncate text-xs font-semibold">{item.name}</p>
                  <p className="text-[10px] text-muted-foreground">
                    {[item.country || "不限国家", item.gender, item.age_group].join(" · ")}
                  </p>
                  <p className="font-mono text-[10px] text-muted-foreground">{item.face_id}</p>
                  {!!item.tags?.length && (
                    <p className="truncate text-[10px] text-muted-foreground">标签：{item.tags.join(" / ")}</p>
                  )}
                </div>
                <div className="mt-3 flex flex-wrap gap-2 border-t pt-3">
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    disabled={toggleMutation.isPending}
                    onClick={() => toggleMutation.mutate({ faceId: item.face_id, enabled: !item.enabled })}
                  >
                    <Plus size={12} />
                    {item.enabled ? "停用" : "启用"}
                  </Button>
                  <Button
                    type="button"
                    size="sm"
                    variant="ghost"
                    className="text-red-600 hover:text-red-700"
                    disabled={deleteMutation.isPending}
                    onClick={() => deleteMutation.mutate(item.face_id)}
                  >
                    <Trash2 size={12} />
                    删除
                  </Button>
                </div>
              </div>
            ))}
          </div>
        )}
      </Panel>
    </div>
  );
}
