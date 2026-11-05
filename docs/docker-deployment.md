# Docker 部署：Mac 与 Windows

## 先看支持边界

本 Compose 部署目标是：**在安装了 Docker 的新机器上启动空库控制台，提供页面、API、持久化存储和明确的依赖未就绪诊断。** 它不是把现有桌面生产环境复制进镜像，也不是“下载即能完成真实视频生产”的承诺。

| 能力 | 默认 Compose | 额外条件 |
| --- | --- | --- |
| Next.js 页面、FastAPI、SQLite、素材卷 | 包含 | Docker Desktop、可访问镜像及依赖下载源 |
| 空库初始化、同源 API、健康检查 | 包含 | 新命名卷；已有库不会被自动迁移或重置 |
| 真实账号、Chrome 登录、浏览器 Profile | 不包含 | 在受控桌面环境单独配置和核验 |
| TikTok_Auto、video_auto 旧引擎及 Python 环境 | 不包含 | 外部源码、依赖、私有业务配置 |
| 影刀 RPA、VidBee | 不包含 | 当前适配器依赖外部应用/消费者及本地文件契约 |
| ComfyUI、模型、自定义节点和 GPU 推理 | 不包含 | 计算环境单独部署并完成真实推理验收 |
| 付费请求、自动恢复、公开发布 | 不会因启动 Compose 而自动启用 | 必须另外完成依赖、身份、授权与安全验收 |

默认 `APP_MODE=integration`、`INTEGRATION_DRY_RUN=true`，关闭生产与外部任务恢复。**空列表及外部依赖 NOT_READY/缺失提示不等于容器启动失败，也不能把 health=healthy 当作真实生产 READY。**

## 1. 准备环境

### macOS

