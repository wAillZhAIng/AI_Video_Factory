# AI Video Factory

中文视频生产控制台：Next.js + FastAPI + SQLAlchemy / SQLite。源码、数据库迁移、Provider/Adapter、RGB/Alpha 抠像与独立合成工作流保留；业务数据与源码分离。

**先区分两件事：控制台启动，不等于真实视频生产环境已经就绪。** 新目录不附带生产 Task、Run、Asset、Review、账号登录、模型或历史成片；不会靠 Mock 数据冒充真实结果。

## Docker 快速启动（Mac / Windows）

前提：已安装并运行 Docker Desktop，Windows 使用 WSL2/Linux containers；可正常下载基础镜像和 npm/pip 依赖。

```text
git clone https://github.com/willzhang35929924-ui/AI_Video_Factory.git
cd AI_Video_Factory
docker compose up -d
```

如果部署改动尚在验收分支、未合并 `main`，克隆时需加 `--branch docker-cross-platform-20261104`；先确认目录中存在 `compose.yaml`。

打开 http://localhost:3000/dashboard。首次会构建镜像；用 `docker compose ps` 检查两项服务均 healthy。

- 默认空库、integration + dry-run，关闭生产/外部任务恢复。
- 数据库和素材使用命名卷；不自动挂载宿主机业务库或 Chrome Profile，也不把本机 `.env` 注入容器。
- 影刀、VidBee、ComfyUI、旧采集/视频引擎及模型 **不在镜像中**。当前默认不是全链路生产部署。
- 仅绑定本机地址；没有完成公网认证/隔离，不要直接暴露到互联网。
- 停止用 `docker compose stop`；移除容器用 `docker compose down`。**不要加 `-v`，否则会删除数据卷。**

详见 [Mac / Windows Docker 部署教程](docs/docker-deployment.md)：端口冲突、备份升级、数据库保护、RPA/VidBee/ComfyUI 边界、GPU 差异、验收与排障。

此配置不承诺“任何机器零 bug”；必须以镜像构建、CI 和对应机器的实际验收结果为准。

## 原生部署（现有桌面生产环境）

旧环境正在运行任务时不要在原目录初始化、切换模式或直接重启。以下用于**新目录**；已有依赖与私有配置不要覆盖。

Mac / Linux：

```bash
python3 -m venv backend/.venv
backend/.venv/bin/python -m pip install -r backend/requirements.txt
cd frontend
npm ci
npm run build -- --webpack
cd ..
cp .env.example .env
cp backend/.env.example backend/.env
cp config.example.yaml config.yaml
backend/.venv/bin/python scripts/init_factory.py --confirm-create
backend/.venv/bin/python scripts/factory_launcher.py check
backend/.venv/bin/python scripts/factory_launcher.py start
```

Windows 原生方式使用 `backend/.venv/Scripts/python.exe` 和 `scripts/windows/` 中的配置/启动脚本；不是把上述 Unix 命令原样粘贴到 PowerShell。Windows 默认 acceptance，正式切换必须显式确认，且不能与 Mac 同时消费同一生产队列。

原生启动器网页：http://127.0.0.1:3000/dashboard；后端：http://127.0.0.1:8000/docs。

停止只由本启动器拥有的服务：

```text
backend/.venv/bin/python scripts/factory_launcher.py stop
```

初始化只创建不存在的新库，运行 Alembic 并建立默认项目/设置，不导入示例任务。已有数据库、残留 sidecar、符号链接和越界路径会拒绝；不要调用 Mock reset 清库。

## 外部引擎与私有配置

控制台可独立启动；真实采集、Prompt、RPA、质量分析与视频处理仍通过 Adapter 调用外部引擎，未被此次 Docker 化重写：

- `LEGACY_TIKTOK_AUTO_ROOT / LEGACY_TIKTOK_AUTO_PYTHON`：旧采集引擎与独立 Python 环境、真实 Chrome Profile 和生产规则。
- `LEGACY_VIDEO_AUTO_ROOT / LEGACY_VIDEO_AUTO_PYTHON`：旧视频/Prompt/RPA 引擎与独立 Python 环境。
- `QUALITY_PYTHON`：相应质量分析环境。
- ComfyUI API、Factory 节点、模型、VidBee、影刀与 HubStudio：按功能单独配置、核验登录、权限、路径和费用。

配置文件：

- `.env`：本机服务密钥，不放入 `NEXT_PUBLIC_*` 或镜像。
- `backend/.env`：模式、旧引擎路径、SQLite 和 storage 位置。
- `config.yaml`：私有发布/Description 配置，默认不应自动公开发布。
- `config/launcher.local.json`：本机端口/路径；仅提供模板，不随仓库分发真实配置。
- 可选 `config/development.local.json`：本机账号/设置映射，必须自行创建、核实并保持不入库。

原生新库可显式导入本机配置；不会恢复账号登录、授权或历史资产：

```text
backend/.venv/bin/python scripts/init_factory.py --local-config config/development.local.json --confirm-create
```

Docker 不自动导入上述私有文件，也不会把宿主机 venv、Windows exe 或 macOS app 变成 Linux 可执行程序。

## 目录

```text
compose.yaml          空库控制台部署
docker/               镜像和安全启动入口
frontend/             页面、组件、API、前端测试、依赖锁文件
backend/app/          API、模型、Service、Adapter
backend/migrations/   显式数据库迁移
backend/tests/        测试；Mock 仅供测试/显式演示
comfy_nodes/          Factory 自定义节点
workflows/            RGB/Alpha 与独立合成 API 工作流
scripts/              原生初始化/启动、Docker 只读验收、跨平台工具
config/               脱敏模板；*.local.* 为私有配置
docs/                 部署教程
```

## 验证

```bash
cd backend
PYTHONPATH=.:tests .venv/bin/python -m unittest discover -s tests -v
.venv/bin/python -m pip check
cd ../frontend
npm run check
```

Docker 新空库只读验收：`python3 scripts/docker_smoke.py`（不是生产测试，不会提交任务）。GitHub CI 配置见 `.github/workflows/docker-console.yml`，实际是否通过以 Actions 运行结果为准；Mac/Windows 实机和外部引擎必须另外验收。
