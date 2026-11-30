from contextlib import asynccontextmanager
import asyncio
import hashlib
import json
from pathlib import Path
from zipfile import BadZipFile
from urllib.parse import unquote

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import FileResponse
from app.domain import audit, find, now
from app.history_retirement import blocked_ids, require_execution

from app.integrations.input_service import CollectorInputService, MAX_IMAGE_BYTES, MAX_UPLOAD_BYTES
from app.integrations.contracts import FactoryCollectorRules
from app.integrations.collector_review import create_collector_review_router
from app.integrations.collector_triage import create_collector_triage_router
from app.integrations.excel_mapping import worksheet_info
from app.integrations.production_rules import read_factory_rules, save_factory_rules


async def upload_body(request: Request, limit: int) -> tuple[bytes, str]:
    filename = unquote(request.headers.get("x-filename", ""))
    if not filename or Path(filename).name != filename or "\\" in filename or "\x00" in filename or len(filename) > 240:
        raise HTTPException(422, "请通过文件选择器上传文件")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > limit:
            raise HTTPException(413, "文件超过大小限制")
        payload.extend(chunk)
    return bytes(payload), filename


def create_input_router(collector_service, settings, production=None) -> APIRouter:
    service = CollectorInputService(collector_service, settings)

    def context_fingerprint(task):
        return hashlib.sha256(json.dumps(task["context"].get("task_context", {}),
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()

    def history_guard(state, task_ids):
        try:
            require_execution(state, task_ids=task_ids)
        except ValueError:
            raise HTTPException(409, "HISTORY_RETIRED") from None

    def save_start_intent(task_ids, status, **details):
        def change(state):
            history_guard(state, task_ids)
            for task_id in task_ids:
                task = find(state, "tasks", task_id)
                if status == "PENDING" and (task["status"] != "CREATED"
                        or any(run["task_id"] == task_id for run in state["runs"])):
                    raise HTTPException(409, "COLLECTOR_ALREADY_STARTED：检查期间任务已执行；未重新排队")
                previous = task["context"].get("collector_start_intent", {})
                task["context"]["collector_start_intent"] = {"stage": "collector", "status": status,
                    "requested_at": previous.get("requested_at") or now(), "updated_at": now(),
                    "context_fingerprint": context_fingerprint(task), **details}
                audit(state, "collector.start_intent", task_id, status + "：明确开始采集意图已保存", task_id)
        collector_service.repository.mutate(change)

    async def queue_created_collection(task_ids):
        if (not isinstance(task_ids, list) or not task_ids or len(task_ids) > 200
                or any(not isinstance(value, str) for value in task_ids)):
            raise HTTPException(422, "请选择 1–200 个尚未执行的关键词任务")
        task_ids = list(dict.fromkeys(task_ids))
        state = collector_service.repository.state()
        history_guard(state, task_ids)
        for task_id in task_ids:
            task = find(state, "tasks", task_id)
            if (task["status"] != "CREATED" or task["execution_mode"] != "integration"
                    or task["context"].get("local_cutout") or any(run["task_id"] == task_id for run in state["runs"])):
                raise HTTPException(409, "COLLECTOR_ALREADY_STARTED：仅排入尚未执行的原关键词任务，不重建或重跑")
        save_start_intent(task_ids, "PENDING")
        if production is None:
            error = {"code": "PRODUCTION_NOT_CONNECTED", "message": "任务已保存，但采集队列未连接"}
        else:
            try:
                queued = await production.start(task_ids, stage="collector")
            except HTTPException as exc:
                error = exc.detail if isinstance(exc.detail, dict) else {"code": str(exc.detail), "message": str(exc.detail)}
                if error.get("code") == "BATCH_ALREADY_ACTIVE":
                    checked = await production.readiness.check(refresh=True, stage="collector", task_id=task_ids[0])
                    if not checked.get("ready"):
                        error = {"code": "PRODUCTION_NOT_READY", "message": "采集环境检查未通过；任务意图已保存，未执行搜索",
                                 "checks": checked.get("checks", [])}
                    else:
                        accepted = []
                        accepted_batch_id = None
                        # continue_task inserts at the head; reverse preserves source-row order.
                        for task_id in reversed(task_ids):
                            outcome = await production.continue_task(task_id, stage="collector", explicit=True)
                            if outcome.get("accepted"):
                                accepted.append(task_id)
                                accepted_batch_id = outcome["batch_id"]
                        if accepted:
                            batch_id = accepted_batch_id
                            batch = find(collector_service.repository.state(), "batches", batch_id)
                            save_start_intent(accepted, "QUEUED", batch_id=batch_id)
                            blocked = [identifier for identifier in task_ids if identifier not in accepted]
                            if blocked:
                                save_start_intent(blocked, "BLOCKED", error_code="COLLECTION_NOT_QUEUED")
                            return {"started": True, "batch_id": batch_id, "status": batch["status"],
                                "queued_task_ids": list(reversed(accepted)), "not_started_task_ids": blocked,
                                "message": "已加入暂停队列，需明确恢复后执行；原任务和顺序保留" if batch["status"] == "PAUSED" else
                                    "已加入现有串行采集队列；等待当前任务完成后自动执行"}
                        error = {"code": "COLLECTION_NOT_QUEUED", "message": "自动推进策略已暂停或任务状态变化；未执行采集"}
            else:
                save_start_intent(task_ids, "QUEUED", batch_id=queued["batch_id"])
                return {"started": True, "batch_id": queued["batch_id"], "status": queued["status"],
                    "queued_task_ids": task_ids, "message": "任务已进入串行采集队列；未启动抠像、背景或合成"}
        save_start_intent(task_ids, "BLOCKED", error_code=error.get("code", "COLLECTION_START_BLOCKED"))
        return {"started": False, "start_error": {**error, "error_code": error.get("code", "COLLECTION_START_BLOCKED")},
                "message": "任务及启动检查已保存；处理检查后继续这些原任务，不需要重新创建"}

    async def recover_start_intents():
        if production is None or not settings.production_recovery_enabled or not production.policy()["auto_resume"]:
            return
        state = collector_service.repository.state()
        retired, _ = blocked_ids(state)
        pending = [task for task in state["tasks"] if task["id"] not in retired and task["context"].get("collector_start_intent", {}).get("status") == "PENDING"]
        for task in pending:
            intent = task["context"]["collector_start_intent"]
            if task["status"] == "QUEUED" and task["context"].get("production", {}).get("requested_stage") == "collector":
                save_start_intent([task["id"]], "QUEUED", batch_id=task["context"]["production"]["batch_id"])
                continue
            if task["status"] != "CREATED" or intent.get("context_fingerprint") != context_fingerprint(task):
                save_start_intent([task["id"]], "BLOCKED", error_code="COLLECTION_INTENT_CHANGED")
                continue
            try:
                result = await queue_created_collection([task["id"]])
            except HTTPException as exc:
                detail = exc.detail if isinstance(exc.detail, dict) else {"code": str(exc.detail)}
                save_start_intent([task["id"]], "BLOCKED", error_code=detail.get("code", "COLLECTION_START_BLOCKED"))
                continue
            if result.get("started") and result["status"] != "PAUSED":
                await production.launch(result["batch_id"])

    @asynccontextmanager
    async def lifespan(_app):
        service.recover()
        await recover_start_intents()
        yield
    router = APIRouter(prefix="/api/collector", tags=["collector-inputs"], lifespan=lifespan)

    @router.post("/tasks/{task_id}/source-review")
    async def register_source_review(task_id: str):
        state = await asyncio.to_thread(collector_service.repository.state)
        task = find(state, "tasks", task_id)
        result = task.get("collector_result", {})
        source = next((row for row in state["assets"] if row["task_id"] == task_id and row["type"] == "source"
            and row["registry_status"] == "registered" and row.get("legacy_video_id") == result.get("video_id")), None)
        if (task["execution_mode"] != "integration" or task["status"] not in {"WAITING_REVIEW", "QUARANTINED"}
                or task["current_stage"] not in {"collector", "review"} or result.get("decision") != "manual_review"
                or result.get("decision_reason") != "watermark_unverified" or result.get("error_code") or source is None):
            raise HTTPException(409, "SOURCE_REVIEW_NOT_ELIGIBLE：仅已下载且等待原片水印核验的真实任务可补登记")
        review_id = await asyncio.to_thread(collector_service.source_reviews.register_pending, task_id)
        saved = await asyncio.to_thread(collector_service.repository.state)
        review, current = find(saved, "reviews", review_id), find(saved, "tasks", task_id)
        return {"task_id": task_id, "review_id": review_id, "asset_id": review["asset_id"], "status": current["status"],
            "review_status": review["status"], "scope": "SOURCE_WATERMARK_ONLY", "paid_requests": 0,
            "search_count": 0, "download_submission_count": 0}
    router.input_service = service
    router.queue_created_collection = queue_created_collection
    router.recover_start_intents = recover_start_intents
    if hasattr(collector_service, "repository"):
        router.include_router(create_collector_review_router(collector_service))
        router.include_router(create_collector_triage_router(collector_service))

    @router.get("/inputs/config")
    def input_config():
        return service.defaults()

    @router.get("/rules")
    def get_rules():
        return read_factory_rules(settings)

    @router.get("/authorization")
    def get_authorization(task_id: str | None = None, include_discovery_scope: bool = False):
        if include_discovery_scope and not task_id:
            raise HTTPException(422, "COLLECTOR_TASK_REQUIRED")
        if task_id:
            find(collector_service.repository.state(), "tasks", task_id)
            if include_discovery_scope:
                return collector_service.resume_authorization(task_id)
        return collector_service.authorization(task_id)

    @router.put("/rules")
    def save_rules(payload: FactoryCollectorRules):
        return save_factory_rules(settings, payload.model_dump())

    @router.post("/images", status_code=201)
    async def upload_image(request: Request):
        payload, filename = await upload_body(request, MAX_IMAGE_BYTES)
        return service.save_image(payload, filename)

    @router.get("/files/{import_id}/{filename:path}")
    def product_image(import_id: str, filename: str):
        return FileResponse(service.file(import_id, filename))

    @router.post("/import/excel", status_code=202)
    async def import_excel(request: Request, background_tasks: BackgroundTasks):
        payload, filename = await upload_body(request, MAX_UPLOAD_BYTES)
        job = service.prepare_import("excel", filename=filename, payload=payload)
        background_tasks.add_task(service.launch, job["import_id"])
        return job

    @router.post("/import/tencent", status_code=202)
    async def import_tencent(payload: dict, background_tasks: BackgroundTasks):
        job = service.prepare_import("tencent", url=str(payload.get("url", "")))
        background_tasks.add_task(service.launch, job["import_id"])
        return job

    @router.get("/imports/{import_id}")
    def import_status(import_id: str):
        return service.read_status(import_id)

    @router.post("/imports/{import_id}/mapping", status_code=202)
    async def remap(import_id: str, payload: dict, background_tasks: BackgroundTasks):
        if set(payload) != {"worksheet", "column_mapping"}:
            raise HTTPException(422, "请提交工作表与字段映射")
        job = service.remap(import_id, payload["worksheet"], payload["column_mapping"])
        background_tasks.add_task(service.launch, job["import_id"])
        return job

    @router.get("/imports/{import_id}/worksheet")
    def inspect_worksheet(import_id: str, worksheet: str):
        try:
            return worksheet_info(service.directory(import_id) / "source.xlsx", worksheet)
        except (OSError, ValueError, KeyError, BadZipFile):
            raise HTTPException(422, "工作表无法读取") from None

    @router.get("/imports")
    def recent_imports(limit: int = Query(default=10, ge=1, le=100)):
        return service.recent_imports(limit)

    @router.post("/create-batch", status_code=201)
    async def create_batch(payload: dict, background_tasks: BackgroundTasks):
        rows = payload.get("rows")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise HTTPException(422, "rows 必须是任务行列表")
        start_collection = payload.get("start_collection", False)
        if type(start_collection) is not bool:
            raise HTTPException(422, "start_collection 必须是布尔值")
        result = await service.create_batch(rows, payload.get("rules"))
        if not start_collection or not result["created"]:
            return result
        queued = await queue_created_collection([item["task_id"] for item in result["created"]])
        if queued.get("started") and queued["status"] != "PAUSED":
            background_tasks.add_task(production.launch, queued["batch_id"])
        result.update(queued)
        return result

    @router.post("/start-created", status_code=202)
    async def start_created(payload: dict, background_tasks: BackgroundTasks):
        result = await queue_created_collection(payload.get("task_ids"))
        if result.get("started") and result["status"] != "PAUSED":
            background_tasks.add_task(production.launch, result["batch_id"])
        return result

    @router.get("/rules/draft")
    def get_draft():
        return service.draft()

    @router.post("/rules/draft")
    def save_draft(payload: dict):
        if not isinstance(payload.get("rules"), dict):
            raise HTTPException(422, "rules 必须是筛选规则对象")
        return service.draft(payload["rules"])

    return router
