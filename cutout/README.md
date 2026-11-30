# VideoAutomationStudio · 剪映精细抠像队列

本目录只有一条生产路径：Factory 已核验的原始视频进入本地队列，剪映桌面 UI 通过 RPA 执行“智能抠像 · 精细”，精细操作启动满 600 秒后以“超清 + 1080P/60fps”导出。服务随后验证导入原片身份、导出规格、真实 Alpha 通道和逐帧 Alpha 质量门禁。

质量门禁通过后，服务会生成非人工的、不可伪造的自动交接票据，并写入唯一接收目录：

`VideoAutomationStudio/.runtime/approved/<approval-version-id>/videofusion_approval.json`

票据使用 `videofusion.person-automatic.v1`，明确标记 `human_review: NOT_REQUIRED`，并绑定：原片清单条目的精确 SHA-256、原片 SHA-256、透明人像 SHA-256、RGB/Alpha 分轨 SHA-256、剪映任务 ID 和通过的 `alpha_quality` 证据。质量门禁失败时不会生成票据，也不会进入背景合成。

队列状态保存在唯一目录 `VideoAutomationStudio/.runtime/cutout`。服务健康端点会返回这两个固定路径，Factory 必须拒绝路径不一致的服务。为避免剪映重复导入，服务重启时运行中的 UI 任务会标记为 `recovery_blocked`，而不会悄悄重新点击或重跑。

此服务不包含其他抠像模型、模型回退、色度抠像或人工审核交接路径。剪映应用本身的自动化和导出只在实际队列任务中触发；单元测试不调用桌面应用、媒体导出或付费服务。
