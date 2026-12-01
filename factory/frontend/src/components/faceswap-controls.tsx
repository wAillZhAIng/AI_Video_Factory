"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Field, Panel, StatusBadge } from "@/components/factory-ui";
import { request } from "@/lib/api";

type Settings = {
  enabled: boolean;
  multi_host_mode: "primary_only" | "swap_top_two";
  enhancer_enabled: boolean;
  enhancer_blend: number;
  yaw_fade_start_deg: number;
  yaw_fade_end_deg: number;
  occlusion_skip_visible: number;
  temp_dir: string;
  swap_passes: 1 | 2;
  frame_stride_60fps: 1 | 2;
  color_match_strength: number;
  max_host_similarity: number;
};

type Status = {
  enabled: boolean;
  ready: boolean;
  python_ready: boolean;
  mflux_ready: boolean;
  missing_models: string[];
  library_count?: number;
  message: string;
  settings: Settings;
};

export function FaceSwapControls() {
  const client = useQueryClient();
  const status = useQuery({ queryKey: ["faceswap-status"], queryFn: () => request<Status>("/api/faceswap/status"), retry: false });
  const [draft, setDraft] = useState<Settings | null>(null);
  const [error, setError] = useState("");
  const settings = draft ?? status.data?.settings;
  const save = useMutation({
    mutationFn: (value: Settings) => request<Settings>("/api/faceswap/settings", { method: "PUT", body: JSON.stringify(value) }),
    onSuccess: async () => {
      setDraft(null);
      setError("");
      await client.invalidateQueries({ queryKey: ["faceswap-status"] });
    },
    onError: exc => setError(exc.message),
  });
  const update = (patch: Partial<Settings>) => settings && setDraft({ ...settings, ...patch });

  return (
    <Panel
      title="自动本地换脸（方案 A · 抠像后合成阶段换脸）"
      description="剪映只需抠像一次并缓存分析结果；在每条背景合成时流式换脸并直接叠入背景。支持「素材库 → 人脸库」人工选脸；未选脸时每条合成视频自动生成全新人脸，绝不复用人脸库。"
      action={status.data && <StatusBadge status={status.data.ready ? "READY" : "WAITING_MANUAL"} />}
    >
      {status.isError ? (
        <p role="alert" className="text-xs text-red-600">换脸状态读取失败：{status.error.message}</p>
      ) : !settings ? (
        <p role="status" className="text-xs">正在读取换脸设置…</p>
      ) : (
        <>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <label className="flex items-start gap-3 text-xs leading-6">
              <input
                aria-label="启用自动本地换脸"
                type="checkbox"
                className="mt-1"
                checked={settings.enabled}
                onChange={event => update({ enabled: event.target.checked })}
              />
              <span>
                启用背景合成自动换脸
                <br />
                <span className="text-[10px] text-muted-foreground">
                  开启后每条背景合成都会写入目标人脸并叠加背景；开启但本地环境未就绪时会暂停合成，不会跳过换脸。
                </span>
              </span>
            </label>
            {typeof status.data?.library_count === "number" && (
              <span className="rounded-md border px-2.5 py-1 text-[10px] text-muted-foreground">
                人脸库已存 {status.data.library_count} 张
              </span>
            )}
          </div>
          {status.data && !status.data.ready && (
            <p role="status" className="mt-3 text-[10px] leading-6 text-muted-foreground">
              {status.data.message}
              {status.data.missing_models.length ? `；缺少模型：${status.data.missing_models.join("、")}` : ""}。
            </p>
          )}
          <div className="mt-5 grid gap-5 sm:grid-cols-2">
            <Field label="换脸加速（60fps 帧步长）" hint="2 倍提速：按 30fps 间隔换脸推理并自动对齐 60fps 时间轴，兼顾自然与速度">
              <select
                aria-label="换脸加速"
                className="h-9 w-full rounded-md border bg-background px-3 text-xs"
                value={settings.frame_stride_60fps}
                onChange={event => update({ frame_stride_60fps: Number(event.target.value) as 1 | 2 })}
              >
                <option value={2}>开启 2x 加速（推荐，30fps 换脸步进）</option>
                <option value={1}>全帧率逐帧换脸（60fps，耗时翻倍）</option>
              </select>
            </Field>
            <Field label="换脸轮次（差异强化）" hint="默认双轮推脸显著强化换脸前后五官差异；单轮速度更快但偏像原主播">
              <select
                aria-label="换脸轮次"
                className="h-9 w-full rounded-md border bg-background px-3 text-xs"
                value={settings.swap_passes}
                onChange={event => update({ swap_passes: Number(event.target.value) as 1 | 2 })}
              >
                <option value={2}>双轮强化差异（推荐默认）</option>
                <option value={1}>单轮（更保守、偏快）</option>
              </select>
            </Field>
            <Field label="肤色贴合强度" hint="0–1（默认 0.65）：适度降低可保留目标人脸自身质感与差异，1.0 完全对齐原皮肤色调">
              <Input
                aria-label="肤色贴合强度"
                type="number"
                min={0}
                max={1}
                step={0.05}
                value={settings.color_match_strength}
                onChange={event => update({ color_match_strength: Number(event.target.value) })}
              />
            </Field>
            <Field label="原主播最大相似度阈值" hint="0.1–0.9（默认 0.35）：生成新人脸时强制与原主播 cosine 相似度低于此值，确保一眼不同">
              <Input
                aria-label="原主播最大相似度阈值"
                type="number"
                min={0.1}
                max={0.9}
                step={0.05}
                value={settings.max_host_similarity}
                onChange={event => update({ max_host_similarity: Number(event.target.value) })}
              />
            </Field>
            <Field label="GFPGAN 清晰度增强" hint="默认关闭可提速 5 倍以上；对极模糊原片再开启">
              <select
                aria-label="GFPGAN 清晰度增强"
                className="h-9 w-full rounded-md border bg-background px-3 text-xs"
                value={settings.enhancer_enabled ? "on" : "off"}
                onChange={event => update({ enhancer_enabled: event.target.value === "on" })}
              >
                <option value="off">关闭（推荐默认，极致提速）</option>
                <option value="on">开启（极慢，逐帧 GFPGAN 精修）</option>
              </select>
            </Field>
            <Field label="面部增强强度" hint="0–1；仅开启 GFPGAN 时生效">
              <Input
                aria-label="面部增强强度"
                type="number"
                min={0}
                max={1}
                step={0.05}
                disabled={!settings.enhancer_enabled}
                value={settings.enhancer_blend}
                onChange={event => update({ enhancer_blend: Number(event.target.value) })}
              />
            </Field>
            <Field label="多人同框策略" hint="默认只换主讲人，路人/海报人像不会被改动">
              <select
                aria-label="多人同框策略"
                className="h-9 w-full rounded-md border bg-background px-3 text-xs"
                value={settings.multi_host_mode}
                onChange={event => update({ multi_host_mode: event.target.value as Settings["multi_host_mode"] })}
              >
                <option value="primary_only">仅换主讲人</option>
                <option value="swap_top_two">双主播同换</option>
              </select>
            </Field>
            <Field label="侧脸退让角度（开始 / 完全）" hint="大侧脸时自动淡回原帧防止五官崩坏">
              <div className="grid grid-cols-2 gap-2">
                <Input aria-label="侧脸开始退让角度" type="number" min={20} max={85} step={1} value={settings.yaw_fade_start_deg} onChange={event => update({ yaw_fade_start_deg: Number(event.target.value) })} />
                <Input aria-label="侧脸完全退回角度" type="number" min={25} max={90} step={1} value={settings.yaw_fade_end_deg} onChange={event => update({ yaw_fade_end_deg: Number(event.target.value) })} />
              </div>
            </Field>
            <Field label="遮挡保留阈值" hint="可见脸占比低于此值（手/商品遮挡过多）时保持原帧">
              <Input
                aria-label="遮挡保留阈值"
                type="number"
                min={0.05}
                max={0.6}
                step={0.01}
                value={settings.occlusion_skip_visible}
                onChange={event => update({ occlusion_skip_visible: Number(event.target.value) })}
              />
            </Field>
            <Field label="临时目录（可选）" hint="磁盘紧张时填写外置盘路径；每条处理完自动清理">
              <Input aria-label="换脸临时目录" value={settings.temp_dir} onChange={event => update({ temp_dir: event.target.value })} />
            </Field>
          </div>
          {error && <p role="alert" className="mt-4 text-xs text-red-600">{error}</p>}
          <div className="mt-5 flex gap-3">
            <Button size="sm" disabled={!draft || save.isPending} onClick={() => draft && save.mutate(draft)}>
              {save.isPending ? "保存中…" : "保存换脸设置"}
            </Button>
            {draft && <Button size="sm" variant="ghost" onClick={() => setDraft(null)}>放弃修改</Button>}
          </div>
        </>
      )}
    </Panel>
  );
}
