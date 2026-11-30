"use client";
import { useState } from "react";
import { Button, buttonVariants } from "@/components/ui/button";
import { PageHeading } from "@/components/factory-ui";

export default function Maintenance() {
  const [version, setVersion] = useState(0);
  return <>
    <PageHeading eyebrow="LOCAL MAINTENANCE" title="程序管理与清理" description="在工作台内使用独立本机管理器，保留原有扫描、确认和操作报告。">
      <Button variant="outline" onClick={() => setVersion(value => value + 1)}>重试加载</Button>
      <a href="http://127.0.0.1:9780/" target="_blank" rel="noopener noreferrer" className={buttonVariants({ variant: "outline" })}>独立窗口打开管理器 ↗</a>
    </PageHeading>
    <section aria-label="管理范围说明" className="mb-5 space-y-2 rounded-xl border p-4 text-xs leading-6">
      <p className="font-medium">选择“3100 工作台生产与采集历史”，可一并清理当前 VideoAutomationStudio 的生产总览与采集历史。</p>
      <p>工作台历史仅支持离线清理：先安全结束任务，再关闭 3100/8100、剪映引擎及相关工作进程，使用独立 9780 窗口重新扫描并输入确认文字。管理器不会自动停止或启动当前工作台；活动任务、未知外部请求和真实发布记录会阻止清理。</p>
      <p>该范围会重置相应采集查重身份并删除四份采集 CSV，再次采集可能产生新的付费请求。产品图片、关键词、账号、规则配置、审计和外部请求账本保留；任务诊断证据、未证明归属的原片与剪映数据也保留，不代表擦除全部磁盘副本。</p>
      <p>原有服务卡仍管理旧 Factory（~/AI_Video_Factory）、ComfyUI、TikTok_Auto、video_auto 和旧 video_publish；“全部关闭”不包含当前工作台。旧工程需另行勾选，清理这些范围会先正常关闭原受管服务。请核对下方目录与扫描清单，不要混淆两个 Factory。</p>
      <p className="text-muted-foreground">若下方无法加载，请先双击“启动程序管理器.command”，再点“重试加载”。操作执行中不要重试或离开本页；如关闭工作台服务后需要刷新、重新打开页面，请使用上方独立窗口查看进度。关闭浏览器页面不会取消管理器任务。</p>
    </section>
    <iframe key={version} src="http://127.0.0.1:9780/embed" title="本机程序管理与清理" referrerPolicy="no-referrer" className="h-[1100px] w-full rounded-xl border bg-background" />
  </>;
}
