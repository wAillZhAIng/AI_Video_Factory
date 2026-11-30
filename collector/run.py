from __future__ import annotations

import argparse
import fcntl
import os
import re
import time
from pathlib import Path

from src.browser import LoginRequired, VerificationRequired
from src.pipeline import NoKeywords, Pipeline
from src.tencent_docs import TencentDocsExportUnavailable, TencentDocsLoginRequired


def load_environment(root: Path) -> None:
    """Load only this project's optional .env; shell values always win."""
    path = root / ".env"
    if not path.is_file():
        return
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"invalid .env line {line_number}")
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"invalid .env variable name on line {line_number}")
        os.environ.setdefault(key, value.strip().strip("\"'"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Excel -> TikTok -> metrics -> download -> analysis")
    parser.add_argument("--config", type=Path, default=Path("config.yaml"))
    parser.add_argument("--watch", type=int, metavar="SECONDS",
                        help="automatically repeat normal collection after a successful pass, using current rules")
    parser.add_argument("--first-eligible", action="store_true", help="stop after the first verified VideoFusion source is saved")
    parser.add_argument("--smoke-url", help="process one real TikTok URL without bypassing search or verification")
    parser.add_argument("--archive-only", action="store_true", help="read the keyword source and archive existing videos; do not search, download, or analyze")
    parser.add_argument("--rescreen-downloaded", action="store_true", help="analyze saved local downloads and update screening outputs; no browser, downloads or ComfyUI")
    parser.add_argument("--video-id", default="", help="select one saved video for local rescreening")
    parser.add_argument("--context-id", default="", help="select the saved country/keyword/product-image context")
    parser.add_argument("--limit", type=int, default=1, help="maximum saved downloads to rescreen (default: 1)")
    parser.add_argument("--retry-semantic", action="store_true", help="explicitly retry an uncertain semantic API request; may incur charges")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    if args.watch is not None and (args.watch < 60 or args.archive_only or args.smoke_url or args.rescreen_downloaded):
        parser.error("--watch requires at least 60 seconds and normal collection mode")
    if args.first_eligible and (args.watch is not None or args.archive_only or args.smoke_url or args.rescreen_downloaded):
        parser.error("--first-eligible requires normal one-pass collection mode")
    if args.archive_only and args.smoke_url:
        parser.error("--archive-only cannot be combined with --smoke-url")
    if args.rescreen_downloaded and (args.archive_only or args.smoke_url):
        parser.error("--rescreen-downloaded is a separate action")
    if not args.rescreen_downloaded and (args.video_id or args.context_id or args.retry_semantic or args.limit != 1):
        parser.error("--video-id/--context-id/--limit/--retry-semantic require --rescreen-downloaded")
    if args.limit < 1:
        parser.error("--limit must be >= 1")
    try:
        config_path = (root / args.config).resolve()
        if not config_path.is_file():
            raise ValueError("collector configuration missing; copy config.example.yaml to config.yaml and configure it first")
        load_environment(root)
        with (root / ".pipeline.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("BLOCKER: another TikTok_Auto process is writing screening outputs")
                return 2
            while True:
                # Reload the operator's current rule file and keyword source each pass.
                pipeline = Pipeline(root, config_path)
                if args.rescreen_downloaded:
                    return pipeline.rescreen_downloads(args.video_id, args.context_id, args.limit, args.retry_semantic)
                pipeline.stop_after_first_eligible = args.first_eligible
                result = pipeline.run(args.smoke_url, archive_only=args.archive_only)
                if pipeline.eligible_limit_reached:
                    return 0
                if pipeline.stop_requested:
                    return 130
                if result != 0 or args.watch is None:
                    return result
                time.sleep(args.watch)
    except NoKeywords as exc:
        print(f"BLOCKER: {exc}")
        return 2
    except (LoginRequired, VerificationRequired, TencentDocsLoginRequired, TencentDocsExportUnavailable) as exc:
        print(f"BLOCKER: {exc}")
        return 3
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"BLOCKER: {exc}")
        return 2
    except KeyboardInterrupt:
        print("STOPPED: saved results retained; rerun resumes from cache")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
