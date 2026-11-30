"use client";

import { useId, useRef, useState, type FormEvent } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Settings2 } from "lucide-react";

import { useNotice } from "@/components/providers";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ApiRequestError, request } from "@/lib/api";

type Scope = "collector" | "background";
type ProviderId = "product" | "semantic" | "prompt";
type Provider = { id: ProviderId; base_url: string; model: string; has_api_key: boolean; inherits_product_key?: boolean };
type ModelConfig = { providers: Provider[] };

const providerTitles = { product: "商品匹配", semantic: "视频语义分析", prompt: "背景提示词" };
const providerIds: Record<Scope, ProviderId[]> = { collector: ["product", "semantic"], background: ["prompt"] };

function describeError(error: unknown) {
  if (!(error instanceof ApiRequestError) || error.status === 408 || error.status >= 500) {
    return "保存结果暂未确认。可以关闭窗口后重新打开，核对当前配置。";
  }
  const detail = error.detail;
  const code = detail && typeof detail === "object" && "code" in detail ? detail.code : detail;
  if (code === "MODEL_API_KEY_REQUIRED") return "请填写所配置服务的 API 密钥。";
  if (code === "MODEL_API_KEY_FOR_NEW_ORIGIN") return "API 地址的域名或端口已更改，请填写该服务对应的密钥。";
  if (error.status === 400 || error.status === 422) {
    return "请核对 API 地址、模型名称和密钥格式后再保存。";
  }
  return "暂时无法保存 API 配置。请重新打开配置窗口。";
}

export function ModelApiConfig({ scope }: { scope: Scope }) {
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const savingRef = useRef(false);
  const client = useQueryClient();
  const notice = useNotice();
  const prefix = useId();
  const path = `/api/model-config/${scope}`;
  const config = useQuery({
    queryKey: ["model-api-config", scope],
    queryFn: ({ signal }) => request<ModelConfig>(path, { signal, cache: "no-store" }, 15000),
    enabled: open,
    retry: false,
    staleTime: 0,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const providers = providerIds[scope].map(id => config.data?.providers.find(provider => provider.id === id));
  const hasAllProviders = providers.every(provider => provider !== undefined);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (savingRef.current || config.isFetching || config.isError || !hasAllProviders) return;
    const fields = new FormData(event.currentTarget);
    const values = providerIds[scope].map(id => {
      const apiKey = String(fields.get(`${id}-key`) ?? "").trim();
      return {
        id,
        base_url: String(fields.get(`${id}-url`) ?? "").trim(),
        model: String(fields.get(`${id}-model`) ?? "").trim(),
        ...(apiKey ? { api_key: apiKey } : {}),
      };
    });
    savingRef.current = true;
    setSaving(true);
    setError("");
    try {
      await request(path, { method: "PUT", body: JSON.stringify({ providers: values }) }, 15000);
      setOpen(false);
      notice("API 配置已保存");
      void client.invalidateQueries({ queryKey: ["model-api-config", scope], refetchType: "none" });
      void client.invalidateQueries({ queryKey: ["production-readiness"] });
      void client.invalidateQueries({ queryKey: ["production-repair-plan"] });
    } catch (caught) {
      setError(describeError(caught));
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }

  return (
    <Dialog open={open} onOpenChange={value => {
      if (savingRef.current) return;
      setError("");
      setOpen(value);
    }}>
      <DialogTrigger render={<Button type="button" variant="outline" />}>
        <Settings2 aria-hidden="true" />AI 大模型 API 配置
      </DialogTrigger>
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-lg" showCloseButton={!saving}>
        <DialogHeader>
          <DialogTitle>{scope === "collector" ? "采集" : "背景"} AI 大模型 API 配置</DialogTitle>
          <DialogDescription>{scope === "collector"
            ? "配置商品匹配和视频语义分析所用的模型。"
            : "此接口用于生成背景提示词。背景图片由影刀流程生成。"}</DialogDescription>
        </DialogHeader>
        {open && (config.isPending || config.isFetching ? (
          <p role="status" className="text-xs text-muted-foreground">正在读取已保存的配置…</p>
        ) : config.isError || !hasAllProviders ? (
          <div className="grid justify-items-start gap-3">
            <p role="alert" className="text-xs text-destructive">暂时无法读取 API 配置。</p>
            <Button type="button" variant="outline" onClick={() => void config.refetch()}>重新读取</Button>
          </div>
        ) : (
          <form className="grid gap-4" autoComplete="off" onSubmit={save}>
            {providers.map(provider => {
              if (!provider) return null;
              const { id, base_url, model, has_api_key, inherits_product_key } = provider;
              const field = `${prefix}-${id}`;
              const optional = id === "semantic";
              return (
                <fieldset key={id} className="min-w-0 space-y-3 rounded-lg border px-3 pb-3" disabled={saving}>
                  <legend className="px-1.5 text-xs font-semibold">{providerTitles[id]}</legend>
                  {optional && <p className="text-xs leading-relaxed text-muted-foreground">地址或模型留空时，沿用对应的商品匹配设置。使用另一家服务时，请填写对应密钥。</p>}
                  <div className="grid gap-1.5">
                    <label htmlFor={`${field}-url`} className="text-xs font-medium">API 地址</label>
                    <Input id={`${field}-url`} name={`${id}-url`} type="url" required={!optional} defaultValue={base_url}
                      placeholder="https://example.com/v1" maxLength={2048} spellCheck={false} />
                  </div>
                  <div className="grid gap-1.5">
                    <label htmlFor={`${field}-model`} className="text-xs font-medium">模型名称</label>
                    <Input id={`${field}-model`} name={`${id}-model`} required={!optional} defaultValue={model}
                      maxLength={256} spellCheck={false} />
                  </div>
                  <div className="grid gap-1.5">
                    <label htmlFor={`${field}-key`} className="text-xs font-medium">API 密钥</label>
                    <Input id={`${field}-key`} name={`${id}-key`} type="password" autoComplete="new-password"
                      maxLength={4096} aria-describedby={`${field}-key-hint`} />
                    <p id={`${field}-key-hint`} className="text-xs text-muted-foreground">
                      {inherits_product_key
                        ? "与商品匹配使用同一服务时，留空即可共用密钥。"
                        : has_api_key ? "已有可用密钥，留空沿用。" : "尚未配置密钥。"}
                    </p>
                  </div>
                </fieldset>
              );
            })}
            {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
            <DialogFooter>
              <Button type="button" variant="outline" disabled={saving} onClick={() => setOpen(false)}>取消</Button>
              <Button type="submit" disabled={saving}>{saving ? "正在保存…" : "保存配置"}</Button>
            </DialogFooter>
          </form>
        ))}
      </DialogContent>
    </Dialog>
  );
}
