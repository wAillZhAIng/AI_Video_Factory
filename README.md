# AI Video Factory（Video Automation Studio）

一套面向短视频电商批量生产的**本机全自动视频工厂工作台**，覆盖：
**关键词采集 → 原片入库 → 剪映精细抠像（RGB + Alpha）→ 20 组视觉提示词生成 → 影刀/ChatGPT 自动生背景 → 方案 A 抠像后流式换脸 + 本地 FFmpeg 批量合成 20 条成片 → 质量核验与按日自动归档**。

仓库内只包含**纯净源码、跨平台安装/启动脚本与配置模板**，不含任何本地数据库、运行时缓存、个人账号状态、API 密钥或私有路径。

---

## 目录结构

| 模块 | 职责 |
| :--- | :--- |
| `studio.py` | 跨平台统一启动与校验入口（默认端口：工作台 `3100`、后端 `8100`、内置抠像服务 `8865`） |
| `factory/frontend` | Next.js 工作台界面（素材管理、剪映抠像队列、生产批次、背景与成片追踪） |
| `factory/backend` | FastAPI 生产调度中心、资产注册、串行队列、允许重复计费不卡死策略、按日自动归档 |
| `cutout/` | 内置剪映专业版精细抠像队列服务（原生 Swift AX 防卡死、每 2 条自动轮换草稿、Alpha 质量门禁） |
| `faceswap/` | 方案 A 抠像后流式换脸与人脸库引擎（单次人像分析缓存、30fps 换脸步进加速、双轮强化差异、手动上传 + 本地 AI 生脸） |
| `background_engine/` | 视觉模型 20 组场景提示词生成（支持无限次归档重试）与 ChatGPT / 影刀 RPA 队列协议 |
| `collector/` | 读取关键词/商品图、Chrome CDP 采集 TikTok、按规则筛选并交 VidBee / 授权下载器入库 |
| `factory/scripts/shadowbot_factory_task.py` | 影刀（ShadowBot）本机循环消费流程统一入口 |

---

## 一、新电脑前置软件准备（不同系统通用清单）

在克隆并运行本程序前，请先在新电脑上准备好以下基础环境与第三方客户端：

### 1. 基础运行时（必装）
- **Python 3.12+**（安装时 Windows 请勾选 *Add Python to PATH*）
- **Node.js 22+（含 npm）**
- **FFmpeg & FFprobe**（加入系统 `PATH`；macOS 可用 `brew install ffmpeg`，Windows 可用 `winget install Gyan.FFmpeg`）
- **Google Chrome**（用于登录 ChatGPT 固定生图对话，以及可选的 TikTok/达人精灵采集）

### 2. 第三方业务客户端与会员登录
1. **VidBee**：安装并启动本机 VidBee 客户端，用于原片下载交接（采集阶段使用）。
2. **影刀 RPA（ShadowBot）**：
   - 安装并登录本机影刀客户端；
   - 在影刀「应用管理」中新建一个独立后台循环应用，将代码模块入口指向本仓库的 `factory/scripts/shadowbot_factory_task.py`；
   - 在 Chrome 中登录你的 **ChatGPT** 账号，并新建/固定一个专门用于生成背景图的对话页面（复制该对话 URL，形如 `https://chatgpt.com/c/xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx`）。
3. **剪映专业版（JianyingPro）**：
   - 安装并登录具备「智能抠像（精细）」「一键超清」权限的剪映会员账号；
   - **macOS 权限要求**：在「系统设置 → 隐私与安全性」中，为启动工作台的终端（Terminal / iTerm2）及影刀授予 **辅助功能（Accessibility）** 与 **屏幕录制（Screen Recording）** 权限。
4. **ComfyUI（可选）**：
   - 当前默认生产链路使用**剪映专业版精细抠像**（发丝与透明通道质量最高），因此**不强依赖 ComfyUI 即可跑通全链路**；
   - 如果你在新电脑上安装了 ComfyUI，可保留作后续扩展（如本地换脸、自定义图像/视频工作流）。

> **关于跨平台（macOS vs Windows）的如实说明**
> - **核心工作台（`3100` 前端 + `8100` 后端）、采集（`collector` + VidBee）、提示词生成、影刀/ChatGPT 背景合成、FFmpeg 批量成片合成与自动归档** 均原生支持 **macOS 与 Windows**；
> - **剪映全自动 UI 抠像驱动**（`cutout/server/jianying_ui_matting.py`）当前基于 macOS 原生 Swift Accessibility API（`VideoFusion-macOS.app`），因此在 **macOS 上可实现 100% 无人值守剪映精细抠像**；在 **Windows** 上运行工作台时，可先用剪映桌面端导出透明/绿幕人像后通过工作台「素材」页手动导入进入全自动背景合成，或后续将 UI 驱动适配为 Windows UIAutomation。

---

## 二、一键安装依赖与初始化模板

### macOS / Linux
```sh
git clone https://github.com/wAillZhAIng/AI_Video_Factory.git
cd AI_Video_Factory
chmod +x setup-local.sh start-macos.command
./setup-local.sh
```

### Windows（PowerShell）
```powershell
git clone https://github.com/wAillZhAIng/AI_Video_Factory.git
cd AI_Video_Factory
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\setup-local.ps1
```

