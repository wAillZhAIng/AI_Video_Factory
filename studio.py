#!/usr/bin/env python3
"""Launch this checkout in real execution mode; historical recovery stays paused."""
import argparse
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

urlopen = build_opener(ProxyHandler({})).open

ROOT = Path(__file__).resolve().parent
RUNTIME = ROOT / ".runtime"
# The workbench owns its Jianying RPA implementation.  Never start the older
# standalone VideoFusion checkout: it has a separate queue/data root and can
# silently put a cutout result where the Factory importer does not watch.
VIDEO_FUSION_ROOT = ROOT / "cutout"
LOCAL_KEYS = {"STUDIO_SHADOWBOT_APP_ID", "STUDIO_SHADOWBOT_APP_NAME", "STUDIO_SHADOWBOT_ENTRY_PATH",
              "STUDIO_NODE_BIN", "QUALITY_PYTHON", "ASSET_VIDEO_ARCHIVE_ROOT", "ASSET_VIDEO_ARCHIVE_TIMEZONE"}


def origins(frontend, backend, cutout):
    if len({frontend, backend, cutout}) != 3 or any(not 1024 <= p <= 65535 for p in (frontend, backend, cutout)):
        raise ValueError("Use three distinct local ports between 1024 and 65535.")
    return tuple(f"http://127.0.0.1:{p}" for p in (frontend, backend, cutout))


def local_environment():
    local = {}
    path = ROOT / ".env"
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key in LOCAL_KEYS:
                local[key] = value.strip().strip('"').strip("'")
    return {**local, **os.environ}


def settings(args):
    front, back, _ = origins(args.port, args.backend_port, args.cutout_port)
    env = local_environment()
    env.pop("VIDEOSTUDIO_MATTING_MODEL", None)
    return {**env, "APP_MODE": "integration", "INTEGRATION_DRY_RUN": "false",
            "AUTOMATIC_RECOVERY_ENABLED": "false", "PRODUCTION_RECOVERY_ENABLED": "true",
            "EXTERNAL_RECOVERY_ENABLED": "false", "FACTORY_MANAGE_VIDEOFUSION": "1",
            "VIDEOFUSION_COMPOSITION_ENABLED": "true",
            # The input mode and the executable engine have intentionally
            # different names.  The former selects the fine-matting action in
            # Jianying; the latter is the only local service Factory may
            # accept.  Keeping both explicit prevents an old GRU/RVM setting
            # from silently becoming a fallback.
            "VIDEOFUSION_MATTING_BACKEND": "jianying-fine",
            "VIDEOFUSION_EXPECTED_ENGINE": "jianying-ui-rpa",
            "FACTORY_VIDEOFUSION_ROOT": str(VIDEO_FUSION_ROOT), "VIDEOFUSION_PORT": str(args.cutout_port),
            "FRONTEND_ORIGIN": front, "FACTORY_API_ORIGIN": back, "NEXT_PUBLIC_API_URL": "/factory-api",
            "NEXT_PUBLIC_APP_MODE": "integration", "NEXT_PUBLIC_STUDIO_VIDEOFUSION_ONLY": "1",
            "DATABASE_URL": "sqlite:///" + str(RUNTIME / "factory.sqlite"),
            "STORAGE_ROOT": str(RUNTIME / "storage"), "FACTORY_STORAGE_ROOT": str(RUNTIME / "storage"),
            # One durable queue root for the embedded Jianying-only cutout
            # service.  Approved receipts are written separately below.
            "VIDEOSTUDIO_DATA_DIR": str(RUNTIME / "cutout"),
            "VIDEOFUSION_APPROVED_ROOT": str(RUNTIME / "approved"),
            "VIDEOFUSION_COMPLETED_ROOT": str(RUNTIME / "completed"),
            "ASSET_VIDEO_ARCHIVE_ROOT": env.get("ASSET_VIDEO_ARCHIVE_ROOT") or str(Path.home() / "video"),
            "LEGACY_TIKTOK_AUTO_ROOT": str(ROOT / "collector"),
            "LEGACY_VIDEO_AUTO_ROOT": str(ROOT / "background_engine"),
            "TIKTOK_AUTO_VIDEOFUSION_INBOX": str(ROOT / "collector" / "output" / "videofusion_inbox.json"),
            "TIKTOK_AUTO_DOWNLOADS_DIR": str(ROOT / "collector" / "downloads"),
            "PYTHONDONTWRITEBYTECODE": "1"}


def execution_ready(backend):
    try:
        with urlopen(backend + "/api/health", timeout=2) as response:
            health = json.load(response)
        return (isinstance(health, dict) and health.get("app_mode") == "integration"
                and health.get("integration_dry_run") is False
                and health.get("production_execution_enabled") is True)
    except (OSError, URLError, ValueError):
        return False


def _venv_python(root: Path) -> Path:
    return root / (".venv/Scripts/python.exe" if sys.platform == "win32" else ".venv/bin/python")


