# 剪映 RPA 验证记录（2026-11-25）

## 结论

本轮未完成真实端到端验证，不能认定生产可用。真实素材卡片点击被权限系统拒绝，未执行；浏览器捕获的 POST 记录为空。初查 8865 队列为空、没有活动 processing run。末次检查发现 3100/8100/8865 全部无监听、原服务 PID 退出；原因未确定，本轮未执行停止/重启命令。

## 范围与保护

仅修改工作台内 cutout 副本。未启动采集，未修改生产数据库或队列记录，未清理历史回执，未绕过源身份、Alpha 质检、恢复或费用许可保护。工作台与旧 VideoFusion 目录均不是 Git 仓库；本轮修改前副本保存于系统临时目录。

## 已复现和修复

1. 原 keying AppleScript 查询在真实剪映窗口返回 -1723：过滤条件作用到了计数结果。修复括号与字符串引号后，只读 `_elem_count` 返回 1，`_elem_pos` 返回 (1340, 954)。
2. 原辅助函数定位 window 1，可能命中无名窗口；改为窗口“剪映专业版”。
3. 原辅助函数仅匹配英文 error，可能把中文 AX 错误当作成功；修复涉及的 press/count/position/prefix 路径。
4. Swift 鼠标事件子进程失败原本未检查；现失败会抛错，并使用独立临时目录保存脚本，不共享固定 /tmp 文件。
5. 补充 Callable 导入。
6. `test_handoff.py` 的幂等重校验离开了假视频 ffprobe mock 范围；扩展 mock 生命周期，未削弱生产校验。
7. 旧队列测试要求重启后自动重新执行未完成的 UI 作业，违背当前防重复导入保护。更新为 recovery_blocked，并验证原 job ID、进度、证据持久化及重复入队不重放。生产队列恢复逻辑未修改。

## TDD 证据

用户旅程：一次生产请求只能驱动正确剪映窗口；查询或点击失败必须如实报错，不能误报成功或无限等待解析错误。

- RED：新增 `test_jianying_ax_helpers.py` 8 个测试，初跑失败 9 个断言（含子用例）。实机只读查询同时复现 -1723。
- GREEN：8 个新增测试通过；实机只读 query 返回 1 与坐标。
- 回归：cutout 88 项通过，无跳过；Factory 28 项通过。
- 初跑真实 VFR 测试使用默认 ffmpeg 时 SIGILL；改用本项目现有 `cutout/build/runtime` 置于 PATH 前端，真实 VFR 与 MOV Alpha 用例均通过。未安装或替换媒体工具。
- 未安装 coverage 模块，未测得覆盖率，不声称达到 80%。

## 实际运行的命令

在 `cutout` 下：

```sh
PATH="$PWD/build/runtime:$PATH" PYTHONPATH=server:tests .venv/bin/python -B -m unittest test_jianying_ax_helpers test_jianying_ui_matting test_jianying_ui_matting_reliability test_jianying_rpa_server_contract test_jianying_live_runtime test_mov_alpha_compat test_matting_queue test_handoff test_automatic_jianying_handoff -v
```

结果：88 tests / OK。日志 `/private/tmp/vf-final-regression-20261125.log`。

在 `factory/backend` 下：

```sh
PYTHONPATH=.:tests .venv/bin/python -B -m unittest test_videofusion_source_queue test_videofusion_runtime test_videofusion_native_bootstrap -v
```

结果：28 tests / OK。日志 `/private/tmp/vf-factory-regression-20261125.log`。

## 仍未验证

- 本次真实点击回执、run/queue ID：无（权限拦截，未创建）。
- 当前截图仅显示既有测试片段在真实轨道上，不能证明本轮按钮自动导入成功。
- 精细效果下拉选中及读回：未验证，现有坐标点击不能证明选中了“精细”。
- 600 秒后的真实导出、1080p60/一键超清读回、源绑定像素蒙版与 Alpha 成品：未产生本次新证据。
- 审核/BG01/合成/质检：无本次新产物。
- 磁盘修改未通过重启部署，不能声称原运行进程已加载修复；末次服务已离线。

真实流程需获得生产点击权限并恢复工作台服务后再验证；不得通过直接 POST、数据库修改、伪造回执或质量通过来替代。

