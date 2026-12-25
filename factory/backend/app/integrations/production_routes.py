import asyncio
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from app.domain import find


class PersonSerialQueueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_ids: list[str] = Field(min_length=2, max_length=100)
    request_id: str = Field(min_length=36, max_length=36)


class PersonVersionDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "reject"]
    expected_current_person_asset_id: str | None = Field(..., min_length=1, max_length=200)
    review_id: str | None = Field(default=None, min_length=1, max_length=200)
    note: str = Field(default="", max_length=2000)
    confirmed_person_review: StrictBool = False
    continue_production: StrictBool = False


class RestoreCancelledBatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool
    fingerprint: str = Field(min_length=64, max_length=64, pattern="^[a-f0-9]+$")


class ExistingBackgroundConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool


class ExplicitBG10RetryConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool
    user_message: Literal["允许 BG10 重新提交一次"]


def create_production_router(production):
    router = APIRouter(tags=["real-production"])

    @router.get("/api/production/readiness")
    async def readiness(refresh: bool = False, stage: str | None = None, task_id: str | None = None):
        if task_id:
            find({"tasks": [row] if (row := await asyncio.to_thread(production.repository.read_task, task_id)) else []}, "tasks", task_id)
        return await production.readiness.check(refresh, stage=stage, task_id=task_id)

    @router.get("/api/collector/preflight")
    async def collector_preflight(refresh: bool = False, task_id: str | None = None):
        if task_id:
            find({"tasks": [row] if (row := await asyncio.to_thread(production.repository.read_task, task_id)) else []}, "tasks", task_id)
        return await production.readiness.check(refresh, stage="collector", task_id=task_id)

    @router.post("/api/production/prepare-tiktok", status_code=202)
    async def prepare_tiktok(background_tasks: BackgroundTasks):
        async with production.start_lock:
            state = production.repository.state()
            if any(row["status"] in {"queued", "running"} for row in state["runs"]):
                raise HTTPException(409, "COLLECTOR_ACTIVE：请等待当前采集结束后准备浏览器")
            if any(row["status"] in {"QUEUED", "RUNNING"} or row["status"] == "PAUSED" and (
                    row.get("active_task_id") or any(item["status"] == "RUNNING" for item in row.get("items", [])))
                    for row in state.get("batches", [])):
                raise HTTPException(409, "PRODUCTION_QUEUE_ACTIVE：不会在生产中改变浏览器状态")
            result, created = await production.readiness.queue_tiktok_preparation()
            if created:
                background_tasks.add_task(production.readiness.run_tiktok_preparation, result["operation_id"])
            return result

    @router.get("/api/production/browser-preparations/{operation_id}")
    def browser_preparation(operation_id: str):
        try:
            return production.readiness.tiktok_preparation(operation_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except OSError:
            raise HTTPException(404, "BROWSER_PREPARATION_NOT_FOUND") from None

    @router.get("/api/production/person-serial-queue")
    def person_serial_queue_status(task_id: str | None = None, queue_id: str | None = None):
        return production.person_serial_status(task_id, queue_id=queue_id)

    @router.post("/api/production/person-serial-queue", status_code=202)
    async def start_person_serial_queue(payload: PersonSerialQueueRequest):
        return await production.start_person_serial_queue(payload.task_ids, payload.request_id)

    @router.post("/api/production/person-serial-queue/{queue_id}/cancel")
    async def cancel_person_serial_queue(queue_id: str):
        return await production.cancel_person_serial_queue(queue_id)

    @router.get("/api/production/queue")
    def queue():
        return production.queue()

    @router.get("/api/production/repair-plan")
    def repair_plan(task_id: str, skip_interrupted_background: bool = False):
        """Read-only diagnosis used by the workbench repair control."""
        return production.repair_plan(task_id, skip_interrupted_background=True) if skip_interrupted_background else production.repair_plan(task_id)

    @router.post("/api/production/existing-background-confirmation")
    async def confirm_existing_background(task_id: str, payload: ExistingBackgroundConfirmation):
        """Record a precise pre-authorized choice, without fetching or producing media."""
        return await production.confirm_existing_background(task_id,payload.confirmed)

    @router.post("/api/production/explicit-bg10-retry-confirmation")
    async def confirm_explicit_bg10_retry(task_id: str, payload: ExplicitBG10RetryConfirmation):
        """Record the exact user choice only; no external submission."""
        return await production.confirm_explicit_bg10_retry(task_id, payload.confirmed, payload.user_message)

    @router.post("/api/production/repair")
    async def repair(task_id: str, background_tasks: BackgroundTasks, request: Request, repair_provider: Literal["local", "cloud"] | None = None, expected_check_key: str | None = None, expected_probe_recheck: str | None = None, expected_skip_run_id: str | None = None):
        if repair_provider is not None:
            # The only supported foreground/cutout boundary is the embedded
            # Jianying fine-matting queue.  Do not parse, authenticate, or
            # forward a retired local/cloud cutout-repair request: stale UI
            # code and old task records must fail closed rather than revive a
            # second execution path.
            if getattr(production, "jianying_cutout_only", False):
                raise HTTPException(409, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED")
            if request.headers.get('content-type','').split(';',1)[0].strip().lower()!='application/json':
                raise HTTPException(415,'JSON_CONTENT_TYPE_REQUIRED')
            origin=request.headers.get('origin')
            if origin:
                try:
                    parsed=urlsplit(origin)
                    valid=(parsed.scheme=='http' and parsed.hostname in {'localhost','127.0.0.1','::1'}
                           and parsed.port in {3000,8000} and not parsed.username and not parsed.password
                           and not parsed.path and not parsed.query and not parsed.fragment)
                except ValueError:
                    valid=False
                if not valid: raise HTTPException(403,'AI_REPAIR_ORIGIN_NOT_ALLOWED')
            try: body=await request.json()
            except ValueError: raise HTTPException(422,'AI_REPAIR_EMPTY_JSON_REQUIRED') from None
            if type(body) is not dict or body:
                raise HTTPException(422,'AI_REPAIR_EMPTY_JSON_REQUIRED')
        options = {"repair_provider": repair_provider} if repair_provider is not None else {}
        if expected_check_key is not None:
            options["expected_check_key"] = expected_check_key
        if expected_probe_recheck is not None:
            options["expected_probe_recheck"] = expected_probe_recheck
        if expected_skip_run_id is not None:
            if repair_provider is not None or expected_check_key is not None or expected_probe_recheck is not None:
                raise HTTPException(422, "BACKGROUND_SKIP_ACTION_CONFLICT")
            options["expected_skip_run_id"] = expected_skip_run_id
        result = await production.repair(task_id, **options)
        if result.get("accepted"):
            if result.get("batch_id"):
                background_tasks.add_task(production.launch, result["batch_id"])
                return JSONResponse(result, status_code=202)
            if result.get("action") == "REPAIR_AI_CUTOUT" and result.get("run_id"):
                # AI owns its async task; never launch it as a legacy batch.
                return JSONResponse(result, status_code=202)
        return result

    @router.post("/api/production/reconcile")
    async def reconcile(task_id: str, background_tasks: BackgroundTasks):
        """Read/verify an external result without resubmitting a paid request."""
        result = await production.reconcile_failure(task_id)
        if result.get("accepted") and result.get("batch_id"):
            background_tasks.add_task(production.launch, result["batch_id"])
            return JSONResponse(result, status_code=202)
        return result

    @router.post("/api/production/retire-cancelled-background-ticket")
    async def retire_cancelled_background_ticket(task_id: str, run_id: str):
        """Settle a failed RPA ticket belonging to a cancelled serial queue."""
        return await production.retire_cancelled_background_ticket(task_id, run_id)

    @router.post("/api/production/recover-current")
    async def recover_current(task_id: str):
        return await production.recover_current_background(task_id)

    @router.post("/api/assets/{asset_id}/prepare-person-review")
    async def prepare_person_review(asset_id: str):
        return await production.prepare_manual_person_review(asset_id)

    @router.get("/api/assets/{asset_id}/person-version-context")
    async def person_version_context(asset_id: str):
        return await production.person_version_context(asset_id)

    @router.post("/api/assets/{asset_id}/person-version-decision")
    async def person_version_decision(asset_id: str, payload: PersonVersionDecisionRequest):
        return await production.person_version_decision(asset_id, payload.model_dump())

    @router.post("/api/assets/{asset_id}/start-production", status_code=202)
    async def start_from_asset(asset_id: str, request: Request):
        native_intake = getattr(request.app.state, "videofusion_source_intake", None)
        origin = request.headers.get("origin")
        if (request.headers.get("sec-fetch-site") == "cross-site"
                or origin is not None and origin.rstrip("/") != production.settings.frontend_origin.rstrip("/")):
            raise HTTPException(403, "请从本机工作台启动素材。")
        # The production service performs this availability check only after
        # confirming the asset is a *source*.  Existing person assets remain
        # allowed to continue their already-verified background pipeline.
        return await production.start_from_asset(asset_id, native_intake=native_intake)

    @router.post("/api/assets/{asset_id}/start-fission", status_code=202)
    async def start_fission_from_asset(asset_id: str, request: Request):
        origin = request.headers.get("origin")
        if (request.headers.get("sec-fetch-site") == "cross-site"
                or origin is not None and origin.rstrip("/") != production.settings.frontend_origin.rstrip("/")):
            raise HTTPException(403, "请从本机工作台启动素材裂变。")
        return await production.start_fission_from_asset(asset_id)

    @router.get("/api/production/batches/{batch_id}")
    def batch(batch_id: str):
        value = find(production.repository.state(), "batches", batch_id)
        return {**value, "summary": production.summary(value["task_ids"])}

    @router.get("/api/production/batches/{batch_id}/restore-cancelled")
    def cancelled_restore_plan(batch_id: str):
        return production.cancelled_restore_plan(batch_id)

    @router.get("/api/production/batches/{batch_id}/restore-environment")
    def environment_restore_plan(batch_id: str):
        return production.environment_restore_plan(batch_id)

    @router.get("/api/production/batches/{batch_id}/restore-detection")
    def detection_restore_plan(batch_id: str):
        return production.detection_restore_plan(batch_id)

    @router.post("/api/production/batches/{batch_id}/restore-detection", status_code=202)
    async def restore_detection(batch_id: str, payload: RestoreCancelledBatchRequest):
        return await production.restore_detection(batch_id, confirmed=payload.confirmed, fingerprint=payload.fingerprint)

    @router.post("/api/production/batches/{batch_id}/restore-environment", status_code=202)
    async def restore_environment(batch_id: str, payload: RestoreCancelledBatchRequest):
        return await production.restore_environment(batch_id, confirmed=payload.confirmed, fingerprint=payload.fingerprint)

    @router.post("/api/production/batches/{batch_id}/restore-cancelled", status_code=202)
    async def restore_cancelled(batch_id: str, payload: RestoreCancelledBatchRequest, background_tasks: BackgroundTasks):
        result = await production.restore_cancelled(batch_id, confirmed=payload.confirmed, fingerprint=payload.fingerprint)
        background_tasks.add_task(production.launch, batch_id)
        return result

    @router.get("/api/assets/{asset_id}/content")
    def media(asset_id: str):
        path, mime = production.registry.content(asset_id)
        return FileResponse(path, media_type=mime, content_disposition_type="inline")

    @router.get("/api/assets/{asset_id}/preview")
    def preview(asset_id: str, channel: str = "black"):
        path, mime = production.registry.preview(asset_id, channel)
        return FileResponse(path, media_type=mime, content_disposition_type="inline")

    @router.get("/api/products/{product_id}/image")
    def product_image(product_id: str):
        product = find(production.repository.state(), "products", product_id)
        path = Path(product["image"]).resolve()
        roots = (production.settings.storage_root.resolve(), (production.settings.legacy_tiktok_auto_root / "data/product_references").resolve())
        if not any(path.is_relative_to(root) for root in roots) or not path.is_file() or path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise HTTPException(404, "产品图片不存在或不属于已登记的参考图")
        return FileResponse(path, content_disposition_type="inline")

    @router.get("/api/tasks/{task_id}/workflows")
    def workflows(task_id: str, scope: Literal["production", "history", "technical"] = "production"):
        snapshots = production.repository.read_task_workflows(task_id, scope=scope)
        if snapshots is None:
            raise HTTPException(404, "指定记录不存在")
        return snapshots

    @router.get("/api/quality")
    def quality(task_id: str | None = None):
        return production.repository.read_quality(task_id=task_id, scope="production")

    @router.post("/api/background/manual", status_code=410)
    async def retired_manual_background_upload():
        """Fail closed instead of reviving the retired upload-to-compose path.

        Existing ``ManualUpload`` assets remain visible through the regular
        read-only asset/history endpoints.  A new request must never write an
        upload, create a background Run, or bypass the automated ChatGPT/RPA
        producer that follows the verified Jianying handoff.
        """
        raise HTTPException(
            410,
            "MANUAL_BACKGROUND_UPLOAD_RETIRED：手动上传背景已永久停用；既有 ManualUpload 背景仅保留为只读历史，新的背景由自动 ChatGPT / RPA 队列生成。",
        )

    return router
