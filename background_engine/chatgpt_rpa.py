from __future__ import annotations

import hashlib
import json
import re
import time
from urllib.parse import urlsplit
import uuid
from pathlib import Path

from common import command, file_hash, save_json
from shadowbot_chatgpt import fixed_chat_url as _legacy_fixed_chat_url

_GEMINI_FIXED_PATH_RE = re.compile(r"^(?:/u/\d+)?/app/[A-Za-z0-9_-]{8,64}/?$")


def fixed_chat_url(value: str) -> str:
    url = urlsplit(str(value or "").strip())
    if url.scheme == "https" and url.netloc == "gemini.google.com" and _GEMINI_FIXED_PATH_RE.fullmatch(url.path):
        return "https://gemini.google.com" + url.path.rstrip("/")
    return _legacy_fixed_chat_url(value)


def image_dimensions(path: Path) -> tuple[int, int]:
    result = json.loads(command(["ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "json", str(path)]))
    stream = result["streams"][0]
    return int(stream["width"]), int(stream["height"])


def require_rpa(config: dict) -> Path:
    fixed_chat_url(config["rpa_chatgpt_url"])
    queue = Path(str(config["rpa_queue_dir"])).expanduser().resolve()
    output = Path(str(config["output_dir"])).expanduser().resolve()
    if queue.parent != output:
        raise ValueError("rpa_queue_must_be_inside_output_dir: 使用output下的直接子目录")
    return queue


def prepare_background_image(entry: dict, job: dict, directory: Path, media: dict, config: dict) -> tuple[Path, dict]:
    state_path = directory / "background_image.json"
    image = directory / "background.png"
    fission_round = int(entry.get("fission_round") or 1)
    round_suffix = f"\n（第{fission_round}轮裂变新背景）" if fission_round > 1 else ""
    instruction = (f"请直接生成一张背景图片，单张静态实景摄影图，用于{entry['country']}市场的"
        f"{entry['keyword']}产品人像视频背景。画幅比例 {media['width']}:{media['height']}。"
        "画面中不要出现人物、手、产品、包装、品牌Logo、水印或文字；中央留出人物位置。"
        "不要生成视频、拼图或多张图片。场景要求：\n" + job["prompt"] +
        "\n避免以下内容：\n" + job["negative_prompt"] + round_suffix)
    base_identity = hashlib.sha256(json.dumps({"instruction": instruction, "app_id": config["rpa_app_id"]},
        ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    identity = base_identity
    state = json.loads(state_path.read_text()) if state_path.is_file() else {}
    if state and state.get("identity") != identity and state.get("base_identity") != base_identity:
        raise RuntimeError("rpa_background_context_changed: existing image and request preserved")
    if state and state.get("identity"):
        identity = state["identity"]
    if state.get("status") == "completed":
        if not image.is_file() or file_hash(image) != state["image_sha256"]:
            raise RuntimeError("rpa_background_missing_or_changed")
        image_dimensions(image)
        print(f"[RPA CACHE] 复用ChatGPT背景图 {image}", flush=True)
        return image, state
    queue = require_rpa(config)
    response_path = directory / "rpa_response.json"
    request_path = directory / "background_image_request.json"

    def _consume_response(expected_identity: str, expected_execution_id: str) -> tuple[Path, dict] | None:
        if not response_path.is_file():
            return None
        response = json.loads(response_path.read_text())
        if response.get("identity") != expected_identity or response.get("execution_id") != expected_execution_id:
            raise RuntimeError("rpa_response_identity_mismatch")
        if response.get("status") != "completed":
            state.update(status="failed", error=response.get("error", "rpa_failed"))
            save_json(state_path, state)
            return None
        raw = Path(response["image"]).resolve()
        if not raw.is_relative_to(directory.resolve()) or not raw.is_file():
            raise RuntimeError("rpa_image_outside_job_or_missing")
        image_dimensions(raw)
        partial = directory / "background.part.png"
        command(["ffmpeg", "-y", "-v", "error", "-i", str(raw), "-frames:v", "1", str(partial)])
        partial.replace(image)
        state.update(status="completed", image=str(image), image_sha256=file_hash(image),
                     conversation_url=response.get("conversation_url", ""))
        save_json(state_path, state)
        print(f"[RPA DONE] ChatGPT背景图已下载并校验 {image}", flush=True)
        return image, state

    if state and state.get("status") == "awaiting_desktop" and response_path.is_file():
        completed = _consume_response(identity, str(state.get("execution_id") or ""))
        if completed is not None:
            return completed
        if not config.get("_retry_background"):
            raise RuntimeError(str(state.get("error") or "rpa_failed"))
    if state and config.get("_retry_background"):
        if state.get("status") not in {"failed", "rejected", "stopped", "canceled", "cancelled"}:
            raise RuntimeError("rpa_retry_unconfirmed_task: 请先确认影刀流程停止和旧响应；不重发未确认请求")
        old_execution_id = state.get("execution_id")
        attempt = str(time.time_ns())
        state_path.replace(directory / f"background_image_attempt_{attempt}.json")
        for path in (request_path, response_path, directory / "rpa_ui_state.json",
                     directory / "rpa_submit_receipt.json", directory / "rpa_presubmit_checkpoint.json"):
            if path.exists():
                path.replace(directory / f"{path.stem}_attempt_{attempt}.json")
        if old_execution_id:
            for suffix in (".json", ".claim.json"):
                stale_ticket = queue / f"{old_execution_id}{suffix}"
                if stale_ticket.exists():
                    stale_ticket.unlink()
        instruction = f"{instruction}\n（重试 #{attempt[-6:]}）"
        identity = hashlib.sha256(json.dumps({"instruction": instruction, "app_id": config["rpa_app_id"]},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        state = {}
    if state and state.get("execution_mode") != "manual_workflow":
        raise RuntimeError("rpa_legacy_attempt_preserved: 旧CLI请求不会自动重发；确认已停止后显式--retry-background")
    if state:
        previous_request = json.loads(request_path.read_text())
        if previous_request.get("chatgpt_url", "").rstrip("/") != fixed_chat_url(config["rpa_chatgpt_url"]):
            raise RuntimeError("rpa_fixed_chat_changed_pending_request: 旧请求保留，不自动重发；请先确认旧流程状态")
    if not state:
        execution_id = uuid.uuid4().hex
        save_json(request_path, {"action": "generate", "identity": identity, "execution_id": execution_id,
            "instruction": instruction, "chatgpt_url": fixed_chat_url(config["rpa_chatgpt_url"]),
            "response_path": str(response_path.resolve()), "download_dir": str(directory.resolve()),
            "browser_download_dir": str(Path(str(config.get("rpa_browser_download_dir", Path.home() / "Downloads"))).expanduser().resolve()),
            "download_timeout_s": config.get("rpa_download_timeout_s", 120),
            "timeout_s": config.get("rpa_timeout_s", 600)})
        state = {"status": "awaiting_desktop", "identity": identity, "base_identity": base_identity,
                 "instruction": instruction, "request_path": str(request_path.resolve()),
                 "app_id": config["rpa_app_id"], "execution_mode": "manual_workflow", "execution_id": execution_id}
        save_json(state_path, state)
    execution_id = state["execution_id"]
    ticket = queue / f"{execution_id}.json"
    if not ticket.exists():
        save_json(ticket, {"identity": identity, "execution_id": execution_id,
                           "request_path": str(request_path.resolve())})
    print(f"[RPA DESKTOP] 本地任务={execution_id}；等待已运行的影刀桌面循环自动领取；不调用CLI", flush=True)
    deadline = time.monotonic() + float(config.get("rpa_manual_wait_s", 1800))
    last_report = 0.0
    while time.monotonic() < deadline:
        if response_path.is_file():
            completed = _consume_response(identity, execution_id)
            if completed is not None:
                return completed
            raise RuntimeError(str(state.get("error") or "rpa_failed"))
        if time.monotonic() - last_report >= float(config.get("progress_wait_interval_s", 15)):
            claimed = (queue / f"{execution_id}.claim.json").is_file()
            print(f"[RPA WAIT] {'影刀已领取，等待生成和下载' if claimed else '等待影刀客户端领取本地任务'}；Ctrl+C保留任务", flush=True)
            last_report = time.monotonic()
        time.sleep(float(config.get("rpa_poll_interval_s", 3)))
    raise RuntimeError("rpa_desktop_wait_timeout: 本地任务和浏览器保留，重跑接收原响应，不自动重新生成")