1. 安装并打开 [Docker Desktop for Mac](https://docs.docker.com/desktop/setup/install/mac-install/)，选择与 Intel / Apple Silicon 对应的版本。
2. 安装 Git；若使用 GitHub 的 ZIP 下载，也可以解压后在项目目录打开终端。
3. 确认 `docker version` 的 Client 和 Server 均可用、`docker compose version` 可用。

### Windows

1. 安装支持当前 Windows 版本的 [Docker Desktop](https://docs.docker.com/desktop/setup/install/windows-install/)，按官方说明启用 WSL2，并使用 **Linux containers**。
2. 安装 Git，在 PowerShell 或 WSL 终端进入项目目录。
3. 确认 `docker version` 的 Client 和 Server 均可用、`docker compose version` 可用。

两端建议先给 Docker 分配至少 4 GB 内存和足够的镜像构建空间；这只是控制台构建/启动起点，不是视频推理容量保证。这里无需在宿主机安装 Python、Node、FFmpeg；镜像负责这些控制台依赖。Docker Desktop 自身的系统要求以官方文档为准。

## 2. 获取代码并启动

```text
git clone https://github.com/willzhang35929924-ui/AI_Video_Factory.git
cd AI_Video_Factory
docker compose up -d
```

请先确认使用的分支已经包含 `compose.yaml`。若部署改动仍在验收分支、尚未合并 `main`，克隆时加 `--branch docker-cross-platform-20261104`；默认克隆旧 `main` 不会自动取得该改动。首次启动会自动构建镜像并下载依赖，不需要先复制任何 `.env`，也不需要手动创建数据库。源码更新后使用 `docker compose up -d --build`，仅 `up -d` 不保证重建已有镜像。

默认打开：

- 页面：http://localhost:3000/dashboard
- 同源 API 健康检查：http://localhost:3000/factory-api/api/health
- OpenAPI JSON：http://localhost:3000/factory-api/openapi.json （后端自身未映射宿主机端口；交互式 `/docs` 未专门适配此代理前缀）

`up -d` 返回表示容器已被创建/启动，不代表应用已完成初始化。检查：

```text
docker compose ps
docker compose logs --tail=100 backend frontend
```

若 Compose 版本支持等待，可使用：

```text
docker compose up -d --wait --wait-timeout 180
```

应看到 backend 和 frontend 均 healthy；frontend 健康检查会实际经过代理读取 backend，而非只探测静态页面。

### 端口冲突

本机已有生产控制台时不要停掉它来试验新容器。可以使用独立 Compose project 和端口。

Mac / WSL：

```bash
FACTORY_WEB_PORT=3100 docker compose -p factory-acceptance up -d --build
```

Windows PowerShell：

```powershell
$env:FACTORY_WEB_PORT = "3100"
docker compose -p factory-acceptance up -d --build
```

随后访问 http://localhost:3100/dashboard。后续所有管理命令都应保留相同的 `-p factory-acceptance` 以及端口设置。不同 project 使用不同命名卷；不要把试验容器接到真实业务数据卷。

## 3. 数据、安全和停止

- `factory-data` 持久卷：`/app/data/factory.db` 及 SQLite 关联文件。
- `factory-storage` 持久卷：`/app/storage`，包括后续产生的媒体与证据。
- 同一 project 中 `down` 后再次 `up` 会复用原卷；数据库不会因容器重建而被主动清空。
- **不要运行 `docker compose down -v`，这会删除本项目数据卷。** CI 中使用该命令只因为 CI 数据是一次性空库。
- 不要运行多份 backend 共享一个 SQLite 卷；当前实现不是多副本/多写入者架构。
- 仅将页面端口绑定宿主机 `127.0.0.1`，后端不直接发布端口。**项目不是已完成公网认证和租户隔离的 SaaS，不要直接改成 `0.0.0.0` 或暴露到互联网。**
- 构建上下文排除 `.env`、数据库、媒体、备份、日志、Profile 与本机 local 配置。镜像不应含账号 Cookie、密钥或已有业务数据。
- 两个服务均以非 root 用户运行；日志设置轮转；后端单 worker；启动入口使用 Python，不依赖宿主机 shell/可执行位/CRLF 差异。

停止但保留容器与卷：

```text
docker compose stop
```

继续启动：

```text
docker compose start
```

删除容器和网络但保留卷：

```text
docker compose down
```

### 备份与升级

以下仅针对本 Compose project，不是宿主机原有生产库。先确认没有活动任务并受控停止；复制整个数据目录，不能只复制正在写入中的 `.db`：

```text
docker compose stop
docker compose cp backend:/app/data ./factory-backup-data-001
docker compose cp backend:/app/storage ./factory-backup-storage-001
docker compose start
```

每次备份使用新的目标目录，并核实备份可读；备份目录含业务信息，不要提交 Git。建议另存于源码目录之外。

已有库的迁移**不是**启动入口的自动行为。如果升级后提示 `EXISTING_DATABASE_NEEDS_EXPLICIT_MIGRATION`：

1. 停止容器，完成并核实备份，阅读版本迁移说明。
2. 构建新镜像：`docker compose build --pull`。
3. 在明确同意迁移该卷后，执行：

   ```text
   docker compose run --rm --no-deps --entrypoint python backend -m alembic upgrade head
   ```

4. 执行 `docker compose up -d --wait` 并检查健康、数据和业务配置。

迁移失败时不要删除数据库、WAL 或 journal 来“修复”。回退应用版本可能同时需要恢复对应版本的数据库；不要把旧镜像直接连到已升级但不兼容的库。

## 4. RPA、VidBee、ComfyUI 能否全部放进 Docker？

### 影刀 RPA：当前不能当作 Linux 服务直接装入此镜像

当前适配的是既有的影刀桌面消费者和已登录 ChatGPT 固定对话。Factory 通过文件请求、claim 和 response 协作；需要校验执行身份及绝对路径。它不是一个已经实现的无头图片生成 API。

仓库未提供可验收的 Linux 容器影刀消费者，也没有封装登录、验证码及桌面应用安装。不能通过写一个名为 `rpa` 的 Compose 服务就声称完成迁移。应先留在有授权、已登录的 Mac/Windows 桌面执行域；不要把整个 Chrome Profile 打进公共镜像，不要绕过登录/验证码/平台限制。

### VidBee：API 可连接不等于下载结果可用

远端桥接 Worker 调用旧项目的 VidBee 客户端，其 Automation descriptor 和 timeout 来自旧采集项目配置；Factory 本身没有一个已核验的通用 `VIDBEE_URL` 环境变量。具体协议、端口、认证及 Linux/headless 支持，需要检查外部客户端和官方实现后确认，不能猜测。

此外，适配器拿到下载路径后会在本地验证文件存在和来源。如果下载器在宿主机写文件，容器必须能按回执中的路径读到同一文件。只开放 API 端口无法解决素材可见性。当前默认保持在桌面执行域；未把未验证的第三方镜像列为受支持服务。

### ComfyUI：可作为单独的计算服务，但不能只改 URL

ComfyUI 的 API 适合独立部署；**当前 Factory Worker 不是纯远程文件传输客户端**：

- Worker 要能访问旧 `comfy_client/common` 模块、节点、模型和相应 Python 环境。
- 默认输入路径使用 `os.link`，源素材与 Comfy input 必须满足同文件系统硬链接条件。
- 合成图包含 RGB、Alpha 和背景的绝对路径；执行端必须能读取相同路径的文件。
- READY 的节点列表不等于模型完成过实际推理，仍需真实素材、全解码、质量与显存验收。

因此较合理的计算部署单元是“ComfyUI + 对应 Worker/旧模块 + FFmpeg + 模型/节点 + 统一媒体路径”，而不是单独启动一个 ComfyUI 镜像就算全链路支持。本次 Compose 没有虚构一个未经验证的 ComfyUI/GPU 服务。

GPU 区别：

- **Apple Silicon Mac**：Docker Desktop 中的 Linux 容器不能直接按宿主机 PyTorch MPS/Metal 的方式使用 Apple GPU。推荐先原生运行 ComfyUI，逐个验证节点的 MPS/CPU 兼容性；不能套用 NVIDIA CUDA Compose 配置。
- **Windows + WSL2 + 受支持 NVIDIA GPU/驱动/runtime**：可进一步验证 CUDA 计算容器，但不是任意 Windows/显卡都支持。需要另行固定 CUDA/PyTorch/节点版本、挂载路径并验收实际推理。
- 仓库当前没有可替代这些测试的 GPU/显存硬门禁；这里不承诺 CPU 性能、所有显卡或所有节点兼容。

### 推荐的后续架构

1. **现在可交付：容器控制台，桌面生产环境独立保留。** 不把容器控制台直接当作远程生产控制器。
2. **下一阶段：定义桌面执行代理和计算执行代理。** 显式传递任务身份、素材、授权边界、取消/暂停和幂等回执。
3. **再做全链路接入。** 在代理协议就绪前，不要通过共享卷、`host.docker.internal` 或 host networking 声称已经支持分布式生产。现有采集 CDP 预检还限定了 loopback 主机名，单改地址会被拒绝。

## 5. 验收范围与故障排查

新增单元测试覆盖首次建库、重启不重置、旧库拒绝自动迁移、损坏库/残留 sidecar/符号链接保护，以及前端仅允许固定 Compose backend 主机名、不开放任意代理目标。

本地检查记录（2026-11-04）：相关后端 65 项、此前端分支单元测试 105 项通过。前端测试复用了已有测试依赖，不等于已完成全新 `npm ci` 或锁定工具链的构建。本机没有 Docker，尚未执行实际镜像构建/Compose 启动、代理 WebSocket、Mac/Windows Docker Desktop 或真实生产验收；这些项目必须在发布为稳定支持前补齐。

`.github/workflows/docker-console.yml` 配置了 amd64 / arm64 的 GitHub Linux runner，构建并启动 Compose，检查页面、同源 API/WebSocket、空库、安全设置、重启和素材卷持久化。**提交了 CI 配置不等于 CI 已运行通过；应查看实际运行结果。** Linux CI 也不能代替 Mac/Windows Docker Desktop 和真实外部引擎的实机验收。

新空库环境可运行只读验收脚本（宿主机需另装 Python，常规启动不需要）：

```text
python3 scripts/docker_smoke.py
```

Windows 没有 `python3` 命令时使用 `py scripts/docker_smoke.py`。该脚本只适合全新验收卷：已有业务数据时会明确报“非空”，不会删除任何数据。

常见问题：

- `docker: command not found` / cannot connect：安装并启动 Docker Desktop，确认 Server 可用。
- 找不到 Compose 文件：确认进入包含 `compose.yaml` 的目录，并使用含此部署改动的版本。
- 端口占用：使用独立 project 和 `FACTORY_WEB_PORT`，不要结束未知进程。
- 镜像或 npm/pip 下载失败：检查网络、代理、磁盘与 registry 可用性；不要改用不明镜像或删除依赖锁文件来掩盖问题。
- backend unhealthy：看 backend 日志，检查卷权限、可用空间、数据库版本和残留 sidecar；不要清库。
- frontend unhealthy / 502：检查 backend 健康以及镜像是否按新配置重建；Compose 内不能把 backend 地址设成 frontend 容器自己的 `localhost`。
- 页面显示外部引擎未就绪：按上述边界安装并验收外部环境；这不是重新建库或关闭安全检查的理由。

**不作“零 bug”承诺。** 对当前交付应分别记录：代码测试、镜像构建、HTTP/WS、卷持久化、Mac/Windows 实机、真实生产和外部服务验收，未做的项目标为未验证，而不是一概写成支持。
