import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from fastapi import HTTPException

from app.domain import new_id, now
from app.integrations.process_runner import BASE_ENV_KEYS, ProcessRunner
from app.integrations.input_service import write_json
from app.integrations.legacy.video_adapter import LegacyPromptAdapter

STAGE_REQUIREMENTS = {
    "collector": {"Collector", "TikTok", "VidBee", "Storage", "Execution"},
    "analysis": {"Collector", "TikTok", "VidBee", "Storage", "Execution"},
    "download": {"Collector", "VidBee", "Storage", "Execution"},
    # There is intentionally one foreground boundary.  A source is cut out
    # only through the embedded Jianying Fine Matting queue; no readiness
    # branch may advertise, probe, or revive Comfy/RVM/local AI assets.
    "cutout": {"Jianying Fine Matting", "Configuration", "Quality", "Media Tools", "Storage", "Execution"},
    "person": {"Jianying Fine Matting", "Configuration", "Quality", "Media Tools", "Storage", "Execution"},
    "prompt": {"AI API", "Configuration", "Storage", "Execution"},
    "background": {"RPA", "Configuration", "Storage", "Execution"},
    "compose": {"VideoFusion Studio", "Configuration", "Quality", "Media Tools", "Storage", "Execution"},
    "quality": {"Quality", "Media Tools", "Storage", "Execution"},
}


def stage_requirements(stage, *, videofusion=False, jianying=False):
    """Return the fixed dependencies for the sole production route.

    ``videofusion`` and ``jianying`` remain accepted keyword arguments so
    older read-only callers do not fail at invocation time.  They are not
    feature switches: both technologies are mandatory for their respective
    stages and an old flag cannot select a retired execution engine.
    """
    del videofusion, jianying
    return set(STAGE_REQUIREMENTS[stage])