安装脚本会自动完成：
1. 为 `factory/backend`、`collector`、`cutout`、`background_engine` 创建各自独立的 `.venv` 并安装所需 Python 依赖；若本机已安装 Python 3.12+，自动初始化 `faceswap/.venv` 与 `faceswap/config.yaml` 并拉取本地换脸 ONNX 模型；
2. 在 `factory/frontend` 执行 `npm ci` 安装前端依赖；
3. 自动从 `*.example` 复制生成本地私有配置文件（`config.yaml` 与 `.env`，已列入 `.gitignore`，不会误提交）；
4. 自动写入 `~/.config/videoautomation-studio/root`，让影刀入口 `shadowbot_factory_task.py` 自动定位本机项目根目录。

---

## 三、填写本机 API 与客户端配置

安装完成后，只需填写以下 3 处本机私有配置即可开跑：

### 1. 视觉提示词 API & ChatGPT 固定生图对话（`background_engine/`）
- 编辑 **`background_engine/.env`**：
  ```dotenv
  VIDEO_AUTO_PROMPT_API_KEY=填写你的视觉大模型APIKey
  ```
- 编辑 **`background_engine/config.yaml`**：
  - `rpa_app_id`：填写你在影刀中创建的背景队列应用 ID
  - `rpa_chatgpt_url`：填写你在 Chrome 中已登录的固定 ChatGPT 对话链接（如 `https://chatgpt.com/c/...`）
  - `rpa_browser_download_dir`：填写 Chrome 默认下载目录（如 `~/Downloads`）
  - `prompt_api_base_url` / `prompt_api_model`：填写你的 OpenAI 兼容视觉模型接口地址与模型名（如 `qwen3.5-omni-plus`）

### 2. 根目录影刀与归档配置（`.env`）
- 编辑项目根目录 **`.env`**：
  ```dotenv
  STUDIO_SHADOWBOT_APP_ID=填写影刀应用ID
  STUDIO_SHADOWBOT_APP_NAME=AI Video Factory 背景队列
  STUDIO_SHADOWBOT_ENTRY_PATH=填写影刀中factory_task.py的本机绝对路径
  ASSET_VIDEO_ARCHIVE_ROOT=        # 留空默认归档到 ~/video/合成视频/YYYY-MM-DD/
  ASSET_VIDEO_ARCHIVE_TIMEZONE=America/Los_Angeles
  ```

### 3. 采集配置（`collector/`，如需自动采集 TikTok）
- 编辑 **`collector/.env`**：填写 `TIKTOK_AUTO_PRODUCT_VISION_API_KEY`、`TIKTOK_AUTO_SEMANTIC_VISION_API_KEY`；
- 编辑 **`collector/config.yaml`**：配置关键词数据源、筛选阈值、VidBee 接口与本机 Chrome CDP 调试端口（默认 `9322`）。

### 4. （推荐）开启无上限背景/提示词全自动策略
新环境首次运行前可执行一次：
```sh
# macOS / Linux
factory/backend/.venv/bin/python factory/backend/scripts/enable_unlimited_background.py --storage-root .runtime/storage

# Windows
factory\backend\.venv\Scripts\python.exe factory\backend\scripts\enable_unlimited_background.py --storage-root .runtime\storage
```
> 注：生产后端 `load_runtime_settings()` 默认已开启 `allow_duplicate_billing=True`（原则是不卡住，允许无上限重复计费重试），且全自动交接模式不设首张成片人工审核卡点。

---

## 四、启动与验收

### 1. 环境自检（不启动业务）
```sh
# macOS / Linux
python3 studio.py check

# Windows
python studio.py check
```

### 2. 一键启动工作台
- **macOS**：直接双击 **`start-macos.command`**（或在终端运行 `./start-macos.command`），就绪后自动打开 `http://127.0.0.1:3100/cutout`；
- **Windows**：直接双击 **`start-windows.bat`**（或在终端运行 `python studio.py start`），就绪后打开 `http://127.0.0.1:3100/cutout`；
- 保持终端窗口运行，需要停止时按 **`Control + C` / `Ctrl + C`** 即可。

### 3. 运行状态验收
```sh
python3 studio.py verify
```
返回 `工作台已处于真实执行模式。` 即表示前后端服务与真实执行链路均已就绪。

---

## 五、已内置的核心稳定性保障

- **全自动不卡死策略（`allow_duplicate_billing=True`）**：视觉提示词超时自动归档 `prompt_request.attempt-XXX.json` 并允许无上限重试，不因 `UNKNOWN_EXTERNAL_REQUEST` 锁死串行队列。
- **剪映防卡死改造**：用原生 Swift AX（含 `AXUIElementSetMessagingTimeout` + `swiftc -O` 二进制缓存）替代易阻塞的 AppleScript `entire contents` 遍历；每 2 条视频自动轮换新空白草稿；卡死自动探活并干净重启剪映；兼容 VFR 帧率及首尾帧出画场景。
- **影刀 SQLite 锁库热防崩溃**：影刀消费脚本查询 `factory.sqlite` 时启用 `15s busy_timeout` + 5 次退避重试，避免高并发合成写库时导致影刀进程意外退出。
- **归档安全**：所有成片自动做完整解码、时间轴与音轨校验，并带 SHA-256 校验副本自动归档至 `~/video/合成视频/YYYY-MM-DD/`。
