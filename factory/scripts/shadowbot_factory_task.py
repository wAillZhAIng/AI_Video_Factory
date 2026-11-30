"""User-owned Shadowbot code-module entry; no account or signature changes.

Resolve the Studio checkout from this source file or an explicit local setting.
"""
import importlib.util
import os
from pathlib import Path


def _load_factory():
    relative = Path("factory/backend/app/integrations/factory_shadowbot_chatgpt.py")
    root = Path(__file__).resolve().parents[2]
    if not (root / relative).is_file():
        value = os.environ.get("VIDEO_AUTOMATION_STUDIO_ROOT")
        if not value:
            marker = Path.home() / ".config/videoautomation-studio/root"
            value = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
        if not value or not Path(value).expanduser().is_absolute():
            raise FileNotFoundError("FACTORY_RPA_STUDIO_ROOT_MISSING")
        root = Path(value).expanduser().resolve()
    path = root / relative
    if not path.is_file():
        raise FileNotFoundError("FACTORY_RPA_HANDLER_MISSING", str(path))
    spec = importlib.util.spec_from_file_location("factory_shadowbot_consumer", path)
    if spec is None or spec.loader is None:
        raise ImportError("FACTORY_RPA_HANDLER_LOAD_FAILED")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def next_request(queue_dir=None):
    factory = _load_factory()
    # The Factory handler validates every claimed ticket against this same root.
    # Never poll a copied old-user path or the separate legacy video_auto queue.
    queue = factory.rpa_storage_root() / "rpa_queue"
    return factory.next_request(str(queue))


def generate_background(request_path):
    return _load_factory().main({"request_path": request_path})


def main(args):
    return _load_factory().main(args)