class ProductionReadiness:
    def __init__(self, settings, collector, vidbee, video, prompt=None, *, composition=None, jianying_only=False):
        self.settings, self.collector, self.vidbee = settings, collector, vidbee
        # Preserve the positional constructor shape while ensuring an old
        # Factory video/Comfy adapter cannot be reached from readiness.
        del video
        self.prompt = prompt
        self.composition = composition
        self.jianying_only = jianying_only
        self.cached = None
        self.checked = 0
        self.cache_scope = None
        self._cache_by_scope: dict[tuple, tuple[float, dict]] = {}
        self.config_generation = 0
        self.lock = asyncio.Lock()
        self._lane_locks = {
            "collector": asyncio.Lock(),
            "production": asyncio.Lock(),
            "compose": asyncio.Lock(),
            "full": asyncio.Lock(),
        }
        self.preparation_id = None

    def invalidate_model_config(self):
        self.config_generation += 1
        self.cached = None
        self._cache_by_scope.clear()

    async def queue_tiktok_preparation(self):
        if self.preparation_id:
            return self.tiktok_preparation(self.preparation_id), False
        async with self.lock:
            if self.preparation_id:
                return self.tiktok_preparation(self.preparation_id), False
            operation_id = new_id("browser")
            directory = self.settings.storage_root / "browser_preparation" / operation_id
            directory.mkdir(parents=True)
            result = {"operation_id": operation_id, "action": "prepare_tiktok", "status": "QUEUED", "created_at": now(),
                      "search_executed": False, "paid_requests": 0}
            write_json(directory / "request.json", result)
            write_json(directory / "result.json", result)
            self.preparation_id = operation_id
            return result, True

    def tiktok_preparation(self, operation_id):
        if not isinstance(operation_id, str) or not operation_id.startswith("browser-") or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for character in operation_id):
            raise ValueError("INVALID_BROWSER_PREPARATION_ID")
        path = self.settings.storage_root / "browser_preparation" / operation_id / "result.json"
        return json.loads(path.read_text())

    async def _prepare_vidbee(self):
        """Only the explicit restore action may open an installed download service."""
        health = await self.vidbee.readiness()
        if health.get("status") == "READY" or sys.platform != "darwin":
            return health
        app = next((path for path in (Path("/Applications/VidBee.app"), Path.home() / "Applications/VidBee.app") if path.is_dir()), None)
        if app is None:
            return {"status": "MISSING", "error_code": "VIDBEE_APP_MISSING",
                    "message": "本机尚未安装 VidBee；请安装官方 macOS 版后再次恢复采集环境。"}
        try:
            process = await asyncio.to_thread(subprocess.run, ["/usr/bin/open", "-g", "-j", "-a", str(app)],
                                             capture_output=True, timeout=10)
            if process.returncode:
                return {"status": "MISSING", "error_code": "VIDBEE_APP_OPEN_FAILED", "message": "VidBee 启动失败；请在 macOS 正常打开应用并处理系统提示后重试。"}
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                await asyncio.sleep(1)
                health = await self.vidbee.readiness()
                if health.get("status") == "READY":
                    return health
        except (OSError, subprocess.SubprocessError):
            return {"status": "MISSING", "error_code": "VIDBEE_APP_OPEN_FAILED", "message": "无法启动 VidBee；请检查本机安装或系统安全提示。"}
        return {**health, "error_code": "VIDBEE_AUTOMATION_NOT_READY",
                "message": "VidBee 已打开但 Automation API 尚未就绪；请检查应用的自动化服务配置，再点击检查。"}

    async def run_tiktok_preparation(self, operation_id):
        async with self.lock:
            directory = self.settings.storage_root / "browser_preparation" / operation_id
            result_path = directory / "result.json"
            initial = self.tiktok_preparation(operation_id)
            initial["started_at"] = now()
            write_json(result_path, {**initial, "status": "RUNNING"})
            response = directory / "browser-result.json"
            command = [str(self.settings.legacy_tiktok_auto_python), "-B", str(Path(__file__).with_name("legacy") / "browser_prepare_worker.py"),
                       "--legacy-root", str(self.settings.legacy_tiktok_auto_root), "--result", str(response)]
            try:
                root, python = Path(self.settings.legacy_tiktok_auto_root), Path(self.settings.legacy_tiktok_auto_python)
                for path, available, code, message in (
                    (root, root.is_dir(), "COLLECTOR_ROOT_MISSING", "采集程序目录不存在；请修正 backend/.env 的 LEGACY_TIKTOK_AUTO_ROOT"),
                    (python, python.is_file() and os.access(python, os.X_OK), "COLLECTOR_PYTHON_UNAVAILABLE", "采集 Python 不存在或不可执行；请修正 LEGACY_TIKTOK_AUTO_PYTHON 或恢复原虚拟环境"),
                    (root / "config.yaml", (root / "config.yaml").is_file(), "COLLECTOR_CONFIG_MISSING", "原采集配置不存在；请恢复该目录的 config.yaml，不要新建登录 Profile"),
                ):
                    if not available:
                        write_json(result_path, {**initial, "status": "FAILED", "finished_at": now(),
                            "error_code": code, "message": message, "missing_path": str(path),
                            "phase": "preflight", "recovery_hint": "修正此路径后再次点击恢复采集环境；任务和原登录数据不会删除。"})
                        return
                vidbee = await self._prepare_vidbee()
                process = await asyncio.to_thread(ProcessRunner().run, command, cwd=self.settings.legacy_tiktok_auto_root,
                                                  log_dir=directory / "logs", timeout_s=180)
                value = json.loads(response.read_text()) if response.is_file() else {"status": "FAILED",
                    "error_code": "BROWSER_PREPARE_TIMEOUT" if process.timed_out else "BROWSER_PREPARE_NO_RESULT", "message": "浏览器准备未返回完整检查结果；未启动业务"}
                if value.get("action", "prepare_tiktok") != "prepare_tiktok" or value.get("search_executed", False) or value.get("paid_requests", 0):
                    raise ValueError("BROWSER_PREPARATION_RESULT_INVALID")
                if value.get("status") not in {"READY", "WAITING_MANUAL", "FAILED"}:
                    raise ValueError("BROWSER_PREPARATION_STATUS_INVALID")
                value = {key: value[key] for key in ("action", "status", "error_code", "message", "phase", "missing_path", "recovery_hint", "profile_path", "page_url", "page_host", "page_title",
                    "readable_character_count", "navigation_routes", "navigation_retry_count", "visible_video", "positive_tiktok_page", "login_page", "search_executed", "paid_requests") if key in value}
                value["vidbee_status"] = vidbee.get("status", "MISSING")
                if value["status"] == "READY" and value["vidbee_status"] != "READY":
                    value.update(status="WAITING_MANUAL", phase="vidbee_service",
                                 error_code=vidbee.get("error_code") or "VIDBEE_AUTOMATION_NOT_READY",
                                 message="TikTok 原环境已恢复；" + vidbee.get("message", "VidBee 下载服务尚未就绪"))
                write_json(result_path, {**initial, **value, "finished_at": now(), "pid": process.pid or None, "exit_code": process.exit_code,
                    "duration_ms": process.duration_ms, "stdout_log_path": process.stdout_log_path, "stderr_log_path": process.stderr_log_path})
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                write_json(result_path, {**initial, "status": "FAILED", "finished_at": now(), "error_code": "BROWSER_PREPARE_" + type(exc).__name__.upper(),
                                        "message": "浏览器准备失败；错误类型=" + type(exc).__name__})
            finally:
                self.preparation_id = None
                self.cached = None
                self._cache_by_scope.clear()

    def _lane_for_stage(self, stage: str | None) -> str:
        if stage in {"collector", "analysis"}:
            return "collector"
        if stage == "compose":
            return "compose"
        if stage is not None:
            return "production"
        return "full"

    async def check(self, refresh=False, stage=None, task_id=None):
        if stage is not None and stage not in STAGE_REQUIREMENTS:
            raise HTTPException(422, "INVALID_PRODUCTION_STAGE")
        scope = (stage, task_id)
        if not refresh:
            cached_entry = self._cache_by_scope.get(scope)
            if cached_entry is not None and time.monotonic() - cached_entry[0] < 15:
                return cached_entry[1]
        lane_lock = self._lane_locks[self._lane_for_stage(stage)]
        async with lane_lock:
            if not refresh:
                cached_entry = self._cache_by_scope.get(scope)
                if cached_entry is not None and time.monotonic() - cached_entry[0] < 15:
                    return cached_entry[1]
            config_generation = self.config_generation
            stages = [stage] if stage else STAGE_REQUIREMENTS
            required = set().union(*(stage_requirements(
                name, videofusion=self.composition is not None, jianying=self.jianying_only
            ) for name in stages))
            checks = []
            if "Jianying Fine Matting" in required:
                checks.append({"name": "Jianying Fine Matting", **self._jianying_fine()})
            if "Configuration" in required:
                # The retired provider/model switches are deliberately not
                # consulted here.  Reaching this object already means the
                # fixed Jianying + automatic-background configuration loaded;
                # per-provider checks, where applicable, are added below.
                checks.append({"name": "Configuration", "status": "READY",
                               "message": "剪映精细抠像与自动背景合成配置已固定；旧 Comfy/本地 AI 设置已忽略"})
            if "VidBee" in required:
                checks.append({"name": "VidBee", **await self.vidbee.readiness()})
            if "TikTok" in required:
                checks.append({"name": "TikTok", **await asyncio.to_thread(self._tiktok)})
            if "Collector" in required:
                evidence = await asyncio.to_thread(self.collector.dry_run, task_id)
                try:
                    snapshot = await asyncio.to_thread(self.collector.rules)
                    failures = [row for row in evidence.get("checks", []) if not row.get("ok", row.get("status") == "READY")]
                    checks.append({"name": "Collector", "status": evidence["status"],
                        "message": "；".join(row.get("message") or row.get("error") or row["name"] for row in failures) if failures else
                            "Task 输入、旧环境、API 配置及产品图已只读检查" if task_id else "旧 Python、模块、Chrome、CDP 与生产配置已只读检查；产品图随 Task 校验",
                        "sha256": snapshot["sha256"], "input_checks": evidence.get("checks", []),
                        "frontend_node_required": False, "error_code": failures[0].get("error_code") if failures else None})
                except (OSError, ValueError, RuntimeError) as exc:
                    checks.append({"name": "Collector", "status": "MISSING", "message": "旧生产规则读取失败：" + type(exc).__name__,
                                   "error_code": "LEGACY_RULES_UNAVAILABLE", "input_checks": evidence.get("checks", []), "frontend_node_required": False})
            if self.composition is not None and "VideoFusion Studio" in required:
                native = await self.composition.readiness()
                checks.extend(native.get("metadata", {}).get("checks", []))
                if not any(row["name"] == "VideoFusion Studio" for row in checks):
                    checks.append({"name": "VideoFusion Studio", "status": "MISSING",
                                   "message": native.get("error_message") or "本地合成依赖检查失败"})
            if self.prompt and required & {"AI API", "RPA"}:
                legacy = await self.prompt.readiness(refresh=True) if refresh and "RPA" in required and isinstance(self.prompt, LegacyPromptAdapter) else await self.prompt.readiness()
                for row in legacy.get("metadata", {}).get("checks", []):
                    if row["name"] in {"AI API", "RPA", "Configuration"} and row["name"] in required:
                        if row["name"] == "Configuration" and any(check["name"] == "Configuration" for check in checks):
                            continue
                        checks = [check for check in checks if check["name"] != row["name"]]
                        checks.append(row)
            if "Quality" in required:
                checks.append({"name": "Quality", **await asyncio.to_thread(self._quality)})
            if "Media Tools" in required:
                checks.append({"name": "Media Tools", **await asyncio.to_thread(self._media_tools)})
            directory = self.settings.storage_root
            parent = directory if directory.is_dir() else directory.parent
            writable = parent.is_dir() and os.access(parent, os.W_OK)
            free = shutil.disk_usage(parent).free if parent.is_dir() else 0
            checks.append({"name": "Storage", "status": "READY" if writable and free > 1024**3 else "MISSING", "required": True,
                           "message": "可写且剩余空间大于 1 GiB" if writable and free > 1024**3 else "存储不可写或空间不足", "free_bytes": free})
            execution = self.settings.app_mode == "integration" and not self.settings.integration_dry_run
            checks.append({"name": "Execution", "status": "READY" if execution else "BLOCKED", "required": True,
                "message": "真实执行模式；检查未执行业务" if execution else "Factory 当前非真实执行模式；不会执行生产"})
            present = {row["name"] for row in checks}
            checks += [{"name": name, "status": "MISSING", "message": "依赖未返回可验证检查结果"} for name in sorted(required - present)]
            checks = [{**row, "required": row["name"] in required} for row in checks]
            missing = [row for row in checks if row["required"] and row["status"] != "READY"]
            result = {"ready": all(row["status"] == "READY" for row in checks if row["required"]),
                      "stage": stage, "task_id": task_id, "checks": checks, "checked_at": now(),
                      "status": "READY" if not missing else "WAITING_MANUAL" if any(row["status"] == "WAITING_MANUAL" for row in missing) else "MISSING",
                      "business_executed": False, "paid_requests": 0}
            if self.config_generation == config_generation:
                now_mono = time.monotonic()
                self.cached = result
                self.checked = now_mono
                self.cache_scope = scope
                self._cache_by_scope[scope] = (now_mono, result)
            return result

    @staticmethod
    def _jianying_fine():
        """Read only the embedded Jianying implementation contract.

        This is deliberately a local source/dependency probe rather than an
        RPA action.  Desktop accessibility and export-profile evidence are
        checked by the actual queued job, where the target source is known.
        """
        studio_root = Path(__file__).resolve().parents[4]
        cutout_root = studio_root / "cutout" / "server"
        expected = {
            "main.py": ("jianying-fine", "/api/matting"),
            "matting_queue.py": ("Jianying",),
            "handoff.py": ("automatic",),
            "jianying_ui_matting.py": (
                "FINE_MATTING_EXPORT_DELAY_SECONDS",
                "_activate_verified_fine_matting",
                "JIAN_YING_FINE_MODE_READBACK_NOT_SELECTED",
                "_set_export_profile",
            ),
        }
        missing = []
        try:
            for name, markers in expected.items():
                path = cutout_root / name
                text = path.read_text(encoding="utf-8")
                if not all(marker in text for marker in markers):
                    missing.append(name)
        except OSError:
            missing = list(expected)
        if missing:
            return {"status": "MISSING", "error_code": "JIANYING_RUNTIME_MISSING",
                    "message": "内嵌剪映精细抠像服务不完整：" + ", ".join(sorted(set(missing)))}
        return {"status": "READY", "error_code": None,
                "message": "内嵌剪映精细抠像服务、自动 Alpha 门禁与交接合约已就绪"}

    def _media_tools(self):
        executables, missing = {}, []
        for name in ("ffmpeg", "ffprobe"):
            executable = shutil.which(name)
            try:
                if executable and subprocess.run([executable, "-version"], capture_output=True, timeout=10).returncode == 0:
                    executables[name] = executable
                    continue
            except (OSError, subprocess.SubprocessError):
                pass
            missing.append(name)
        return {"status": "MISSING" if missing else "READY", "executables": executables,
                "error_code": "LOCAL_MEDIA_TOOLS_MISSING" if missing else None,
                "message": "缺少或无法运行 " + ", ".join(missing) + "；重新运行启动脚本自动恢复，然后继续原任务，无需重新上传" if missing else "ffmpeg / ffprobe 可运行"}

    def _quality(self):
        try:
            process = subprocess.run([str(self.settings.quality_python), "-B", "-c", "import cv2, numpy"],
                env={key: os.environ[key] for key in BASE_ENV_KEYS if key in os.environ}, capture_output=True, timeout=20)
            return {"status": "READY" if process.returncode == 0 else "MISSING", "message": "OpenCV / NumPy 可用" if process.returncode == 0 else "质检环境不可用"}
        except (OSError, subprocess.SubprocessError):
            return {"status": "MISSING", "message": "质检 Python 不可用"}

    def _tiktok(self):
        command = [str(self.settings.legacy_tiktok_auto_python), "-B", str(Path(__file__).with_name("legacy") / "readiness_worker.py"),
                   str(self.settings.legacy_tiktok_auto_root)]
        try:
            result = subprocess.run(command, cwd=self.settings.legacy_tiktok_auto_root,
                env={key: os.environ[key] for key in BASE_ENV_KEYS if key in os.environ}, capture_output=True, text=True, timeout=20)
            return json.loads(result.stdout) if result.returncode == 0 else {"status": "ERROR", "message": "TikTok 当前页面检查失败", "error_code": "TIKTOK_INSPECTION_FAILED"}
        except (OSError, ValueError, subprocess.SubprocessError):
            return {"status": "MISSING", "message": "现有 Chrome/CDP 检查无法执行；请查看 Collector 的 Python 与 CDP 检查", "error_code": "TIKTOK_ENVIRONMENT_UNAVAILABLE"}