def checks(search_path=None):
    paths = {
        "Factory Python": _venv_python(ROOT / "factory/backend"),
        "VideoFusion Python": _venv_python(VIDEO_FUSION_ROOT),
        "VideoFusion server": VIDEO_FUSION_ROOT / "server/main.py",
        "Collector Python": _venv_python(ROOT / "collector"),
        "Background Python": _venv_python(ROOT / "background_engine"),
        "Next.js": ROOT / "factory/frontend/node_modules/next/dist/bin/next",
    }
    missing = [name for name, path in paths.items() if not path.is_file()]
    for name in ("node", "ffmpeg", "ffprobe"):
        if not shutil.which(name, path=search_path):
            missing.append(name)
    return paths, missing


FACESWAP_FILES = ("retinaface_10g.onnx", "arcface_w600k_r50.onnx", "fairface.onnx", "hyperswap_1a_256.onnx",
                  "xseg_3.onnx", "bisenet_resnet_34.onnx", "gfpgan_1.4.onnx")


def faceswap_note():
    """Non-blocking: the local face-swap stage is optional until its environment is installed."""
    root = ROOT / "faceswap"
    if not root.is_dir():
        return ""
    absent = [name for name in FACESWAP_FILES if not (root / "models" / name).is_file()]
    if not _venv_python(root).is_file() or absent:
        return "提示：本机换脸环境未就绪（faceswap/.venv 或模型缺失）；开启自动换脸时任务会暂停在换脸前。请运行 ./setup-local.sh。"
    return ""


def runtime_lease():
    """Share one stable inode with offline maintenance; never truncate its receipt."""
    RUNTIME.mkdir(exist_ok=True)
    if fcntl is None:
        # Windows fallback: lock the maintenance file via msvcrt without truncating.
        import msvcrt
        lock_path = RUNTIME / "maintenance.lock"
        fh = open(lock_path, "a+b")
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return fh
        except BaseException:
            fh.close()
            raise
    directory = os.open(RUNTIME, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open('maintenance.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('维护锁必须是独立普通文件')
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return os.fdopen(fd, 'r+')
    except BaseException:
        os.close(fd)
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "start", "verify"))
    parser.add_argument("--port", type=int, default=3100)
    parser.add_argument("--backend-port", type=int, default=8100)
    parser.add_argument("--cutout-port", type=int, default=8865)
    parser.add_argument("--live", action="store_true", help="兼容旧命令；现在始终真实执行")
    args = parser.parse_args(argv)
    try:
        env = settings(args)
    except ValueError as exc:
        parser.error(str(exc))
    if args.action == "verify":
        if execution_ready(env["FACTORY_API_ORIGIN"]):
            print("工作台已处于真实执行模式。")
            return 0
        print("工作台尚未就绪或不是当前真实执行版本；请检查启动日志。", file=sys.stderr)
        return 2
    media_tools = VIDEO_FUSION_ROOT / "build/runtime"
    node_bin = env.get("STUDIO_NODE_BIN")
    if node_bin and (not Path(node_bin).is_absolute() or not os.access(node_bin, os.X_OK)):
        parser.error("STUDIO_NODE_BIN must be the absolute path to an executable Node.js binary.")
    env["PATH"] = os.pathsep.join(filter(None, (str(Path(node_bin).parent) if node_bin else None,
                                              env.get("PATH"), str(media_tools))))
    paths, missing = checks(env["PATH"])
    missing.extend(str(p.relative_to(ROOT)) for p in
                   (ROOT / "collector/config.yaml", ROOT / "background_engine/config.yaml") if not p.is_file())
    if missing:
        print("尚未配置：" + "、".join(missing) + "。请按 README 安装本项目依赖。", file=sys.stderr)
        return 2
    note = faceswap_note()
    if note:
        print(note, file=sys.stderr)
    if args.action == "check":
        print("本项目运行依赖已找到。未启动采集或生产。")
        return 0
    RUNTIME.mkdir(exist_ok=True)
    children = []
    lease = None
    try:
        lease = runtime_lease()
        commands = [
            (ROOT / "factory/backend", [str(paths["Factory Python"]), "-B", "-m", "uvicorn", "app.main:app",
                                        "--host", "127.0.0.1", "--port", str(args.backend_port)]),
            (ROOT / "factory/frontend", [node_bin or "node", str(paths["Next.js"]), "dev", "--webpack",
                                         "--hostname", "127.0.0.1", "--port", str(args.port)]),
        ]
        for cwd, command in commands:
            children.append(subprocess.Popen(command, cwd=cwd, env=env))
        print(f"工作台：http://127.0.0.1:{args.port}/cutout（真实执行模式；历史任务自动恢复已暂停）", flush=True)
        while all(p.poll() is None for p in children):
            time.sleep(.5)
        return 1
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
        try:
            for child in reversed(children):
                child.wait()
        finally:
            if lease is not None:
                lease.close()


if __name__ == "__main__":
    raise SystemExit(main())
