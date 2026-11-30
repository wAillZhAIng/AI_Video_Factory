# 真实执行模式修复验证记录

日期：2026-11-16。需求直接来自本轮用户，无外部计划文件。目录不是 Git 仓库，未初始化仓库或创建提交。本记录由 README 的“真实执行修复验证记录”链接引用，不覆盖旧文档。

## 用户旅程与实现

- 双击或 `studio.py start` 始终真实执行，`--live` 仅兼容旧命令，不再需要。
- 正式后端入口覆盖遗留 mock/dry-run 环境；显式构造的测试配置仍可隔离 Provider。
- 双击脚本打开页面前用 `studio.py verify` 检查真实执行字段，不只检查 HTTP 在线。本机验收请求绕过系统及环境代理。
- 新任务队列可运行，但历史自动恢复、外部恢复关闭；费用许可、登录、依赖、审核检查不变。
- 关闭恢复时，启动前审核包和启动后才导出的旧审批均不自动续跑。本次启动后的新审核、重新审核可交接；主动 `/import` 保留原行为。

实现位置：`studio.py`、`../启动3100工作台.command`、`factory/backend/app/config.py`、`app/main.py`、`app/integrations/videofusion_import.py`。没有修改前端来隐藏状态，也没有硬编码 Execution READY。

## RED 证据

命令均使用本项目 `factory/backend/.venv/bin/python -B`：

1. 根目录 `-m unittest discover -s tests -v`：初次 `Ran 20 tests`，`FAILED (failures=6, errors=8)`。默认模式断言 `'true' != 'false'`，旧脚本缺少 verify，verifier 尚未实现。
2. backend 目录 `-m unittest discover -s tests -p test_runtime_execution.py -v`：初次 `Ran 4 tests`，`FAILED (failures=2, errors=1)`。health 返回 mock、默认 dry-run 为 true，正式 loader 尚未实现。
3. 根测试中单独运行 `test_execution_verifier_never_uses_system_or_environment_proxy`：真实本机测试 HTTPServer 在线，但代理导致验收失败，`Ran 1 test / FAILED (failures=1)`。改用无代理 opener 后通过。
4. 后端单独运行 `test_paused_recovery_skips_existing_approval_but_accepts_new_or_changed_packets`：关闭恢复仍导入旧文件，实际 `FAILED (failures=1)`。快照修复后通过。
5. 扩展同一用例模拟启动时间 1000，随后落盘新审核 1001 和迟到旧审核 999；实际再次 `FAILED (failures=1)`。补充原始 `reviewed_at` 筛选后通过，并增加时间类型、非有限数、超大整数、256 KiB 读取上限测试。

## GREEN：50 项针对性测试

| 保证 | 测试目标 | 项数 | 结果 |
| --- | --- | ---: | --- |
| 默认真实执行、旧环境及别名、验收和代理、双击入口失败路径、维护锁 | 根 `tests/` | 21 | PASS |
| 正式模式/HTTP 健康、旧审核/迟到旧包隔离、新审批及重新审核、时间边界 | `test_runtime_execution` | 7 | PASS |
| 主动导入、绑定、许可、幂等及真实队列，不派发 Provider | `test_videofusion_admission` | 10 | PASS |
| 默认配置、采集持久化及迁移 | `test_collector_persistence` | 7 | PASS |
| 真实执行与自动恢复暂停独立 | `test_web_only_recovery.WebOnlyRecoveryTests.test_recovery_pause_preserves_execution_settings_without_starting_any_recovery` | 1 | PASS |
| 阶段依赖及就绪缓存不被绕过 | `test_stage_only_production.StageReadinessTests` | 4 | PASS |

最终根测试实际执行 `factory/backend/.venv/bin/python -B -m unittest discover -s tests -v`，输出 `Ran 21 tests / OK`。

最终后端命令在 `factory/backend` 执行，以临时数据库、存储及交接目录隔离现场：

```sh
.venv/bin/python -B - <<'PY'
import os
from pathlib import Path
import sys
import tempfile
import unittest
sys.path.insert(0, str(Path('tests').resolve()))
with tempfile.TemporaryDirectory() as temporary:
    root = Path(temporary).resolve()
    os.environ.update(DATABASE_URL='sqlite:///' + str(root / 'fixture.db'), STORAGE_ROOT=str(root / 'storage'),
        VIDEOFUSION_APPROVED_ROOT=str(root / 'approved'), VIDEOFUSION_COMPLETED_ROOT=str(root / 'completed'),
        FACTORY_MANAGE_VIDEOFUSION='0')
    suite = unittest.defaultTestLoader.loadTestsFromNames([
        'test_runtime_execution', 'test_videofusion_admission', 'test_collector_persistence',
        'test_web_only_recovery.WebOnlyRecoveryTests.test_recovery_pause_preserves_execution_settings_without_starting_any_recovery',
        'test_stage_only_production.StageReadinessTests'])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
PY
```

实际 `Ran 29 tests in 5.453s / OK`。另 `zsh -n ../启动3100工作台.command` 语法通过。未提交真实付费请求。

## 实际运行验收

修复前设置页 Execution BLOCKED，health 的 dry-run=true、production_execution_enabled=false。重启前生产队列 IDLE，抠像队列仅 1 条 approved、无运行中任务。

停止旧进程最初被权限保护拒绝；用户在确认对话明确选择“允许重启（推荐）”后，才正常停止 PID 81281 及其工作台子进程。随后实际运行 `zsh ../启动3100工作台.command`，不附加 --live。

`studio.py verify` 成功输出“工作台已处于真实执行模式。”；新 health 为 integration、dry-run=false、production_execution_enabled=true、automatic_recovery_enabled=false、external_recovery_enabled=false、worker=recovery_paused。数据库身份与重启前相同。

实际设置页快照与截图显示 **Execution READY / 真实执行模式；检查未执行业务**。没有启动采集、历史补跑或付费生产。现场独立的 **RPA_PROBE_STALE / WAITING_MANUAL** 是无费用影刀探针过期，未篡改为 READY。

点击设置页“检查”被权限保护拒绝，因此未点击成功；页面导航、快照/截图及只读 HTTP 验收完成。未点击“保存设置”。

## 已知限制与扩大回归

- 覆盖率命令 `.venv/bin/python -B -m coverage --version` 报 `No module named coverage`；未安装额外依赖，未量化或声称达到 80%。
- 完整 `test_stage_only_production.py` 有 5 个错误：测试替身 MemoryRepository 缺少 execution_disabled。完整 `test_collector_autostart.py` 有 1 个失败、2 个错误：历史恢复预期及缺少 queued_task_ids/status 返回字段。
- 为区分模式改动，在独立临时数据库进程中将 Settings 的 dry-run 默认临时还原 true、将正式 loader 替换为旧 Settings() 语义，再运行上述两组：`Ran 27 tests / FAILED (failures=1, errors=7)`，复现相同 8 项问题。未改写生产文件。这不是完整旧版本源码回归，仅证明旧模式语义下同样复现。
- 未运行后端全部测试、真实付费生产或发布端到端测试。

## 证据保留

无 Git 仓库，故无检查点提交或 PR。若以后迁入 Git/压缩提交，可引用本记录中的 RED、GREEN 和现场验收，不应删除失败及未测覆盖率说明。