## 2026-11-26 07:23 UTC 后：真实授权按钮验证（更新）

前文“权限拦截、未点击”仅描述之前一轮，不再代表本次操作。本次用户直接授权目标资产真实运行，并要求不绕过质量与费用许可。

### 真实操作与回执

- 通过 3100 素材库“原始视频”中精确 aria-label 按钮点击一次：`一键抠像与背景合成 ast-20261125024025913361-358460a6`。
- 点击时间：`2026-11-26T07:23:56.742Z`。
- 浏览器真实 POST：`/factory-api/api/assets/ast-20261125024025913361-358460a6/start-production`，HTTP 202，`accepted=true`、`status=QUEUED`、跳转 `/cutout`。
- task：`tsk-20261125015303166138-85a519a2`。
- queue：`review_queue-20261125063416948297-998c9c4f`（沿用既有身份，不是本次新建）。
- handoff：`a2ebb6de8fd4f65eaf4831a90abb8a223793d3cd484e5e7224b90e1adf5a84b7`。
- SHA256：`dc78c5f67a15a00b2bc986e42ef7fcd349936b1b4d245a38cd8134c125640005`，已对登记原片实际计算并一致。
- 回执仍保留旧 `jianying-independent-gru` backend_execution；不能将其当作本轮剪映执行或质量证明。

### 已验证的派发阻塞

- 原生 `/api/matting-queue` 仍为 `entries=[]`，没有本次 job ID、导入副本、结果或新 processing run。
- 只读 SQLite/当前源码 guard 检查：目标素材 retired/held=false、unknown_external=false、existing_cutout=false、busy=false，source-bound packet 有效。
- 排在前面的任务 `tsk-20261125015303062751-26460e32` 为 `DISPATCHING`、`VIDEOFUSION_NATIVE_RECEIPT_NOT_VISIBLE`、`dispatch_recovery_attempts=1`。
- `videofusion_source_queue.py` 当前 `_advance` 在该前序任务缺失原生回执且恢复次数已用完时返回，目标素材未获得派发机会。此处不能通过清空前序证据、直接 POST 原生队列或重新提交未知任务绕过。
- Factory PID 76938 启动于本地 2026-11-25 23:13:21；source queue 磁盘代码修改于 23:22:03，不能声称运行进程已加载当前磁盘全部修复。当前源码 SHA256 `2eb06714fe15e3eb3dd0757b5e16311a4fc5a76600f408b1d1bdc62430fb28da`。
- 未停止/重启工作台、剪映、Chrome 或影刀；未重发按钮、改数据库或清除历史失败。

### 原生窗口观察

REA Evidence `ev_ccea98457c8f251532f96ab49288d4275a7e04b9bdb84508d8d38270e5d91455`。已读取全部返回元数据并查看 PNG；AX 树限100节点且 truncated，不能据此断言完整窗口内容。截图显示既有 `vf_import_test_7649556002714422546.mp4`、时间线02、46秒片段，智能抠像未勾。它不是本次10秒目标原片导入成功的证据。

### 当前磁盘代码测试结果

- cutout 当前存在的6个目标测试模块：74 tests / OK，日志 `/private/tmp/vf-jianying-existing-regression-20261126.log`。
- 旧完整命令运行77项（含加载错误），3个模块 `test_mov_alpha_compat`、`test_matting_queue`、`test_handoff` 已不存在，报 ModuleNotFoundError；不再沿用旧88项结论。
- Factory source_queue/runtime/bootstrap：31 tests / OK，日志 `/private/tmp/vf-factory-authorized-regression-20261126.log`。包含当前磁盘旧引擎回执 canonicalization 的模拟用例，不等于生产进程已加载或真实执行成功。
- 本轮独立审查未取得结果；未将其作为验证证据。

### 当前验收

真实按钮/HTTP接收已验证；原生队列派发、目标原片时间线、精细下拉读回、600秒等待、真实1080p60导出、Alpha门禁、审核交接、背景和合成均未取得本轮成功证据。下一步必须先核对前序缺失原生回执的任务，保留其证据并通过受支持恢复流程处理；不把排队成功写成端到端成功。
