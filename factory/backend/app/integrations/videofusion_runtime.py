"""Factory-owned VideoFusion worker and one-pass TikTok collection controls."""
import asyncio
import json
import logging
import os
import shutil
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from app.config import STUDIO_ROOT
from app.integrations.model_config import model_environment

LOG = logging.getLogger(__name__)
PORT = 8765


class VideoFusionRuntime:
    def __init__(self, settings):
        self.settings = settings
        self.enabled = (settings.app_mode == "integration"
                        and os.environ.get("FACTORY_MANAGE_VIDEOFUSION") == "1")
        self.collection_enabled = self.enabled and not settings.integration_dry_run
        self.port = int(os.environ.get("VIDEOFUSION_PORT", PORT))
        if not 1024 <= self.port <= 65535:
            raise ValueError("VIDEOFUSION_PORT must be between 1024 and 65535")
        # The workbench embeds the only supported cutout runtime.  Never
        # discover a sibling/home VideoFusion checkout here: doing so can send
        # a verified source to an unrelated queue and make Factory miss its
        # exported approval packet.
        self.root = (STUDIO_ROOT / "cutout").resolve()
        configured_root = os.environ.get("FACTORY_VIDEOFUSION_ROOT")
        if configured_root and Path(configured_root).expanduser().resolve() != self.root:
            raise ValueError("FACTORY_VIDEOFUSION_ROOT must be the embedded VideoAutomationStudio/cutout runtime")
        self.data_root = (STUDIO_ROOT / ".runtime" / "cutout").resolve()
        self.approved_root = (STUDIO_ROOT / ".runtime" / "approved").resolve()
        self.collector_root = settings.legacy_tiktok_auto_root.resolve()
        self.logs = settings.storage_root / "videofusion-runtime"
        self.inbox = Path(os.environ.get("TIKTOK_AUTO_VIDEOFUSION_INBOX") or
                          self.collector_root / "output" / "videofusion_inbox.json").expanduser()
        self.stop = asyncio.Event()
        self.collect_lock = asyncio.Lock()
        self.worker = None
        self.collector = None
        self.watch_task = None

    def start(self):
        if self.enabled:
            self.watch_task = asyncio.create_task(self._watch(), name="videofusion-local-worker")

    async def _watch(self):
        while not self.stop.is_set():
            try:
                self.logs.mkdir(parents=True, exist_ok=True)
                python = self.root / ".venv" / "bin" / "python"
                script = self.root / "server" / "main.py"
                bootstrap = Path(__file__).with_name("videofusion_native_bootstrap.py")
                def media_tool(name):
                    configured = os.environ.get("VIDEOSTUDIO_" + name.upper())
                    bundled = self.root / "build" / "runtime" / name
                    found = configured or (str(bundled) if bundled.is_file() else shutil.which(name))
                    if not found:
                        raise OSError(f"Local media tool missing: {name}")
                    return Path(found)
                ffmpeg, ffprobe = media_tool("ffmpeg"), media_tool("ffprobe")
                if not all(p.is_file() for p in (python, script, bootstrap, ffmpeg, ffprobe)):
                    raise OSError(f"Original VideoFusion runtime dependencies missing: {self.root}")
                env = {**os.environ, "VIDEOSTUDIO_DATA_DIR": str(self.data_root),
                       "VIDEOSTUDIO_FFMPEG": str(ffmpeg), "VIDEOSTUDIO_FFPROBE": str(ffprobe),
                       "VIDEOFUSION_MATTING_BACKEND": "jianying-fine",
                       "TIKTOK_AUTO_VIDEOFUSION_INBOX": str(self.inbox),
                       "TIKTOK_AUTO_DOWNLOADS_DIR": os.environ.get("TIKTOK_AUTO_DOWNLOADS_DIR", str(self.collector_root / "downloads")),
                       "VIDEOFUSION_APPROVED_ROOT": str(self.approved_root)}
                env.pop("VIDEOSTUDIO_MATTING_MODEL", None)
                with (self.logs / "cutout.log").open("ab") as output:
                    self.worker = await asyncio.create_subprocess_exec(
                        str(python), "-B", str(bootstrap), "--videofusion-root", str(self.root),
                        "--factory-storage-root", str(self.settings.storage_root), "--port", str(self.port),
                        "--web-dir", str(self.root / "web"), "--cutout-only", "--parent-pipe", cwd=self.root, env=env,
                        stdin=asyncio.subprocess.PIPE, stdout=output, stderr=output)
                if self.stop.is_set() and self.worker.stdin:
                    self.worker.stdin.close()
                await self.worker.wait()
                if not self.stop.is_set():
                    LOG.warning("VideoFusion worker exited (%s); see cutout.log", self.worker.returncode)
            except OSError as exc:
                LOG.warning("VideoFusion worker not ready: %s", exc)
            try:
                await asyncio.wait_for(self.stop.wait(), 10)
            except asyncio.TimeoutError:
                continue

    async def shutdown(self):
        self.stop.set()
        worker = self.worker
        if worker and worker.stdin and not worker.stdin.is_closing():
            worker.stdin.close()
        if self.watch_task:
            await self.watch_task
        # An explicit collection pass runs to its own checkpoint, even on web reload.

    def _collector_locked(self):
        import fcntl
        lock_path = self.collector_root / ".pipeline.lock"
        try:
            with lock_path.open("rb") as stream:
                try:
                    fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                return False
        except FileNotFoundError:
            return False

    def status(self):
        try:
            document = json.loads(self.inbox.read_text(encoding="utf-8"))
            entries = document.get("entries")
            count = (len(entries) if document.get("schema") == "tiktok-auto.videofusion-inbox.v1"
                     and isinstance(entries, list) else 0)
        except (OSError, ValueError, AttributeError):
            count = 0
        if not self.collection_enabled:
            return {"status": "DISABLED", "eligible_count": count}
        code = self.collector.returncode if self.collector else None
        if (self.collector and code is None) or self._collector_locked():
            return {"status": "RUNNING", "eligible_count": count}
        if self.collector:
            return {"status": "COMPLETED" if code == 0 else "BLOCKED" if code in (2, 3, 130) else "FAILED",
                    "eligible_count": count, "exit_code": code}
        return {"status": "IDLE", "eligible_count": count}

    async def collect_once(self):
        if not self.collection_enabled:
            raise HTTPException(409, "VIDEOFUSION_COLLECTION_DISABLED")
        async with self.collect_lock:
            status = await asyncio.to_thread(self.status)
            if status["status"] == "RUNNING":
                return status
            python = self.settings.legacy_tiktok_auto_python
            script = self.collector_root / "run.py"
            if not python or not Path(python).is_file() or not script.is_file():
                raise HTTPException(503, "TIKTOK_COLLECTOR_RUNTIME_MISSING")
            self.logs.mkdir(parents=True, exist_ok=True)
            environment = {**os.environ, **await asyncio.to_thread(model_environment, self.settings.storage_root, "collector")}
            with (self.logs / "collection.log").open("ab") as output:
                self.collector = await asyncio.create_subprocess_exec(
                    str(python), "-B", str(script), "--first-eligible", cwd=self.collector_root, env=environment,
                    stdin=asyncio.subprocess.DEVNULL, stdout=output, stderr=output,
                    start_new_session=True)
            return {"status": "RUNNING", "eligible_count": status["eligible_count"]}


def create_videofusion_collection_router(service):
    router = APIRouter(prefix="/api/integrations/videofusion", tags=["videofusion"])

    @router.get("/collection")
    async def collection_status():
        return await asyncio.to_thread(service.status)

    @router.post("/collection", status_code=202)
    async def collect_once(request: Request):
        if request.headers.get("origin") != service.settings.frontend_origin.rstrip("/"):
            raise HTTPException(403, "VIDEOFUSION_COLLECTION_ORIGIN")
        return await service.collect_once()

    return router
