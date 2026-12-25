import asyncio
import copy
import hashlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException

from app.domain import audit, find, new_id, now, task_stage
from app.history_retirement import blocked_ids, require_execution
from app.integrations.asset_registry import AssetRegistry, file_hash, probe_media
from app.integrations.completed_videos import COMPOSITION_REVIEW_POLICIES, PERSON_APPROVAL_POLICY, verified_person_quality_checkpoint
from app.integrations.collector_service import record_collector_environment
from app.integrations.background_repair import matched_repair
from app.integrations.background_download_repair import bound_download_proof, permit_bound_download
from app.integrations.background_skip import recorded_background_skip
from app.integrations import factory_shadowbot_chatgpt as desktop
from app.integrations.shadowbot_runtime_repair import ensure_factory_consumer, unresolved_business_tickets
from app.integrations.rpa_probe import probe_status, probe_matches_config, fixed_chat_url_from_config, prepare_probe_for_consumer, probe_is_genuinely_absent
from app.integrations.legacy.video_adapter import BackgroundRPAAdapter, LegacyPromptAdapter, VideoFusionComposeAdapter
from app.integrations.legacy.vidbee_adapter import VidbeeDownloaderAdapter
from app.integrations.legacy.video_worker import credential_field
from app.integrations.jianying_person_assets import (
    JIANYING_PERSON_SOURCES,
    is_retired_manual_asset,
    verified_jianying_person_pair,
)
from app.integrations.videofusion_contract import (
    AUTOMATIC_COMPOSITION_POLICY, AUTOMATIC_CUTOUT_REVIEW, AUTOMATIC_PACKET_SCHEMA,
    AUTOMATIC_POLICY_ID, AUTOMATIC_POLICY_SCHEMA, AUTOMATIC_PRODUCTION_SCHEMA,
    automatic_proof_valid,
)
from app.integrations.videofusion_source_evidence import (
    FACTORY_OPERATOR_ADOPTION_KEY, factory_operator_source_adopted, operator_source_adopted,
)
from app.integrations.production_readiness import ProductionReadiness, STAGE_REQUIREMENTS, stage_requirements
from app.integrations.source_review import SourceWatermarkReview
from app.integrations.process_probe import probe_process
from app.integrations.production_contracts import ProductionResult
from app.integrations.external_budget import ExternalBudgetExceeded, _family_task_ids, authorization_status, configured_cloud_api_policy
from app.schemas import ProductionEvent
from app.storage import StoragePaths

PRODUCTION_STAGES = ("collector", "analysis", "download", "cutout", "person", "prompt", "background", "compose", "quality", "review", "final", "publish")
ACTIVE_BATCHES = {"QUEUED", "RUNNING", "PAUSED"}
EXTERNAL_AUTHORIZATION_ERRORS = {"EXTERNAL_BUDGET_EXHAUSTED", "EXTERNAL_AUTHORIZATION_REQUIRED", "EXTERNAL_TASK_NOT_AUTHORIZED"}
EXTERNAL_WAIT_ERRORS = EXTERNAL_AUTHORIZATION_ERRORS | {"UNKNOWN_EXTERNAL_REQUEST", "DEPENDENCY_NOT_READY", "MANUAL_BACKGROUND_REQUIRED",
    "BACKGROUND_DOWNLOAD_PENDING", "BACKGROUND_IMAGE_IDENTITY_UNCONFIRMED"}
EXTERNAL_DOWNLOAD_MARKERS = ("background_download_pending", "chatgpt_control_not_unique:download:0")
EXTERNAL_IDENTITY_MARKERS = ("background_image_identity_unconfirmed", "factory_rpa_image_identity_unconfirmed")
EXTERNAL_UNKNOWN_MARKERS = (
    "unknown_external_request", "chatgpt_image_timeout", "request_not_retried", "response_invalid",
    "response_unknown", "submission_uncertain", "rpa_retry_unconfirmed", "rpa_legacy_attempt_preserved",
    "rpa_fixed_chat_changed_pending_request", "rpa_response_identity_mismatch", "rpa_image_outside_job_or_missing",
    "chatgpt_existing_draft_preserved", "chatgpt_composer_not_ready", "chatgpt_generation_turn_changed",
    "chatgpt_multiple_generated_images", "chatgpt_download_timeout", "rpa_desktop_wait_timeout",
)
EXISTING_BACKGROUND_TARGET = {
    'task_id':'tsk-20261030133950088911-5488ce0a',
    'run_id':'run-20261104055547016851-5b61480c',
    'execution_id':'695bc38dadf74ccbaf3f16a0f33cf357',
    'prompt_id':'prompt-20261103165536512955-0cc39ea7',
    'original_turn':'864f750a-c9e4-4d3c-848a-4b6b312a9842',
    'adopted_turn':'1fc4d683-edb8-4de9-9833-49d93a6972ab',
    'conversation':'https://chatgpt.com/c/00000000-0000-0000-0000-000000000000',
    'person_asset_id':'ast-20261103121119435004-a9df7c09',
    'source_asset_id':'ast-20261030160727130288-8a314021',
    'rgb_sha256':'abbb2276663935d13574a7c54846873548903676cf6956275f65b49c4ca54a2b',
    'alpha_sha256':'c62549cbb7300aaa3476a1f31d64b856a67d34990ade0f23409312275fd665c3',
    'source_sha256':'c87626971832fdcd1d61e7945946d75b54f759f347d2300cda70473db6908deb',
    'manifest_sha256':'8d78691816a1c5d21203ccd37317c7cd204861f194ff339de29282f1b377afef',
    'manual_review_id':'review-20261103163349018884-dca93324',
    'first_review_id':'review-20261104002120410209-83f962f8',
}

DEFAULT_POLICY = {"concurrency": 1, "auto_advance": True, "auto_resume": True,
                  "retry_limit": 2, "background_strategy": "chatgpt_rpa", "person_review_required": False,
                  "quality_thresholds": {}}


def _reconciled_prompt_response_run(state, task, run, storage_root):
    """Verify replayable proof that a saved prompt_response.json resolved this run."""
    if not storage_root or not isinstance(run, dict) or not isinstance(task, dict):
        return False
    if (run.get('stage') != 'prompt' or run.get('provider') != 'LegacyPromptAdapter'
            or run.get('error_code') != 'UNKNOWN_EXTERNAL_REQUEST'):
        return False
    rec = (task.get('context') or {}).get('production', {}).get('reconciled_prompt_response')
    if not isinstance(rec, dict) or rec.get('status') != 'RECONCILED':
        return False
    if run.get('id') not in (rec.get('resolved_run_ids') or []):
        return False
    cache_identity = str(rec.get('cache_identity') or '').strip()
    expected_sha = str(rec.get('response_sha256') or '').strip()
    if not cache_identity or not expected_sha or '/' in cache_identity or '\\' in cache_identity or '..' in cache_identity:
        return False
    root = Path(storage_root).resolve()
    project_id = task.get('project_id') or 'proj-local'
    resp_path = (root / 'projects' / project_id / 'tasks' / task['id']
                 / 'metadata' / 'production' / 'shared' / 'prompt' / 'cache' / cache_identity / 'prompt_response.json').resolve()
    if not resp_path.is_relative_to(root) or not resp_path.is_file():
        return False
    if file_hash(resp_path) != expected_sha:
        return False
    ready_ordinals = {p.get('ordinal') for p in state.get('prompts', [])
                      if p.get('task_id') == task['id'] and p.get('status') == 'READY'}
    return ready_ordinals == set(range(1, 21))


def _resolved_adoption_run(state, run, storage_root):
    """Only a completely replayable BG09, BG10 or saved prompt_response proof resolves its own old run."""
    if not storage_root or not isinstance(run, dict):
        return False
    try:
        from app.integrations.existing_background_adoption import reconciled_existing_background
        from app.integrations.explicit_background_retry import reconciled_explicit_background_retry
        from app.integrations.retired_background_receipts import retired_background_run
        from app.integrations.background_skip import skipped_background_run

        task = next(t for t in state.get('tasks', []) if t.get('id') == run.get('task_id'))
        if (retired_background_run(state, task, run, storage_root)
                or skipped_background_run(state, task, run, storage_root)
                or _reconciled_prompt_response_run(state, task, run, storage_root)):
            return True
        for validator in (reconciled_existing_background, reconciled_explicit_background_retry):
            proof = validator(state, task, storage_root=storage_root)
            if proof and proof.get('original_run_id') == run.get('id'):
                return True
        return False
    except (OSError, ValueError, KeyError, TypeError, AttributeError, StopIteration, ImportError):
        return False


def _serial_run_has_unresolved_external_result(state, run, storage_root):
    unknown = any(str(run.get(field) or '').upper().startswith('UNKNOWN_EXTERNAL')
                  for field in ('error_code', 'status'))
    return unknown and not _resolved_adoption_run(state, run, storage_root)


def _serial_unknown_run_blocks(state, task_id, storage_root=None):
    """Hold uncertain work except a distinct, already quarantined collector task.

    Quarantine preserves its evidence and prevents that collection from resuming;
    it cannot be an excuse to ignore this task's uncertainty or any other provider.
    Unknown/missing task identity remains blocking by default.
    """
    tasks = {row.get('id'): row for row in state.get('tasks', []) if row.get('id')}
    for run in state.get('runs', []):
        unknown_code = str(run.get('error_code') or '').upper().startswith('UNKNOWN_EXTERNAL')
        unknown_status = str(run.get('status') or '').upper() in {'UNKNOWN_EXTERNAL_REQUEST', 'UNKNOWN_EXTERNAL_RESULT'}
        if not (unknown_code or unknown_status):
            continue
        if _resolved_adoption_run(state,run,storage_root):
            continue
        other_id = run.get('task_id')
        other = tasks.get(other_id)
        independent_quarantined_collector = (
            other_id and other_id != task_id and other is not None
            and str(other.get('status') or '').upper() == 'QUARANTINED'
            and str(run.get('stage') or '').lower() == 'collector'
            and run.get('provider') == 'LegacyCollectorAdapter'
        )
        if not independent_quarantined_collector:
            return True
    return False


class HistoryRetiredStopped(Exception):
    """Worker exits without changing the preserved business state or queue."""


class ProductionStopped(Exception):
    pass


class TaskStopped(Exception):
    pass


class JianyingFineQueueBoundary:
    """An explicit non-executing boundary for the retired Factory cutout path.

    In the embedded workbench, a source video is admitted by
    :class:`VideoFusionSourceQueue` and the only implementation that may create
    a person asset is the Jianying fine-matting queue.  ``ProductionService``
    still owns a number of historical read/repair views which expect a
    ``providers['cutout'].assets`` object.  This narrow adapter preserves that
    shape without importing or instantiating the old Comfy/RVM implementation.

    It deliberately cannot execute or checkpoint a cutout.  A direct legacy
    route therefore becomes a visible ``VIDEOFUSION_JIANYING_QUEUE_REQUIRED``
    error instead of a silent fallback to another model.
    """

    provider = "jianying-ui-rpa-boundary"
    stages = ("cutout", "person")

    def __init__(self, *, compose_assets=None):
        self.assets = self
        # A legacy composition adapter may still own composition readiness in
        # deployments that have not opted into VideoFusion composition.  It is
        # never used to process a cutout.
        self._compose_assets = compose_assets

    async def readiness(self, *, compose_only=False):
        if compose_only and self._compose_assets is not None:
            return await self._compose_assets.readiness(compose_only=True)
        return {
            "status": "NOT_CONNECTED",
            "error_code": "VIDEOFUSION_JIANYING_QUEUE_REQUIRED",
            "error_message": "原始视频只能由嵌入式剪映精细抠像队列处理",
            "metadata": {"checks": [
                {"name": "ComfyUI", "status": "BLOCKED", "ok": False,
                 "message": "旧 Comfy/RVM 抠像已停用；请从素材入口交给剪映精细抠像队列"},
                {"name": "Person Asset", "status": "BLOCKED", "ok": False,
                 "message": "等待剪映精细抠像实际导出并通过 Alpha 质量门"},
            ]},
        }

    def implementation_fingerprint(self, stage, **_kwargs):
        if stage not in self.stages:
            raise ValueError("JIANYING_CUTOUT_STAGE_INVALID")
        return {
            "factory_algorithm_version": "jianying-fine-export-v1",
            "engine": "jianying-ui-rpa",
            "stage": stage,
            "execution": "external-queue-receipt-only",
        }

    async def execute(self, *_args, **_kwargs):
        raise HTTPException(409, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED：原始视频必须从素材入口进入剪映精细抠像队列；未回退到旧抠像。")

    async def checkpoint(self, *_args, **_kwargs):
        raise HTTPException(409, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED：旧 Comfy 检查点恢复已停用；请核对剪映队列和实际导出回执。")


def _has_family_wire_evidence(report):
    """Detect the actual _metadata/batch report marker without model-name guesses."""
    pending = [report]
    seen = set()
    while pending:
        value = pending.pop()
        if not isinstance(value, (dict, list)) or id(value) in seen:
            continue
        seen.add(id(value))
        if isinstance(value, dict):
            if 'family_wire_evidence' in value:
                return True
            pending.extend(value.values())
        else:
            pending.extend(value)
    return False


class ProductionService:
    """One serial queue; persisted checkpoints and providers can later move to a worker."""

    # Composition is factory-owned and fixed.  This is intentionally not a
    # deployment setting: an old config value must not revive the retired
    # Comfy composition implementation.
    videofusion_composition = True
    # A partially constructed service (for example a recovery/read-only test
    # fixture) must fail closed just like a normally initialized one.  An
    # instance may never gain the retired cutout route merely because it lacks
    # the initialization-time marker.
    jianying_cutout_only = True
    faceswap = None
    compose_parallel_workers = 0

    def _history_guard(self, *, task_ids=(), batch_id=None, asset_id=None, state=None):
        try:
            require_execution(state if state is not None else self.repository.state(),
                task_ids=task_ids, batch_id=batch_id, asset_id=asset_id)
        except ValueError:
            raise HTTPException(409, "HISTORY_RETIRED") from None

    @staticmethod
    def _history_disabled(state, *, task_id=None, batch_id=None):
        tasks, batches = blocked_ids(state)
        return task_id in tasks or batch_id in batches

    def __init__(self, repository, hub, settings, collector, providers=None):
        self.repository, self.hub, self.settings, self.collector = repository, hub, settings, collector
        # Factory has one cutout contract in every mode. Environment toggles
        # must not silently revive an old Comfy/RVM/local implementation.
        self.jianying_cutout_only = True
        options = {"legacy_root": settings.legacy_video_auto_root, "storage_root": settings.storage_root,
                   "python_path": settings.legacy_video_auto_python, "timeout_s": settings.legacy_video_timeout_seconds}
        # Old deployment switches are deliberately not read here. Factory
        # production is permanently pinned to the local VideoFusion renderer.
        self.videofusion_composition = True
        if providers is None:
            compose = VideoFusionComposeAdapter(**options)
            cutout = JianyingFineQueueBoundary(compose_assets=getattr(compose, "assets", None))
            self.providers = {"prompt": LegacyPromptAdapter(**options), "background": BackgroundRPAAdapter(**options),
                              "cutout": cutout, "compose": compose}
        else:
            self.providers = providers
        self.vidbee = VidbeeDownloaderAdapter(settings)
        self.source_review = SourceWatermarkReview(repository, settings, collector, self.vidbee)
        self.registry = AssetRegistry(repository, settings)
        self.readiness = ProductionReadiness(settings, collector, self.vidbee, self.providers["cutout"], self.providers["prompt"],
                                             composition=self.providers["compose"],
                                             jianying_only=self.jianying_cutout_only)
        self.rpa_runtime_repair = ensure_factory_consumer
        self.jobs = {}
        self.cancels = {}
        self.start_lock = asyncio.Lock()
        self.person_serial_lock = asyncio.Lock()
        self.closing = False
        self.recovered_batches = []
        self.recovered_run_ids = set()
        self.recovered_item_ids = set()
        self.external_recovery_watcher = None
        self.external_recovery_resuming = False
        self.person_serial_resume_task = None

    def policy(self):
        configured = self.repository.read_settings().get("production_policy", {})
        policy = {**DEFAULT_POLICY, **configured}
        # Manual background upload was a legacy alternate execution path.  The
        # stored setting remains readable for audit/migration, but it cannot
        # suppress the automatic ChatGPT/RPA production route at runtime.
        if configured.get("background_strategy") not in {None, "chatgpt_rpa"}:
            policy["retired_background_strategy"] = configured.get("background_strategy")
        policy["background_strategy"] = "chatgpt_rpa"
        return policy

    def next_stage(self, task, *, state=None):
        # A persisted ``local_cutout`` record is historical evidence, not a
        # production strategy.  In particular, it must never select the old
        # Factory cutout/review flow.  Admission of a source is owned by the
        # embedded Jianying queue; a verified Jianying person resumes at the
        # normal prompt/background stages below.
        if not task.get("collector_result") or task["collector_result"].get("error_code"):
            return "collector"
        if not task.get("context", {}).get("production", {}).get("current_person_asset_id"):
            return "cutout"
        # Callers that already hold an immutable repository snapshot (notably
        # recovery) must not perform another full repository read just to
        # count ready prompts.  The optional snapshot also keeps a recovery
        # decision internally consistent with the state it has already
        # validated.
        snapshot = state if state is not None else self.repository.state()
        prompts = [row for row in snapshot["prompts"] if row["task_id"] == task["id"] and row["status"] == "READY"]
        return "prompt" if len({row.get("ordinal") for row in prompts}) < 20 else "background"

    def _person_pipeline_entry(self, task, person):
        """Return the first real step still missing for a verified person asset.

        This is used only for the asset entrypoint and navigation.  Execution
        remains in the existing production queue; a composition is never
        selected before its matching, verified background asset exists.
        """
        prompts = {row.get("ordinal"): row for row in self._prompts_for_context(task)
                   if row.get("status") == "READY" and row.get("ordinal") in range(1, 21)}
        if set(prompts) != set(range(1, 21)):
            return {"stage": "prompt", "prompt_id": None}

        for ordinal in range(1, 21):
            prompt = prompts[ordinal]
            background = self._asset(task["id"], "background", prompt["id"])
            if background is None:
                return {"stage": "background", "prompt_id": prompt["id"]}
            composition = self._asset(task["id"], "compose", prompt["id"], person=person, background=background)
            if composition is None:
                return {"stage": "compose", "prompt_id": prompt["id"]}
            if ordinal == 1 and not self._first_composition_release_allowed(task["id"], person):
                return {"stage": "review", "prompt_id": prompt["id"]}
        return {"stage": "review", "prompt_id": prompts[1]["id"]}

    @staticmethod
    def workflow_route(task_id, stage):
        routes = {
            "cutout": "cutout",
            "person": "review",
            "quality": "review",
            "review": "review",
            "prompt": "background",
            "background": "background",
            "compose": "compose",
        }
        page = routes.get(stage, "tasks")
        return f"/{page}/{task_id}" if page == "tasks" else f"/{page}?task={task_id}"

    async def start_from_asset(self, asset_id, *, native_intake=None):
        """Dispatch an asset entrypoint without creating a parallel production flow."""
        self._history_guard(asset_id=asset_id)
        state = await asyncio.to_thread(self.repository.state)
        asset = next((row for row in state["assets"] if row["id"] == asset_id), None)
        if asset and asset.get("type") == "source":
            if native_intake is None:
                raise HTTPException(503, "VIDEOFUSION_JIANYING_QUEUE_UNAVAILABLE：原始视频只能交给嵌入式剪映精细抠像队列；未回退到旧抠像。")
            return await native_intake.start_from_asset(asset_id)
        if asset and asset.get("type") == "person":
            return await self.start_from_person_asset(asset_id)
        if asset is None or asset.get("registry_status") != "registered":
            raise HTTPException(404, "ASSET_NOT_FOUND：只支持已登记的原始视频或纯人像视频")
        raise HTTPException(409, "UNSUPPORTED_ASSET_TYPE：当前素材类型不能进入抠像或背景合成")

    async def start_fission_from_asset(self, asset_id):
        """Start a new full fission round (20 new prompts + 20 new backgrounds + 20 new faces)
        reusing the already-verified lossless person RGB+Alpha mother asset without re-cutting."""
        self._history_guard(asset_id=asset_id)
        async with self.start_lock:
            state = await asyncio.to_thread(self.repository.state)
            asset = next((row for row in state["assets"] if row["id"] == asset_id and row.get("registry_status") == "registered"), None)
            if asset is None or asset.get("type") not in {"source", "person"}:
                raise HTTPException(404, "ASSET_NOT_FOUND：只支持已登记的原始视频或纯人像视频")
            task_id = asset["task_id"]
            task = find(state, "tasks", task_id)
            if task.get("execution_mode") != "integration":
                raise HTTPException(409, "REAL_TASK_REQUIRED：该素材没有真实生产任务")
            if task.get("status") != "COMPLETED":
                raise HTTPException(409, f"FISSION_REQUIRES_COMPLETED_TASK：当前任务状态为 {task.get('status')}，请等待当前轮次完成后再发起新一轮裂变")
            production = task.get("context", {}).get("production", {})
            if asset["type"] == "person":
                person = asset
            else:
                person_id = production.get("current_person_asset_id")
                person = next((row for row in state["assets"] if row["id"] == person_id
                               and row.get("task_id") == task_id and row.get("type") == "person"
                               and row.get("registry_status") == "registered"), None)
            if not person or not self.business_asset(person) or person.get("source_system") not in JIANYING_PERSON_SOURCES:
                raise HTTPException(409, "FISSION_PERSON_ASSET_REQUIRED：尚未找到可复用的已验证纯人像母资产，请先完成首次抠像")
            if production.get("current_person_asset_id") != person["id"]:
                raise HTTPException(409, "FISSION_PERSON_NOT_CURRENT：只能基于当前任务的生效纯人像版本开启新一轮裂变")
            source = next((row for row in reversed(state["assets"]) if row.get("task_id") == task_id
                           and row.get("type") == "source" and row.get("registry_status") == "registered"
                           and self.business_asset(row)), None)
            if not source:
                raise HTTPException(409, "SOURCE_ASSET_REQUIRED：缺少已登记的原始视频")
            if not self._alpha_available(person) or not self._person_review_approved(task_id, person):
                raise HTTPException(409, "FISSION_PERSON_NOT_VERIFIED：纯人像 Alpha 母资产或授权回执未核验通过")
            verified_quality = await asyncio.to_thread(self._resolved_person_quality, task_id, person)
            if not await asyncio.to_thread(self._videofusion_person_quality_accepted, task_id, person, verified_quality):
                raise HTTPException(409, "FISSION_PERSON_QUALITY_NOT_PASS：纯人像几何质检未通过，不能发起裂变")
            if (any(r.get("task_id") == task_id and r.get("status") in {"queued", "running", "verifying"} for r in state["runs"])
                    or any(b.get("status") in ACTIVE_BATCHES and task_id in b.get("task_ids", []) for b in state["batches"])):
                raise HTTPException(409, "FISSION_TASK_BUSY：该任务当前仍有运行中的生产批次")
            active_serial = self._serial_active(state)
            if active_serial and any(i.get("task_id") == task_id for i in active_serial.get("items", [])[active_serial.get("cursor", 0):]):
                raise HTTPException(409, "FISSION_TASK_ALREADY_QUEUED：该任务已在串行队列等待执行")

            def commit(current):
                live_task = find(current, "tasks", task_id)
                if live_task.get("status") != "COMPLETED":
                    raise HTTPException(409, "FISSION_TASK_STATE_CHANGED：任务状态在检查期间发生变化")
                live_person = find(current, "assets", person["id"])
                live_source = find(current, "assets", source["id"])
                live_prod = live_task.setdefault("context", {}).setdefault("production", {})
                new_round = int(live_prod.get("fission_round") or 1) + 1
                new_gen = int(live_prod.get("compose_generation") or 1) + 1
                stamp = now()
                live_prod["fission_round"] = new_round
                live_prod["compose_generation"] = new_gen
                live_prod.pop("waiting", None)
                live_prod.pop("background_sequence_failure", None)
                live_prod.pop("background_skips", None)
                live_prod.setdefault("fission_history", []).append({
                    "fission_round": new_round,
                    "compose_generation": new_gen,
                    "trigger_asset_id": asset_id,
                    "person_asset_id": live_person["id"],
                    "started_at": stamp,
                })
                live_task.update(status="COLLECTED", current_stage="prompt", progress=0, updated_at=stamp)
                policy = live_prod.get("videofusion_policy") or {}
                receipt_id = policy.get("approval_version_id")
                manual_review_id = (live_prod.get("manual_person_review") or {}).get("review_id")
                if receipt_id and self._automatic_videofusion_receipt_valid(current, live_task, live_person, live_source, receipt_id=receipt_id):
                    queue_id, created = self._enqueue_person_auto_in_state(
                        current, task_id, live_person["id"], live_source["id"],
                        automatic_videofusion_receipt_id=receipt_id, fission_round=new_round)
                elif manual_review_id:
                    queue_id, created = self._enqueue_person_auto_in_state(
                        current, task_id, live_person["id"], live_source["id"],
                        manual_review_id=manual_review_id, fission_round=new_round)
                else:
                    raise HTTPException(409, "FISSION_PERSON_AUTHORIZATION_MISSING：当前纯人像缺少有效的生产授权回执")
                audit(current, "production.fission_started", queue_id,
                      json.dumps({"fission_round": new_round, "compose_generation": new_gen,
                                  "trigger_asset_id": asset_id, "person_asset_id": live_person["id"]},
                                 ensure_ascii=False), task_id)
                return new_round, new_gen, queue_id, created

            new_round, new_gen, queue_id, created = await asyncio.to_thread(self.repository.mutate, commit)
            if created:
                self._schedule_person_serial_resume(queue_id)
            return {
                "task_id": task_id,
                "asset_id": asset_id,
                "person_asset_id": person["id"],
                "fission_round": new_round,
                "compose_generation": new_gen,
                "person_serial_queue_id": queue_id,
                "accepted": True,
                "status": "QUEUED",
                "route": self.workflow_route(task_id, "background"),
                "message": f"已复用纯人像（免重抠）开启第 {new_round} 轮全维度裂变（20 组全新背景 + 20 张全新人脸）。",
            }

    def _allow_duplicate_billing(self) -> bool:
        return bool(getattr(self.settings, "allow_duplicate_billing", False))

    def _assert_manual_person_no_unknown_external(self, state, task_id, source):
        """Preserve unresolved external receipts and their waiting state."""
        if self._allow_duplicate_billing():
            return
        task = find(state, "tasks", task_id)
        waiting = task.get("context", {}).get("production", {}).get("waiting", {}) or {}
        if (any(str(waiting.get(key) or "").upper().startswith("UNKNOWN_EXTERNAL") for key in ("reason", "status", "error_code"))
                or any(row.get("task_id") == task_id and _serial_run_has_unresolved_external_result(state, row, self.settings.storage_root)
                       for row in state.get("runs", []))
                or any(row.get("status") in {"STARTED", "UNKNOWN"}
                       for row in task.get("context", {}).get("production", {}).get("ai_composition_checks", []))):
            raise HTTPException(409, "UNKNOWN_EXTERNAL_REQUEST：外部请求结果待核对，审核未保存")
        if self._legacy_cloud_result_unknown(task, source):
            raise HTTPException(409, "UNKNOWN_EXTERNAL_RESULT：云端结果待核对，审核未保存")

    @staticmethod
    def _legacy_cloud_result_unknown(task, source):
        """Read old records for safety without loading the retired cutout service."""
        context = task.get("context", {})
        source_sha256 = source.get("sha256")
        for attempt in context.get("production", {}).get("ai_composition_checks", []):
            identity = attempt.get("identity", {})
            if (identity.get("sha256", {}).get("source") == source_sha256
                    and (identity.get("vision_identity") or {}).get("provider") == "cloud"
                    and attempt.get("status") in {"STARTED", "UNKNOWN"}):
                return True
        for attempt in context.get("post_pixel_hand_reviews", []):
            identity = attempt.get("identity", {})
            if (identity.get("source_sha256") == source_sha256
                    and (identity.get("review_identity") or {}).get("provider") == "cloud"
                    and (attempt.get("status") == "OUTCOME_UNKNOWN" or attempt.get("external_request_in_flight") is True)):
                return True
        for attempt in context.get("ai_cleanup_resume_attempts", []):
            if (attempt.get("source_sha256") == source_sha256
                    and (attempt.get("status") == "OUTCOME_UNKNOWN" or attempt.get("external_request_in_flight") is True)
                    and (attempt.get("review_identity") or {}).get("provider") == "cloud"):
                return True
        for job in context.get("ai_cutout_jobs", []):
            if (job.get("provider") != "cloud" or job.get("source_sha256") != source_sha256
                    or job.get("status") != "FAILED"):
                continue
            code = str(job.get("error_code") or "")
            if code in {"VISION_TIMEOUT", "VISION_CONNECTION_FAILED", "AI_VISION_TIMEOUT", "UNKNOWN_EXTERNAL_RESULT"} or code.startswith("VISION_HTTP_5"):
                return True
            if code in {"AI_INTERRUPTED", "AI_TOTAL_TIMEOUT"}:
                directory = Path(job.get("directory") or "")
                try:
                    for request in directory.glob("**/model/**/request.json"):
                        payload = json.loads(request.read_text())
                        if payload.get("provider") == "cloud" and not (request.parent / "response.json").is_file():
                            return True
                except (OSError, ValueError, TypeError):
                    return True
        return False

    @staticmethod
    def _manual_person_review_record(task, asset_id):
        production = task.get("context", {}).get("production", {})
        record = production.get("manual_person_reviews", {}).get(asset_id)
        if record is not None:
            return record
        legacy = production.get("manual_person_review", {})
        return legacy if legacy.get("person_asset_id") == asset_id else {}

    def _manual_person_review_evidence(self, state, task_id, asset_id, *, require_approved=False, verify_media=True, require_current=True):
        """Verify exact-version evidence; execution still requires the owner's current version."""
        task = find(state, "tasks", task_id)
        asset = next((row for row in state["assets"] if row["id"] == asset_id and row["task_id"] == task_id and row["type"] == "person"), None)
        record = self._manual_person_review_record(task, asset_id)
        review = next((row for row in state["reviews"] if row["id"] == record.get("review_id") and row["task_id"] == task_id and row["asset_id"] == asset_id), None)
        source = next((row for row in state["assets"] if row["id"] == record.get("source_asset_id") and row["task_id"] == task_id and row["type"] == "source"), None)
        if (not asset or not source or not review or task.get("execution_mode") != "integration"
                or (require_current and task.get("context", {}).get("production", {}).get("current_person_asset_id") != asset_id)
                or not self.business_asset(asset) or not self.business_asset(source)
                or asset.get("registry_status") != "registered" or source.get("registry_status") != "registered"
                or asset.get("source_system") not in JIANYING_PERSON_SOURCES
                or asset.get("status") in {"rejected", "failed", "media_deleted"}
                or asset.get("legacy_reference", {}).get("superseded_by_person_asset_id")
                or (require_approved and (review.get("status") != "approved" or asset.get("status") != "approved"
                    or not any(a.get("task_id") == task_id and a.get("action") == "review.approve" and a.get("entity_id") == review["id"] for a in state.get("audits", []))))
                or (not require_approved and review.get("status") not in {"pending", "manual"})):
            raise HTTPException(409, "MANUAL_PERSON_REVIEW_IDENTITY_CHANGED：人像审核身份或状态已变化")
        ref = asset.get("legacy_reference", {})
        if (record.get("person_asset_id") != asset_id or record.get("person_sha256") != asset.get("sha256")
                or record.get("alpha_sha256") != ref.get("alpha_sha256") or record.get("manifest_sha256") != ref.get("manifest_sha256")
                or record.get("source_sha256") != source.get("sha256")
                or self._manual_person_source(state, task, asset)["id"] != source["id"]
                or (ref.get("source_sha256") != source.get("sha256")
                    and ref.get("videofusion_handoff", {}).get("bound_source_sha256") != source.get("sha256"))):
            raise HTTPException(409, "MANUAL_PERSON_REVIEW_IDENTITY_CHANGED：源片或人物版本已变化")
        if not verify_media:
            # Read-only diagnosis runs during UI polling; the serial-queue
            # admission retains the default full RGB/Alpha/source verification.
            return asset
        self._verify_jianying_person_media(task, asset, source, record)
        return asset

    def _manual_person_source(self, state, task, person):
        ref = person.get("legacy_reference", {})
        proof = ref.get("videofusion_handoff", {})
        if (person.get("source_system") == "VideoFusionStudio"
                and proof.get("schema") == "videofusion.person-approved.v1"
                and proof.get("registered_rgb_sha256") == person.get("sha256")
                and proof.get("registered_alpha_sha256") == ref.get("alpha_sha256")):
            source = next((a for a in state["assets"] if a.get("id") == proof.get("source_asset_id")
                and a.get("task_id") == task["id"] and a.get("type") == "source"
                and a.get("registry_status") == "registered" and a.get("sha256") == proof.get("bound_source_sha256")), None)
            if not source:
                raise HTTPException(409, "VIDEO_FUSION_SOURCE_BINDING_MISSING")
            return source
        matches = [a for a in state["assets"] if a["task_id"] == task["id"] and a["type"] == "source"
                   and a.get("registry_status") == "registered" and self.business_asset(a)
                   and a.get("status", "").lower() not in {"rejected", "failed", "media_deleted"}
                   and a.get("sha256") and a["sha256"] == ref.get("source_sha256")]
        # Legacy ordinary reviews may omit the source ID. Only a unique exact
        # registered source hash can supply it; never bind the newest source by guess.
        if "source_asset_id" in ref:
            source = next((a for a in matches if a["id"] == ref["source_asset_id"]), None)
        else:
            source = matches[0] if len(matches) == 1 else None
        if not source:
            raise HTTPException(409, "MANUAL_PERSON_SOURCE_MISSING：人物缺少唯一绑定原片证据")
        return source

    def _assert_manual_person_available(self, state, task, person, source, *, allow_rejected=False):
        if (task.get("execution_mode") != "integration" or task.get("status") in {"REJECTED", "CANCELLED", "SKIPPED", "PAUSED"}
                or task.get("context", {}).get("production", {}).get("requested_action") in {"pause", "cancel"}
                or not self.business_asset(person) or person.get("registry_status") != "registered"
                or person.get("status", "").lower() not in ({"ready", "approved", "rejected"} if allow_rejected else {"ready", "approved"})
                or person.get("legacy_reference", {}).get("superseded_by_person_asset_id")):
            raise HTTPException(409, "PERSON_VERSION_NOT_REVIEWABLE：只能审核保留的有效真实人物版本")
        if (any(r.get("task_id") == task["id"] and r.get("status", "").lower() in {"queued", "running", "verifying"} for r in state["runs"])
                or any(b.get("status") in ACTIVE_BATCHES and (task["id"] in b.get("task_ids", [])
                    or any(i.get("task_id") == task["id"] for i in b.get("items", []))) for b in state["batches"])
                or any(g.get("status") == "ACTIVE" and any(i.get("task_id") == task["id"] for i in g.get("items", [])[g.get("cursor", 0):])
                       for owner in state["tasks"] for g in owner.get("context", {}).get("person_serial_queues", []))):
            raise HTTPException(409, "PERSON_REVIEW_TASK_BUSY：请先等待执行结束或取消人物生产队列")
        self._assert_manual_person_no_unknown_external(state, task["id"], source)

    def _verify_jianying_person_media(self, task, person, source, record):
        try:
            # This is deliberately owner-scoped.  The helper accepts only an
            # embedded-Jianying RGB/Alpha export and cannot reach the retired
            # manual upload/transform/composition service.
            paired, rgb, alpha, media = verified_jianying_person_pair(
                self.repository, self.registry, task, person["id"]
            )
            source_path, _ = self.registry.content(source["id"])
            source_media = probe_media(source_path, count_frames=True)
            is_jianying_export = (
                person.get("source_system") in JIANYING_PERSON_SOURCES
                and person.get("legacy_reference", {}).get("jianying_export_import") is True
            )
            media_dur = float(media.get("duration") or 0)
            source_dur = float(source_media.get("duration") or 0)
            timeline_mismatch = (
                (int(media.get("frame_count") or 0) <= 0
                 or media_dur <= 0 or source_dur <= 0
                 or abs(media_dur - source_dur) > max(0.5, 0.02 * source_dur))
                if is_jianying_export
                else (media.get("frame_count") != source_media.get("frame_count")
                      or abs(float(media.get("fps", 0)) - float(source_media.get("fps", 0))) > .01)
            )
            if (paired["id"] != person["id"] or file_hash(rgb) != record["person_sha256"]
                    or file_hash(alpha) != record["alpha_sha256"] or file_hash(source_path) != record["source_sha256"]
                    or file_hash(self.registry.read_path(person["legacy_reference"]["manifest_path"])) != record["manifest_sha256"]
                    or timeline_mismatch):
                raise ValueError("SOURCE_PERSON_EVIDENCE_CHANGED")
        except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise HTTPException(409, "JIANYING_PERSON_REVIEW_MEDIA_CHANGED：源片、人物、Alpha 或时间线校验失败") from exc

    def _manual_person_candidate(self, state, asset_id, *, review_id=None, allow_rejected=False):
        person = next((a for a in state["assets"] if a["id"] == asset_id and a["type"] == "person"), None)
        if not person:
            raise HTTPException(404, "PERSON_ASSET_NOT_FOUND")
        task = find(state, "tasks", person["task_id"])
        source = self._manual_person_source(state, task, person)
        self._assert_manual_person_available(state, task, person, source, allow_rejected=allow_rejected)
        record = self._manual_person_review_record(task, asset_id)
        rows = [r for r in state["reviews"] if r["task_id"] == task["id"] and r["asset_id"] == asset_id]
        identity = review_id or record.get("review_id")
        # An AUTOMATIC_ALPHA_RECEIPT superseded row is not a human decision;
        # ignore it when selecting the default candidate so an operator can
        # explicitly re-admit a Jianying asset after a serial queue is cancelled.
        candidate_rows = [
            r for r in rows
            if not (r.get("status") == "superseded" and r.get("issues") == ["AUTOMATIC_ALPHA_RECEIPT"])
        ]
        review = next((r for r in rows if r["id"] == identity), None) if identity else (candidate_rows[-1] if candidate_rows else None)
        if (identity and not review) or (record and review and record.get("review_id") != review["id"]):
            raise HTTPException(409, "MANUAL_PERSON_REVIEW_CHANGED：审核不属于所选人物版本")
        if review and review.get("status") not in ({"pending", "manual", "approved", "rejected"} if allow_rejected else {"pending", "manual", "approved"}):
            raise HTTPException(409, "REVIEW_ALREADY_DECIDED")
        ref = person.get("legacy_reference", {})
        binding = {"person_asset_id": asset_id, "person_sha256": person.get("sha256"),
                   "alpha_sha256": ref.get("alpha_sha256"), "manifest_sha256": ref.get("manifest_sha256"),
                   "source_asset_id": source["id"], "source_sha256": source["sha256"]}
        if not all(binding.values()) or (record and any(record.get(k) != v for k, v in binding.items())):
            raise HTTPException(409, "MANUAL_PERSON_REVIEW_IDENTITY_CHANGED：保存的版本证据已变化")
        if review and review["status"] == "approved" and (person.get("status") != "approved" or not any(
                a.get("task_id") == task["id"] and a.get("action") == "review.approve" and a.get("entity_id") == review["id"] for a in state.get("audits", []))):
            raise HTTPException(409, "MANUAL_PERSON_REVIEW_AUDIT_REQUIRED")
        if not record:
            record = {**binding, "review_id": review["id"] if review else new_id("review"),
                      "created_at": now(), "mode": "HUMAN_PERSON_ACCEPTANCE"}
        return task, person, source, record, review

    def _store_manual_person_candidate(self, state, task, record, review):
        production = task["context"].setdefault("production", {})
        production.setdefault("manual_person_reviews", {})[record["person_asset_id"]] = copy.deepcopy(record)
        if review is None:
            review = {"id": record["review_id"], "task_id": task["id"], "asset_id": record["person_asset_id"], "status": "pending",
                      "issues": ["MANUAL_PERSON_ACCEPTANCE"], "note": "仅人工采纳此精确人物版本；保留原 AI 与质检结果，不代表最终成片通过。"}
            state["reviews"].append(review)
            # Preserve the legacy current-only alias, without converting ordinary
            # pre-existing review rows into a different automatic review workflow.
            if production.get("current_person_asset_id") == record["person_asset_id"]:
                production["manual_person_review"] = copy.deepcopy(record)
            audit(state, "person.manual_review_requested", review["id"], json.dumps(record, ensure_ascii=False), task["id"])
        return review

    async def prepare_manual_person_review(self, asset_id):
        """Save exact-version review evidence without selecting it or producing media."""
        self._history_guard(asset_id=asset_id)
        async with self.start_lock:
            state = await asyncio.to_thread(self.repository.state)
            task, person, source, record, review = self._manual_person_candidate(state, asset_id)
            await asyncio.to_thread(self._verify_jianying_person_media, task, person, source, record)
            def change(current):
                selected, live, live_source, live_record, live_review = self._manual_person_candidate(current, asset_id)
                if (live != person or live_source != source or live_review != review
                        or self._manual_person_review_record(selected, asset_id) != self._manual_person_review_record(task, asset_id)):
                    raise HTTPException(409, "MANUAL_PERSON_REVIEW_CHANGED")
                self._verify_jianying_person_media(selected, live, live_source, record)
                self._store_manual_person_candidate(current, selected, record, live_review)
            await asyncio.to_thread(self.repository.mutate, change)
            return {"task_id": task["id"], "asset_id": asset_id, "review_id": record["review_id"],
                    "status": review["status"] if review else "pending", "reused": review is not None}

    async def person_version_context(self, asset_id):
        """Read-only UI preflight; decision still performs full transactional checks."""
        result = await asyncio.to_thread(self.repository.read_person_version_context, asset_id)
        if result is None:
            raise HTTPException(404, "PERSON_ASSET_NOT_FOUND：未找到人物所属真实任务")
        return result

    async def person_version_decision(self, asset_id, payload):
        """Save an exact human decision and optionally admit that version to production."""
        self._history_guard(asset_id=asset_id)
        action = payload.get("action")
        continue_production = payload.get("continue_production", False)
        if action not in {"approve", "reject"} or "expected_current_person_asset_id" not in payload:
            raise HTTPException(422, "PERSON_VERSION_DECISION_INVALID")
        if type(continue_production) is not bool or continue_production and action != "approve":
            raise HTTPException(422, "PERSON_VERSION_PRODUCTION_REQUIRES_APPROVAL")
        if action == "approve" and payload.get("confirmed_person_review") is not True:
            raise HTTPException(422, "PERSON_REVIEW_CONFIRMATION_REQUIRED")
        expected = payload["expected_current_person_asset_id"]
        note = str(payload.get("note", ""))[:2000]
        async with self.start_lock:
            state = await asyncio.to_thread(self.repository.state)
            if continue_production:
                prior_receipt = self._person_version_production_receipt(state, asset_id, expected, payload.get("review_id"))
                if prior_receipt:
                    return prior_receipt
            task, person, source, record, review = self._manual_person_candidate(state, asset_id, review_id=payload.get("review_id"), allow_rejected=action == "reject")
            target = "approved" if action == "approve" else "rejected"
            prior = not continue_production and any(a.get("task_id") == task["id"] and a.get("action") == "person.version_" + action
                        and a.get("entity_id") == record["review_id"] for a in state.get("audits", []))
            current_id = task.get("context", {}).get("production", {}).get("current_person_asset_id")
            replay = bool(prior and review and review["status"] == target and person.get("status") == target
                          and (action != "approve" or current_id == asset_id))
            if current_id != expected and not (replay and action == "approve" and current_id == asset_id):
                raise HTTPException(409, "CURRENT_VERSION_CHANGED：当前人物版本已变化，请刷新后确认")
            if review and review["status"] in {"approved", "rejected"} and review["status"] != target:
                raise HTTPException(409, "REVIEW_ALREADY_DECIDED：不能覆盖已保存的审核结论")
            if continue_production:
                self._assert_person_version_production_available(state, task, person, source)
            if not replay:
                await asyncio.to_thread(self._verify_jianying_person_media, task, person, source, record)
            elif action == "approve":
                await asyncio.to_thread(self._manual_person_review_evidence, state, task["id"], asset_id, require_approved=True)
            def change(current):
                if continue_production:
                    prior_receipt = self._person_version_production_receipt(current, asset_id, expected, payload.get("review_id"))
                    if prior_receipt:
                        return prior_receipt["review_id"], prior_receipt["person_serial_queue_id"], False
                selected, live, live_source, live_record, live_review = self._manual_person_candidate(current, asset_id, review_id=payload.get("review_id"), allow_rejected=action == "reject")
                if (live != person or live_source != source or live_review != review
                        or self._manual_person_review_record(selected, asset_id) != self._manual_person_review_record(task, asset_id)
                        or selected.get("context", {}).get("production", {}).get("current_person_asset_id") != current_id):
                    raise HTTPException(409, "MANUAL_PERSON_REVIEW_CHANGED：版本或审核状态已变化")
                if replay:
                    if action == "approve":
                        self._manual_person_review_evidence(current, task["id"], asset_id, require_approved=True)
                    return
                if continue_production:
                    self._assert_person_version_production_available(current, selected, live, live_source)
                self._verify_jianying_person_media(selected, live, live_source, record)
                row = self._store_manual_person_candidate(current, selected, record, live_review)
                if row["status"] in {"pending", "manual"}:
                    row.update(status=target, note=note)
                    live["status"] = target
                    scope = "PERSON_VERSION_ONLY" if continue_production else "LOCAL_PERSON_ONLY"
                    audit(current, "review." + action, row["id"], json.dumps({**record, "note": note, "scope": scope}, ensure_ascii=False), task["id"])
                production = selected["context"].setdefault("production", {})
                if continue_production:
                    previous_status, previous_stage = selected["status"], selected["current_stage"]
                    self._adopt_person_version_for_production(selected, record)
                    queue_id, created = self._enqueue_person_auto_in_state(current, task["id"], asset_id, source["id"], manual_review_id=row["id"])
                    group = self._serial_active(current)
                    if not group or group["id"] != queue_id:
                        raise HTTPException(409, "PERSON_VERSION_PRODUCTION_ALREADY_DECIDED：该版本已有终态队列，请查看原生产记录")
                    audit(current, "person.version_approve_and_queue", row["id"], json.dumps({**record,
                        "previous_current_person_asset_id": current_id, "previous_status": previous_status,
                        "previous_stage": previous_stage, "person_serial_queue_id": queue_id,
                        "note": note, "scope": "PERSON_PRODUCTION_QUEUE"}, ensure_ascii=False), task["id"])
                    return row["id"], queue_id, created
                if action == "approve":
                    self._record_unqueued_person_version(selected, record)
                elif production.get("current_person_asset_id") == asset_id:
                    production["review_approved"] = False
                selected["updated_at"] = now()
                audit(current, "person.version_" + action, row["id"], json.dumps({**record, "previous_current_person_asset_id": current_id,
                      "note": note, "scope": "LOCAL_PERSON_ONLY"}, ensure_ascii=False), task["id"])
            if continue_production:
                commit_task = asyncio.create_task(asyncio.to_thread(self.repository.mutate, change))

                def wake_after_commit(done):
                    if done.cancelled() or done.exception() is not None:
                        return
                    _, queue_id, created = done.result()
                    # Appending an item never wakes another task's queue head.
                    if created:
                        self._schedule_person_serial_resume(queue_id)

                commit_task.add_done_callback(wake_after_commit)
                committed_review_id, queue_id, _ = await asyncio.shield(commit_task)
                return self._person_version_production_result(task["id"], asset_id, committed_review_id, queue_id)
            await asyncio.to_thread(self.repository.mutate, change)
            return {"task_id": task["id"], "asset_id": asset_id, "review_id": record["review_id"], "status": target,
                    "current_person_asset_id": asset_id if action == "approve" else current_id,
                    "route": f"/assets?task={task['id']}",
                    "message": "人物决定已保留，但旧手动合成已退役；请通过剪映精细抠像生产队列继续。"}

    @staticmethod
    def _person_version_production_result(task_id, asset_id, review_id, queue_id):
        return {"task_id": task_id, "asset_id": asset_id, "review_id": review_id, "status": "approved",
                "current_person_asset_id": asset_id, "person_serial_queue_id": queue_id,
                "route": f"/background?task={task_id}"}

    def _person_version_production_receipt(self, state, asset_id, expected, review_id):
        asset = next((a for a in state["assets"] if a["id"] == asset_id and a["type"] == "person"), None)
        if asset is None:
            return None
        task = find(state, "tasks", asset["task_id"])
        record = self._manual_person_review_record(task, asset_id)
        previous = [row for row in state["audits"] if row.get("task_id") == task["id"]
                    and row.get("action") == "person.version_approve_and_queue" and row.get("entity_id") == record.get("review_id")]
        if not previous:
            return None
        try:
            receipt = json.loads(previous[0]["message"])
            queue_id = receipt["person_serial_queue_id"]
            queues = [group for owner in state["tasks"] for group in owner.get("context", {}).get("person_serial_queues", [])
                      if group.get("id") == queue_id]
            if (len(previous) != 1 or not isinstance(queue_id, str) or not queue_id or len(queues) != 1
                    or receipt.get("scope") != "PERSON_PRODUCTION_QUEUE" or any(receipt.get(key) != value for key, value in record.items())
                    or review_id not in (None, record["review_id"]) or expected not in (asset_id, receipt.get("previous_current_person_asset_id"))
                    or not any(item.get("task_id") == task["id"] and item.get("person_asset_id") == asset_id
                               and item.get("manual_review_id") == record["review_id"] and item.get("source_asset_id") == record["source_asset_id"]
                               and item.get("source_sha256") == record["source_sha256"] and item.get("rgb_sha256") == record["person_sha256"]
                               and item.get("alpha_sha256") == record["alpha_sha256"] for item in queues[0].get("items", []))):
                raise ValueError("receipt mismatch")
        except (ValueError, TypeError, KeyError, AttributeError):
            raise HTTPException(409, "PERSON_VERSION_PRODUCTION_RECEIPT_CHANGED：原队列回执已变化，请核对后再处理") from None
        self._manual_person_review_evidence(state, task["id"], asset_id, require_approved=True, verify_media=False)
        return self._person_version_production_result(task["id"], asset_id, record["review_id"], queue_id)

    @staticmethod
    def _automatic_person_production_result(task_id, asset_id, receipt_id, queue_id):
        return {"task_id": task_id, "asset_id": asset_id, "review_id": None,
                "automatic_receipt_id": receipt_id, "status": "AUTOMATIC_ALPHA_PASSED",
                "current_person_asset_id": asset_id, "person_serial_queue_id": queue_id,
                "route": f"/background?task={task_id}"}

    def _automatic_videofusion_receipt_valid(self, state, task, person, source=None, *, receipt_id=None):
        """Verify the immutable non-human Jianying export receipt at every gate."""
        try:
            production = task["context"]["production"]
            policy = production["videofusion_policy"]
            if source is None:
                source = find(state, "assets", policy["source_asset_id"])
            proof = person.get("legacy_reference", {}).get("videofusion_handoff", {})
            if (not automatic_proof_valid(policy, proof, person, source)
                    or receipt_id not in (None, policy.get("approval_version_id"))
                    or production.get("current_person_asset_id") != person.get("id")
                    or person.get("source_system") != "VideoFusionStudio"):
                return False
            authorization = production.get("automatic_production_authorized", {})
            required = {"schema": AUTOMATIC_PRODUCTION_SCHEMA, "policy_id": AUTOMATIC_POLICY_ID,
                "handoff_id": policy.get("handoff_id"), "approval_version_id": policy.get("approval_version_id"),
                "receipt_sha256": policy.get("receipt_sha256"), "source_entry_sha256": policy.get("source_entry_sha256"),
                "task_id": task.get("id"), "person_asset_id": person.get("id"), "source_asset_id": source.get("id"),
                "source_sha256": source.get("sha256"), "stages": ["prompt", "background"], "status": "AUTHORIZED"}
            if any(authorization.get(key) != value for key, value in required.items()):
                return False
            audits = [row for row in state.get("audits", []) if row.get("task_id") == task.get("id")
                      and row.get("action") == "videofusion.person_auto_imported"
                      and row.get("entity_id") == policy.get("approval_version_id")]
            if len(audits) != 1:
                return False
            message = json.loads(audits[0].get("message") or "{}")
            if any(message.get(key) != value for key, value in {
                    "asset_id": person.get("id"), "review_id": None,
                    "packet_sha256": policy.get("receipt_sha256"), "status": "AUTOMATIC_ALPHA_PASSED",
                    "approval_version_id": policy.get("approval_version_id"), "handoff_id": policy.get("handoff_id"),
                    "source_entry_sha256": policy.get("source_entry_sha256"), "policy_id": AUTOMATIC_POLICY_ID}.items()):
                return False
            return not any(row.get("task_id") == task.get("id") and row.get("asset_id") == person.get("id")
                           and row.get("status") == "rejected" for row in state.get("reviews", []))
        except (KeyError, TypeError, ValueError, HTTPException):
            return False

    def _automatic_person_production_receipt(self, state, asset_id, receipt_id):
        asset = next((row for row in state.get("assets", []) if row.get("id") == asset_id and row.get("type") == "person"), None)
        if not asset:
            return None
        try:
            task = find(state, "tasks", asset["task_id"])
            policy = task["context"]["production"]["videofusion_policy"]
            source = find(state, "assets", policy["source_asset_id"])
            if not self._automatic_videofusion_receipt_valid(state, task, asset, source, receipt_id=receipt_id):
                return None
            audits = [row for row in state.get("audits", []) if row.get("task_id") == task["id"]
                      and row.get("action") == "production.videofusion_auto_queued" and row.get("entity_id") == receipt_id]
            if len(audits) != 1:
                return None
            message = json.loads(audits[0].get("message") or "{}")
            queue_id = message["person_serial_queue_id"]
            queues = [group for owner in state.get("tasks", [])
                      for group in owner.get("context", {}).get("person_serial_queues", []) if group.get("id") == queue_id]
            if (len(queues) != 1 or message.get("packet_sha256") != policy["receipt_sha256"]
                    or not any(item.get("task_id") == task["id"] and item.get("person_asset_id") == asset_id
                               and item.get("automatic_videofusion_receipt_id") == receipt_id
                               and item.get("source_asset_id") == source["id"] and item.get("source_sha256") == source["sha256"]
                               for item in queues[0].get("items", []))):
                raise ValueError("automatic receipt changed")
            return self._automatic_person_production_result(task["id"], asset_id, receipt_id, queue_id)
        except (KeyError, TypeError, ValueError, HTTPException, json.JSONDecodeError):
            raise HTTPException(409, "VIDEOFUSION_AUTOMATIC_PRODUCTION_RECEIPT_CHANGED") from None

    async def accept_videofusion_automatic_person(self, asset_id, receipt_id):
        """Queue a genuinely alpha-passed Jianying export without synthesizing review approval."""
        self._history_guard(asset_id=asset_id)
        async with self.start_lock:
            state = await asyncio.to_thread(self.repository.state)
            previous = await asyncio.to_thread(self._automatic_person_production_receipt, state, asset_id, receipt_id)
            if previous:
                return previous
            person = next((row for row in state.get("assets", []) if row.get("id") == asset_id and row.get("type") == "person"), None)
            if not person:
                raise HTTPException(404, "PERSON_ASSET_NOT_FOUND")
            task = find(state, "tasks", person["task_id"])
            policy = task.get("context", {}).get("production", {}).get("videofusion_policy", {})
            source = find(state, "assets", policy.get("source_asset_id"))
            if not self._automatic_videofusion_receipt_valid(state, task, person, source, receipt_id=receipt_id):
                raise HTTPException(409, "VIDEOFUSION_AUTOMATIC_RECEIPT_INVALID")
            self._assert_person_version_production_available(state, task, person, source)

            def commit(current):
                existing = self._automatic_person_production_receipt(current, asset_id, receipt_id)
                if existing:
                    return existing, False
                live_person = find(current, "assets", asset_id)
                live_task = find(current, "tasks", live_person["task_id"])
                live_policy = live_task["context"]["production"]["videofusion_policy"]
                live_source = find(current, "assets", live_policy["source_asset_id"])
                if not self._automatic_videofusion_receipt_valid(current, live_task, live_person, live_source,
                                                                  receipt_id=receipt_id):
                    raise HTTPException(409, "VIDEOFUSION_AUTOMATIC_RECEIPT_CHANGED")
                self._assert_person_version_production_available(current, live_task, live_person, live_source)
                queue_id, created = self._enqueue_person_auto_in_state(
                    current, live_task["id"], asset_id, live_source["id"],
                    automatic_videofusion_receipt_id=receipt_id)
                audit(current, "production.videofusion_auto_queued", receipt_id,
                      json.dumps({"person_serial_queue_id": queue_id, "packet_sha256": live_policy["receipt_sha256"],
                                  "approval_version_id": receipt_id, "person_asset_id": asset_id,
                                  "source_asset_id": live_source["id"]}, ensure_ascii=False), live_task["id"])
                return self._automatic_person_production_result(live_task["id"], asset_id, receipt_id, queue_id), created

            decision, created = await asyncio.to_thread(self.repository.mutate, commit)
            if created:
                self._schedule_person_serial_resume(decision["person_serial_queue_id"])
            return decision

    def _assert_person_version_production_available(self, state, task, person, source):
        if is_retired_manual_asset(person):
            raise HTTPException(409, "MANUAL_COMPOSE_RETIRED：该人物属于已退役的手动合成路径；不会交给任何旧渲染器")
        production = task["context"].get("production", {})
        collector = task.get("collector_result") or {}
        adopted = factory_operator_source_adopted(task, source)
        source_ready = (collector.get("decision") == "accepted"
            or operator_source_adopted(task, source)
            or collector.get("decision") == "manual_review" and collector.get("decision_reason") == "watermark_unverified")
        status_ready = task["status"] in {"FAILED", "WAITING_REVIEW", "COLLECTED"}
        if task["status"] == "WAITING_MANUAL" and task["current_stage"] == "quality" and not production.get("waiting"):
            # A Jianying receipt may wait here while its automatic import is
            # committed.  Do not reinstate the former "cancelled local AI"
            # exception as a route into production.
            status_ready = person.get("source_system") in JIANYING_PERSON_SOURCES
        if (not status_ready or production.get("asset_family_deleted")
                or (not adopted and (not collector or collector.get("error_code"))) or not source_ready):
            raise HTTPException(409, "PERSON_VERSION_PRODUCTION_NOT_READY：请先处理原任务状态，再继续背景与合成")
        if not state.get("settings", {}).get("production_policy", {}).get("auto_advance", DEFAULT_POLICY["auto_advance"]):
            raise HTTPException(409, "PERSON_SERIAL_AUTO_ADVANCE_DISABLED：请先启用生产自动推进")
        latest_source = next((asset for asset in reversed(state["assets"]) if asset["task_id"] == task["id"]
                              and asset["type"] == "source" and asset.get("registry_status") == "registered" and self.business_asset(asset)), None)
        if latest_source != source:
            raise HTTPException(409, "PERSON_SERIAL_SOURCE_CHANGED：此人物版本未绑定当前原片")
        first = production.get("first_composition", {})
        if first.get("person_asset_id") == person["id"] and first.get("composition_asset_id"):
            raise HTTPException(409, "PERSON_VERSION_FIRST_REVIEW_EXISTS：当前版本已有首条成片，请处理原生产审核")

    @staticmethod
    def _adopt_person_version_for_production(task, record):
        context = task["context"]
        production = context.setdefault("production", {})
        manual = context.get("manual_compose", {})
        if context.get("production_strategy") == "manual_compose":
            previous = manual.get("previous_strategy")
            if previous and previous != "manual_compose":
                context["production_strategy"] = previous
            else:
                context.pop("production_strategy")
        manual.pop("auto_resume_required", None)
        saved = manual.get("saved_backgrounds") if isinstance(manual, dict) else None
        if isinstance(saved, dict) and saved.get("status") in {"AUTHORIZED", "RUNNING"}:
            saved.update(status="RETIRED", error_code="MANUAL_COMPOSE_RETIRED", retired_at=now())
            context.setdefault("retired_manual_compose", {}).update(
                status="RETIRED", reason="PERSON_VERSION_REPLACED", retired_at=now()
            )
        for key in ("local_person_adoption", "ai_person_handoff", "first_composition", "background_dependency_recovery",
                    "system_background_recovery", "background_sequence_failure", "rejected_review", "waiting", "deferred_continue"):
            if key in production:
                production.setdefault(key + "_history", []).append(production.pop(key))
        production.update(current_person_asset_id=record["person_asset_id"], manual_person_review=copy.deepcopy(record),
                          automatic=True, review_approved=False, retry=False)
        for key in ("requested_stage", "requested_prompt_id", "requested_person_asset_id"):
            production.pop(key, None)
        task.update(status="COLLECTED", current_stage="prompt", updated_at=now())

    @staticmethod
    def _manual_compose_execution_pending(task):
        """Whether a historical manual context was still asking to execute.

        Merely retaining a prior ``manual_compose`` dictionary is not an
        execution request and must not block a later verified Jianying person.
        """
        context = task.get("context", {})
        manual = context.get("manual_compose", {})
        saved = manual.get("saved_backgrounds", {}) if isinstance(manual, dict) else {}
        return bool(
            context.get("production_strategy") == "manual_compose"
            or isinstance(manual, dict) and manual.get("auto_resume_required")
            or isinstance(saved, dict) and saved.get("status") in {"AUTHORIZED", "RUNNING"}
        )

    @staticmethod
    def _retire_manual_compose_context(task, reason):
        """Preserve a stale manual intent without allowing its renderer to run."""
        context = task["context"]
        manual = context.get("manual_compose", {})
        if not isinstance(manual, dict):
            manual = {}
        if context.get("production_strategy") == "manual_compose":
            context.pop("production_strategy", None)
        manual.pop("auto_resume_required", None)
        saved = manual.get("saved_backgrounds")
        if isinstance(saved, dict):
            saved.update(status="RETIRED", error_code="MANUAL_COMPOSE_RETIRED", retired_at=now())
        context.setdefault("retired_manual_compose", {}).update(
            status="RETIRED", reason=reason, retired_at=now(),
            had_saved_backgrounds=isinstance(saved, dict),
        )
        return context["retired_manual_compose"]

    def _retire_legacy_manual_execution(self, task_id, reason, *, batch_id=None):
        """Atomically stop a stale manual path without deleting its evidence."""
        def retire(state):
            task = find(state, "tasks", task_id)
            retired = self._retire_manual_compose_context(task, reason)
            already_retired = retired.get("reported_reason") == reason
            retired["reported_reason"] = reason
            production = task["context"].setdefault("production", {})
            production["manual_compose_retired"] = {
                "status": "RETIRED", "reason": reason, "retired_at": now(),
            }
            task.update(status="WAITING_MANUAL", current_stage="compose", updated_at=now())
            task_stage(state, task_id, "compose").update(
                status="failed", end_time=now(), error="MANUAL_COMPOSE_RETIRED"
            )
            if batch_id:
                batch = next((row for row in state.get("batches", []) if row.get("id") == batch_id), None)
                if batch and batch.get("status") not in {"CANCELLED", "COMPLETED"}:
                    batch.update(status="PAUSED", active_task_id=None, updated_at=now())
                    item = next((row for row in batch.get("items", []) if row.get("task_id") == task_id), None)
                    if item:
                        item.update(status="PAUSED", stage="compose")
            if not already_retired:
                audit(state, "production.manual_compose_retired", task_id,
                      "旧手动合成请求已退役；原始人物、背景、审核和失败证据保留，未启动任何旧渲染器。", task_id)
        self.repository.mutate(retire)

    @staticmethod
    def _legacy_cutout_context_present(task):
        """Whether a task still carries an old Factory cutout execution intent.

        ``local_cutout`` and ``ai_cutout_jobs`` are retained as immutable
        history.  Their presence must not by itself make an already-imported
        Jianying person unusable, but a task without that replacement asset
        cannot be allowed to resume the retired Factory model path.
        """
        context = task.get("context", {})
        production = context.get("production", {})
        handoff = production.get("ai_person_handoff", {})
        return (
            bool(context.get("local_cutout"))
            or bool(context.get("ai_cutout_jobs"))
            # Older Factory AICutout handoffs are executable cutout state too.
            # Preserve their record, but do not allow an omitted job list to
            # make the handoff dispatcher reachable after migration.
            or isinstance(handoff, dict)
            and bool(handoff.get("run_id") or handoff.get("person_asset_id") or handoff.get("receipt_path"))
        )

    @staticmethod
    def _has_current_jianying_person(state, task):
        """Check the state-only identity gate for a replacement person asset.

        Full RGB/Alpha verification remains at normal production admission.
        This narrow check merely prevents an old cutout history record from
        blocking a task that has already been replaced by a Jianying receipt.
        """
        person_id = task.get("context", {}).get("production", {}).get("current_person_asset_id")
        if not person_id:
            return False
        person = next((row for row in state.get("assets", []) if row.get("id") == person_id), None)
        return bool(
            person
            and person.get("task_id") == task.get("id")
            and person.get("type") == "person"
            and person.get("registry_status") == "registered"
            and str(person.get("status") or "").lower() not in {"rejected", "failed", "media_deleted"}
            and person.get("source_system") in JIANYING_PERSON_SOURCES
        )

    def _legacy_cutout_requires_retirement(self, state, task):
        return (self._legacy_cutout_context_present(task)
                and not self._has_current_jianying_person(state, task))

    @staticmethod
    def _retire_legacy_cutout_context(task, reason):
        """Add a retirement marker without rewriting any historical evidence."""
        context = task.setdefault("context", {})
        local = context.get("local_cutout")
        jobs = context.get("ai_cutout_jobs")
        production = context.setdefault("production", {})
        handoff = production.get("ai_person_handoff", {})
        interrupted_quality = production.get("restart_unstarted_quality")
        retired = context.setdefault("retired_cutout", {})
        retired.update(
            status="RETIRED",
            reason=reason,
            retired_at=now(),
            had_local_cutout=isinstance(local, dict),
            retired_ai_run_ids=[row.get("run_id") for row in jobs if isinstance(row, dict) and row.get("run_id")],
            had_ai_person_handoff=isinstance(handoff, dict) and bool(handoff),
        )
        if isinstance(interrupted_quality, dict) and interrupted_quality.get("status") != "RETIRED":
            retired.setdefault("unstarted_quality_history", []).append(copy.deepcopy(interrupted_quality))
            interrupted_quality.update(
                status="RETIRED",
                error_code="LEGACY_CUTOUT_RECEIPT_RETIRED",
                reason=reason,
                retired_at=now(),
            )
        return retired

    def _retire_legacy_cutout_receipt(self, task_id, reason):
        """Archive a stale old receipt without changing a current Jianying flow.

        This is intentionally lighter than ``_retire_legacy_cutout_execution``:
        a task that already has a verified current Jianying person may keep
        producing backgrounds/compositions.  A direct request to revive its
        old Factory handoff still records the retirement and always fails
        closed, rather than pausing the valid replacement work.
        """
        def retire(state):
            task = find(state, "tasks", task_id)
            if not self._legacy_cutout_context_present(task):
                return False
            retired = self._retire_legacy_cutout_context(task, reason)
            already_reported = retired.get("receipt_reported_reason") == reason
            retired["receipt_reported_reason"] = reason
            production = task.setdefault("context", {}).setdefault("production", {})
            production["legacy_cutout_receipt_retired"] = {
                "status": "RETIRED", "reason": reason, "retired_at": now(),
            }
            if not already_reported:
                audit(state, "production.legacy_cutout_receipt_retired", task_id,
                      "旧本地/云端/Comfy/RVM 抠像交接回执已退役；记录保留，未启动旧执行器。", task_id)
            return True
        return self.repository.mutate(retire)

    def _retire_legacy_cutout_execution(self, task_id, reason, *, batch_id=None):
        """Fail closed on a stale Factory cutout intent and preserve its history.

        This is deliberately separate from composition retirement: it never
        touches backgrounds, compositions, or a verified Jianying import.  It
        only stops an old local/cloud/Comfy/RVM cutout request before a worker
        can consume it again.
        """
        def retire(state):
            task = find(state, "tasks", task_id)
            if not self._legacy_cutout_requires_retirement(state, task):
                return False
            retired = self._retire_legacy_cutout_context(task, reason)
            already_reported = retired.get("reported_reason") == reason
            retired["reported_reason"] = reason
            production = task["context"].setdefault("production", {})
            production["legacy_cutout_retired"] = {
                "status": "RETIRED", "reason": reason, "retired_at": now(),
            }
            task.update(status="WAITING_MANUAL", current_stage="cutout", updated_at=now())
            task_stage(state, task_id, "cutout").update(
                status="failed", end_time=now(), error="LEGACY_CUTOUT_RECORD_RETIRED"
            )
            if batch_id:
                batch = next((row for row in state.get("batches", []) if row.get("id") == batch_id), None)
                if batch and batch.get("status") not in {"CANCELLED", "COMPLETED"}:
                    batch.update(status="PAUSED", active_task_id=None, updated_at=now())
                    item = next((row for row in batch.get("items", []) if row.get("task_id") == task_id), None)
                    if item:
                        item.update(status="PAUSED", stage="cutout")
            if not already_reported:
                audit(state, "production.legacy_cutout_retired", task_id,
                      "旧本地/云端/Comfy/RVM 抠像请求已退役；原始记录和媒体保留，未启动任何旧执行器。", task_id)
            return True
        return self.repository.mutate(retire)

    @staticmethod
    def _manual_background_context_present(task):
        """Recognize only a retired manual-background execution request."""
        context = task.get("context", {})
        production = context.get("production", {})
        waiting = production.get("waiting", {})
        return bool(
            waiting.get("reason") == "MANUAL_BACKGROUND_REQUIRED"
            or waiting.get("error_code") == "MANUAL_BACKGROUND_REQUIRED"
            or production.get("background_strategy") == "manual"
            or context.get("background_strategy") == "manual"
        )

    @staticmethod
    def _retire_manual_background_context(task, reason):
        """Preserve an old upload wait while making automation eligible again."""
        context = task.setdefault("context", {})
        production = context.setdefault("production", {})
        waiting = production.get("waiting", {})
        manual_wait = (waiting.get("reason") == "MANUAL_BACKGROUND_REQUIRED"
                       or waiting.get("error_code") == "MANUAL_BACKGROUND_REQUIRED")
        retired = production.setdefault("retired_manual_background", {})
        retired.update(status="RETIRED", reason=reason, retired_at=now())
        if manual_wait:
            history = production.setdefault("manual_background_wait_history", [])
            saved = copy.deepcopy(waiting)
            if saved not in history:
                history.append(saved)
            production.pop("waiting", None)
            retired["waiting"] = saved
        return manual_wait

    def _retire_manual_background_execution(self, task_id, reason, *, batch_id=None):
        """Migrate a stale manual-upload wait to the automatic RPA stage.

        It never fabricates a background or bypasses authorization.  It only
        removes the retired manual gate, saves it as audit history, and lets the
        normal automatic stage re-run its existing dependency/fee checks.
        """
        def retire(state):
            task = find(state, "tasks", task_id)
            if not self._manual_background_context_present(task):
                return False
            manual_wait = self._retire_manual_background_context(task, reason)
            production = task["context"].setdefault("production", {})
            prior_status = task.get("status")
            stopped = (prior_status in {"PAUSED", "CANCELLED", "REJECTED", "SKIPPED", "QUARANTINED"}
                       or production.get("requested_action") in {"pause", "cancel", "stop"})
            if manual_wait and not stopped:
                prompt_id = production.get("requested_prompt_id") or production.get("retired_manual_background", {}).get("waiting", {}).get("prompt_id")
                production.update(requested_stage="background", requested_prompt_id=prompt_id,
                                  automatic=True, retry=False)
                task.update(status="QUEUED", current_stage="background", updated_at=now())
                task_stage(state, task_id, "background").update(status="pending", error=None)
                if batch_id:
                    batch = next((row for row in state.get("batches", []) if row.get("id") == batch_id), None)
                    if batch and batch.get("status") not in {"CANCELLED", "COMPLETED"}:
                        batch.update(status="QUEUED", active_task_id=None, updated_at=now())
                        item = next((row for row in batch.get("items", []) if row.get("task_id") == task_id), None)
                        if item:
                            item.update(status="QUEUED", stage="background")
            audit(state, "production.manual_background_retired", task_id,
                  "旧手动上传背景策略已退役；原等待记录保留，自动 ChatGPT/RPA 路径将重新核验依赖与授权。", task_id)
            return manual_wait and not stopped
        return self.repository.mutate(retire)

    def _record_unqueued_person_version(self, task, record):
        """Keep a non-production decision as history; do not enter old UI work."""
        production = task["context"].setdefault("production", {})
        self._retire_manual_compose_context(task, "UNQUEUED_PERSON_VERSION")
        for key in ("first_composition", "background_dependency_recovery", "system_background_recovery", "background_sequence_failure"):
            if key in production:
                production.setdefault(key + "_history", []).append(production.pop(key))
        production.update(current_person_asset_id=record["person_asset_id"], manual_person_review=copy.deepcopy(record),
                          local_person_adoption={**copy.deepcopy(record), "mode": "RETIRED_UNQUEUED_ONLY", "adopted_at": now()},
                          automatic=False, review_approved=False, retry=False)
        for key in ("requested_stage", "requested_prompt_id"):
            production.pop(key, None)
        task.update(status="WAITING_MANUAL", current_stage="review", updated_at=now())
        # A non-queued historical decision must not rewrite AI failures or
        # imply production approval.  It has no manual renderer to fall back to.

    async def start_from_person_asset(self, asset_id, *, expected_serial_queue_id=None, _serial_authorization_retry=None):
        """Open the existing background pipeline from a verified PERSON_VIDEO asset."""
        self._history_guard(asset_id=asset_id)
        async with self.start_lock:
            state = await asyncio.to_thread(self.repository.state)
            if expected_serial_queue_id:
                group = self._serial_active(state)
                if not group or group['id'] != expected_serial_queue_id:
                    raise HTTPException(409, 'PERSON_SERIAL_QUEUE_CANCELLED')
            asset = next((row for row in state["assets"] if row["id"] == asset_id), None)
            if asset is None or asset.get("registry_status") != "registered":
                raise HTTPException(404, "PERSON_ASSET_NOT_FOUND：纯人像素材没有已登记的媒体文件")
            if asset.get("type") != "person":
                raise HTTPException(409, "PERSON_ASSET_REQUIRED：当前素材不是纯人像视频")
            if (not self.business_asset(asset) or asset.get("status") in {"rejected", "failed"}
                    or asset.get("legacy_reference", {}).get("superseded_by_person_asset_id")):
                raise HTTPException(409, "PERSON_ASSET_NOT_ELIGIBLE：纯人像版本已拒绝、被替代或属于技术验证")
            task = next((row for row in state["tasks"] if row["id"] == asset.get("task_id")), None)
            if task is None or task.get("execution_mode") != "integration":
                raise HTTPException(409, "REAL_TASK_REQUIRED：该纯人像素材没有可执行的真实生产任务")
            if task.get("status") in {"REJECTED", "QUARANTINED", "CANCELLED", "SKIPPED"}:
                raise HTTPException(409, f"TASK_{task['status']}：保留原任务状态，未覆盖审核或失败历史")
            source = next((row for row in state["assets"] if row.get("task_id") == task["id"] and row.get("type") == "source"
                           and row.get("registry_status") == "registered" and self.business_asset(row)), None)
            if source is None:
                raise HTTPException(409, "SOURCE_ASSET_REQUIRED：该纯人像素材缺少已登记的原始视频")
            try:
                path, _ = self.registry.content(asset_id)
                media = await asyncio.to_thread(probe_media, path)
            except (HTTPException, OSError, ValueError, KeyError, TypeError, RuntimeError):
                if not shutil.which("ffprobe"):
                    raise HTTPException(503, "MEDIA_PROBE_TOOL_MISSING：服务未找到 ffprobe，请使用 Factory 启动器恢复媒体环境") from None
                raise HTTPException(422, "PERSON_VIDEO_INVALID：纯人像视频不存在、不可读取或无法解码") from None
            if media.get("duration", 0) <= 0 or media.get("width", 0) <= 0 or media.get("height", 0) <= 0 or media.get("fps", 0) <= 0:
                raise HTTPException(422, "PERSON_VIDEO_INVALID：纯人像视频媒体规格无效")
            if not self._alpha_available(asset):
                raise HTTPException(422, "PERSON_ALPHA_NOT_VERIFIED：当前纯人像缺少已核验的 Alpha 母资产")

            production = task.get("context", {}).get("production", {})
            current_person = production.get("current_person_asset_id")
            if current_person and current_person != asset_id:
                raise HTTPException(409, "PERSON_ASSET_NOT_CURRENT：当前任务已绑定另一个有效人像版本，请从审核中心切换版本")
            if not current_person:
                def adopt(current):
                    selected = find(current, "tasks", task["id"])
                    selected_production = selected["context"].setdefault("production", {})
                    bound = selected_production.get("current_person_asset_id")
                    if bound and bound != asset_id:
                        raise HTTPException(409, "PERSON_ASSET_NOT_CURRENT：任务绑定在检查期间发生变化")
                    selected_production.update(current_person_asset_id=asset_id, review_approved=False)
                await asyncio.to_thread(self.repository.mutate, adopt)
                state = await asyncio.to_thread(self.repository.state)
                task = next(row for row in state["tasks"] if row["id"] == task["id"])
                production = task["context"].get("production", {})

            task_id = task["id"]
            if not self._person_review_approved(task_id, asset):
                raise HTTPException(409, "PERSON_REVIEW_REQUIRED：请先审核当前人物；未请求提示词或背景")
            entry = self._person_pipeline_entry(task, asset)
            entry_stage, entry_prompt_id = entry["stage"], entry.get("prompt_id")
            active_runs = [row for row in state["runs"] if row["task_id"] == task_id and row["status"] in {"queued", "running", "verifying"}]
            active_batch = next((batch for batch in state["batches"] if task_id in batch.get("task_ids", []) and batch.get("status") in ACTIVE_BATCHES
                                 and self._batch_lane(state, batch) == "production"), None)
            if active_runs or active_batch:
                batch_id = active_batch["id"] if active_batch else production.get("batch_id")
                stage = active_runs[-1].get("stage") if active_runs else (production.get("waiting", {}).get("stage") or entry_stage)
                return {"accepted": True, "reused": True, "task_id": task_id, "asset_id": asset_id,
                        "batch_id": batch_id, "status": task.get("status"), "stage": stage,
                        "route": self.workflow_route(task_id, stage),
                        "message": "该纯人像已有运行中的生产任务；已复用，不重复抠像或重复排队"}
            if task.get("status") in {"WAITING_REVIEW", "WAITING_MANUAL"} or (
                    task.get("status") == "COMPLETED" and entry_stage == "review"):
                waiting_stage = production.get("waiting", {}).get("stage")
                stage = "review" if task.get("status") == "WAITING_REVIEW" and waiting_stage in {"review", "quality"} else entry_stage
                return {"accepted": True, "reused": True, "task_id": task_id, "asset_id": asset_id,
                        "batch_id": production.get("batch_id"), "status": task.get("status"), "stage": stage,
                        "route": self.workflow_route(task_id, stage),
                        "message": "该纯人像已有待审核或已完成状态；已按真实背景/合成资产打开对应阶段，不重复执行"}
            if not task.get("collector_result") or task["collector_result"].get("error_code"):
                raise HTTPException(409, "SOURCE_CONTEXT_NOT_READY：任务没有已确认的采集结果，未重新采集")
            retry = task.get("status") in {"FAILED", "COMPLETED"}

        if entry_stage == "review":
            return {"accepted": True, "reused": True, "task_id": task_id, "asset_id": asset_id,
                    "batch_id": production.get("batch_id"), "status": task.get("status"), "stage": entry_stage,
                    "route": self.workflow_route(task_id, entry_stage),
                    "message": "当前人物对应的背景与成片已存在或首条成片仍待审核；未重复提交合成"}

        result = await self.start([task_id], retry=retry, stage=entry_stage,
                                  prompt_id=None if entry_stage == "compose" else entry_prompt_id, person_asset_id=asset_id,
                                  serial_queue_id=expected_serial_queue_id, _serial_authorization_retry=_serial_authorization_retry)
        await self.launch(result["batch_id"])
        message = ("已复用纯人像 RGB + Alpha 母资产（无需重新抠像），进入背景与人脸合成阶段"
                   if entry_stage == "compose"
                   else "已复用纯人像 RGB + Alpha 母资产，先进入背景生成/验证阶段；背景未 READY 前不会启动合成")
        return {**result, "task_id": task_id, "asset_id": asset_id, "reused": False, "stage": entry_stage,
                "route": self.workflow_route(task_id, entry_stage),
                "message": message}

    @staticmethod
    def _person_is_local_only(task, person_id):
        marker = task.get("context", {}).get("production", {}).get("local_person_adoption", {})
        return marker.get("mode") == "LOCAL_MANUAL_ONLY" and marker.get("person_asset_id") == person_id

    def _enqueue_person_auto_in_state(self, state, task_id, person_id, source_id, *, manual_review_id=None, ordinary_review_id=None,
                                      automatic_videofusion_receipt_id=None, fission_round=1):
        """Record newly accepted person once, within the acceptance transaction.

        Old approved assets are never scanned into production.  Admission and
        each dispatch revalidate the bound files and all existing gates.
        """
        if sum(bool(v) for v in (manual_review_id, ordinary_review_id,
                                 automatic_videofusion_receipt_id)) != 1:
            raise HTTPException(409, 'PERSON_AUTO_EVENT_INVALID')
        task = find(state, 'tasks', task_id)
        if self._person_is_local_only(task, person_id):
            raise HTTPException(409, 'PERSON_LOCAL_ONLY：此版本仅保存为本地手动合成，不自动进入生产')
        person = find(state, 'assets', person_id)
        source = find(state, 'assets', source_id)
        production = task.get('context', {}).get('production', {})
        ref = person.get('legacy_reference', {})
        if (task.get('execution_mode') != 'integration' or person.get('task_id') != task_id
                or person.get('type') != 'person' or source.get('task_id') != task_id or source.get('type') != 'source'
                or production.get('current_person_asset_id') != person_id
                or ref.get('source_asset_id', source_id) != source_id or ref.get('source_sha256') != source.get('sha256')
                or not all(isinstance(v, str) and v for v in (person.get('sha256'), ref.get('alpha_sha256'), source.get('sha256')))):
            raise HTTPException(409, 'PERSON_AUTO_IDENTITY_CHANGED')
        if manual_review_id:
            manual = production.get('manual_person_review', {})
            review = next((r for r in state['reviews'] if r.get('id') == manual_review_id), None)
            if (manual.get('review_id') != manual_review_id or manual.get('person_asset_id') != person_id
                    or not review or review.get('task_id') != task_id or review.get('asset_id') != person_id
                    or review.get('status') != 'approved' or person.get('status') != 'approved'):
                raise HTTPException(409, 'PERSON_AUTO_MANUAL_EVENT_CHANGED')
        elif ordinary_review_id:
            review = next((r for r in state['reviews'] if r.get('id') == ordinary_review_id), None)
            if (not review or review.get('task_id') != task_id or review.get('asset_id') != person_id
                    or review.get('status') != 'approved' or person.get('status') != 'approved'
                    or not any(a.get('task_id') == task_id and a.get('action') == 'review.approve'
                               and a.get('entity_id') == ordinary_review_id for a in state.get('audits', []))):
                raise HTTPException(409, 'PERSON_AUTO_REVIEW_EVENT_CHANGED')
        elif not self._automatic_videofusion_receipt_valid(state, task, person, source,
                                                            receipt_id=automatic_videofusion_receipt_id):
            raise HTTPException(409, 'PERSON_AUTO_VIDEOfusion_RECEIPT_CHANGED')
        target_round = int(fission_round or 1)
        groups = [g for owner in state.get('tasks', [])
                  for g in owner.get('context', {}).get('person_serial_queues', [])]
        for group in groups:
            if group.get('status') == 'CANCELLED':
                continue
            for item in group.get('items', []):
                if (item.get('task_id') == task_id and item.get('person_asset_id') == person_id
                        and int(item.get('fission_round') or 1) == target_round
                        and (manual_review_id and item.get('manual_review_id') == manual_review_id
                             or ordinary_review_id and item.get('ordinary_review_id') == ordinary_review_id
                             or automatic_videofusion_receipt_id
                             and item.get('automatic_videofusion_receipt_id') == automatic_videofusion_receipt_id)):
                    return group['id'], False
        active = self._serial_active(state)
        item = {'task_id':task_id, 'person_asset_id':person_id, 'rgb_sha256':person['sha256'],
                'alpha_sha256':ref['alpha_sha256'], 'source_asset_id':source_id, 'source_sha256':source['sha256'],
                'manual_review_id':manual_review_id, 'ordinary_review_id':ordinary_review_id,
                'automatic_videofusion_receipt_id':automatic_videofusion_receipt_id,
                'initial_batch_id':production.get('batch_id'),
                'auto_queued_at':now(),
                **({'fission_round': target_round} if target_round > 1 else {})}
        if active:
            existing_idx = next(
                (idx for idx in range(active.get('cursor', 0), len(active.get('items', [])))
                 if active['items'][idx].get('task_id') == task_id),
                None,
            )
            if existing_idx is not None:
                if task.get('status') in {'COLLECTED', 'FAILED', 'WAITING_REVIEW', 'COMPLETED'}:
                    active['items'][existing_idx] = item
                    queue_id = active['id']
                    audit(state, 'production.person_auto_queued', queue_id,
                          '已用新版剪映精细抠像资产原地更新串行背景队列绑定', task_id)
                    return queue_id, True
                raise HTTPException(409, 'PERSON_AUTO_TASK_ALREADY_QUEUED')
            # Keep the original request identity stable when automatic entries
            # extend a previously submitted explicit queue.
            active.setdefault('request_task_ids', [i['task_id'] for i in active['items']])
            active['items'].append(item)
            queue_id = active['id']
        else:
            queue_id = new_id('person_serial')
            group = {'id':queue_id, 'request_id':str(uuid.uuid4()), 'status':'ACTIVE', 'items':[item],
                     'cursor':0, 'completed':[], 'created_at':now(), 'automatic':True}
            task['context'].setdefault('person_serial_queues', []).append(group)
        audit(state, 'production.person_auto_queued', queue_id,
              ('已按剪映精细抠像的 Alpha 验收回执自动登记；保留来源、未知外部请求和逐次调用凭据'
               if automatic_videofusion_receipt_id else '已按人物通过时间自动登记；保留已有审核、费用和未知请求门槛'), task_id)
        return queue_id, active is None

    @staticmethod
    def _validate_serial_authorization_retry(group, token):
        if token is None:
            return
        if (not group or not isinstance(token, dict) or not token
                or group.get('authorization_retry_intent') != token
                or token.get('queue_id') != group.get('id') or token.get('cursor') != group.get('cursor')
                or token.get('error_code') not in EXTERNAL_AUTHORIZATION_ERRORS
                or token.get('error_code') != (group.get('last_error') or {}).get('code')):
            raise HTTPException(409, 'PERSON_SERIAL_AUTHORIZATION_REQUIRES_REPAIR')

    @staticmethod
    def _person_auto_wake_allowed(group):
        # A prior Factory-AI busy marker must not wake an old cutout route.
        # Authorization, unknown results and pauses remain held as before.
        error = group.get('last_error') or {}
        return not error

    @staticmethod
    def _serial_active(state):
        groups = [group for task in state.get('tasks', [])
                  for group in task.get('context', {}).get('person_serial_queues', [])
                  if group.get('status') == 'ACTIVE']
        if len(groups) > 1:
            raise HTTPException(409, 'PERSON_SERIAL_MULTIPLE_ACTIVE')
        return groups[0] if groups else None

    @staticmethod
    def _serial_member_matches(task, item):
        production = task.get('context', {}).get('production', {})
        return (not item.get('ai_run_id')
                and production.get('current_person_asset_id') == item.get('person_asset_id')
                and (not item.get('automatic_videofusion_receipt_id')
                     or production.get('videofusion_policy', {}).get('approval_version_id')
                     == item['automatic_videofusion_receipt_id']))

    def _serial_guard(self, state, task_ids, *, verify_media=True):
        self._history_guard(task_ids=task_ids, state=state)
        group = self._serial_active(state)
        if not group:
            return
        cursor = group.get('cursor')
        if type(cursor) is not int or not 0 <= cursor < len(group.get('items', [])):
            raise HTTPException(409, 'PERSON_SERIAL_STATE_INVALID')
        item = group['items'][cursor]
        if task_ids != [item['task_id']]:
            raise HTTPException(409, 'PERSON_SERIAL_WAITING_TURN：请等待当前人物的20个成片完成')
        task = find(state, 'tasks', item['task_id'])
        if self._person_is_local_only(task, item.get('person_asset_id')):
            raise HTTPException(409, 'PERSON_LOCAL_ONLY：本地采纳版本不会由 FIFO 恢复自动生产')
        if not self._serial_member_matches(task, item):
            raise HTTPException(409, 'PERSON_SERIAL_IDENTITY_CHANGED')
        if item.get('manual_review_id'):
            review = task.get('context', {}).get('production', {}).get('manual_person_review', {})
            if review.get('review_id') != item['manual_review_id']:
                raise HTTPException(409, 'PERSON_SERIAL_MANUAL_REVIEW_CHANGED')
            self._manual_person_review_evidence(state, item['task_id'], item['person_asset_id'],
                                                require_approved=True, verify_media=verify_media)
        if item.get('ordinary_review_id'):
            review = next((r for r in state.get('reviews', []) if r.get('id') == item['ordinary_review_id']), None)
            if (not review or review.get('task_id') != task['id'] or review.get('asset_id') != item['person_asset_id']
                    or review.get('status') != 'approved' or not any(a.get('task_id') == task['id']
                       and a.get('action') == 'review.approve' and a.get('entity_id') == review['id'] for a in state.get('audits', []))):
                raise HTTPException(409, 'PERSON_SERIAL_REVIEW_CHANGED')
        person = find(state, 'assets', item['person_asset_id'])
        if item.get('ordinary_review_id') and (person.get('status') != 'approved' or person.get('registry_status') != 'registered'):
            raise HTTPException(409, 'PERSON_SERIAL_REVIEW_CHANGED')
        source = find(state, 'assets', item['source_asset_id'])
        if (item.get('automatic_videofusion_receipt_id')
                and not self._automatic_videofusion_receipt_valid(state, task, person, source,
                                                                  receipt_id=item['automatic_videofusion_receipt_id'])):
            raise HTTPException(409, 'PERSON_SERIAL_AUTOMATIC_RECEIPT_CHANGED')
        waiting = task.get('context', {}).get('production', {}).get('waiting', {}) or {}
        if not self._allow_duplicate_billing() and (any(r.get('task_id') == task['id'] and _serial_run_has_unresolved_external_result(state, r, self.settings.storage_root)
                for r in state.get('runs', []))
                or any(str(waiting.get(k) or '').startswith('UNKNOWN_EXTERNAL') for k in ('reason', 'status', 'error_code'))
                or any(c.get('status') in {'STARTED', 'UNKNOWN'} for c in task.get('context', {}).get('production', {}).get('ai_composition_checks', []))):
            raise HTTPException(409, 'UNKNOWN_EXTERNAL_RESULT：存在未确认外部结果，保留回执并停止')
        self._assert_manual_person_no_unknown_external(state, task['id'], source)
        latest_source = next((a for a in reversed(state.get('assets', [])) if a.get('task_id') == task['id']
                              and a.get('type') == 'source' and a.get('registry_status') == 'registered' and self.business_asset(a)), None)
        if not latest_source or latest_source.get('id') != source['id'] or latest_source.get('sha256') != item['source_sha256']:
            raise HTTPException(409, 'PERSON_SERIAL_SOURCE_CHANGED：当前来源与排队人物不一致，已停止')
        source_reviews = task.get('context', {}).get('source_watermark_reviews', [])
        adopted = factory_operator_source_adopted(task, source)
        if not adopted and any(w.get('status') in {'pending', 'manual'} and w.get('asset_id', source['id']) == source['id'] for w in source_reviews):
            raise HTTPException(409, 'SOURCE_WATERMARK_REVIEW_REQUIRED：请先完整核验当前原片水印')
        if not adopted and (task.get('collector_result') or {}).get('decision_reason') == 'watermark_unverified':
            if not any(w.get('status') == 'approved' and w.get('confirmed_full_video_watermark_free') is True
                       and w.get('asset_id') == source['id'] and any(r.get('id') == w.get('review_id')
                           and r.get('task_id') == task_id and r.get('asset_id') == source['id'] and r.get('status') == 'approved'
                           for r in state.get('reviews', [])) for w in source_reviews for task_id in [task['id']]):
                raise HTTPException(409, 'SOURCE_WATERMARK_REVIEW_REQUIRED：请先完整核验当前原片水印')
        ref = person.get('legacy_reference', {})
        if (person.get('sha256') != item['rgb_sha256']
                or ref.get('alpha_sha256') != item['alpha_sha256']
                or source.get('sha256') != item['source_sha256']):
            raise HTTPException(409, 'PERSON_SERIAL_IDENTITY_CHANGED')
        if not verify_media:
            return
        try:
            rgb = person.get('external_path') or person['storage_path']
            if (file_hash(rgb) != item['rgb_sha256'] or file_hash(ref['alpha_path']) != item['alpha_sha256']
                    or file_hash(source['storage_path']) != item['source_sha256']):
                raise HTTPException(409, 'PERSON_SERIAL_MEDIA_CHANGED')
        except (OSError, KeyError, TypeError, ValueError):
            raise HTTPException(409, 'PERSON_SERIAL_MEDIA_UNAVAILABLE') from None

    def person_serial_status(self, task_id=None, *, queue_id=None):
        state = self.repository.state()
        return self._person_serial_status_from_state(state, task_id=task_id, queue_id=queue_id)

    def _person_serial_status_from_state(self, state, task_id=None, *, queue_id=None):
        group = self._serial_active(state)
        if queue_id:
            groups = [g for task in state.get('tasks', []) for g in task.get('context', {}).get('person_serial_queues', []) if g.get('id') == queue_id]
            group = groups[0] if len(groups) == 1 else None
        elif task_id and (not group or not any(i.get('task_id') == task_id for i in group.get('items', []))):
            groups = [g for task in state.get('tasks', []) for g in task.get('context', {}).get('person_serial_queues', [])
                      if any(i.get('task_id') == task_id for i in g.get('items', []))]
            if groups: group = groups[-1]
        if not group:
            return {'status':'NONE', 'message':'尚未建立双人像串行队列'}
        cursor = group['cursor']
        rows = []
        for index, item in enumerate(group['items']):
            task = find(state, 'tasks', item['task_id'])
            if index < cursor:
                status = 'COMPLETED'
            elif index > cursor:
                status = 'WAITING_TURN'
            else:
                status = task.get('status', 'UNKNOWN')
                origin = next((b for b in state.get('batches', []) if b.get('id') == task.get('context', {}).get('production', {}).get('batch_id')), None)
                if origin and origin.get('status') == 'PAUSED': status = 'PAUSED'
            rows.append({'task_id':item['task_id'], 'person_asset_id':item['person_asset_id'], 'status':status})
        active = group['items'][cursor]['task_id'] if group['status'] == 'ACTIVE' else None
        detail = group.get('last_error') or {}
        if active and detail:
            rows[cursor]['status'] = 'WAITING_MANUAL'
        message = (detail.get('message') if active and detail else
                   '当前人物完成20个成片后自动开始下一条；首条审核和异常等待保持有效' if active else
                   '串行队列已取消；任务和素材均保留' if group['status'] == 'CANCELLED' else '两条人物均已完成20个成片')
        return {'status':group['status'], 'queue_id':group['id'], 'request_id':group.get('request_id'), 'task_ids':group.get('request_task_ids', [x['task_id'] for x in group['items']]),
                'active_task_id':active, 'items':rows, 'message':message, 'error_code':detail.get('code')}

    @staticmethod
    def _serial_request_match(state, request_id, task_ids):
        groups = [g for task in state.get('tasks', [])
                  for g in task.get('context', {}).get('person_serial_queues', [])
                  if g.get('request_id') == request_id]
        if len(groups) > 1:
            raise HTTPException(409, 'PERSON_SERIAL_REQUEST_ID_DUPLICATE')
        if groups and groups[0].get('request_task_ids', [item['task_id'] for item in groups[0]['items']]) != task_ids:
            raise HTTPException(409, 'PERSON_SERIAL_REQUEST_ID_CONFLICT')
        return groups[0] if groups else None

    async def start_person_serial_queue(self, task_ids, request_id):
        if isinstance(task_ids, list) and all(isinstance(t, str) for t in task_ids):
            self._history_guard(task_ids=task_ids)
        try:
            if not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id:
                raise ValueError
        except (ValueError, AttributeError):
            raise HTTPException(422, 'PERSON_SERIAL_REQUEST_ID_REQUIRED') from None
        if (not isinstance(task_ids, list) or len(task_ids) < 2 or len(task_ids) > 100
                or len(set(task_ids)) != len(task_ids)
                or any(not isinstance(x, str) or not x for x in task_ids)):
            raise HTTPException(422, 'PERSON_SERIAL_TWO_DISTINCT_TASKS_REQUIRED')
        # Keep serial-queue admission independent of retired AI handoffs.
        async with self.person_serial_lock:
            async with self.start_lock:
                state = await asyncio.to_thread(self.repository.state)
                prior = self._serial_request_match(state, request_id, task_ids)
                if prior:
                    result = self._person_serial_status_from_state(state, queue_id=prior['id'])
                    return {'accepted':True, **result}
                if self._serial_active(state):
                    raise HTTPException(409, 'PERSON_SERIAL_QUEUE_ALREADY_ACTIVE')
                if not (await asyncio.to_thread(self.policy)).get('auto_advance'):
                    raise HTTPException(409, 'PERSON_SERIAL_AUTO_ADVANCE_DISABLED')
                if any(r.get('status') in {'queued','running','verifying'} and r.get('task_id') != task_ids[0] for r in state['runs']):
                    raise HTTPException(409, 'PERSON_SERIAL_OTHER_TASK_ACTIVE')
                if any(b.get('status') in {'QUEUED','RUNNING'} and b.get('task_ids') != [task_ids[0]] for b in state['batches']):
                    raise HTTPException(409, 'PERSON_SERIAL_OTHER_BATCH_ACTIVE')
                items = []
                for index, task_id in enumerate(task_ids):
                    task = find(state, 'tasks', task_id)
                    production = task.get('context', {}).get('production', {})
                    person_id = production.get('current_person_asset_id')
                    person = next((a for a in state['assets'] if a.get('id') == person_id and a.get('task_id') == task_id and a.get('type') == 'person'), None)
                    if not person or task.get('execution_mode') != 'integration' or task.get('status') in {'REJECTED','QUARANTINED','CANCELLED','SKIPPED','PAUSED'}:
                        raise HTTPException(409, 'PERSON_SERIAL_PERSON_NOT_ELIGIBLE')
                    if task.get('status') == 'FAILED':
                        raise HTTPException(409, 'PERSON_SERIAL_TASK_NEEDS_RESOLUTION：失败任务必须先通过当前剪映人物版本或背景恢复路径处理')
                    elif task.get('status') in {'WAITING_MANUAL','COMPLETED'}:
                        raise HTTPException(409, 'PERSON_SERIAL_TASK_NEEDS_RESOLUTION：请先处理任务失败、等待或既有完成状态')
                    if task.get('status') == 'WAITING_REVIEW':
                        checkpoint = production.get('first_composition', {})
                        first_asset = next((a for a in state['assets'] if a.get('id') == checkpoint.get('composition_asset_id') and a.get('task_id') == task_id and a.get('type') == 'compose'), None)
                        pending_review = any(r.get('task_id') == task_id and r.get('asset_id') == checkpoint.get('composition_asset_id')
                                             and r.get('status') in {'pending','manual'} for r in state.get('reviews', []))
                        if (index != 0 or not first_asset or not pending_review or checkpoint.get('person_asset_id') != person_id
                                or checkpoint.get('composition_sha256') != first_asset.get('sha256')):
                            raise HTTPException(409, 'PERSON_SERIAL_REVIEW_NEEDS_RESOLUTION：请先处理当前审核')
                    elif index and task.get('status') not in {'COLLECTED','CREATED','FAILED'}:
                        raise HTTPException(409, 'PERSON_SERIAL_SECOND_NOT_READY：第二条尚不能安全自动启动')
                    if any(b.get('status') == 'PAUSED' and task_id in b.get('task_ids', []) for b in state.get('batches', [])):
                        raise HTTPException(409, 'PERSON_SERIAL_TASK_PAUSED')
                    if index and (any(r.get('task_id') == task_id and r.get('status') in {'queued','running','verifying'} for r in state['runs'])
                                  or any(b.get('status') in {'QUEUED','RUNNING'} and task_id in b.get('task_ids', []) for b in state['batches'])):
                        raise HTTPException(409, 'PERSON_SERIAL_SECOND_ALREADY_ACTIVE')
                    if not self._allow_duplicate_billing():
                        if any(r.get('task_id') == task_id and r.get('error_code') == 'UNKNOWN_EXTERNAL_REQUEST' for r in state['runs']):
                            raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST')
                        if any(x.get('status') in {'STARTED','UNKNOWN'} for x in production.get('ai_composition_checks', [])):
                            raise HTTPException(409, 'UNKNOWN_EXTERNAL_RESULT')
                    source, _ = await self._saved_context(task)
                    if not factory_operator_source_adopted(task, source) and any(
                           x.get('status') in {'pending','manual'} and x.get('asset_id', source['id']) == source['id']
                           for x in task.get('context', {}).get('source_watermark_reviews', [])):
                        raise HTTPException(409, 'SOURCE_WATERMARK_REVIEW_REQUIRED')
                    manual_record = production.get('manual_person_review', {})
                    manual_review_id = None
                    if manual_record.get('person_asset_id') == person_id:
                        await asyncio.to_thread(self._manual_person_review_evidence, state, task_id, person_id, require_approved=True)
                        manual_review_id = manual_record['review_id']
                    else:
                        if production.get('ai_person_handoff'):
                            # An imported Jianying person can coexist with an
                            # archived Factory receipt.  Retire that receipt,
                            # then use the normal current-person review gate.
                            await asyncio.to_thread(
                                self._retire_legacy_cutout_receipt,
                                task_id,
                                'LEGACY_CUTOUT_SERIAL_QUEUE_RETIRED',
                            )
                        if not self._person_review_approved(task_id, person):
                            raise HTTPException(409, 'PERSON_SERIAL_PERSON_REVIEW_REQUIRED')
                    if not await asyncio.to_thread(self._alpha_available, person):
                        raise HTTPException(409, 'PERSON_ALPHA_NOT_VERIFIED')
                    if source['id'] != person.get('legacy_reference', {}).get('source_asset_id', source['id']) or source['sha256'] != person.get('legacy_reference', {}).get('source_sha256'):
                        raise HTTPException(409, 'PERSON_SERIAL_SOURCE_CHANGED')
                    items.append({'task_id':task_id, 'person_asset_id':person_id, 'rgb_sha256':person['sha256'],
                        'alpha_sha256':person['legacy_reference']['alpha_sha256'], 'source_asset_id':source['id'],
                        'source_sha256':source['sha256'], 'manual_review_id':manual_review_id,
                        'initial_batch_id':production.get('batch_id')})
                group = {'id':new_id('person_serial'), 'request_id':request_id, 'status':'ACTIVE', 'items':items, 'cursor':0,
                         'completed':[], 'created_at':now()}
                def commit(current):
                    prior = self._serial_request_match(current, request_id, task_ids)
                    if prior:
                        return prior['id'], False, self._person_serial_status_from_state(current, queue_id=prior['id'])
                    if self._serial_active(current): raise HTTPException(409, 'PERSON_SERIAL_QUEUE_ALREADY_ACTIVE')
                    for item in items:
                        task = find(current, 'tasks', item['task_id'])
                        if not self._serial_member_matches(task, item): raise HTTPException(409, 'PERSON_SERIAL_IDENTITY_CHANGED')
                        if item.get('manual_review_id'):
                            record = task.get('context', {}).get('production', {}).get('manual_person_review', {})
                            if record.get('review_id') != item['manual_review_id']:
                                raise HTTPException(409, 'PERSON_SERIAL_MANUAL_REVIEW_CHANGED')
                            self._manual_person_review_evidence(current, item['task_id'], item['person_asset_id'], require_approved=True)
                        person = find(current, 'assets', item['person_asset_id'])
                        source = find(current, 'assets', item['source_asset_id'])
                        if (person.get('sha256') != item['rgb_sha256'] or person.get('legacy_reference', {}).get('alpha_sha256') != item['alpha_sha256']
                                or source.get('sha256') != item['source_sha256']): raise HTTPException(409, 'PERSON_SERIAL_IDENTITY_CHANGED')
                    find(current, 'tasks', task_ids[0])['context'].setdefault('person_serial_queues', []).append(copy.deepcopy(group))
                    audit(current, 'production.person_serial_created', group['id'], '指定两个人物按顺序生产，20项完成后进入下一条', task_ids[0])
                    return group['id'], True, self._person_serial_status_from_state(current, queue_id=group['id'])
                # Shield the transaction from HTTP disconnect. Even if the caller is
                # cancelled just after commit, its callback schedules the durable queue.
                commit_task = asyncio.create_task(asyncio.to_thread(self.repository.mutate, commit))
                def wake_after_commit(done):
                    if done.cancelled(): return
                    try:
                        queue_id, created, view = done.result()
                    except Exception:
                        return  # The request receives the same exception.
                    if created and view.get('status') == 'ACTIVE':
                        self._schedule_person_serial_resume(queue_id)
                commit_task.add_done_callback(wake_after_commit)
                committed_id, created, view = await asyncio.shield(commit_task)
        return {'accepted':True, **view}

    def _schedule_person_serial_resume(self, queue_id):
        # Coalesce wakes by durable queue identity; a cancelled older queue must
        # never swallow the wake for a newly committed queue.
        if getattr(self, 'closing', False):
            return
        pending = getattr(self, 'person_serial_pending_wakes', None)
        if pending is None:
            pending = self.person_serial_pending_wakes = set()
        pending.add(queue_id)
        existing = getattr(self, 'person_serial_resume_task', None)
        if existing and not existing.done():
            return
        async def wake():
            while pending and not getattr(self, 'closing', False):
                expected_queue_id = pending.pop()
                try:
                    await self.resume_person_serial_queue(expected_queue_id=expected_queue_id)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logging.getLogger(__name__).exception('Failed to resume durable person serial queue')
        self.person_serial_resume_task = asyncio.create_task(wake())

    async def resume_person_serial_queue(self, *, expected_queue_id=None):
        state = await asyncio.to_thread(self.repository.state)
        group = self._serial_active(state)
        if not group or (expected_queue_id is not None and group.get('id') != expected_queue_id): return
        retired, _ = blocked_ids(state)
        if any(item.get("task_id") in retired for item in group.get("items", [])):
            return
        item = group['items'][group['cursor']]
        task = find(state, 'tasks', item['task_id'])
        if item.get('ai_run_id'):
            # Historical serial queues can still point at an old Factory AI
            # handoff.  Preserve the queue record and stop it visibly instead
            # of invoking the retired handoff dispatcher.
            await asyncio.to_thread(
                self._retire_legacy_cutout_receipt,
                task['id'],
                'LEGACY_CUTOUT_SERIAL_RESUME_RETIRED',
            )
            def hold_retired(current):
                live = self._serial_active(current)
                if live and live.get('id') == group['id'] and live.get('cursor') == group['cursor']:
                    live['last_error'] = {
                        'code': 'LEGACY_CUTOUT_RECEIPT_RETIRED',
                        'message': '旧 AI 人像交接队列已退役；历史记录保留，未启动旧执行器。',
                        'at': now(),
                    }
            await asyncio.to_thread(self.repository.mutate, hold_retired)
            return
        # A previously refused external authorization must not start just because
        # a service restart observed a newly edited ledger. The operator's one-click
        # intent is bound to the durable queue, cursor and exact refusal.
        refusal = group.get('last_error') or {}
        if refusal.get('code') in EXTERNAL_AUTHORIZATION_ERRORS:
            intent = group.get('authorization_retry_intent') or {}
            if (intent.get('queue_id') != group.get('id') or intent.get('cursor') != group.get('cursor')
                    or intent.get('error_code') != refusal.get('code')):
                return
            # State can change after the click or while the process is down. Do
            # not consume a durable intent when any external outcome is unknown.
            unknown_run = False if self._allow_duplicate_billing() else _serial_unknown_run_blocks(state, task['id'], self.settings.storage_root)
            unknown_ticket = False if self._allow_duplicate_billing() else await asyncio.to_thread(unresolved_business_tickets, self.settings.storage_root)
            if unknown_run or unknown_ticket:
                def hold_unknown(current):
                    live = self._serial_active(current)
                    if (live and live.get('id') == group['id'] and live.get('cursor') == group['cursor']
                            and live.get('authorization_retry_intent') == intent):
                        live.pop('authorization_retry_intent', None)
                        # Preserve the authorization refusal code so restart never
                        # treats this as an unrestricted resumable queue.
                        live['last_error'] = {**refusal, 'blocked_reason':'UNKNOWN_EXTERNAL_REQUEST',
                            'message':'存在未确认外部请求；保留原队列与回执，核实后再使用一键修复。', 'at':now()}
                await asyncio.to_thread(self.repository.mutate, hold_unknown)
                return
        try:
            await asyncio.to_thread(self._serial_guard, state, [task['id']])
        except HTTPException as exc:
            def identity_wait(current):
                live = self._serial_active(current)
                if live and live.get('id') == group['id'] and live.get('cursor') == group['cursor']:
                    live.pop('authorization_retry_intent', None)
                    live['last_error'] = {'code':str(exc.detail).split('：',1)[0], 'message':str(exc.detail), 'at':now()}
            await asyncio.to_thread(self.repository.mutate, identity_wait)
            return
        if any(b.get('status') in {'QUEUED','RUNNING','PAUSED'} and task['id'] in b.get('task_ids', [])
               and self._batch_lane(state, b) == 'production' for b in state['batches']): return
        if any(r.get('task_id') == task['id'] and (r.get('status') in {'queued','running','verifying'}
                or (not self._allow_duplicate_billing() and r.get('error_code') == 'UNKNOWN_EXTERNAL_REQUEST' and not _resolved_adoption_run(state,r,self.settings.storage_root)))
               for r in state['runs']): return
        if task.get('status') == 'FAILED':
            if self._serial_finalization_failure(state, group, task):
                await self._reconcile_serial_finalization(group['id'])
                return
            if self._is_sequence_local_compose_failure(state, task):
                retries_map = group.get('local_compose_auto_retries') or {}
                used_retries = int(retries_map.get(task['id']) or 0)
                if used_retries < 2:
                    def mark_auto_retry(current):
                        live = self._serial_active(current)
                        if live and live.get('id') == group['id'] and live.get('cursor') == group['cursor']:
                            live.setdefault('local_compose_auto_retries', {})[task['id']] = used_retries + 1
                            live.pop('last_error', None)
                            audit(current, 'production.person_serial_local_compose_retry', group['id'],
                                  f"本地合成阶段临时失败自动续跑 ({used_retries + 1}/2)，不重复任何外部付费请求", task['id'])
                    await asyncio.to_thread(self.repository.mutate, mark_auto_retry)
                    try:
                        res = await self.continue_task(task['id'], stage='background', explicit=True)
                        if res.get('accepted') and res.get('batch_id'):
                            await self.launch(res['batch_id'])
                    except HTTPException as exc:
                        def save_retry_err(current):
                            live = self._serial_active(current)
                            if live and live.get('id') == group['id'] and live.get('cursor') == group['cursor']:
                                live['last_error'] = {'code': str(exc.detail).split('：', 1)[0][:120],
                                                      'message': str(exc.detail)[:500], 'at': now()}
                        await asyncio.to_thread(self.repository.mutate, save_retry_err)
                    return
                if not group.get('last_error'):
                    seq_err = (task.get('context') or {}).get('production', {}).get('background_sequence_failure') or {}
                    def surface_compose_err(current):
                        live = self._serial_active(current)
                        if live and live.get('id') == group['id'] and live.get('cursor') == group['cursor'] and not live.get('last_error'):
                            live['last_error'] = {
                                'code': str(seq_err.get('error_code') or 'VIDEOFUSION_COMPOSE_FAILED'),
                                'stage': 'compose',
                                'message': f"BG{int(seq_err.get('ordinal') or 0):02d} 本地合成连续重试仍失败，请检查合成日志后继续",
                                'at': now(),
                            }
                    await asyncio.to_thread(self.repository.mutate, surface_compose_err)
            return
        elif task.get('status') in {'WAITING_REVIEW', 'WAITING_MANUAL'} and refusal.get('code') in EXTERNAL_AUTHORIZATION_ERRORS:
            production = task.get('context', {}).get('production', {})
            checkpoint = production.get('first_composition', {})
            if checkpoint and (checkpoint.get('person_asset_id') != item.get('person_asset_id')
                    or not await asyncio.to_thread(self._first_composition_release_allowed, task['id'])):
                return
            if task.get('status') == 'WAITING_REVIEW' and not checkpoint:
                return
            if task.get('status') == 'WAITING_MANUAL':
                saved_wait = production.get('external_authorization_wait', {})
                if (saved_wait.get('error_code') != refusal.get('code') or saved_wait.get('stage') not in {'prompt', 'background'}
                        or saved_wait.get('stage') != refusal.get('stage') or saved_wait.get('prompt_id') != refusal.get('prompt_id')):
                    return
            try:
                preflight = await asyncio.to_thread(self._serial_preflight_authorization_wait, state, group)
                entry = ({'stage':preflight['entry_stage'], 'prompt_id':preflight.get('entry_prompt_id')}
                         if preflight else {})
                result = await self.continue_task(task['id'], _serial_authorization_retry=intent, **entry)
            except HTTPException as exc:
                def hold_failed(current):
                    live = self._serial_active(current)
                    if (live and live.get('id') == group['id'] and live.get('cursor') == group['cursor']
                            and live.get('authorization_retry_intent') == intent):
                        live.pop('authorization_retry_intent', None)
                        live['last_error'] = {**refusal, 'blocked_reason':str(exc.detail).split('：',1)[0],
                                              'message':'续跑条件变化；保留原等待与回执，请检查后一键修复。', 'at':now()}
                await asyncio.to_thread(self.repository.mutate, hold_failed)
                return
            if result.get('accepted') and result.get('batch_id'):
                await self.launch(result['batch_id'])
            return
        elif task.get('status') in {'WAITING_MANUAL','WAITING_REVIEW','PAUSED','CANCELLED','REJECTED','QUARANTINED','SKIPPED'}: return
        try:
            await self.start_from_person_asset(item['person_asset_id'], expected_serial_queue_id=group['id'], **({'_serial_authorization_retry':intent} if refusal.get('code') in EXTERNAL_AUTHORIZATION_ERRORS else {}))
        except HTTPException as exc:
            # Persist a visible pre-submission wait; preserve all evidence.
            detail = exc.detail
            code = detail.get('code', 'PERSON_SERIAL_WAITING') if isinstance(detail, dict) else str(detail).split('：', 1)[0]
            message = detail.get('message', str(detail)) if isinstance(detail, dict) else str(detail)
            checks = detail.get('checks', []) if isinstance(detail, dict) else []
            denied = next((row for row in checks if row.get('task_id') == task['id']
                           and row.get('stage') in {'prompt', 'background'} and row.get('error_code') == code), None)
            def save_wait(current):
                live = self._serial_active(current)
                if live and live.get('id') == group['id'] and live.get('cursor') == group['cursor']:
                    live.pop('authorization_retry_intent', None)
                    live['last_error'] = {'code':str(code)[:120], 'message':str(message)[:500], 'at':now()}
                    if code in EXTERNAL_AUTHORIZATION_ERRORS:
                        binding = self._serial_preflight_authorization_wait(current, live)
                        if binding:
                            stage = denied['stage'] if denied else binding['stage']
                            prompt_id = binding.get('prompt_id') if stage == binding['stage'] else None
                            authorization = self._external_authorization(task['id'], stage)
                            self._save_external_authorization_wait(current, task['id'], stage, code, message,
                                                                   prompt_id, authorization.get('sha256'))
            await asyncio.to_thread(self.repository.mutate, save_wait)
            return

    async def cancel_person_serial_queue(self, queue_id):
        if not isinstance(queue_id, str) or not queue_id:
            raise HTTPException(422, 'PERSON_SERIAL_QUEUE_ID_REQUIRED')
        async with self.person_serial_lock:
            async with self.start_lock:
                state = await asyncio.to_thread(self.repository.state)
                groups = [g for task in state.get('tasks', []) for g in task.get('context', {}).get('person_serial_queues', []) if g.get('id') == queue_id]
                if len(groups) != 1: raise HTTPException(404, 'PERSON_SERIAL_QUEUE_NOT_FOUND')
                group = groups[0]
                if group.get('status') == 'CANCELLED':
                    return {'accepted':True, **self.person_serial_status(queue_id=queue_id)}
                if group.get('status') != 'ACTIVE': raise HTTPException(409, 'PERSON_SERIAL_QUEUE_NOT_ACTIVE')
                ids = {i['task_id'] for i in group['items']}
                def assert_no_work(current):
                    if any(b.get('status') in {'QUEUED','RUNNING'} and ids.intersection(b.get('task_ids', [])) for b in current.get('batches', [])):
                        raise HTTPException(409, 'PERSON_SERIAL_WORK_RUNNING：请先等待当前任务结束或正常暂停')
                    if any(r.get('task_id') in ids and (str(r.get('status') or '').lower() in {'queued','running','verifying','submitted','submitting'}
                           or (not self._allow_duplicate_billing() and _serial_run_has_unresolved_external_result(current, r, self.settings.storage_root)))
                           for r in current.get('runs', [])):
                        raise HTTPException(409, 'PERSON_SERIAL_UNKNOWN_OR_RUNNING：请先核实正在执行或结果未知的请求')
                    if not self._allow_duplicate_billing():
                        for item in group['items']:
                            task = find(current, 'tasks', item['task_id'])
                            production = task.get('context', {}).get('production', {})
                            checks = production.get('ai_composition_checks', [])
                            waiting = production.get('waiting') or {}
                            if (any(c.get('status') in {'STARTED','UNKNOWN'} for c in checks)
                                    or any(str(waiting.get(k) or '').startswith('UNKNOWN_EXTERNAL') for k in ('status','reason','error_code'))):
                                raise HTTPException(409, 'PERSON_SERIAL_UNKNOWN_OR_RUNNING')
                assert_no_work(state)
                def commit(current):
                    live = self._serial_active(current)
                    if not live or live['id'] != queue_id: raise HTTPException(409, 'PERSON_SERIAL_QUEUE_CHANGED')
                    assert_no_work(current)
                    live.update(status='CANCELLED', cancelled_at=now())
                    audit(current, 'production.person_serial_cancelled', queue_id, '用户取消串行队列；人物、背景、任务及历史全部保留，不自动重交', live['items'][0]['task_id'])
                await asyncio.to_thread(self.repository.mutate, commit)
        return {'accepted':True, **self.person_serial_status(queue_id=queue_id)}

    @staticmethod
    def _serial_finalization_failure(state, group, task):
        """Identify only a finished final member hit by the historical raw-UNKNOWN guard."""
        task_id = task['id']
        production = task.get('context', {}).get('production', {})
        cursor = group.get('cursor')
        items = group.get('items', [])
        if (group.get('status') != 'ACTIVE' or not items or type(cursor) is not int or cursor != len(items) - 1
                or items[cursor].get('task_id') != task_id or not items[cursor].get('manual_review_id')
                or group.get('last_error') or group.get('authorization_retry_intent')
                or task.get('status') != 'FAILED' or task.get('current_stage') != 'compose'
                or production.get('asset_family_deleted') or production.get('waiting')
                or production.get('first_composition', {}).get('human_review') != 'APPROVED'):
            return None
        batches = [b for b in state['batches'] if task_id in b.get('task_ids', [])]
        batch = max(batches, key=lambda b: (b.get('updated_at') or '', b['id']), default={})
        if (any(b.get('status') in ACTIVE_BATCHES or b.get('active_task_id') == task_id for b in batches)
                or not batch or batch['id'] != production.get('batch_id') or batch.get('active_task_id') is not None
                or batch.get('status') != 'COMPLETED_WITH_ERRORS' or batch.get('task_ids') != [task_id]
                or len(batch.get('items', [])) != 1 or batch['items'][0].get('task_id') != task_id
                or batch['items'][0].get('status') != 'FAILED' or batch['items'][0].get('stage') != 'compose'):
            return None
        runs = [r for r in state['runs'] if r.get('task_id') == task_id]
        errors = [e for e in state.get('errors', []) if e.get('task_id') == task_id]
        if (any(str(r.get('status') or '').lower() in {'queued','running','verifying','submitted','submitting'} for r in runs)
                or not any(r.get('error_code') == 'UNKNOWN_EXTERNAL_REQUEST' for r in runs)):
            return None
        run = max(runs, key=lambda r: (r.get('created_at') or '', r['id']), default={})
        error = max(errors, key=lambda e: (e.get('created_at') or '', e['id']), default={})
        prompt_id = production.get('active_prompt_id')
        result = production.get('results', {}).get(f'compose:{prompt_id}', {})
        if (not prompt_id or not run.get('id') or run['id'] != production.get('active_run_id')
                or run.get('stage') != 'compose' or run.get('status') != 'success'
                or result.get('run_id') != run['id'] or result.get('status') != 'READY'
                or error.get('provider') != 'FactoryProductionQueue' or error.get('stage') != 'compose'
                or error.get('code') != 'PRODUCTION_ERROR' or error.get('message') != 'UNKNOWN_EXTERNAL_RESULT'
                or not run.get('finished_at') or not error.get('created_at') or not batch.get('updated_at')
                or not run['finished_at'] <= error['created_at'] <= batch['updated_at']):
            return None
        return batch['id'], error['id'], run['id'], prompt_id

    async def _reconcile_serial_finalization(self, queue_id):
        # Use the same admission lock order. The only mutation is the final
        # queue receipt, so a restart cannot turn this into production dispatch.
        async with self.person_serial_lock:
            async with self.start_lock:
                return await asyncio.to_thread(self._record_serial_finalization_recovery, queue_id)

    def _record_serial_finalization_recovery(self, queue_id):
        state = self.repository.state()
        group = self._serial_active(state)
        if (not group or group['id'] != queue_id or not group.get('items')
                or type(group.get('cursor')) is not int or group['cursor'] != len(group['items']) - 1):
            return False
        task_id = group['items'][-1]['task_id']
        task = find(state, 'tasks', task_id)
        failure = self._serial_finalization_failure(state, group, task)
        if not failure:
            return False
        try:
            self._serial_guard(state, [task_id])
            if unresolved_business_tickets(self.settings.storage_root):
                return False
            member = group['items'][group['cursor']]
            person = find(state, 'assets', member['person_asset_id'])
            quality = self._resolved_person_quality(task_id, person)
            if not quality or quality.get('status') != 'PASS' or not self._first_review_approved(task_id, person):
                return False
            production = task['context']['production']
            first = production['first_composition']
            approval = next((a for a in state['audits'] if a.get('task_id') == task_id and a.get('action') == 'review.approve'
                             and a.get('entity_id') == first.get('review_id')), None)
            quality_run = next((r for r in state['runs'] if r['id'] == quality.get('processing_run_id')), None)
            if (quality['id'] != first.get('quality_id') or quality['fingerprint'] != first.get('quality_fingerprint')
                    or not approval or not quality_run):
                return False
            quality_path = self.registry.allowed_path(first['quality_report_path'])
            if file_hash(quality_path) != first['quality_report_sha256']:
                return False
            prompts = sorted((p for p in state['prompts'] if p['task_id'] == task_id and p['status'] != 'MOCK'),
                             key=lambda p: p.get('ordinal') or 0)
            if [p.get('ordinal') for p in prompts] != list(range(1, 21)) or prompts[-1]['id'] != failure[3]:
                return False
            if any(p['status'] != 'READY' for p in prompts):
                return False
            implementation = self._media_implementation('compose')
            rows, evidence = [], []
            for prompt in prompts:
                background = self._asset(task_id, 'background', prompt['id'], state=state)
                composition = self._asset(task_id, 'compose', prompt['id'], person=person, background=background,
                                          state=state, implementation=implementation) if background else None
                if not composition:
                    return False
                if prompt['ordinal'] == 1 and (composition['id'] != first.get('composition_asset_id')
                        or background['id'] != first.get('background_asset_id')):
                    return False
                if prompt['ordinal'] == 20 and composition['legacy_reference'].get('processing_run_id') != failure[2]:
                    return False
                review = [r for r in state['reviews'] if r['task_id'] == task_id and r['asset_id'] == composition['id']]
                if len(review) != 1 or review[0]['status'] not in {'approved', 'pending'}:
                    return False
                if prompt['ordinal'] == 1 and (review[0]['id'] != first['review_id'] or review[0]['status'] != 'approved'):
                    return False
                path = self.registry.allowed_path(composition['legacy_reference']['manifest_path'])
                if not path.is_relative_to(self.settings.storage_root.resolve()):
                    return False
                manifest_bytes = path.read_bytes()
                manifest = json.loads(manifest_bytes)
                expected = {'schema':'factory.composition.v1', 'status':'READY', 'full_decode_verified':True,
                    'cutout_inference_executions':0, 'task_id':task_id,
                    'context_id':task['context']['task_context']['context_id'], 'person_asset_id':person['id'],
                    'background_asset_id':background['id'], 'rgb_sha256':member['rgb_sha256'],
                    'alpha_sha256':member['alpha_sha256'], 'source_sha256':member['source_sha256'],
                    'background_sha256':background['sha256'], 'output_sha256':composition['sha256']}
                frames = person['probe_metadata']['frame_count']
                reconstructed = bool(manifest.get('timeline_reconstructed'))
                out_frames = manifest.get('output_media', {}).get('frame_count')
                frames_ok = (manifest.get('source_media', {}).get('frame_count') == frames
                             and (bool(out_frames and out_frames > 0) if reconstructed else out_frames == frames))
                if (any(manifest.get(key) != value for key, value in expected.items()) or not frames or not frames_ok):
                    return False
                manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
                if prompt['ordinal'] == 1 and manifest_hash != first['manifest_sha256']:
                    return False
                rows.append((prompt, background, composition, review, path, manifest_hash))
                evidence.append({'ordinal':prompt['ordinal'], 'prompt_id':prompt['id'],
                    'background_id':background['id'], 'background_sha256':background['sha256'],
                    'composition_id':composition['id'], 'composition_sha256':composition['sha256']})

            def commit(current):
                live = self._serial_active(current)
                live_task = find(current, 'tasks', task_id)
                if (live != group or live_task != task or self._serial_finalization_failure(current, live, live_task) != failure
                        or unresolved_business_tickets(self.settings.storage_root)):
                    raise HTTPException(409, 'PERSON_SERIAL_FINALIZATION_CHANGED')
                self._serial_guard(current, [task_id])
                if (find(current, 'assets', person['id']) != person or file_hash(quality_path) != first['quality_report_sha256']
                        or quality not in current['quality_assessments'] or quality_run not in current['runs']
                        or approval not in current['audits']):
                    raise HTTPException(409, 'PERSON_SERIAL_FINALIZATION_CHANGED')
                for prompt, background, composition, review, path, manifest_hash in rows:
                    if (find(current, 'prompts', prompt['id']) != prompt
                            or [r for r in current['reviews'] if r['task_id'] == task_id and r['asset_id'] == composition['id']] != review
                            or file_hash(path) != manifest_hash or any(find(current, 'assets', a['id']) != a
                                or file_hash(a['storage_path']) != a['sha256'] for a in (background, composition))):
                        raise HTTPException(409, 'PERSON_SERIAL_FINALIZATION_CHANGED')
                batch = find(current, 'batches', failure[0])
                self._record_serial_completed(current, live, live_task, batch, batch['items'][0], person, evidence,
                                              recovered_error_id=failure[1])

            self.repository.mutate(commit)
            return True
        except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    @staticmethod
    def _record_serial_completed(state, group, task, batch, batch_item, person, evidence, *, recovered_error_id=None, automatic_videofusion=False, skipped_ordinals=()):
        # The batch and cursor move together so a restart cannot claim the old task.
        finished_at = now()
        production = task.get('context', {}).get('production', {})
        checkpoint = production.get('first_composition', {})
        batch_item.update(status='COMPLETED' if automatic_videofusion else 'WAITING_REVIEW',
                          stage='final' if automatic_videofusion else 'review')
        batch.update(status='COMPLETED' if automatic_videofusion else 'COMPLETED_WITH_ERRORS',
                     active_task_id=None, updated_at=finished_at)
        task.update(status='COMPLETED' if automatic_videofusion else 'WAITING_REVIEW',
                    current_stage='final' if automatic_videofusion else 'review',
                    progress=100 if automatic_videofusion else task.get('progress', 0), updated_at=finished_at)
        receipt = {'task_id':task['id'], 'person_asset_id':person['id'], 'assets':copy.deepcopy(evidence), 'completed_at':finished_at}
        message = 'VideoFusion 人物审核后20个背景成片与质量凭据均已核验，释放下一条' if automatic_videofusion else '当前人物20个背景成片已核验，释放下一条'
        if skipped_ordinals:
            receipt['skipped_ordinals'] = list(skipped_ordinals)
            production['background_sequence_summary'] = {'completed':len(evidence), 'skipped_ordinals':list(skipped_ordinals)}
            message = f'已核验 {len(evidence)} 条成片，跳过 {len(skipped_ordinals)} 个编号；释放下一条'
            if not evidence:
                batch_item.update(status='FAILED',stage='background')
                batch.update(status='COMPLETED_WITH_ERRORS')
                task.update(status='FAILED',current_stage='background',progress=0)
        if automatic_videofusion and evidence:
            policy = production['videofusion_policy']
            receipt.update(archive_schema='factory.videofusion-completed.v1', batch_id=batch['id'],
                           handoff_id=policy['handoff_id'], context_id=task['context']['task_context']['context_id'],
                           source_asset_id=policy['source_asset_id'], source_sha256=policy['source_sha256'],
                           rgb_sha256=checkpoint['rgb_sha256'], alpha_sha256=checkpoint['alpha_sha256'],
                           person_review_id=policy.get('person_review_id'), first_fingerprint=checkpoint['fingerprint'])
            if policy.get('schema') == AUTOMATIC_POLICY_SCHEMA:
                receipt.update(approval_version_id=policy['approval_version_id'],
                               receipt_sha256=policy['receipt_sha256'],
                               source_entry_sha256=policy['source_entry_sha256'],
                               automatic_policy_id=policy['policy_id'])
        if recovered_error_id:
            receipt['recovered_finalization_error_id'] = recovered_error_id
            message = '复核已有20个背景成片与首条批准，恢复队列结算；原失败和外部回执保留'
        if automatic_videofusion and evidence:
            for stage in state["stages"]:
                if stage.get("task_id") == task["id"] and stage.get("name") in {"review", "final"}:
                    stage.update(status="skipped" if stage["name"] == "review" else "success",
                                 end_time=finished_at, error=None)
        group['completed'].append(receipt)
        group['cursor'] += 1
        if group['cursor'] == len(group['items']):
            group['status'] = 'COMPLETED'
        audit(state, 'production.person_serial_completed', group['id'], message, task['id'])

    def _release_serial_quality_blocked(self, task_id, person, quality):
        """Advance an automatic serial queue past a permanent geometry FAIL so later tasks do not starve."""
        if not quality or quality.get("status") != "FAIL":
            return
        def change(state):
            group = self._serial_active(state)
            if not group or not group.get("automatic"):
                return
            items = group.get("items") or []
            cursor = group.get("cursor", 0)
            if cursor >= len(items) or items[cursor].get("task_id") != task_id or items[cursor].get("person_asset_id") != person.get("id"):
                return
            task = find(state, "tasks", task_id)
            policy = task.get("context", {}).get("production", {}).get("videofusion_policy", {})
            if policy.get("schema") != AUTOMATIC_POLICY_SCHEMA:
                return
            group.setdefault("skipped", []).append({
                "task_id": task_id,
                "person_asset_id": person["id"],
                "reason": "VIDEOFUSION_PERSON_QUALITY_NOT_PASS",
                "at": now(),
            })
            group["cursor"] = cursor + 1
            if group["cursor"] >= len(items):
                group["status"] = "COMPLETED"
            audit(state, "production.person_serial_quality_skipped", group["id"],
                  "当前自动抠像质检未通过；已保留失败记录并释放串行队列推进下一条", task_id)
        self.repository.mutate(change)

    def _serial_complete(self, task_id, person, evidence, *, skipped_ordinals=()):
        state = self.repository.state()
        group = self._serial_active(state)
        if not group:
            if person.get("source_system") == "VideoFusionStudio":
                raise HTTPException(409, "VIDEOFUSION_SERIAL_QUEUE_REQUIRED")
            return
        self._serial_guard(state, [task_id])
        item = group['items'][group['cursor']]
        owner = find(state, 'tasks', task_id)
        owner_production = owner['context']['production']
        saved_skips = copy.deepcopy(owner_production.get('background_skips',{}))
        if (person.get('id') != item['person_asset_id']
                or [r.get('ordinal') for r in evidence] != [i for i in range(1,21) if i not in skipped_ordinals]
                or list(skipped_ordinals) != sorted({r['ordinal'] for r in saved_skips.values()
                    if r.get('person_asset_id')==person.get('id') and r.get('batch_id')==owner_production.get('batch_id')
                    and r.get('prompt_id') in {p['id'] for p in self._prompts_for_context(owner)}})):
            raise HTTPException(409, 'PERSON_SERIAL_COMPLETION_INVALID')
        for row in evidence:
            prompt = find(state, 'prompts', row['prompt_id'])
            bg = find(state, 'assets', row['background_id'])
            comp = find(state, 'assets', row['composition_id'])
            checked_bg = self._asset(task_id, 'background', prompt['id'])
            checked_comp = self._asset(task_id, 'compose', prompt['id'], person=person, background=bg)
            if not checked_bg or checked_bg.get('id') != bg.get('id') or not checked_comp or checked_comp.get('id') != comp.get('id'):
                raise HTTPException(409, 'PERSON_SERIAL_COMPLETION_EVIDENCE_CHANGED')
            if (prompt.get('task_id') != task_id or prompt.get('ordinal') != row['ordinal'] or prompt.get('status') != 'READY'
                    or bg.get('task_id') != task_id or comp.get('task_id') != task_id
                    or bg.get('sha256') != row['background_sha256'] or comp.get('sha256') != row['composition_sha256']
                    or bg.get('type') != 'background' or comp.get('type') != 'compose'
                    or bg.get('legacy_reference', {}).get('prompt_id') != prompt['id']
                    or comp.get('legacy_reference', {}).get('prompt_id') != prompt['id']
                    or file_hash(bg['storage_path']) != bg['sha256'] or file_hash(comp['storage_path']) != comp['sha256']):
                raise HTTPException(409, 'PERSON_SERIAL_COMPLETION_EVIDENCE_CHANGED')
        if evidence and not self._first_composition_release_allowed(task_id, person):
            raise HTTPException(409, 'FIRST_COMPOSITION_REVIEW_REQUIRED')
        automatic_videofusion = self._uses_videofusion_policy(owner_production, person)
        if skipped_ordinals and not automatic_videofusion:
            raise HTTPException(409, 'PERSON_SERIAL_COMPLETION_INVALID')
        policy_snapshot = copy.deepcopy(owner_production.get('videofusion_policy'))
        if automatic_videofusion and evidence:
            source = find(state, 'assets', policy_snapshot['source_asset_id'])
            if evidence[0]['composition_id'] != owner_production['first_composition']['composition_asset_id']:
                raise HTTPException(409, 'VIDEOFUSION_FIRST_COMPOSITION_CHANGED')
            for row in evidence:
                bg = find(state, 'assets', row['background_id'])
                comp = find(state, 'assets', row['composition_id'])
                if row.get('manifest_sha256') != self._verified_composition_manifest(owner, source, person, bg, comp):
                    raise HTTPException(409, 'VIDEOFUSION_COMPOSITION_MANIFEST_CHANGED')
        first_snapshot = copy.deepcopy(owner.get('context', {}).get('production', {}).get('first_composition', {}))
        first_reviews = copy.deepcopy([r for r in state.get('reviews', []) if r.get('task_id') == task_id
                                      and r.get('asset_id') == first_snapshot.get('composition_asset_id')])
        expected_id, expected_cursor = group['id'], group['cursor']
        def commit(current):
            live = self._serial_active(current)
            if not live or live['id'] != expected_id or live['cursor'] != expected_cursor:
                raise HTTPException(409, 'PERSON_SERIAL_QUEUE_CHANGED')
            self._serial_guard(current, [task_id])
            for row in evidence:
                bg = find(current, 'assets', row['background_id']); comp = find(current, 'assets', row['composition_id'])
                if bg.get('sha256') != row['background_sha256'] or comp.get('sha256') != row['composition_sha256']:
                    raise HTTPException(409, 'PERSON_SERIAL_COMPLETION_EVIDENCE_CHANGED')
            task = find(current, 'tasks', task_id)
            production = task.get('context', {}).get('production', {})
            live_reviews = [r for r in current.get('reviews', []) if r.get('task_id') == task_id
                            and r.get('asset_id') == first_snapshot.get('composition_asset_id')]
            if (production.get('first_composition', {}) != first_snapshot or live_reviews != first_reviews
                    or production.get('background_skips',{}) != saved_skips
                    or automatic_videofusion and production.get('videofusion_policy') != policy_snapshot):
                raise HTTPException(409, 'PERSON_SERIAL_FIRST_REVIEW_CHANGED')
            batch = next((b for b in current['batches'] if b.get('id') == production.get('batch_id')), None)
            batch_item = next((i for i in (batch or {}).get('items', []) if i.get('task_id') == task_id), None)
            if (not batch or batch.get('status') != 'RUNNING' or batch.get('task_ids') != [task_id]
                    or batch.get('active_task_id') != task_id or not batch_item or batch_item.get('status') != 'RUNNING'
                    or task.get('status') in {'PAUSED','CANCELLED','REJECTED','QUARANTINED','SKIPPED'}):
                raise HTTPException(409, 'PERSON_SERIAL_BATCH_NOT_ACTIVE')
            self._record_serial_completed(current, live, task, batch, batch_item, person, evidence,
                                          automatic_videofusion=automatic_videofusion,skipped_ordinals=skipped_ordinals)
        self.repository.mutate(commit)

    async def start_from_source_asset(self, asset_id, *, local_cutout=None):
        """Retired Factory source-entry boundary.

        The former entry accepted a ``local_cutout`` collaborator and could
        fall back to Factory/Comfy/RVM workers.  Source admission now belongs
        solely to the embedded VideoFusion/Jianying queue, which carries the
        source identity and obtains the real export receipt before Factory is
        allowed to continue with backgrounds and composition.
        """
        del asset_id  # Do not inspect, probe, or mutate a source through this retired route.
        if local_cutout is not None:
            raise HTTPException(
                409,
                "VIDEOFUSION_JIANYING_QUEUE_REQUIRED：local_cutout 参数已退役；原始视频只能通过素材入口进入剪映精细抠像队列。",
            )
        raise HTTPException(
            409,
            "VIDEOFUSION_JIANYING_QUEUE_REQUIRED：Factory 原片启动入口已退役；请通过素材入口进入嵌入式剪映精细抠像队列。",
        )

    def _wait(self, task_id, reason, stage, message):
        def change(state):
            task = find(state, "tasks", task_id)
            if task["status"] == "QUARANTINED":
                return
            production = task["context"].setdefault("production", {})
            dependency_wait = reason in EXTERNAL_WAIT_ERRORS
            status = "WAITING_MANUAL" if dependency_wait else "WAITING_REVIEW"
            production["waiting"] = {"status": status, "reason": reason,
                "stage": stage, "message": message, "next_step": stage, "saved_at": now(),
                "resume": "处理后继续原任务；已核实的采集、下载、RGB/Alpha、提示词和背景不会重复执行"}
            task.update(status=status, current_stage=stage, updated_at=now())
        self.repository.mutate(change)

    def _pause_dependency(self, batch_id, task_id, stage, details):
        waiting = {"status": "WAITING_MANUAL", "reason": details["code"], "stage": stage,
            "message": details.get("message", "当前阶段依赖未就绪；修复后继续原队列"),
            "checks": details.get("checks", []), "next_step": stage, "saved_at": now(),
            "resume": "依赖就绪后恢复原批次；未执行项、历史 Run 和已有资产保持不变"}
        def pause(state):
            batch, task = find(state, "batches", batch_id), find(state, "tasks", task_id)
            if batch["status"] == "CANCELLED" or task["status"] in {"CANCELLED", "SKIPPED", "REJECTED", "QUARANTINED"}:
                return
            for item in batch["items"]:
                if item["task_id"] == task_id and item["status"] == "RUNNING":
                    item["status"] = "QUEUED"
            task["context"].setdefault("production", {})["waiting"] = waiting
            dependency_wait = details["code"] in EXTERNAL_AUTHORIZATION_ERRORS
            task.update(status="WAITING_MANUAL" if dependency_wait else "WAITING_REVIEW", current_stage=stage, updated_at=now())
            batch.update(status="PAUSED", active_task_id=None, updated_at=now())
            batch.setdefault("summary", {})["environment_wait"] = waiting
            audit(state, "production.environment_pause", batch_id, waiting["message"], task_id)
        self.repository.mutate(pause)

    def _adopted_first_resolves_stale_source_guard(self, state, task_id):
        """An approved current FIFO mother and BG01 resolve only its stale source reason."""
        try:
            task=find(state,'tasks',task_id);group=self._serial_active(state)
            if not group:return False
            item=group['items'][group['cursor']];production=task.get('context',{}).get('production',{})
            first=production.get('first_composition',{})
            if (item.get('task_id')!=task_id or not item.get('manual_review_id')
                or first.get('human_review')!='APPROVED' or first.get('person_asset_id')!=item.get('person_asset_id')
                or first.get('source_sha256')!=item.get('source_sha256')
                or first.get('rgb_sha256')!=item.get('rgb_sha256') or first.get('alpha_sha256')!=item.get('alpha_sha256')
                or not any(r.get('id')==first.get('review_id') and r.get('task_id')==task_id
                    and r.get('asset_id')==first.get('composition_asset_id') and r.get('status')=='approved' for r in state['reviews'])):return False
            self._manual_person_review_evidence(state,task_id,item['person_asset_id'],require_approved=True,verify_media=False)
            rows=task.get('context',{}).get('source_watermark_reviews',[])
            if any(w.get('asset_id')==item['source_asset_id'] and w.get('status') in {'pending','manual'} for w in rows):return False
            return any(w.get('status')=='approved' and w.get('confirmed_full_video_watermark_free') is True
                and w.get('asset_id')==item['source_asset_id'] and any(r.get('id')==w.get('review_id')
                    and r.get('task_id')==task_id and r.get('asset_id')==item['source_asset_id'] and r.get('status')=='approved'
                    for r in state['reviews']) for w in rows)
        except (HTTPException,KeyError,IndexError,TypeError):return False

    async def continue_task(self, task_id, *, stage=None, prompt_id=None, deferred_id=None, recovered_batch_id=None, explicit=False, verified_prompt_sync=None, verified_bound_background=None, _serial_authorization_retry=None):
        """A resolved human prerequisite re-enters the same serial scheduler."""
        self._history_guard(task_ids=[task_id])
        if stage is None and not deferred_id and not recovered_batch_id:
            await asyncio.to_thread(self._restore_approved_first_review, task_id)
            task = await asyncio.to_thread(self.repository.read_task, task_id)
            if task and self._legacy_cutout_context_present(task):
                snapshot = await asyncio.to_thread(self.repository.state)
                current = find(snapshot, "tasks", task_id)
                if self._legacy_cutout_requires_retirement(snapshot, current):
                    await asyncio.to_thread(
                        self._retire_legacy_cutout_execution,
                        task_id,
                        "LEGACY_CUTOUT_EARLY_CONTINUATION_RETIRED",
                    )
                    return {
                        "task_id": task_id,
                        "status": "WAITING_MANUAL",
                        "reason": "LEGACY_CUTOUT_RECORD_RETIRED",
                        "message": "历史本地/云端/Comfy/RVM 抠像上下文已退役；未调用旧人物交接恢复器。",
                    }
            if task and self._manual_background_context_present(task):
                snapshot = await asyncio.to_thread(self.repository.state)
                current = find(snapshot, "tasks", task_id)
                batch_id = current.get("context", {}).get("production", {}).get("batch_id")
                if not any(row.get("id") == batch_id for row in snapshot.get("batches", [])):
                    batch_id = None
                resumed = await asyncio.to_thread(
                    self._retire_manual_background_execution,
                    task_id,
                    "MANUAL_BACKGROUND_CONTINUATION_RETIRED",
                    batch_id=batch_id,
                )
                if resumed:
                    if batch_id:
                        await self.launch(batch_id)
                    return {
                        "accepted": True,
                        "task_id": task_id,
                        "batch_id": batch_id,
                        "status": "QUEUED",
                        "stage": "background",
                        "message": "历史手动背景等待已退役；已按自动 ChatGPT/RPA 路径重新排队并重新核验授权与依赖。",
                    }
            marker = (task or {}).get('context', {}).get('production', {}).get('ai_person_handoff', {})
            if marker:
                # A current Jianying replacement is allowed to keep its
                # background/compose work, but an old handoff receipt must not
                # be resumed by this convenience continuation path.
                await asyncio.to_thread(
                    self._retire_legacy_cutout_receipt,
                    task_id,
                    "LEGACY_AI_PERSON_HANDOFF_CONTINUATION_RETIRED",
                )
                marker = {}
        async with self.start_lock:
            state = self.repository.state()
            target_lane = self._request_lane(state, [task_id], stage)
            if target_lane != "collector":
                try:
                    self._serial_guard(state, [task_id])
                except HTTPException as exc:
                    return {'task_id':task_id, 'status':'WAITING_QUEUE', 'reason':str(exc.detail).split('：', 1)[0],
                            'message':'审核已保存；等待指定的前一条人物完成20个背景成片后再继续'}
            task = find(state, "tasks", task_id)
            if self._legacy_cutout_requires_retirement(state, task):
                await asyncio.to_thread(
                    self._retire_legacy_cutout_execution,
                    task_id,
                    "LEGACY_CUTOUT_CONTINUATION_RETIRED",
                )
                return {
                    "task_id": task_id,
                    "status": "WAITING_MANUAL",
                    "reason": "LEGACY_CUTOUT_RECORD_RETIRED",
                    "message": "历史本地/云端/Comfy/RVM 抠像上下文已退役并保留；不会继续旧人物或启动旧修复。请从素材入口交给剪映精细抠像队列。",
                }
            production = task["context"].get("production", {})
            serial_for_continue = self._serial_active(state)
            self._validate_serial_authorization_retry(serial_for_continue, _serial_authorization_retry)
            if (serial_for_continue and serial_for_continue['items'][serial_for_continue['cursor']]['task_id'] == task_id
                    and (serial_for_continue.get('last_error') or {}).get('code') in EXTERNAL_AUTHORIZATION_ERRORS):
                intent = serial_for_continue.get('authorization_retry_intent') or {}
                if (_serial_authorization_retry != intent or not intent
                        or intent.get('queue_id') != serial_for_continue['id'] or intent.get('cursor') != serial_for_continue['cursor']
                        or intent.get('error_code') != (serial_for_continue.get('last_error') or {}).get('code')):
                    return {'task_id':task_id, 'status':'WAITING_MANUAL', 'reason':'PERSON_SERIAL_AUTHORIZATION_REQUIRES_REPAIR',
                            'message':'审核已保存；费用许可等待处理，请使用一键修复继续原队列。'}
            if (not self._allow_duplicate_billing() and serial_for_continue
                    and serial_for_continue['items'][serial_for_continue['cursor']]['task_id'] == task_id
                    and (_serial_unknown_run_blocks(state, task_id, self.settings.storage_root) or unresolved_business_tickets(self.settings.storage_root))):
                return {'task_id':task_id, 'status':'WAITING_MANUAL', 'reason':'UNKNOWN_EXTERNAL_REQUEST',
                        'message':'审核已保存；存在未确认外部请求或票据，未继续提交。'}
            if task["status"] == "QUARANTINED":
                raise HTTPException(409, "COLLECTOR_QUARANTINED：采集证据不确定，已隔离且不会自动续跑或重复外部请求")
            if production.get("asset_family_deleted"):
                raise HTTPException(409, "ASSET_FAMILY_DELETED：素材家族已明确删除，原任务仅保留记录；不会重新生成已删除媒体，请创建新任务")
            manual = task["context"].get("manual_compose", {})
            saved = manual.get("saved_backgrounds", {}) if isinstance(manual, dict) else {}
            if (isinstance(saved, dict) and saved.get("status") in {"AUTHORIZED", "RUNNING"}
                    or self._manual_compose_execution_pending(task)):
                await asyncio.to_thread(self._retire_legacy_manual_execution, task_id,
                                        "MANUAL_COMPOSE_CONTINUATION_RETIRED")
                return {"task_id": task_id, "status": "WAITING_MANUAL", "reason": "MANUAL_COMPOSE_RETIRED",
                        "message": "历史手动合成请求已退役并保留证据；不会调用旧渲染器。请以剪映精细抠像的当前人物版本重新入队。"}
            selected_person = next((row for row in state["assets"] if row["id"] == production.get("current_person_asset_id") and row["task_id"] == task_id and row["type"] == "person"), None)
            if is_retired_manual_asset(selected_person):
                await asyncio.to_thread(self._retire_legacy_manual_execution, task_id,
                                        "RETIRED_MANUAL_PERSON_SELECTED")
                return {"task_id": task_id, "status": "WAITING_MANUAL", "reason": "MANUAL_COMPOSE_RETIRED",
                        "message": "当前人物属于已退役的手动合成路径；没有回退渲染器被调用。"}
            intent = production.get("deferred_continue", {})
            if deferred_id and (intent.get("id") != deferred_id or intent.get("status") != "PENDING"
                    or production.get("current_person_asset_id") != intent.get("person_asset_id")
                    or production.get("first_composition", {}).get("fingerprint") != intent.get("first_fingerprint")
                    or production.get("first_composition", {}).get("human_review") != intent.get("first_human_review")):
                return {"task_id": task_id, "message": "待续跑版本已变化，保留当前任务与所有版本"}
            origin = next((row for row in state["batches"] if row["id"] == production.get("batch_id")), None)
            if task["status"] in {"REJECTED", "CANCELLED", "SKIPPED"} or origin and origin["status"] == "CANCELLED" or not self.policy()["auto_advance"]:
                return {"task_id": task_id, "message": "审核已保存；自动续跑未启用，或任务已拒绝、取消或跳过"}
            if task["status"] == "PAUSED" or origin and origin["status"] == "PAUSED" and not (
                    origin["id"] == recovered_batch_id and origin["id"] in self.recovered_batches):
                return {"task_id": task_id, "message": "审核已保存；生产已暂停，恢复队列后继续"}
            # A direct, verified BG01 continuation may use its own serial batch.
            # Implicit review callbacks must still respect unrelated paused work.
            isolated = bool(explicit and stage in {None, "background"}
                and await asyncio.to_thread(self._first_review_approved, task_id))
            # An automatic FIFO human-approved person may continue its exact
            # approved BG01 despite unrelated historical paused batches.
            # The serial guard above revalidates the current person, source,
            # review and unknown results; do not extend this to other tasks.
            group = self._serial_active(state)
            prompt_preflight = None
            if not isolated and group and stage == 'prompt' and _serial_authorization_retry:
                prompt_preflight = await asyncio.to_thread(self._serial_preflight_authorization_wait, state, group)
            if not isolated and group and (stage in {None, 'background'} or
                    prompt_preflight and prompt_preflight.get('entry_stage') == 'prompt'):
                item = group['items'][group['cursor']]
                checkpoint = production.get('first_composition', {})
                bound_person = (item.get('task_id') == task_id and (item.get('manual_review_id') or item.get('ordinary_review_id'))
                                and selected_person and selected_person['id'] == item.get('person_asset_id'))
                approved_checkpoint = (checkpoint.get('person_asset_id') == item.get('person_asset_id')
                        and checkpoint.get('source_sha256') == item.get('source_sha256')
                        and checkpoint.get('rgb_sha256') == item.get('rgb_sha256')
                        and checkpoint.get('alpha_sha256') == item.get('alpha_sha256'))
                if bound_person and approved_checkpoint:
                    isolated = bool(await asyncio.to_thread(self._first_composition_release_allowed, task_id, selected_person))
                elif bound_person and not checkpoint and _serial_authorization_retry:
                    isolated = True  # Bound user repair before BG01; source/person gates already ran.
            # A verified current background receipt is an independent
            # continuation even when an unrelated historical batch is paused.
            if verified_prompt_sync is not None:
                # The narrowly scoped prompt continuation is allowed beside an
                # unrelated paused history only for this durable current item.
                group = self._serial_active(state)
                if (not explicit or stage != 'background' or not group
                        or group.get('id') != verified_prompt_sync.get('queue_id')
                        or group.get('cursor') != verified_prompt_sync.get('cursor')
                        or group['items'][group['cursor']].get('task_id') != task_id
                        or _serial_unknown_run_blocks(state, task_id, self.settings.storage_root)
                        or unresolved_business_tickets(self.settings.storage_root)):
                    raise HTTPException(409, 'PROMPT_SYNC_CONTINUATION_CHANGED')
                self._assert_prompt_sync_no_unknown(state, task_id)
                current_prompt = self._sync_prompt_db_evidence(state, task_id, verified_prompt_sync['run_id'])
                if current_prompt != verified_prompt_sync.get('prompt_snapshot'):
                    raise HTTPException(409, 'PROMPT_SYNC_EVIDENCE_CHANGED')
                isolated = True
            if verified_bound_background is not None:
                group = self._serial_active(state)
                expected = verified_bound_background
                if (not explicit or stage != 'background' or not group or group.get('id') != expected.get('queue_id')
                        or group.get('cursor') != expected.get('cursor') or group['items'][group['cursor']].get('task_id') != task_id
                        or prompt_id != expected.get('prompt_id') or _serial_unknown_run_blocks(state, task_id, self.settings.storage_root)
                        or unresolved_business_tickets(self.settings.storage_root)):
                    raise HTTPException(409, 'BACKGROUND_DOWNLOAD_CONTINUATION_CHANGED')
                self._assert_prompt_sync_no_unknown(state, task_id)
                intent = production.get('system_background_recovery', {})
                if (intent.get('status') != 'PENDING' or any(intent.get(k) != expected.get(k)
                        for k in ('run_id','queue_id','cursor','identity','execution_id','prompt_id'))):
                    raise HTTPException(409, 'BACKGROUND_RECOVERY_INTENT_CHANGED')
                run = find(state, 'runs', expected['run_id'])
                proof = await asyncio.to_thread(bound_download_proof, self.settings, state, task, run)
                if (not proof or not proof.get('completed') or any(proof.get(k) != expected.get(k)
                    for k in ('identity','execution_id','prompt_id','image_sha256','response_sha256'))):
                    raise HTTPException(409, 'BACKGROUND_DOWNLOAD_EVIDENCE_CHANGED')
                isolated = True
            if isolated and (any(row["status"] in {"QUEUED", "RUNNING"} and self._batch_lane(state, row) == target_lane and task_id not in row["task_ids"] for row in state["batches"])
                    or any(row["task_id"] != task_id and row["status"] in {"queued", "running"} and self._run_lane(row) == target_lane for row in state["runs"])):
                return {"task_id": task_id, "status": "WAITING_QUEUE", "reason": "OTHER_TASK_RUNNING",
                    "message": "已有真实任务运行；保留当前 BG01 批准，等待串行执行槽空闲。"}
            if not isolated and stage != "collector" and any(row["status"] == "PAUSED" and self._batch_lane(state, row) == target_lane and task_id not in row["task_ids"] for row in state["batches"]):
                return {"task_id": task_id, "status": "WAITING_MANUAL", "reason": "OTHER_BATCH_PAUSED",
                    "message": "审核已保存；另一个生产批次仍暂停，此任务未加入该历史队列。"}
            unknown = None if self._allow_duplicate_billing() else next((row for row in reversed(state["runs"]) if row["task_id"] == task_id and row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST"), None)
            if unknown:
                self._wait(task_id, "UNKNOWN_EXTERNAL_REQUEST", unknown.get("stage") or task["current_stage"], "外部请求状态未确认；审核已保存，不自动重新提交已付费请求")
                return {"task_id": task_id, "message": "审核已保存；需核实外部未知请求后继续"}
            active = [row for row in state["runs"] if row["task_id"] == task_id and row["status"] in {"running", "queued"}]
            if active and all(row["provider"] == "FactoryMatteRepair" and row["stage"] == "person" for row in active):
                # Do not turn a pre-migration FactoryMatteRepair Run into a
                # deferred continuation.  The run remains visible in history,
                # while the current task must be re-entered through a real
                # Jianying export instead of waiting for a local repair worker.
                await asyncio.to_thread(
                    self._retire_legacy_cutout_receipt,
                    task_id,
                    "LEGACY_FACTORY_MATTE_REPAIR_RETIRED",
                )
                return {
                    "task_id": task_id,
                    "status": "WAITING_MANUAL",
                    "reason": "LEGACY_CUTOUT_RECORD_RETIRED",
                    "message": "旧本地人物精修运行已退役并保留；未等待、续接或应用该运行。请使用剪映精细抠像新回执。",
                }
            if active:
                return {"task_id": task_id, "message": "当前任务已在执行，不重复排队"}
            if stage not in {"cutout", "person", "quality", "compose", "saved_background_compose"}:
                held = self._external_authorization_hold(task)
                if held:
                    self._wait_external(task_id, held["stage"], held["result"], held.get("prompt_id"))
                    return {"task_id": task_id, "status": "WAITING_MANUAL", "reason": held["result"]["error_code"],
                        "message": held["result"]["error_message"]}
            batch = next((row for row in state["batches"] if row["status"] in ACTIVE_BATCHES
                and self._batch_lane(state, row) == target_lane
                and (not isolated or row["status"] != "PAUSED")), None)
            batch_id = batch["id"] if batch else new_id("batch")
            locals_retry_failed = bool(explicit and stage == 'background' and self._is_sequence_local_compose_failure(state, task))
            def change(current):
                if target_lane != "collector":
                    self._serial_guard(current, [task_id])
                task = find(current, "tasks", task_id)
                serial_group = self._serial_active(current)
                self._validate_serial_authorization_retry(serial_group, _serial_authorization_retry)
                if serial_group and serial_group['items'][serial_group['cursor']]['task_id'] == task_id:
                    if (serial_group.get('last_error') or {}).get('code') in EXTERNAL_AUTHORIZATION_ERRORS:
                        intent = serial_group.get('authorization_retry_intent') or {}
                        if (_serial_authorization_retry != intent or not intent or intent.get('queue_id') != serial_group['id']
                                or intent.get('cursor') != serial_group['cursor']
                                or intent.get('error_code') != (serial_group.get('last_error') or {}).get('code')):
                            raise HTTPException(409, 'PERSON_SERIAL_AUTHORIZATION_REQUIRES_REPAIR')
                    if not self._allow_duplicate_billing() and (_serial_unknown_run_blocks(current, task_id, self.settings.storage_root) or unresolved_business_tickets(self.settings.storage_root)):
                        raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST：存在未确认外部请求或票据，不自动重发')
                    serial_group.pop('last_error', None)
                    serial_group.pop('authorization_retry_intent', None)
                if verified_prompt_sync is not None:
                    group = self._serial_active(current)
                    if (not group or group.get('id') != verified_prompt_sync.get('queue_id')
                            or group.get('cursor') != verified_prompt_sync.get('cursor')
                            or group['items'][group['cursor']].get('task_id') != task_id
                            or _serial_unknown_run_blocks(current, task_id, self.settings.storage_root)
                            or unresolved_business_tickets(self.settings.storage_root)
                            or self._sync_prompt_db_evidence(current, task_id, verified_prompt_sync['run_id']) != verified_prompt_sync.get('prompt_snapshot')):
                        raise HTTPException(409, 'PROMPT_SYNC_CONTINUATION_CHANGED')
                    self._assert_prompt_sync_no_unknown(current, task_id)
                    task['context'].setdefault('production', {})['prompt_sync_unconfirmed'] = {
                        'status':'UNCONFIRMED', 'run_id':verified_prompt_sync['run_id'],
                        'cache_sha256':verified_prompt_sync['cache_sha256'], 'observed_at':now(),
                        'message':'已复用同一运行的20条本地提示词；腾讯表格同步仍未确认，未重试同步。'}
                if verified_bound_background is not None:
                    expected = verified_bound_background
                    group = self._serial_active(current)
                    if (not group or group.get('id') != expected.get('queue_id') or group.get('cursor') != expected.get('cursor')
                            or group['items'][group['cursor']].get('task_id') != task_id
                            or _serial_unknown_run_blocks(current, task_id, self.settings.storage_root) or unresolved_business_tickets(self.settings.storage_root)):
                        raise HTTPException(409, 'BACKGROUND_DOWNLOAD_CONTINUATION_CHANGED')
                    self._assert_prompt_sync_no_unknown(current, task_id)
                    intent = task.get('context', {}).get('production', {}).get('system_background_recovery', {})
                    if (intent.get('status') != 'PENDING' or any(intent.get(k) != expected.get(k)
                            for k in ('run_id','queue_id','cursor','identity','execution_id','prompt_id'))):
                        raise HTTPException(409, 'BACKGROUND_RECOVERY_INTENT_CHANGED')
                    check = bound_download_proof(self.settings, current, task, find(current,'runs',expected['run_id']))
                    if (not check or not check.get('completed') or any(check.get(k) != expected.get(k)
                            for k in ('identity','execution_id','prompt_id','image_sha256','response_sha256'))):
                        raise HTTPException(409, 'BACKGROUND_DOWNLOAD_EVIDENCE_CHANGED')
                    intent.update(status='CONSUMED', consumed_at=now(), batch_id=batch_id,
                                  image_sha256=expected['image_sha256'], response_sha256=expected['response_sha256'])
                if locals_retry_failed and not self._is_sequence_local_compose_failure(current, task):
                    raise HTTPException(409, 'BACKGROUND_SEQUENCE_FAILURE_CHANGED')
                if isolated and (any(row.get('status') in {'QUEUED','RUNNING'} and row.get('id') != batch_id for row in current['batches'])
                        or any(row.get('status') == 'PAUSED' and task_id in row.get('task_ids', []) for row in current['batches'])
                        or any(row.get('task_id') != task_id and row.get('status') in {'queued','running'} for row in current['runs'])):
                    raise HTTPException(409, 'OTHER_TASK_RUNNING_OR_PAUSED')
                if task["status"] == "QUARANTINED":
                    raise HTTPException(409, "COLLECTOR_QUARANTINED：采集证据已隔离，未重新加入生产队列")
                production = task["context"].setdefault("production", {})
                production.update(batch_id=batch_id, previous_status=task["status"], requested_stage=stage,
                                  requested_prompt_id=prompt_id, requested_person_asset_id=None, retry=False, automatic=True,
                                  policy_snapshot=self.policy(), queued_at=now())
                recovery = production.get("external_recovery", {})
                if recovery.get("status") == "PENDING" and recovery.get("stage") == stage:
                    recovery.update(status="CONSUMED", consumed_at=now(), consumed_prompt_id=prompt_id)
                production.pop("waiting", None)
                if production.get("deferred_continue", {}).get("status") == "PENDING":
                    production["deferred_continue"].update(status="CONSUMED", batch_id=batch_id, consumed_at=now())
                task.update(status="QUEUED", updated_at=now())
                if batch:
                    selected = find(current, "batches", batch_id)
                    if selected["status"] == "PAUSED" and selected["id"] == recovered_batch_id:
                        selected.update(status="QUEUED", updated_at=now())
                    item = next((row for row in selected["items"] if row["task_id"] == task_id), None)
                    if item:
                        item.update(status="QUEUED", stage=stage or task["current_stage"])
                    else:
                        selected["task_ids"].insert(0, task_id)
                        selected["items"].insert(0, {"task_id": task_id, "status": "QUEUED", "stage": stage or task["current_stage"]})
                else:
                    current["batches"].append({"id": batch_id, "status": "QUEUED", "task_ids": [task_id],
                        "items": [{"task_id": task_id, "status": "QUEUED", "stage": stage or task["current_stage"]}],
                        "active_task_id": None, "summary": {"lane": target_lane}, "created_at": now(), "updated_at": now()})
                audit(current, "production.auto_continue", batch_id, "人工前置条件已处理，继续已保存步骤；不重复抠像或外部请求", task_id)
            self.repository.mutate(change)
            return {"accepted": True, "task_id": task_id, "batch_id": batch_id, "message": "已自动进入生产队列"}

    async def continue_after_repair(self, task_id):
        self._history_guard(task_ids=[task_id])
        return await self.continue_task(task_id, stage="quality")

    async def resume_cutout_checkpoint(self, task_id):
        """Retired boundary for the former Factory/Comfy checkpoint runner."""
        del task_id
        # Never make this contingent on a mutable compatibility attribute.
        raise HTTPException(409, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED：旧 Comfy 抠像检查点恢复已停用；请核对剪映精细抠像队列。")

    def _deferred_identity_valid(self, task_id, intent):
        task = find(self.repository.state(), "tasks", task_id)
        production = task["context"].get("production", {})
        first = production.get("first_composition", {})
        if (task["execution_mode"] != "integration" or production.get("current_person_asset_id") != intent.get("person_asset_id")
                or first.get("human_review") != intent.get("first_human_review")
                or first.get("fingerprint") != intent.get("first_fingerprint")
                or first.get("composition_asset_id") != intent.get("first_composition_asset_id")
                or production.get("rejected_review", {}).get("asset_id") in {
                    intent.get("person_asset_id"), intent.get("first_composition_asset_id")} and production.get("rejected_review")):
            return False
        try:
            person = self._asset(task_id, "person")
            if (not person or person["id"] != intent.get("person_asset_id") or person["sha256"] != intent.get("rgb_sha256")
                    or person["legacy_reference"].get("alpha_sha256") != intent.get("alpha_sha256")):
                return False
            if intent.get("first_human_review") == "NOT_REQUIRED":
                return self._videofusion_first_composition_verified(task_id, person)
            return intent.get("first_human_review") != "APPROVED" or self._first_review_approved(task_id, person)
        except (OSError, ValueError, KeyError, HTTPException):
            return False

    async def consume_deferred_continue(self, task_id, *, recovered_batch_id=None):
        if self.repository.execution_disabled(task_id):
            return None
        if self.closing or not self.policy()["auto_advance"]:
            return
        state = self.repository.state()
        task = find(state, "tasks", task_id)
        production = task["context"].get("production", {})
        intent = production.get("deferred_continue", {})
        origin = next((row for row in state["batches"] if row["id"] == production.get("batch_id")), None)
        if intent.get("status") != "PENDING" or task["status"] in {"PAUSED", "CANCELLED", "REJECTED", "SKIPPED", "QUARANTINED"} or origin and (
                origin["status"] == "CANCELLED" or origin["status"] == "PAUSED" and not (
                    origin["id"] == recovered_batch_id and origin["id"] in self.recovered_batches)):
            return
        if any(row["task_id"] == task_id and row["status"] in {"queued", "running"} for row in state["runs"]):
            return
        if not self._allow_duplicate_billing() and any(row["task_id"] == task_id and row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST"
               and not _resolved_adoption_run(state,row,self.settings.storage_root) for row in state["runs"]):
            self._wait(task_id, "UNKNOWN_EXTERNAL_REQUEST", task["current_stage"], "待续跑前需核实外部未知请求；不会重复付费")
            return
        if not await asyncio.to_thread(self._deferred_identity_valid, task_id, intent):
            def changed(current):
                selected = find(current, "tasks", task_id)["context"]["production"]["deferred_continue"]
                if selected.get("id") == intent["id"]:
                    selected.update(status="BLOCKED", reason="DEFERRED_INPUT_CHANGED", checked_at=now())
            self.repository.mutate(changed)
            self._wait(task_id, "DEFERRED_INPUT_CHANGED", "review", "等待期间母资产或审核证据已变化；请确认当前版本，未应用预览或复用旧批准")
            return
        outcome = await self.continue_task(task_id, stage=intent.get("stage"), deferred_id=intent["id"], recovered_batch_id=recovered_batch_id)
        if outcome.get("accepted"):
            await self.launch(outcome["batch_id"])

    def queue(self):
        batch = self.repository.read_latest_batch(ACTIVE_BATCHES)
        return {"concurrency": 1, "status": "IDLE", "task_ids": [], "items": [], "active_task_id": None, "summary": {}} if batch is None else {**batch, "batch_id": batch["id"], "concurrency": 1}

    def _download_resume(self, task_id):
        check = getattr(self.collector, "can_resume_download", None)
        return bool(check and check(task_id))

    def _authorization_resume(self, task_id):
        check = getattr(self.collector, "can_resume_authorization", None)
        return bool(callable(check) and check(task_id))

    def _stage_result_evidence(self, run):
        """Read a provider result only to explain a persistence mismatch.

        A worker can write a valid external result and then fail while the
        result is being recorded.  The run remains marked STAGE_RESULT_INVALID
        in the database, so the repair UI must use the local result file to
        avoid presenting an external authorization wait as a generic crash.
        This helper is read-only and never changes task state.
        """
        stdout = run.get("stdout_log_path")
        if not stdout:
            return {}
        try:
            log_path = Path(stdout).resolve()
            root = self.settings.storage_root.resolve()
            result_path = log_path.parent.parent / "result.json"
            if not result_path.is_relative_to(root) or not result_path.is_file():
                return {}
            value = json.loads(result_path.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return {}

    @staticmethod
    def _external_repair_message(stage, code):
        if code == "EXTERNAL_TASK_NOT_AUTHORIZED":
            return (f"{stage} 阶段的费用授权未包含当前 task_id；请把当前任务加入对应授权后，再点击“一键修复”。"
                    "只读核对不会重发提示词或图片请求。")
        if code == "EXTERNAL_AUTHORIZATION_REQUIRED":
            return (f"{stage} 阶段没有可用的活动费用授权；请完成该阶段的授权后，再点击“一键修复”。"
                    "不会自动重发或重复计费。")
        if code == "EXTERNAL_BUDGET_EXHAUSTED":
            return (f"{stage} 阶段的已授权额度已用尽；请更新对应授权后，再点击“一键修复”。"
                    "已有资产和历史 Run 保留。")
        if code == "UNKNOWN_EXTERNAL_REQUEST":
            return (f"{stage} 阶段的外部请求状态未知；请先核对固定对话、回执和文件身份，再点击“一键修复”。"
                    "不会盲目重复付费请求。")
        return "外部提示词/图片请求状态未确认；先核对固定对话、回执和文件身份，确认前不重复计费。"

    def _verified_authorization_receipt(self, task, run):
        """Only a task/run-bound pre-submission denial may repair a saved wait."""
        if (run.get("stage") not in {"prompt", "background"}
                or run.get("provider") not in {"LegacyPromptAdapter", "BackgroundRPAAdapter"}
                or run.get("status") not in {"failed", "waiting_review"}
                or run.get("error_code") not in EXTERNAL_AUTHORIZATION_ERRORS | {"STAGE_RESULT_INVALID"}):
            return None
        try:
            path = Path(run["stdout_log_path"]).resolve().parent.parent / "result.json"
            if (path.parent.name != run["id"] or not path.resolve().is_relative_to(self.settings.storage_root.resolve())
                    or path.stat().st_size > 1024 * 1024):
                return None
            receipt = ProductionResult.model_validate_json(path.read_text(encoding="utf-8")).model_dump()
            context_id = task.get("context", {}).get("task_context", {}).get("context_id")
            if (receipt["task_id"] != task["id"] or receipt["context_id"] != context_id
                    or receipt["stage"] != run["stage"] or receipt["provider"] != "video_auto." + run["stage"]
                    or receipt["status"] not in {"WAITING_MANUAL", "WAITING_REVIEW"}
                    or receipt["error_code"] not in EXTERNAL_AUTHORIZATION_ERRORS
                    or receipt["prompts"] or receipt["assets"]):
                return None
            return {"result": receipt, "path": str(path), "sha256": file_hash(path)}
        except (OSError, KeyError, TypeError, ValueError):
            return None

    def _restore_authorization_wait(self, task_id, run_id, expected_sha256):
        """Repair the recorded outcome, never authorize or invoke a provider."""
        def restore(state):
            task, run = find(state, "tasks", task_id), find(state, "runs", run_id)
            if (task["status"] in {"CANCELLED", "REJECTED", "SKIPPED", "QUARANTINED"}
                    or task["context"].get("production", {}).get("asset_family_deleted")
                    or any(r["task_id"] == task_id and (r["status"] in {"queued", "running"}
                           or (not self._allow_duplicate_billing() and r.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST")) for r in state["runs"])):
                raise HTTPException(409, "EXTERNAL_WAIT_REPAIR_NOT_SAFE")
            eligible = [r for r in state["runs"] if r["task_id"] == task_id
                        and r["status"] in {"failed", "waiting_review"}]
            latest = max(eligible, key=lambda r: (r.get("finished_at") or r.get("created_at") or "", r["id"]))
            proof = self._verified_authorization_receipt(task, run)
            newer_success = any(r["task_id"] == task_id and r["stage"] == run["stage"] and r["status"] == "success"
                and (r.get("finished_at") or r.get("created_at") or "") > (run.get("finished_at") or run.get("created_at") or "")
                for r in state["runs"])
            if latest["id"] != run_id or not proof or proof["sha256"] != expected_sha256 or newer_success:
                raise HTTPException(409, "EXTERNAL_WAIT_RECEIPT_CHANGED")
            if run.get("pid"):
                try:
                    probe_process(run["pid"])
                except ProcessLookupError:
                    pass
                except PermissionError:
                    raise HTTPException(409, "EXTERNAL_WAIT_PROCESS_UNKNOWN") from None
                else:
                    raise HTTPException(409, "EXTERNAL_WAIT_PROCESS_STILL_ALIVE")
            receipt = proof["result"]
            production = task["context"].setdefault("production", {})
            previous = production.get("external_wait_repair", {})
            if (previous.get("receipt_sha256") == proof["sha256"] and previous.get("run_id") == run_id
                    and run["status"] == "waiting_review" and run.get("error_code") == receipt["error_code"]):
                return {"repaired": False, "already_repaired": True, "receipt_sha256": proof["sha256"]}
            original = {key: run.get(key) for key in ("status", "error_code", "error_message")}
            run.update(status="waiting_review", error_code=receipt["error_code"], error_message=receipt["error_message"])
            run["logs"].append("一键修复：核验原任务回执并恢复授权等待；未启动进程、未授权、未发送提示词或背景请求")
            production.setdefault("results", {})[run["stage"]] = {**receipt, "run_id": run_id}
            production["external_wait_repair"] = {"run_id": run_id, "receipt_sha256": proof["sha256"],
                "receipt_path": proof["path"], "original": original, "repaired_at": now(), "paid_requests": 0}
            recovery = production.get("external_recovery", {})
            if recovery.get("status") == "PENDING":
                recovery.update(status="WAITING_AUTHORIZATION", auto_resume=False, checked_at=now())
            production["waiting"] = {"status": "WAITING_MANUAL", "reason": receipt["error_code"],
                "stage": run["stage"], "message": self._external_repair_message(run["stage"], receipt["error_code"]),
                "resume": "状态已修复；需用户明确处理费用许可。此按钮不授予权限、不提交生成、不登记自动付费续跑。", "saved_at": now()}
            task.update(status="WAITING_MANUAL", current_stage=run["stage"], updated_at=now())
            task_stage(state, task_id, run["stage"]).update(status="waiting_review", error=receipt["error_message"])
            for batch in state.get("batches", []):
                if batch["id"] == production.get("batch_id"):
                    for item in batch.get("items", []):
                        if item["task_id"] == task_id and item["status"] in {"FAILED", "WAITING_MANUAL", "WAITING_REVIEW"}:
                            item.update(status="WAITING_MANUAL", stage=run["stage"])
            audit(state, "production.external_wait_repaired", run_id,
                "从已核验原回执恢复等待；保留原错误审计、PID/退出码及资产；未提交外部请求", task_id)
            return {"repaired": True, "already_repaired": False, "receipt_sha256": proof["sha256"]}
        outcome = self.repository.mutate(restore)
        return {**outcome, "accepted": False, "task_id": task_id, "status": "WAITING_MANUAL", "paid_requests": 0,
            "message": "已修复进程结果记录，原回执确认费用许可不足；保持等待授权，未重跑抠像、未启动生成进程、未提交外部请求。"}

    def _saved_prompt_receipt(self, state, task):
        """Bind already-generated cache records to a real task; no provider calls."""
        found = {}
        root = self.settings.storage_root.resolve()
        for run in state["runs"]:
            if (run["task_id"] != task["id"] or run["stage"] != "prompt"
                    or run.get("provider") != "LegacyPromptAdapter" or not run.get("stdout_log_path")):
                continue
            try:
                directory = Path(run["stdout_log_path"]).resolve().parent.parent
                if directory.name != run["id"] or not directory.is_relative_to(root):
                    continue
                context = json.loads((directory / "context.json").read_text())
                current = task["context"]["task_context"]
                if any(context.get(k) != current.get(k) for k in ("task_id", "context_id", "country", "keyword", "product_id")):
                    continue
                for cache in (directory.parent.parent / "cache").glob("*/prompts.json"):
                    if cache.resolve().is_relative_to(root) and cache.stat().st_size < 1024 * 1024:
                        saved = json.loads(cache.read_text())
                        request = json.loads(cache.with_name("prompt_request.json").read_text())
                        response = json.loads(cache.with_name("prompt_response.json").read_text())
                        identity = saved["identity"]
                        source = Path(context["source_video"]).resolve()
                        if (saved.get("method") != "vision_api" or request.get("status") != "response_saved"
                                or request.get("identity") != identity or response.get("identity") != identity
                                or not (source.is_relative_to(root) or any(a["task_id"] == task["id"] and a["type"] == "source"
                                    and a.get("registry_status") == "registered" and a.get("sha256") == identity["source_sha256"] for a in state["assets"]))
                                or file_hash(source) != identity["source_sha256"]
                                or identity.get("context_id") != current["context_id"]
                                or identity.get("reference_sha256") != [file_hash(Path(p)) for p in context["product_images"]]):
                            continue
                        jobs = saved["jobs"]
                        if len(jobs) != 20 or {j["id"] for j in jobs} != {f"BG{n:02d}" for n in range(1, 21)}:
                            continue
                        records = []
                        for job in jobs:
                            path = cache.parent / "records" / (job["id"] + ".json")
                            record = json.loads(path.read_text())
                            if (not path.resolve().is_relative_to(root) or any(record.get(k) != current.get(k)
                                    for k in ("task_id", "context_id", "country", "keyword", "product_id"))
                                    or record.get("cache_identity") != cache.parent.name
                                    or any(record.get(k) != job.get(k) for k in ("id", "prompt", "negative_prompt"))
                                    or not record.get("prompt") or not record.get("negative_prompt")):
                                raise ValueError("PROMPT_CACHE_IDENTITY_CHANGED")
                            records.append(record)
                        found[str(cache)] = {"records": records, "source_run_id": run["id"], "path": str(cache), "sha256": file_hash(cache)}
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return next(iter(found.values())) if len(found) == 1 else None

    def _assert_prompt_sync_no_unknown(self, state, task_id):
        task = find(state, 'tasks', task_id)
        production = task.get('context', {}).get('production', {})
        if any(str(check.get('status') or '').upper() in {'STARTED','UNKNOWN','OUTCOME_UNKNOWN'}
               for check in production.get('ai_composition_checks', [])):
            raise HTTPException(409, 'UNKNOWN_EXTERNAL_RESULT：成片检查结果未确认')
        group = self._serial_active(state)
        if not group or group['items'][group['cursor']].get('task_id') != task_id:
            raise HTTPException(409, 'PERSON_SERIAL_WAITING_TURN')
        source_id = group['items'][group['cursor']].get('source_asset_id')
        source = next((row for row in state.get('assets', []) if row.get('id') == source_id
                       and row.get('task_id') == task_id and row.get('type') == 'source'), None)
        if not source:
            raise HTTPException(409, 'SOURCE_VIDEO_NOT_REGISTERED')
        self._assert_manual_person_no_unknown_external(state, task_id, source)

    @staticmethod
    def _sync_prompt_db_evidence(state, task_id, run_id):
        run = next((r for r in state.get('runs', []) if r.get('id') == run_id and r.get('task_id') == task_id), None)
        if (not run or run.get('stage') != 'prompt' or run.get('provider') != 'LegacyPromptAdapter'
                or run.get('status') != 'waiting_review' or run.get('error_code') != 'TENCENT_SYNC_UNCONFIRMED'):
            raise HTTPException(409, 'PROMPT_SYNC_RUN_CHANGED')
        rows = [p for p in state.get('prompts', []) if p.get('task_id') == task_id and p.get('status') == 'READY']
        if len(rows) != 20 or {p.get('ordinal') for p in rows} != set(range(1, 21)) or any(p.get('processing_run_id') != run_id for p in rows):
            raise HTTPException(409, 'PROMPT_SYNC_RECORD_IDENTITY_MISMATCH')
        return sorted([{k:p.get(k) for k in ('id','ordinal','fingerprint','prompt','negative_prompt')} for p in rows], key=lambda p:p['ordinal'])

    async def _reconcile_unconfirmed_prompt_sync(self, task_id, run_id):
        state = await asyncio.to_thread(self.repository.state)
        task = find(state, 'tasks', task_id)
        group = self._serial_active(state)
        if not group or group['items'][group['cursor']].get('task_id') != task_id:
            return {'accepted':False, 'status':'WAITING_QUEUE', 'message':'等待当前人物的自动队列，未重发请求。'}
        self._assert_prompt_sync_no_unknown(state, task_id)
        snapshot = self._sync_prompt_db_evidence(state, task_id, run_id)
        proof = await asyncio.to_thread(self._saved_prompt_receipt, state, task)
        if not proof or proof.get('source_run_id') != run_id or not proof.get('sha256'):
            raise HTTPException(409, 'PROMPT_SYNC_CACHE_EVIDENCE_MISMATCH')
        records = {int(row['id'][2:]):row for row in proof['records']}
        if set(records) != set(range(1,21)) or any(
                row['prompt'] != records[row['ordinal']].get('prompt')
                or row['negative_prompt'] != records[row['ordinal']].get('negative_prompt')
                or row['fingerprint'] != hashlib.sha256(json.dumps({key:records[row['ordinal']].get(key)
                    for key in ('cache_identity','id','prompt','negative_prompt')}, sort_keys=True).encode()).hexdigest()
                for row in snapshot):
            raise HTTPException(409, 'PROMPT_SYNC_RECORD_IDENTITY_MISMATCH')
        verified = {'run_id':run_id,'queue_id':group['id'],'cursor':group['cursor'],
                    'cache_sha256':proof['sha256'],'prompt_snapshot':snapshot}
        outcome = await self.continue_task(task_id, stage='background', explicit=True, verified_prompt_sync=verified)
        return {**outcome, 'paid_requests':0, 'sync_status':'UNCONFIRMED',
                'message':('已核验并复用当前运行的20条本地提示词；腾讯同步仍未确认，未重发提示词或重试云表写入。'
                           if outcome.get('accepted') else outcome.get('message','腾讯同步仍未确认；未重发请求。'))}

    async def recover_current_background(self, task_id):
        """Local evidence recovery only: never resumes a batch or submits work."""
        self._history_guard(task_ids=[task_id])
        def recover(state):
            task = find(state, "tasks", task_id)
            production = task["context"].setdefault("production", {})
            if task["status"] in {"CANCELLED", "SKIPPED", "REJECTED", "QUARANTINED", "COMPLETED"} or production.get("asset_family_deleted"):
                raise HTTPException(409, "TASK_STOPPED：仅保留历史，不恢复已停止任务")
            if not any(s in {"prompt", "background"} for s in (task["current_stage"], production.get("requested_stage"), production.get("waiting", {}).get("stage"))):
                raise HTTPException(409, "BACKGROUND_RECOVERY_STAGE_REQUIRED：不会覆盖抠像或人工审核状态")
            runs = [r for r in state["runs"] if r["task_id"] == task_id]
            if any(r["status"] in {"running", "queued"} for r in runs):
                return {"status": "RUNNING", "registered_prompts": 0, "message": "当前任务仍有真实进程，不并行恢复或重发"}
            proof = self._saved_prompt_receipt(state, task)
            added = 0
            if proof:
                for record in proof["records"]:
                    fingerprint = hashlib.sha256(json.dumps({k: record.get(k) for k in ("cache_identity", "id", "prompt", "negative_prompt")}, sort_keys=True).encode()).hexdigest()
                    if any(p["task_id"] == task_id and p.get("fingerprint") == fingerprint for p in state["prompts"]):
                        continue
                    state["prompts"].append({"id": new_id("prompt"), "task_id": task_id, "prompt": record["prompt"],
                        "negative_prompt": record["negative_prompt"], "provider": "chatgpt_rpa", "scene_type": record.get("scene", ""),
                        "style": "", "lighting": "", "color": "", "aspect_ratio": "9:16", "created_at": now(),
                        "ordinal": int(record["id"][2:]), "status": "READY", "processing_run_id": proof["source_run_id"], "fingerprint": fingerprint})
                    added += 1
            unknown = any((r.get("error_code") or "").startswith("UNKNOWN_EXTERNAL") for r in runs)
            latest = max(runs, key=lambda r: r.get("created_at") or "", default={})
            count = sum(p["task_id"] == task_id and p["status"] == "READY" for p in state["prompts"])
            reason = "UNKNOWN_EXTERNAL_REQUEST" if unknown else "TENCENT_SYNC_UNCONFIRMED" if latest.get("error_code") == "TENCENT_SYNC_UNCONFIRMED" else "BACKGROUND_GENERATION_NOT_AUTHORIZED" if count == 20 else "PROMPT_RESULT_REQUIRED"
            message = (f"当前任务已有{count}条真实提示词。" + ("外部同步/历史请求仍待确认，未知记录原样保留。" if unknown else
                "腾讯同步尚未确认；已生成内容保留，不重复调用模型。" if reason == "TENCENT_SYNC_UNCONFIRMED" else "背景未获执行许可。" if count == 20 else "尚无完整可核验提示词。")
                + "本次仅恢复本地记录，不恢复大批次、不调用模型、不提交RPA背景。")
            changed = added or production.get("waiting", {}).get("reason") != reason or task["status"] != "WAITING_MANUAL"
            production["waiting"] = {"status": "WAITING_MANUAL", "reason": reason, "stage": (latest.get("stage") or task["current_stage"]) if unknown else "prompt" if reason in {"TENCENT_SYNC_UNCONFIRMED", "PROMPT_RESULT_REQUIRED"} else "background",
                "message": message, "resume": "一键恢复只核验当前任务；外部未知请求须人工确认，不自动重发", "saved_at": now()}
            production.update(automatic=False, current_recovery={"registered_prompts": count, "added_prompts": added,
                "cache_sha256": proof["sha256"] if proof else None, "paid_requests": 0, "batch_resumed": False})
            for key in ("active_run_id", "active_stage"):
                production.pop(key, None)
            task.update(status="WAITING_MANUAL", updated_at=now())
            for batch in state["batches"]:
                for item in batch["items"]:
                    if item["task_id"] == task_id and item["status"] in {"QUEUED", "RUNNING", "FAILED"}:
                        item.update(status="WAITING_MANUAL", stage=task["current_stage"])
            if changed:
                audit(state, "production.current_background_recovered", task_id, message, task_id)
            return {"status": "WAITING_MANUAL", "reason": reason, "registered_prompts": count, "added_prompts": added, "message": message}
        result = await asyncio.to_thread(self.repository.mutate, recover)
        return {**result, "task_id": task_id, "accepted": False, "paid_requests": 0, "batch_resumed": False}

    def _background_dependency_plan(self, state, task, *, verify_media=False):
        """An adopted current mother may resume its own unsent background step.

        This is a source/media-bound human decision, not a replacement AI PASS.
        Polling checks the saved identities; queue admission rehashes the files.
        """
        production = task.get('context', {}).get('production', {})
        waiting = production.get('waiting', {})
        record = production.get('manual_person_review', {})
        if (not record or task.get('status') != 'WAITING_MANUAL' or task.get('current_stage') != 'background'
                or waiting.get('reason') != 'DEPENDENCY_NOT_READY' or waiting.get('stage') != 'background'):
            return None
        blocked = {'action':'NONE', 'status':'WAITING_MANUAL', 'can_auto_repair':False,
                   'task_id':task['id'], 'stage':'background', 'paid_requests':0}
        try:
            if record.get('mode')!='HUMAN_PERSON_ACCEPTANCE':
                raise HTTPException(409,'MANUAL_PERSON_REVIEW_IDENTITY_CHANGED')
            person = self._manual_person_review_evidence(state, task['id'], production.get('current_person_asset_id'),
                                                        require_approved=True, verify_media=verify_media)
            source = find(state, 'assets', record['source_asset_id'])
            self._assert_manual_person_no_unknown_external(state, task['id'], source)
            if (production.get('rejected_review', {}).get('asset_id') == person['id']
                    or any(row.get('status') in {'STARTED','UNKNOWN','OUTCOME_UNKNOWN'}
                           for row in production.get('ai_composition_checks', []))):
                raise HTTPException(409, 'UNKNOWN_EXTERNAL_RESULT')
            reviews = [r for r in state.get('reviews', []) if r.get('task_id') == task['id'] and r.get('asset_id') == person['id']]
            def order(pair):
                row = pair[1];parts = row.get('id', '').split('-')
                stamp = ''.join(c for c in str(row.get('created_at') or '') if c.isdigit())[:20]
                return stamp or (parts[1] if len(parts)>1 and parts[1].isdigit() else ''), pair[0]
            if not reviews or max(enumerate(reviews), key=order)[1].get('id') != record['review_id']:
                raise HTTPException(409, 'MANUAL_PERSON_REVIEW_IDENTITY_CHANGED')
            if not factory_operator_source_adopted(task, source) and any(
                   w.get('status') in {'pending','manual'} and w.get('asset_id') == source['id']
                   for w in task.get('context', {}).get('source_watermark_reviews', [])):
                raise HTTPException(409, 'SOURCE_WATERMARK_REVIEW_REQUIRED')
            prompts = [p for p in self._prompts_for_context(task) if p.get('status') == 'READY']
            if len(prompts)!=20 or any(type(p.get('ordinal'))is not int for p in prompts) or {p.get('ordinal') for p in prompts}!=set(range(1,21)):
                raise HTTPException(409, 'PROMPT_SET_INVALID')
            producers = {p.get('processing_run_id') for p in prompts}
            producer = next((r for r in state.get('runs', []) if r.get('id') in producers and r.get('task_id')==task['id']
                             and r.get('stage')=='prompt' and r.get('provider')=='LegacyPromptAdapter' and r.get('status')=='success'), None)
            if len(producers)!=1 or not producer:
                raise HTTPException(409, 'PROMPT_SOURCE_RUN_UNVERIFIED')
            prompt_id = waiting.get('prompt_id') or production.get('requested_prompt_id')
            prompt = next((p for p in prompts if p['id']==prompt_id), None) if prompt_id else next(p for p in prompts if p['ordinal']==1)
            if not prompt or type(prompt.get('ordinal')) is not int:
                raise HTTPException(409, 'PROMPT_REQUIRED')
            if prompt['ordinal']>1 and not self._first_composition_release_allowed(task['id'], person):
                raise HTTPException(409, 'FIRST_COMPOSITION_REVIEW_REQUIRED')
            if any(a.get('task_id')==task['id'] and a.get('type')=='background'
                   and a.get('legacy_reference', {}).get('prompt_id')==prompt['id'] for a in state.get('assets', [])):
                raise HTTPException(409, 'BACKGROUND_ALREADY_REGISTERED')
            batch = next((b for b in state.get('batches', []) if b.get('id')==production.get('batch_id')), None)
            if (not batch or batch.get('task_ids')!=[task['id']] or len(batch.get('items', []))!=1
                    or batch['items'][0].get('task_id')!=task['id']
                    or batch.get('status') not in {'COMPLETED','COMPLETED_WITH_ERRORS','RUNNING','QUEUED'}
                    or batch['items'][0].get('status') not in {'WAITING_MANUAL','WAITING_REVIEW','RUNNING','QUEUED'}):
                raise HTTPException(409, 'ORIGINAL_BACKGROUND_BATCH_UNAVAILABLE')
            if unresolved_business_tickets(self.settings.storage_root):
                raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST')
            group = self._serial_active(state)
            other_turn = bool(group and group['items'][group['cursor']].get('task_id')!=task['id'])
            policy = {**DEFAULT_POLICY, **state.get('settings', {}).get('production_policy', {})}
            if not policy.get('auto_advance'):
                raise HTTPException(409, 'AUTO_ADVANCE_DISABLED')
            binding = {'version':'adopted-background-dependency-v1', 'task_id':task['id'], 'batch_id':batch['id'],
                'person_asset_id':person['id'], 'rgb_sha256':person['sha256'], 'alpha_sha256':record['alpha_sha256'],
                'manifest_sha256':record['manifest_sha256'], 'source_asset_id':source['id'], 'source_sha256':source['sha256'],
                'manual_review_id':record['review_id'], 'prompt_id':prompt['id'], 'ordinal':prompt['ordinal'],
                'prompt_set_sha256':hashlib.sha256(json.dumps(sorted(prompts,key=lambda p:p['ordinal']),sort_keys=True).encode()).hexdigest()}
            busy = (other_turn or any(r.get('status') in {'queued','running','verifying'} for r in state.get('runs', []))
                    or any(b.get('status') in {'QUEUED','RUNNING'} for b in state.get('batches', []))
                    or any(b.get('status')=='PAUSED' and task['id'] in b.get('task_ids', []) for b in state.get('batches', []))
                    or batch['id'] in getattr(self,'jobs', {}))
            return {'status':'WAITING_QUEUE' if busy else 'READY_TO_REPAIR', 'can_auto_repair':not busy,
                'action':'RESTORE_BACKGROUND_DEPENDENCY','task_id':task['id'],'stage':'background',
                'prompt_id':prompt['id'],'dependency_binding':binding,'paid_requests':0,
                'error_code':'DEPENDENCY_NOT_READY',
                'message':'等待原执行槽空闲；不恢复历史暂停批次。' if busy else
                          '核验本人采纳版本与无费用探针后，续接原批次和已保存提示词；旧 AI 失败保留。'}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
            detail=exc.detail if isinstance(exc,HTTPException) else str(exc)
            code=str(detail).split('：',1)[0]
            return {**blocked,'error_code':code,'message':'当前人物、提示词或原批次证据未通过核验；保留等待，不启动旧 AI 或外部请求。'}

    def _remember_background_dependency(self, task_id, *, expected=None):
        """Persist only an already-started production wait or its one-click repair."""
        def remember(state):
            task=find(state,'tasks',task_id);plan=self._background_dependency_plan(state,task)
            binding=(plan or {}).get('dependency_binding')
            if not binding or expected is not None and binding!=expected:
                raise HTTPException(409,'BACKGROUND_DEPENDENCY_EVIDENCE_CHANGED')
            production=task['context']['production'];old=production.get('background_dependency_recovery',{})
            if old.get('binding')==binding and old.get('status')=='PENDING':return old
            intent={'status':'PENDING','binding':binding,'requested_at':now(),'automatic_final_pass':False}
            production['background_dependency_recovery']=intent
            audit(state,'production.background_dependency_wait',binding['batch_id'],
                  '保存已启动背景阶段的依赖续接；只复用原批次和提示词，不提交模型或生成请求',task_id)
            return intent
        return self.repository.mutate(remember)

    async def _resume_background_dependency(self, task_id, binding):
        """Queue exactly the original single-task batch after a late ready probe."""
        if self.repository.execution_disabled(task_id):
            return {"accepted": False, "code": "HISTORY_RETIRED"}
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            intent=task.get('context',{}).get('production',{}).get('background_dependency_recovery',{})
            if intent.get('status')!='PENDING' or intent.get('binding')!=binding:
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'BACKGROUND_DEPENDENCY_INTENT_CHANGED'}
            plan=await asyncio.to_thread(self._background_dependency_plan,state,task)
            if not plan or not plan.get('can_auto_repair') or plan.get('dependency_binding')!=binding:
                return {**(plan or {}),'accepted':False}
            if not (await asyncio.to_thread(self._external_authorization,task_id,'background')).get('ready'):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'EXTERNAL_TASK_NOT_AUTHORIZED'}
            if await self._future_background_dependency_checks(task_id,refresh=False):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'DEPENDENCY_NOT_READY'}
            # Full source/RGB/Alpha/manifest verification happens once at admission,
            # never on every UI repair-plan poll.
            proof=await asyncio.to_thread(self._background_dependency_plan,state,task,verify_media=True)
            if not proof or proof.get('dependency_binding')!=binding or not proof.get('can_auto_repair'):
                return {**(proof or {}),'accepted':False}
            await asyncio.to_thread(self._serial_guard,state,[task_id])
            def queue(current):
                task=find(current,'tasks',task_id);production=task['context']['production']
                check=self._background_dependency_plan(current,task)
                saved=production.get('background_dependency_recovery',{})
                if (not check or not check.get('can_auto_repair') or check.get('dependency_binding')!=binding
                        or saved.get('status')!='PENDING' or saved.get('binding')!=binding):
                    raise HTTPException(409,'BACKGROUND_DEPENDENCY_EVIDENCE_CHANGED')
                batch=find(current,'batches',binding['batch_id'])
                production.update(requested_stage='background',requested_prompt_id=binding['prompt_id'],retry=False,automatic=True)
                production.pop('waiting',None);saved.update(status='CONSUMED',consumed_at=now())
                task.update(status='QUEUED',current_stage='background',updated_at=now())
                batch['items'][0].update(status='QUEUED',stage='background')
                batch.update(status='QUEUED',active_task_id=None,updated_at=now())
                audit(current,'production.background_dependency_resumed',batch['id'],
                      '当前依赖已就绪；续接原单任务批次及同一提示词，未重跑 AI 或提示词',task_id)
            await asyncio.to_thread(self.repository.mutate,queue)
            return {'accepted':True,'task_id':task_id,'batch_id':binding['batch_id'],'prompt_id':binding['prompt_id'],
                    'status':'QUEUED','message':'依赖已恢复，原背景批次已续接。'}

    async def _resume_background_dependency_intents(self, state):
        policy={**DEFAULT_POLICY,**state.get('settings',{}).get('production_policy',{})}
        if getattr(self,'closing',False) or not policy.get('auto_resume') or not policy.get('auto_advance'):return
        for task in state.get('tasks',[]):
            if self._history_disabled(state, task_id=task["id"]):
                continue
            intent=task.get('context',{}).get('production',{}).get('background_dependency_recovery',{})
            if intent.get('status')!='PENDING' or task['id'] in getattr(self,'_background_dependency_repairing',set()):continue
            try:
                outcome=await self._resume_background_dependency(task['id'],intent['binding'])
                if outcome.get('accepted'):
                    await self.launch(outcome['batch_id'])
                    return
            except (HTTPException,OSError,ValueError,KeyError,TypeError):continue

    def _serial_preflight_authorization_wait(self, state, group, *, verify_media=True):
        """Recognize an audited, unstarted person whose FIFO preflight was refused.

        Older versions saved only group.last_error, leaving a stale person review
        on the task.  This read-only proof also supports their original queue.
        """
        refusal = group.get('last_error') or {}
        if refusal.get('code') not in EXTERNAL_AUTHORIZATION_ERRORS:
            return None
        item = group['items'][group['cursor']]
        task = find(state, 'tasks', item['task_id'])
        production = task.get('context', {}).get('production', {})
        if (task.get('status') not in {'CREATED', 'COLLECTED', 'WAITING_MANUAL'}
                or not (item.get('ordinary_review_id') or item.get('manual_review_id'))
                or production.get('first_composition') or _serial_unknown_run_blocks(state, task['id'], self.settings.storage_root)
                or unresolved_business_tickets(self.settings.storage_root)
                or any(b.get('status') in {'QUEUED', 'RUNNING', 'PAUSED'} and task['id'] in b.get('task_ids', [])
                       for b in state.get('batches', []))
                or any(r.get('task_id') == task['id'] and r.get('status') in {'queued', 'running', 'verifying'}
                       for r in state.get('runs', []))):
            return None
        try:
            self._serial_guard(state, [task['id']], verify_media=verify_media)
            person = find(state, 'assets', item['person_asset_id'])
            if verify_media:
                if not self._person_review_approved(task['id'], person):
                    return None
                entry = self._person_pipeline_entry(task, person)
            else:
                # Polling uses persisted identities and the latest audited
                # review. Full file verification remains mandatory on the click
                # and again in the dispatcher.
                reviews = [r for r in state['reviews'] if r.get('task_id') == task['id']
                           and r.get('asset_id') == person['id']]
                def order(pair):
                    parts = pair[1].get('id', '').split('-')
                    return (parts[1] if len(parts) > 1 else '', pair[0])
                latest = max(enumerate(reviews), key=order)[1] if reviews else None
                if not latest or latest.get('status') != 'approved' or person.get('status') != 'approved':
                    return None
                prompts = {p.get('ordinal'):p for p in state.get('prompts', []) if p.get('task_id') == task['id']
                           and p.get('status') == 'READY' and p.get('ordinal') in range(1, 21)}
                if set(prompts) != set(range(1, 21)):
                    entry = {'stage':'prompt', 'prompt_id':None}
                elif any(a.get('task_id') == task['id'] and a.get('type') == 'background'
                         and a.get('registry_status') == 'registered'
                         and a.get('legacy_reference', {}).get('prompt_id') == prompts[1]['id']
                         for a in state.get('assets', [])):
                    return None
                else:
                    entry = {'stage':'background', 'prompt_id':prompts[1]['id']}
        except (HTTPException, OSError, ValueError, KeyError, TypeError):
            return None
        if entry.get('stage') not in {'prompt', 'background'}:
            return None
        wait_stage, wait_prompt = refusal.get('stage') or entry['stage'], refusal.get('prompt_id')
        if refusal.get('stage'):
            same_entry = wait_stage == entry['stage'] and wait_prompt == entry.get('prompt_id')
            # A prompt entry may preflight the following image permission too.
            # Keep the denied family visible, but resume from the missing prompts.
            future_background = entry['stage'] == 'prompt' and wait_stage == 'background' and wait_prompt is None
            if not (same_entry or future_background):
                return None
        else:
            wait_prompt = entry.get('prompt_id')
        return {'stage':wait_stage, 'prompt_id':wait_prompt,
                'entry_stage':entry['stage'], 'entry_prompt_id':entry.get('prompt_id')}

    def _background_skip_plan(self, state, task, *, resume=False):
        """A skip belongs to the current stopped sequence slot, never a dependency or review."""
        task_id = task['id']
        prod = task.get('context', {}).get('production', {})
        group = self._serial_active(state)
        if (not group or task.get('execution_mode') != 'integration' or not prod.get('automatic')
                or task.get('status') not in {'WAITING_MANUAL','WAITING_REVIEW','FAILED'}
                or prod.get('asset_family_deleted') or prod.get('rejected_review')):
            return None
        item = group['items'][group['cursor']]
        if item.get('task_id') != task_id or item.get('person_asset_id') != prod.get('current_person_asset_id'):
            return None
        person = find(state,'assets',item['person_asset_id'])
        if not self._uses_videofusion_policy(prod,person):
            return None
        wait=prod.get('waiting') or prod.get('background_sequence_failure') or {}
        active_prompt_id,run_id=prod.get('active_prompt_id'),prod.get('active_run_id')
        if not active_prompt_id or not run_id:
            return None
        run=find(state,'runs',run_id)
        saved=recorded_background_skip(state,task,run)
        if resume:
            if (task.get('status')!='WAITING_REVIEW' or task.get('current_stage')!='person'
                    or wait.get('reason')!='VIDEOFUSION_SOURCE_NOT_VERIFIED' or not saved
                    or saved['prompt_id']!=active_prompt_id):
                return None
            stage,prompt_id=saved['stage'],saved['prompt_id']
        else:
            stage,prompt_id=wait.get('stage'),wait.get('prompt_id')
            if (prompt_id!=active_prompt_id or prompt_id in prod.get('background_skips',{})
                    or (wait.get('reason') or wait.get('error_code')) in EXTERNAL_AUTHORIZATION_ERRORS |
                    {'DEPENDENCY_NOT_READY','MANUAL_BACKGROUND_REQUIRED','FIRST_COMPOSITION_REVIEW_REQUIRED'}):
                return None
        if stage not in {'background','compose'}:
            return None
        prompt=find(state,'prompts',prompt_id)
        batch=find(state,'batches',prod.get('batch_id'))
        if (prompt.get('task_id')!=task_id or prompt.get('status')!='READY' or prompt.get('ordinal') not in range(1,21)
                or run.get('task_id')!=task_id or run.get('stage')!=stage
                or run.get('status') not in {'failed','waiting_review','cancelled'}
                or prod.get('results',{}).get(f'{stage}:{prompt_id}',{}).get('run_id')!=run_id
                or batch.get('status')!='COMPLETED_WITH_ERRORS' or batch.get('task_ids')!=[task_id]
                or batch.get('active_task_id') or len(batch.get('items',[]))!=1
                or batch['items'][0].get('task_id')!=task_id
                or any(b.get('status') in {'QUEUED','RUNNING'} or b.get('status')=='PAUSED' and task_id in b.get('task_ids',[])
                       for b in state['batches'])
                or any(r.get('status') in {'queued','running','verifying','submitted','submitting'} for r in state['runs'])):
            return None
        ordinal=prompt['ordinal']
        proof=bound_download_proof(self.settings,state,task,run,for_skip=True) if stage=='background' else None
        if stage=='background' and not (proof and proof.get('prompt_id')==prompt_id and proof.get('ordinal')==ordinal):
            return None
        if any(r.get('id')!=run_id and _serial_run_has_unresolved_external_result(state,r,self.settings.storage_root)
               for r in state['runs'] if r.get('task_id')==task_id):
            return None
        record={'schema':'factory.background-skip.v1','task_id':task_id,'person_asset_id':person['id'],
                'batch_id':batch['id'],'queue_id':group['id'],'cursor':group['cursor'],'ordinal':ordinal,
                'prompt_id':prompt_id,'stage':stage,'run_id':run_id,'error_code':run.get('error_code'),
                'ticket':proof['ticket'] if proof else None}
        if resume and any(saved.get(key)!=value for key,value in record.items()):
            return None
        if unresolved_business_tickets(self.settings.storage_root,allowed_background_skip=record if proof else None):
            return None
        prefix = '已跳过' if resume else '跳过'
        message=(f'{prefix} BG{ordinal:02d}，原批次从 BG{ordinal+1:02d} 继续；保留原回执。' if ordinal<20
                 else f'{prefix} BG20，核验并结算已完成的成片；保留原回执。')
        return {'status':'READY_TO_REPAIR','can_auto_repair':True,
                'action':'RESUME_SKIPPED_BACKGROUND' if resume else 'SKIP_INTERRUPTED_BACKGROUND',
                'task_id':task_id,'stage':stage,'run_id':run_id,'prompt_id':prompt_id,
                'known_bug_id':'BG-OPERATOR-SKIP','known_bug_title':'当前背景编号中断',
                'repair_strategy':message,'message':message,'skip_binding':record,'paid_requests':0}

    async def _skip_interrupted_background(self, task_id, plan):
        expected=plan['skip_binding']
        resume=plan['action']=='RESUME_SKIPPED_BACKGROUND'
        async with self.start_lock:
            def commit(state):
                task=find(state,'tasks',task_id)
                fresh=self._background_skip_plan(state,task,resume=resume)
                if not fresh or fresh['skip_binding']!=expected:
                    raise HTTPException(409,'BACKGROUND_SKIP_STATE_CHANGED：中断编号已变化，未跳过其它编号')
                prod=task['context']['production']
                batch=find(state,'batches',expected['batch_id'])
                group=self._serial_active(state)
                if resume:
                    audit(state,'production.background_skip_resumed',expected['run_id'],plan['message'],task_id)
                else:
                    prod.setdefault('background_skips',{})[expected['prompt_id']]={**expected,'skipped_at':now()}
                    audit(state,'production.background_ordinal_skipped',expected['run_id'],plan['message'],task_id)
                prod.pop('waiting',None)
                prod.pop('background_sequence_failure',None)
                for key in ('bound_download_recovery','system_background_recovery'):
                    value=prod.get(key) or {}
                    if value.get('status')=='PENDING' and value.get('run_id')==expected['run_id']:
                        value.update(status='SKIPPED',skipped_at=now())
                refusal=group.get('last_error') or {}
                if refusal:
                    group.setdefault('last_error_history',[]).append({**group.pop('last_error'),'skipped_by_run_id':expected['run_id'],'at':now()})
                self._serial_guard(state,[task_id])
                if not self._videofusion_auto_composition_policy(task_id,find(state,'assets',expected['person_asset_id'])):
                    raise HTTPException(409,'PERSON_REVIEW_REQUIRED')
                prod.update(requested_stage=None,requested_prompt_id=None,retry=False,automatic=True)
                task.update(status='QUEUED',current_stage='background',updated_at=now())
                batch.update(status='QUEUED',active_task_id=None,updated_at=now())
                batch['items'][0].update(status='QUEUED',stage='background')
            await asyncio.to_thread(self.repository.mutate,commit)
        return {'accepted':True,'status':'QUEUED','batch_id':expected['batch_id'],'paid_requests':0,'message':plan['message']}

    def repair_plan(self, task_id, *, skip_interrupted_background=False):
        if skip_interrupted_background:
            state=self.repository.state()
            task=find(state,'tasks',task_id)
            try:
                skip=self._background_skip_plan(state,task)
            except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError):
                skip=None
            if skip:
                return skip
        plan = self._repair_plan(task_id)
        plan = self._studio_repair_policy(plan)
        if plan.get('status') == 'RUNNING':
            return plan
        if plan.get('status') == 'NOT_REPAIRABLE' and plan.get('action') == 'NONE':
            state = self.repository.state()
            task = find(state, 'tasks', task_id)
            if self._is_sequence_local_compose_failure(state, task):
                busy = any(b.get('status') in {'RUNNING', 'QUEUED'} for b in state.get('batches', [])) or any(
                    r.get('status') in {'running', 'queued'} for r in state.get('runs', []))
                blocked = unresolved_business_tickets(self.settings.storage_root)
                if not blocked:
                    seq = (task.get('context') or {}).get('production', {}).get('background_sequence_failure') or {}
                    return {
                        **plan,
                        'status': 'WAITING_QUEUE' if busy else 'READY_TO_REPAIR',
                        'can_auto_repair': not busy,
                        'action': 'RETRY_LOCAL_SEQUENCE_COMPOSE',
                        'task_id': task_id,
                        'stage': 'compose',
                        'paid_requests': 0,
                        'known_bug_id': 'VF-LOCAL-COMPOSE-RETRY',
                        'known_bug_title': '本地视频合成临时异常，可安全续跑',
                        'repair_strategy': '复用已保存背景与纯人像母资产续跑缺失序号成片，不重复外部请求',
                        'message': f"BG{int(seq.get('ordinal') or 0):02d} 本地合成中断；已保存前序结果，点击一键修复即可继续。",
                    }
        # When the AI failure is not safely retryable, this same button can
        # independently restore the unpaid RPA dependency. It must never turn
        # a failed person into an approved one or advance production.
        manual_person = plan.get('action') == 'OPEN_PERSON_SERIAL_QUEUE'
        if (plan.get('status') == 'NOT_REPAIRABLE' and plan.get('action') == 'NONE') or manual_person:
            probe = probe_status(self.settings.storage_root)
            config_path = self.settings.legacy_video_auto_root / 'config.yaml'
            try:
                fixed_chat_url_from_config(config_path)
                matches = probe_matches_config(self.settings.storage_root, config_path)
                absent = probe_is_genuinely_absent(self.settings.storage_root)
            except (OSError, ValueError, KeyError, TypeError):
                matches = None
                absent = False
            if (self.policy().get('background_strategy') == 'chatgpt_rpa'
                    and probe.get('status') != 'ERROR' and matches is not None
                    and (absent or (probe.get('execution_id') and (probe.get('error_code') in {'RPA_PROBE_STALE', 'RPA_PROBE_SYSTEM_PAGE', 'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED', 'CHATGPT_PAGE_LOADING', 'CHATGPT_PROBE_RECHECK_REQUIRED'} or not matches)))):
                state = self.repository.state()
                task = find(state, 'tasks', task_id)
                busy = any(b.get('status') in {'RUNNING', 'QUEUED'} for b in state.get('batches', [])) or any(
                    r.get('status') in {'running', 'queued'} for r in state.get('runs', []))
                unknown = any(r.get('stage') == 'background' and str(r.get('error_code', '')).startswith('UNKNOWN_EXTERNAL')
                              for r in state.get('runs', []))
                blocked = unresolved_business_tickets(self.settings.storage_root)
                allowed_status = {'FAILED', 'COLLECTED', 'CREATED'} if manual_person else {'FAILED'}
                if task.get('status') in allowed_status and not busy and not unknown and not blocked:
                    plan = {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RESTORE_RPA_PROBE_ONLY',
                        'task_id':task_id,'stage':'background','paid_requests':0,'original_failure':plan.get('error_code'),
                        'message':'仅恢复影刀并核验无付费探针；保留人物失败状态，不启动抠像或生成背景。'}
                    if matches and probe.get('error_code') in {'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED', 'CHATGPT_PAGE_LOADING', 'CHATGPT_PROBE_RECHECK_REQUIRED'}:
                        plan.update(probe_recheck_of=probe['execution_id'], message=probe['message'] + '；可再次点击一键修复，仅执行一次无付费检查。')
        if plan.get('action') == 'OPEN_PERSON_SERIAL_QUEUE' or plan.get('known_bug_id') != 'AI-UNKNOWN-REQUEST':
            state = self.repository.state()
            group = self._serial_active(state)
            if group and group['items'][group['cursor']]['task_id'] == task_id:
                item = group['items'][group['cursor']]
                task = find(state, 'tasks', task_id)
                checkpoint = task.get('context', {}).get('production', {}).get('first_composition', {})
                approved_first = (task.get('status') in {'WAITING_REVIEW', 'WAITING_MANUAL'} and checkpoint.get('human_review') == 'APPROVED'
                    and checkpoint.get('person_asset_id') == item.get('person_asset_id')
                    and checkpoint.get('source_sha256') == item.get('source_sha256')
                    and checkpoint.get('rgb_sha256') == item.get('rgb_sha256')
                    and checkpoint.get('alpha_sha256') == item.get('alpha_sha256')
                    and any(r.get('task_id') == task_id and r.get('asset_id') == checkpoint.get('composition_asset_id')
                            and r.get('status') == 'approved' for r in state.get('reviews', [])))
                refusal = group.get('last_error') or {}
                saved_wait = task.get('context', {}).get('production', {}).get('external_authorization_wait', {})
                policy = task.get('context', {}).get('production', {}).get('videofusion_policy', {})
                automatic_first = (policy.get('schema') == 'factory.videofusion-policy.v1'
                    and checkpoint.get('composition_review_mode') == 'AUTOMATIC_POLICY'
                    and checkpoint.get('human_review') == 'NOT_REQUIRED'
                    and checkpoint.get('status') == checkpoint.get('geometry_status') == 'PASS'
                    and checkpoint.get('policy_id') == policy.get('handoff_id')
                    and checkpoint.get('person_asset_id') == policy.get('person_asset_id') == item.get('person_asset_id')
                    and all(checkpoint.get(key) == item.get(key) for key in ('source_sha256', 'rgb_sha256', 'alpha_sha256')))
                approved_or_unstarted = not checkpoint or approved_first or automatic_first
                waiting_auth = (task.get('status') == 'WAITING_MANUAL' and approved_or_unstarted
                    and saved_wait.get('error_code') == refusal.get('code') and saved_wait.get('stage') in {'prompt','background'}
                    and saved_wait.get('stage') == refusal.get('stage') and saved_wait.get('prompt_id') == refusal.get('prompt_id'))
                preflight = self._serial_preflight_authorization_wait(state, group, verify_media=False)
                if refusal.get('code') in EXTERNAL_AUTHORIZATION_ERRORS and (plan.get('action') == 'OPEN_PERSON_SERIAL_QUEUE' or approved_first or waiting_auth or preflight):
                    ready = all(self._external_authorization(task_id, stage).get('ready') for stage in ('prompt', 'background'))
                    if ready:
                        plan = {'status':'READY_TO_REPAIR', 'can_auto_repair':True, 'action':'RESUME_PERSON_SERIAL_QUEUE',
                            'task_id':task_id, 'stage':'background', 'queue_id':group['id'], 'cursor':group['cursor'],
                            'error_code':refusal['code'], 'paid_requests':0,
                            'message':'当前任务的提示词与背景许可已就绪；一键核验并唤醒原串行队列，不重抠、不重建队列。'}
                        if preflight:
                            plan['preflight_binding'] = {**preflight, 'person_asset_id':item['person_asset_id'],
                                'source_asset_id':item['source_asset_id'], 'rgb_sha256':item['rgb_sha256'],
                                'alpha_sha256':item['alpha_sha256'], 'source_sha256':item['source_sha256']}
                    elif preflight:
                        plan = {'status':'WAITING_MANUAL', 'can_auto_repair':False, 'action':'NONE',
                            'task_id':task_id, 'stage':preflight['stage'], 'queue_id':group['id'], 'cursor':group['cursor'],
                            'error_code':refusal['code'], 'paid_requests':0,
                            'message':self._external_repair_message(preflight['stage'], refusal['code'])}
        if plan.get("action") == "RESTORE_BACKGROUND_DEPENDENCY" and plan.get("can_auto_repair"):
            probe = probe_status(self.settings.storage_root)
            if (probe.get("chrome_window_missing") and probe.get("error_code") == "RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED"
                    and probe.get("execution_id")):
                try:
                    same_chat = probe_matches_config(self.settings.storage_root, self.settings.legacy_video_auto_root / "config.yaml")
                except (OSError, ValueError, KeyError, TypeError):
                    same_chat = False
                if same_chat:
                    plan = {**plan, "probe_recheck_of": probe["execution_id"], "message": probe["message"]}
        if plan.get("action") == "RESUME_SKIPPED_BACKGROUND":
            return plan
        return matched_repair(plan)

    def _ai_cutout_repair_plan(self, state, task):
        """Expose retired Factory cutout evidence without reviving an executor.

        Old local/cloud/Comfy/RVM entries remain readable in task context for
        audit and migration, but no environment toggle or repair catalog can
        turn them into a runnable action.  A replacement must be admitted by
        the embedded Jianying fine-matting queue and its real export receipt.
        """
        del state
        jobs = task.get("context", {}).get("ai_cutout_jobs", [])
        if not jobs:
            return None
        latest = jobs[-1]
        return {
            "repair_domain": "retired_cutout",
            "status": "WAITING_MANUAL",
            "can_auto_repair": False,
            "action": "NONE",
            "task_id": task["id"],
            "run_id": latest.get("run_id"),
            "stage": "cutout",
            "error_code": "LEGACY_CUTOUT_RECORD_RETIRED",
            "known_bug_id": "LEGACY-CUTOUT-RETIRED",
            "known_bug_title": "旧本地 AI 抠像记录已退役",
            "repair_strategy": "保留原始审计记录；当前版本只能由剪映精细抠像的真实 Alpha 门禁重新进入生产。",
            "message": "历史本地/云端/Comfy/RVM 抠像记录已保留，但旧执行器已删除；未恢复、重发或自动采纳该记录。",
        }


    def _repair_plan(self, task_id):
        """Classify the latest real failure without submitting any work.

        The plan is deliberately conservative: local process interruptions can
        be retried as a new version, while external background requests and
        semantic/quality decisions require a human checkpoint first.
        """
        activity_reader = getattr(self.repository, "read_active_task_run", None)
        active_run = activity_reader(task_id) if callable(activity_reader) else None
        if active_run:
            return {"status": "RUNNING", "can_auto_repair": False, "action": "NONE", "task_id": task_id,
                    "stage": active_run.get("stage"), "run_id": active_run.get("id"),
                    "message": "当前阶段仍在执行；不会并行启动修复。"}
        state = self.repository.state()
        task = find(state, "tasks", task_id)
        from app.integrations.approved_history_retry import pending_for_task
        pending_retry = pending_for_task(getattr(self.settings, 'storage_root', None), task_id)
        from app.integrations.empty_history_repair import pending as pending_empty_history
        empty_pending=pending_empty_history(getattr(self.settings,'storage_root',None),task_id)
        if empty_pending and task.get('status') not in {'CANCELLED','REJECTED','QUARANTINED','SKIPPED','COMPLETED','PAUSED'}:
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'REARM_EMPTY_HISTORY','task_id':task_id,
                'stage':'background','run_id':empty_pending['run_id'],'download_proof':empty_pending,
                'message':'继续已验证的输入前历史加载故障恢复；保留原请求和费用记录。'}
        if pending_retry:
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'REARM_APPROVED_HISTORY',
                    'task_id':task_id,'stage':'background','run_id':pending_retry['run_id'],
                    'download_proof':pending_retry,'message':'继续已授权原票据的恢复；全部旧回执与费用记录保留。'}
        runs = [row for row in state["runs"] if row["task_id"] == task_id]
        ordered = sorted(runs, key=lambda row: (row.get("finished_at") or row.get("created_at") or "", row["id"]))
        active = [row for row in ordered if row.get("status") in {"queued", "running"}]
        if active:
            run = active[-1]
            return {"status": "RUNNING", "can_auto_repair": False, "action": "NONE", "task_id": task_id,
                    "stage": run.get("stage"), "run_id": run.get("id"),
                    "message": "当前阶段仍在执行；不会并行启动修复。"}
        if task.get("status") in {"CANCELLED", "REJECTED", "QUARANTINED", "SKIPPED"} or task.get("context", {}).get("production", {}).get("asset_family_deleted"):
            return {"status": "BLOCKED", "can_auto_repair": False, "action": "NONE", "task_id": task_id,
                    "message": "任务已取消、拒绝、隔离或素材家族已删除；保留历史，不覆盖原结果。"}
        waiting = task.get("context", {}).get("production", {}).get("waiting", {})
        if waiting.get("reason") == "VIDEOFUSION_SOURCE_NOT_VERIFIED":
            try:
                resume_skip = self._background_skip_plan(state, task, resume=True)
            except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError):
                resume_skip = None
            if resume_skip:
                return resume_skip
        image_lookup=self._explicit_bg10_image_recovery_plan(state,task)
        if image_lookup:
            return image_lookup
        guard=self._explicit_bg10_guard_plan(state,task)
        if guard:
            return guard
        preflight=self._explicit_bg10_preflight_plan(state,task)
        if preflight:
            return preflight
        explicit_retry=self._explicit_bg10_retry_plan(state,task)
        if explicit_retry:
            return explicit_retry
        adoption=self._existing_background_capture_plan(state,task)
        if adoption:
            return adoption
        source_recovery = self._consumed_adoption_source_recovery_plan(state, task)
        if source_recovery:
            return source_recovery
        # An older uncertain paid request outranks a newer local failure.
        unknown = next((row for row in reversed(ordered) if row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST"
                        and not _resolved_adoption_run(state,row,self.settings.storage_root)), None)
        latest = ordered[-1] if ordered else {}
        # Older workers recorded the same post-send Chrome failure as a
        # generic error. Grant only the exact ACK-bound download repair.
        if (not unknown and latest.get('stage') == 'background'
                and latest.get('provider') == 'BackgroundRPAAdapter'
                and latest.get('error_code') == 'LEGACY_STAGE_FAILED'
                and desktop.browser_frame_error(latest.get('error_message'))):
            try:
                proof = bound_download_proof(self.settings, state, task, latest)
                if proof and proof.get('acknowledged_browser_frame_error'):
                    unknown = latest
            except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError):
                pass
        if unknown:
            try:empty=bound_download_proof(self.settings,state,task,unknown)
            except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError):empty=None
            if empty and empty.get('empty_history_rearm'):
                return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'REARM_EMPTY_HISTORY','task_id':task_id,
                    'stage':'background','run_id':unknown['id'],'download_proof':empty,'paid_requests':0,
                    'message':'历史未加载导致输入前停止；一键归档原回执，复用同一未发送票据和费用预留续跑。'}
            if empty and empty.get('late_bound_image_recovery'):
                binding = self._late_bound_background_binding(state, task, unknown, empty)
                if binding:
                    if empty.get('lookup_attempted') and not empty.get('completed'):
                        return {'status':'WAITING_MANUAL','can_auto_repair':False,'action':'CONFIRM_EXTERNAL',
                            'task_id':task_id,'stage':'background','run_id':unknown['id'],
                            'error_code':'ACKNOWLEDGED_BACKGROUND_IMAGE_NOT_VERIFIED','paid_requests':0,
                            'message':'已只读核对原对话，仍未验证到该轮次的唯一图片。保留原提交和诊断，未重新出图。'}
                    return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RECOVER_BOUND_BACKGROUND',
                        'task_id':task_id,'stage':'background','run_id':unknown['id'],'error_code':'UNKNOWN_EXTERNAL_REQUEST',
                        'prompt_id':empty['prompt_id'],'download_proof':empty,'late_download_binding':binding,'paid_requests':0,
                        'message':'原提示词已确认提交；只查找并下载原生成轮次的唯一图片，成功核验后继续原批次合成，不重新生成。'}
                return {'status':'WAITING_MANUAL','can_auto_repair':False,'action':'CONFIRM_EXTERNAL',
                    'task_id':task_id,'stage':'background','run_id':unknown['id'],'error_code':'LATE_DOWNLOAD_IDENTITY_CHANGED',
                    'paid_requests':0,'message':'原图片票据已保留，但当前任务、人物或原批次身份不一致；未领取或重发请求。'}
            if empty and empty.get('completed'):
                return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RECOVER_BOUND_BACKGROUND',
                    'task_id':task_id,'stage':'background','run_id':unknown['id'],'error_code':'UNKNOWN_EXTERNAL_REQUEST',
                    'prompt_id':empty['prompt_id'],'download_proof':empty,'paid_requests':0,
                    'message':f"BG{empty['ordinal']:02d} 原票据、下载回执与图片哈希已核验；一键登记现有图片并继续合成，不重复生成。"}
            if empty and empty.get('multiple_images_recovery'):
                return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RECOVER_BOUND_BACKGROUND',
                    'task_id':task_id,'stage':'background','run_id':unknown['id'],'error_code':'UNKNOWN_EXTERNAL_REQUEST',
                    'prompt_id':empty['prompt_id'],'download_proof':empty,'paid_requests':0,
                    'message':'原 BG12 提示词已有已确认回执但图片数量不唯一；一键只重查该原生成轮次、按顺序下载第一张，不重发提示词。'}
            return {"status": "WAITING_MANUAL", "can_auto_repair": False, "action": "CONFIRM_EXTERNAL",
                "task_id": task_id, "stage": unknown.get("stage"), "run_id": unknown["id"],
                "error_code": "UNKNOWN_EXTERNAL_REQUEST", "message": self._external_repair_message(unknown.get("stage"), "UNKNOWN_EXTERNAL_REQUEST")}
        # Unknown AI outcomes and downstream quality holds retain priority over
        # prompt-sync recovery, even when the prompt Run is more recent.
        # A separately approved current mother already in production owns its
        # background wait. Do not inspect/retry an older failed AI policy here.
        dependency_plan = self._background_dependency_plan(state, task)
        if dependency_plan:
            return dependency_plan
        # A verified Jianying person may legitimately continue background and
        # compose work while retaining a prior Factory cutout record for audit.
        # Only an un-replaced legacy context is a repair blocker.
        if self._legacy_cutout_requires_retirement(state, task):
            ai_plan = self._ai_cutout_repair_plan(state, task)
            if ai_plan:
                return ai_plan
        clock_plan = self._composition_time_repair_plan(state, task, ordered)
        if clock_plan:
            return clock_plan
        # A later prompt-sync wait belongs to the current production stage and
        # must outrank an older AI interruption; the cloud write stays unknown.
        sync = ordered[-1] if ordered else {}
        if (sync.get('stage') == 'prompt' and sync.get('provider') == 'LegacyPromptAdapter'
                and sync.get('status') == 'waiting_review' and sync.get('error_code') == 'TENCENT_SYNC_UNCONFIRMED'):
            try:
                self._assert_prompt_sync_no_unknown(state, task_id)
            except HTTPException:
                return {'repair_domain':'retired_cutout','status':'WAITING_MANUAL','can_auto_repair':False,
                        'action':'NONE','task_id':task_id,'stage':'quality','error_code':'UNKNOWN_EXTERNAL_RESULT',
                        'known_bug_id':'AI-UNKNOWN-REQUEST','known_bug_title':'外部请求结果未知',
                        'repair_strategy':'核对原请求和回执，不自动重发',
                        'message':'外部请求结果未确认；保留原记录，不自动续跑或重发。'}
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RECONCILE_PROMPT_SYNC',
                    'task_id':task_id,'stage':'prompt','run_id':sync['id'],'error_code':'TENCENT_SYNC_UNCONFIRMED',
                    'paid_requests':0,'message':'20条提示词已保存但腾讯同步未确认；一键核验本地来源并继续背景，不重发提示词或云表写入。'}
        approved_inputs = self._approved_first_review_inputs(state, task)
        if approved_inputs and task.get("context", {}).get("production", {}).get("waiting", {}).get("reason") == "COMPOSITION_PERSON_QUALITY_NOT_PASS":
            return {"status":"READY_TO_REPAIR", "can_auto_repair":True, "action":"RESTORE_APPROVED_FIRST_REVIEW",
                    "task_id":task_id, "stage":"review", "composition_asset_id":approved_inputs[3]["id"],
                    "message":"首片已由本人通过，但旧人物质检阻断检查点；核验原素材和原审核后继续剩余背景。"}
        # Only deterministic local composition failures can be safely resumed.
        # External background outcomes keep the existing unknown-request gate.
        sequence = task.get('context', {}).get('production', {}).get('background_sequence_failure', {})
        if sequence.get('stage') == 'compose' and task.get('status') == 'FAILED':
            checks = task.get('context', {}).get('production', {}).get('ai_composition_checks', [])
            if any(row.get('status') in {'STARTED','UNKNOWN'} for row in checks):
                return {'status':'WAITING_MANUAL','can_auto_repair':False,'action':'CONFIRM_EXTERNAL',
                        'task_id':task_id,'stage':'quality','error_code':'UNKNOWN_EXTERNAL_RESULT',
                        'message':'已有成片检查结果未知；先核实记录，不自动重发。'}
            plan = self._approved_background_continuation_plan(state, task) if self._is_sequence_local_compose_failure(state, task) else None
            if plan:
                return {**plan, 'failed_ordinal':sequence.get('ordinal'), 'failed_prompt_id':sequence.get('prompt_id'),
                        'message':f"BG{sequence.get('ordinal',0):02d} 本地合成未完成；一键校验现有结果并从缺失方案继续。"}
        latest = ordered[-1] if ordered else {}
        if (latest.get('stage') == 'background' and latest.get('provider') == 'BackgroundRPAAdapter'
                and latest.get('status') == 'failed' and latest.get('error_code') == 'LEGACY_STAGE_FAILED'):
            try:
                self._assert_prompt_sync_no_unknown(state, task_id)
                proven = bound_download_proof(self.settings, state, task, latest)
            except (HTTPException, OSError, ValueError, KeyError, TypeError):
                proven = None
            if proven and proven.get('history_hold'):
                from app.integrations.approved_history_retry import approval
                if approval(getattr(self.settings, 'storage_root', None), proven):
                    return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'REARM_APPROVED_HISTORY',
                            'task_id':task_id,'stage':'background','run_id':latest['id'],'download_proof':proven,
                            'message':'已获原票据重试许可；归档两次输入前失败回执并恢复同一请求。'}
                return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'DIAGNOSE_SYSTEM_HISTORY_HOLD',
                        'task_id':task_id,'stage':'background','run_id':latest['id'],'error_code':'RPA_HISTORY_UNCONFIRMED',
                        'download_proof':proven,'paid_requests':0,
                        'message':'原票据恢复在输入前因对话历史未确认而停止；一键核验原回执，仅诊断，不重发。'}
            if proven and (proven.get('system_presubmit') or proven.get('system_send_recovery') or proven.get('lookup_only') or proven.get('completed')):
                unsupported = self._system_presubmit_recovery_unsupported(state, task_id, proven)
                if unsupported:
                    return unsupported
                return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RECOVER_BOUND_BACKGROUND',
                        'task_id':task_id,'stage':'background','run_id':latest['id'],'error_code':latest['error_code'],
                        'prompt_id':proven['prompt_id'],'download_proof':proven,'paid_requests':0,
                        'message':('原提示词已确认接收；一键仅核对并下载对应唯一图片，不重复发送。' if proven.get('lookup_only') else '原背景图片已完成；一键核验原票据并继续登记合成，不重新生成。' if proven.get('completed') else
                                   'BG01 系统页连接在发送前失败；一键核验原票据和固定对话，复用原额度，不重复创建请求。')}
        if task.get("status")=="COMPLETED":
            return {"status":"BLOCKED","can_auto_repair":False,"action":"NONE","task_id":task_id,"message":"任务已完成且没有待重新验收的AI质量版本；保留原结果。"}
        if (waiting.get("reason") == "DEPENDENCY_NOT_READY" and waiting.get("stage") == "background"
                and waiting.get("prompt_id") in {p["id"] for p in state["prompts"]
                    if p["task_id"] == task_id and p["status"] == "READY"}
                and self._first_composition_release_allowed(task_id)):
            return {"status": "READY_TO_REPAIR", "can_auto_repair": True, "action": "RESTORE_BACKGROUND_DEPENDENCY",
                "task_id": task_id, "stage": "background", "prompt_id": waiting["prompt_id"],
                "error_code": "DEPENDENCY_NOT_READY", "message": "当前停在下一张背景的连接检查；一键核验无费用探针并继续缺失编号，保留已批准母资产与成片。"}
        def superseded(row):
            # An unrelated background success must never clear another prompt's
            # failure. Local mother stages are resolved by their later success.
            if recorded_background_skip(state, task, row):
                return row.get("stage") == "compose" or _resolved_adoption_run(state, row, self.settings.storage_root)
            if row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST":
                return False
            if row.get("stage") == "prompt" and row.get("error_code") == "TENCENT_SYNC_UNCONFIRMED":
                ready = [p for p in state.get("prompts", []) if p.get("task_id") == task_id
                    and p.get("status") == "READY" and p.get("processing_run_id") == row["id"]]
                identifiers = {p["id"] for p in ready}
                if ({p.get("ordinal") for p in ready} == set(range(1, 21)) and any(
                        asset.get("task_id") == task_id and asset.get("type") == "background"
                        and asset.get("registry_status") == "registered" and asset.get("status") not in {"failed", "rejected"}
                        and asset.get("legacy_reference", {}).get("prompt_id") in identifiers for asset in state.get("assets", []))):
                    # The original sync receipt stays unknown, but its already
                    # verified model result has demonstrably entered production.
                    return True
            def scope(run):
                path = run.get("stdout_log_path")
                return str(Path(path).parent.parent.parent.parent) if path else None
            return any(later.get("stage") == row.get("stage") and later.get("status") == "success"
                and ordered.index(later) > ordered.index(row)
                and (row.get("stage") in {"person", "cutout", "quality"}
                    or scope(row) is not None and scope(row) == scope(later)) for later in ordered)
        failed = [row for row in ordered if row.get("status") in {"failed", "cancelled", "waiting_review"} and not superseded(row)]
        continuation = self._approved_background_continuation_plan(state, task) if not failed else None
        if continuation:
            return continuation
        if not failed:
            production = task.get("context", {}).get("production", {})
            if task.get("status") != "COMPLETED" and any(stage in {"prompt", "background"} for stage in (
                    task.get("current_stage"), production.get("requested_stage"), production.get("waiting", {}).get("stage"))):
                plan = {"status": "READY_TO_REPAIR", "can_auto_repair": True, "action": "RECOVER_SAVED_BACKGROUND_STATE",
                    "task_id": task_id, "stage": task.get("current_stage"),
                    "message": "未找到活动进程或失败回执；一键核验当前任务已保存结果，不提交未知外部请求。"}
                try:
                    probe = probe_status(self.settings.storage_root)
                    config_path = self.settings.legacy_video_auto_root / 'config.yaml'
                    if (probe.get('error_code') == 'RPA_PROBE_EXTENSION_RETRY_EXHAUSTED'
                            and probe.get('execution_id')
                            and probe_matches_config(self.settings.storage_root, config_path)):
                        plan.update(
                            probe_recheck_of=probe['execution_id'],
                            message=probe['message'] + '；已在 Chrome 重置扩展后，可再次点击一键修复执行一次无付费检查。',
                        )
                except (OSError, ValueError, KeyError, TypeError):
                    pass
                return plan
            return {"status": "NONE", "can_auto_repair": False, "action": "NONE", "task_id": task_id,
                    "message": "没有未解决的失败 Run；已恢复的历史错误保留为记录。"}
        run = failed[-1]
        stage = run.get("stage")
        stored_code = run.get("error_code") or "UNKNOWN"
        stored_message = run.get("error_message") or ""
        download = bound_download_proof(self.settings, state, task, run)
        if download and download.get('history_hold'):
            from app.integrations.approved_history_retry import approval
            if approval(getattr(self.settings, 'storage_root', None), download):
                return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'REARM_APPROVED_HISTORY',
                        'task_id':task_id,'stage':'background','run_id':run['id'],'download_proof':download,
                        'message':'已获原票据重试许可；归档两次输入前失败回执并恢复同一请求。'}
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'DIAGNOSE_SYSTEM_HISTORY_HOLD',
                    'task_id':task_id,'stage':'background','run_id':run['id'],'error_code':'RPA_HISTORY_UNCONFIRMED',
                    'download_proof':download,'paid_requests':0,
                    'message':'原票据恢复在输入前因对话历史未确认而停止；一键核验原回执，仅诊断，不重发。'}
        if download:
            if download.get('late_bound_image_recovery'):
                binding=self._late_bound_background_binding(state,task,run,download)
                if not binding:
                    return {'status':'WAITING_MANUAL','can_auto_repair':False,'action':'CONFIRM_EXTERNAL',
                        'task_id':task_id,'stage':'background','run_id':run['id'],'error_code':'LATE_DOWNLOAD_IDENTITY_CHANGED',
                        'paid_requests':0,'message':'原票据完成结果已保留；当前人物或原批次证据变化，未重复提交。'}
                return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RECOVER_BOUND_BACKGROUND',
                    'task_id':task_id,'stage':'background','run_id':run['id'],'download_proof':download,
                    'late_download_binding':binding,'prompt_id':download['prompt_id'],'paid_requests':0,
                    'message':'原票据唯一图片已经核验；一键继续原批次原提示词，未重新生成。'}
            unsupported = self._system_presubmit_recovery_unsupported(state, task_id, download)
            if unsupported:
                return unsupported
            return {"status": "READY_TO_REPAIR", "can_auto_repair": True, "action": "RECOVER_BOUND_BACKGROUND",
                "task_id": task_id, "stage": "background", "run_id": run["id"], "error_code": stored_code,
                "prompt_id": download["prompt_id"], "download_proof": download, "paid_requests": 0,
                "message": (f"BG{download['ordinal']:02d} 原票据在首次发送前停止；一键核对原草稿及历史，等待发送控件后继续原请求，不新增费用预留。"
                    if download.get("send_ready") else f"BG{download['ordinal']:02d} 原提示词及唯一图片已核验；一键接续原票据下载、登记与合成，不重新生成该背景。")}
        proof = self._verified_authorization_receipt(task, run)
        if any(row.get("stage") == stage and row.get("status") == "success"
               and (row.get("finished_at") or row.get("created_at") or "") > (run.get("finished_at") or run.get("created_at") or "") for row in runs):
            proof = None
        unknown = any(row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST" for row in runs)
        if proof and not unknown:
            code = proof["result"]["error_code"]
            repaired = run.get("status") == "waiting_review" and run.get("error_code") == code
            return {"status": "WAITING_MANUAL" if repaired else "READY_TO_REPAIR", "can_auto_repair": True,
                "action": "RESTORE_EXTERNAL_WAIT", "task_id": task_id, "stage": run["stage"], "run_id": run["id"],
                "error_code": code, "original_error_code": run.get("error_code"), "paid_request": False,
                "repair_completed": repaired, "receipt_sha256": proof["sha256"],
                "message": ("等待状态已正确保存；" if repaired else "原回执为费用授权等待，被错误记录成进程失败；可一键恢复真实等待状态。")
                    + self._external_repair_message(run["stage"], code) + " 修复会核验原回执与当前任务许可；许可就绪后继续原阶段，未就绪时保持等待，不扩大许可或重发未知请求。"}
        evidence = self._stage_result_evidence(run)
        code = stored_code
        message = stored_message
        if stored_code in {"STAGE_RESULT_INVALID", "PROCESS_EVENT_PERSISTENCE_FAILED"}:
            evidence_code = evidence.get("error_code")
            evidence_message = evidence.get("error_message")
            if evidence_code:
                code = str(evidence_code)
                message = str(evidence_message or stored_message)
        evidence = {"pid": run.get("pid"), "termination_signal": run.get("termination_signal"),
                    "stdout_log_path": run.get("stdout_log_path"), "stderr_log_path": run.get("stderr_log_path")}
        lower = f"{code} {message}".lower()
        external_background = stage == "background" and (
            run.get("provider") == "BackgroundRPAAdapter"
            or code in {"UNKNOWN_EXTERNAL_REQUEST", "LEGACY_STAGE_FAILED", "BACKGROUND_IMAGE_IDENTITY_UNCONFIRMED"}
            or any(marker in lower for marker in EXTERNAL_UNKNOWN_MARKERS + EXTERNAL_IDENTITY_MARKERS + EXTERNAL_DOWNLOAD_MARKERS)
        )
        if external_background or code == "UNKNOWN_EXTERNAL_REQUEST" or stage == "prompt":
            recovery = task.get("context", {}).get("production", {}).get("external_recovery", {})
            pending_recovery = recovery.get("status") == "PENDING"
            message = self._external_repair_message(stage, code)
            if pending_recovery:
                message += " 已登记一键修复请求；队列空闲且授权就绪后自动续跑。"
            return {"status": "WAITING_MANUAL", "can_auto_repair": False, "action": "CONFIRM_EXTERNAL", "task_id": task_id,
                    "stage": stage, "run_id": run.get("id"), "error_code": code, "error_message": message,
                    **({"original_error_code": stored_code} if stored_code != code else {}),
                    "paid_request": stage in {"prompt", "background"}, "pending_recovery": pending_recovery,
                    "message": message, **evidence}
        if stage == "quality" or code == "QUALITY_GEOMETRY_FAIL":
            quality = [row for row in state.get("quality_assessments", []) if row.get("task_id") == task_id]
            latest_quality = sorted(quality, key=lambda row: (row.get("created_at") or "", row["id"]))[-1:]
            return {"status": "REVIEW_REQUIRED", "can_auto_repair": False, "action": "OPEN_REVIEW", "task_id": task_id,
                    "stage": "quality", "run_id": run.get("id"), "error_code": code, "error_message": message,
                    "issue_segments": (latest_quality[0].get("issue_segments", []) if latest_quality else []),
                    "message": "质量检测发现真实几何或时序问题；先在审核工作台处理异常区间，不自动重跑以免掩盖缺陷。", **evidence}
        retired_local = (stage == "cutout" or run.get("provider") in {
            "LegacyComfyUIAdapter", "LegacyComposeAdapter"})
        interrupt = code in {"LOCAL_EXECUTION_INTERRUPTED", "PROCESS_CANCELLED", "PROCESS_TIMEOUT"}
        if retired_local:
            return {"repair_domain": "retired_cutout", "status": "WAITING_MANUAL", "can_auto_repair": False,
                    "action": "NONE", "task_id": task_id, "stage": stage, "run_id": run.get("id"),
                    "error_code": "LEGACY_CUTOUT_RECORD_RETIRED", "error_message": message,
                    "message": "历史本地/Comfy 抠像或合成运行已退役；保留记录，不会重试或启动旧 worker。"}
        current_composition = stage == "compose" and run.get("provider") == "VideoFusionComposeAdapter"
        if (current_composition and code == "VIDEOFUSION_COMPOSE_FAILED"
                and message == "composition_videofusion_source_binding_mismatch" and not unknown):
            production = task.get("context", {}).get("production", {})
            person_id = production.get("current_person_asset_id")
            candidates = []
            for prompt in state.get("prompts", []):
                if prompt.get("task_id") != task_id or prompt.get("status") != "READY":
                    continue
                backgrounds = [asset for asset in state.get("assets", [])
                               if asset.get("task_id") == task_id and asset.get("type") == "background"
                               and asset.get("registry_status") == "registered"
                               and asset.get("status") not in {"failed", "rejected"}
                               and asset.get("legacy_reference", {}).get("prompt_id") == prompt.get("id")]
                compositions = [asset for asset in state.get("assets", [])
                                if asset.get("task_id") == task_id and asset.get("type") == "composition"
                                and asset.get("registry_status") == "registered"
                                and asset.get("status") not in {"failed", "rejected"}
                                and asset.get("legacy_reference", {}).get("prompt_id") == prompt.get("id")
                                and asset.get("legacy_reference", {}).get("person_asset_id") == person_id]
                if len(backgrounds) == 1 and not compositions:
                    candidates.append(prompt)
            queue_active = any(batch.get("status") in ACTIVE_BATCHES for batch in state.get("batches", []))
            if len(candidates) == 1:
                prompt = candidates[0]
                return {"status": "READY_TO_REPAIR" if not queue_active else "WAITING_QUEUE",
                        "can_auto_repair": not queue_active, "action": "RETRY_LOCAL_STAGE",
                        "task_id": task_id, "stage": "compose", "run_id": run.get("id"),
                        "error_code": code, "error_message": message, "prompt_id": prompt["id"],
                        "person_asset_id": person_id, "paid_request": False, "new_version": True,
                        "message": (f"BG{prompt.get('ordinal', 0):02d} 的背景文件已核验；修复自动人物交接契约后，仅重新执行本地合成，不重新生成背景。"
                                    if not queue_active else "本地合成修复已定位；等待当前生产队列到达安全边界后续跑。"), **evidence}
        if current_composition and interrupt:
            production = task.get("context", {}).get("production", {})
            prompt_id = production.get("requested_prompt_id") or production.get("active_prompt_id")
            person_id = production.get("current_person_asset_id")
            queue_active = any(batch.get("status") in ACTIVE_BATCHES for batch in state.get("batches", []))
            return {"status": "READY_TO_REPAIR" if not queue_active else "WAITING_QUEUE", "can_auto_repair": not queue_active,
                    "action": "RETRY_LOCAL_STAGE", "task_id": task_id, "stage": stage, "run_id": run.get("id"),
                    "error_code": code, "error_message": message, "prompt_id": prompt_id, "person_asset_id": person_id,
                    "paid_request": False, "new_version": True,
                    "message": ("本地阶段被中止；可创建新 Run 并保存新版本，复用已核验输入。"
                                 if not queue_active else "另一个生产队列正在运行；当前失败已定位，可在队列到达安全边界后修复。"), **evidence}
        return {"status": "NOT_REPAIRABLE", "can_auto_repair": False, "action": "NONE", "task_id": task_id,
                "stage": stage, "run_id": run.get("id"), "error_code": code, "error_message": message,
                "message": "该失败不是可自动重试的本地中断；请查看 Run 日志和任务详情后再决定人工处理。", **evidence}

    def _is_sequence_local_compose_failure(self, state, task):
        production = task.get('context', {}).get('production', {})
        sequence = production.get('background_sequence_failure', {})
        if (task.get('status') != 'FAILED' or sequence.get('stage') != 'compose'
                or type(sequence.get('ordinal')) is not int or not 2 <= sequence['ordinal'] <= 20
                or not sequence.get('prompt_id') or not sequence.get('error_code')
                or not self._has_current_jianying_person(state, task)):
            return False
        prompt = next((row for row in state.get('prompts', []) if row.get('task_id') == task['id']
                       and row.get('id') == sequence['prompt_id'] and row.get('ordinal') == sequence['ordinal']
                       and row.get('status') == 'READY'), None)
        batch = next((row for row in state.get('batches', []) if row.get('id') == production.get('batch_id')), None)
        item = next((row for row in (batch or {}).get('items', []) if row.get('task_id') == task['id']), None)
        errors = [row for row in state.get('errors', []) if row.get('task_id') == task['id']]
        latest = errors[-1] if errors else {}
        return bool(prompt and batch and batch.get('status') in {'COMPLETED_WITH_ERRORS','FAILED','COMPLETED'}
                    and item and item.get('status') == 'FAILED' and latest.get('provider') == 'FactoryProductionQueue'
                    and latest.get('code') == sequence['error_code'] and latest.get('created_at','') >= sequence.get('at','')
                    and not any(row.get('task_id') == task['id'] and row.get('error_code') == 'UNKNOWN_EXTERNAL_REQUEST' for row in state.get('runs', []))
                    and not any(row.get('status') in {'STARTED','UNKNOWN'} for row in production.get('ai_composition_checks', [])))

    def _consumed_adoption_source_recovery_plan(self, state, task):
        """Resume only the proven source-review guard failure after adoption."""
        if task.get('status') != 'FAILED' or task.get('current_stage') != 'background':
            return None
        errors = [e for e in state.get('errors', []) if e.get('task_id') == task.get('id')]
        error = errors[-1] if errors else {}
        if (error.get('stage') != 'background' or error.get('code') != 'SAVED_SOURCE_NOT_VERIFIED'
                or error.get('message') != 'UNKNOWN_EXTERNAL_REQUEST：不能以水印审核放行未确认外部请求'):
            return None
        try:
            from app.integrations.existing_background_adoption import reconciled_existing_background
            proof = reconciled_existing_background(state, task, storage_root=self.settings.storage_root)
            production = task.get('context', {}).get('production', {})
            adoption = production.get('existing_background_adoption') or {}
            binding = adoption.get('binding') or {}
            group = self._serial_active(state)
            batch = find(state, 'batches', binding.get('batch_id'))
            consumed = production.get('source_review_adoption_retries', [])
            if (not proof or production.get('requested_action') in {'pause', 'cancel'}
                    or any(row.get('status') == 'PAUSED' and task['id'] in row.get('task_ids', []) for row in state.get('batches', []))
                    or not group or group.get('id') != binding.get('queue_id')
                    or group.get('cursor') != binding.get('cursor')
                    or group['items'][group['cursor']].get('task_id') != task['id']
                    or group.get('last_error') or batch.get('status') != 'COMPLETED_WITH_ERRORS'
                    or batch.get('active_task_id') is not None or len(batch.get('items', [])) != 1
                    or batch['items'][0].get('task_id') != task['id'] or batch['items'][0].get('status') != 'FAILED'
                    or proof.get('image_asset_id') != adoption.get('resolution', {}).get('image_asset_id')
                    or any(row.get('error_id') == error.get('id') for row in consumed)
                    or _serial_unknown_run_blocks(state, task['id'], self.settings.storage_root)):
                return None
            busy = any(b.get('status') in {'QUEUED', 'RUNNING'} for b in state.get('batches', [])) or any(
                r.get('status') in {'queued', 'running', 'verifying'} for r in state.get('runs', []))
            return {'status':'WAITING_QUEUE' if busy else 'READY_TO_REPAIR', 'can_auto_repair':not busy,
                'action':'RESUME_ADOPTED_SOURCE_REVIEW', 'task_id':task['id'], 'stage':'background',
                'error_code':error['code'], 'error_id':error['id'], 'batch_id':batch['id'],
                'prompt_id':binding['prompt_id'], 'image_asset_id':proof['image_asset_id'],
                'adoption_key':proof['adoption_key'], 'paid_requests':0,
                'message':'原水印审核误拦截已采纳背景的历史请求；核验原审核与已登记图片，继续原批次合成。'}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, HTTPException):
            return None

    def _approved_background_continuation_plan(self, state, task):
        """Repair a missed handoff after BG01 approval using verified saved inputs."""
        task_id = task["id"]
        production = task.get("context", {}).get("production", {})
        if (task.get("execution_mode") != "integration" or production.get("first_composition", {}).get("human_review") != "APPROVED"
                or production.get("requested_stage") in {"cutout", "person", "quality", "saved_background_compose"}
                or task.get("context", {}).get("production_strategy") == "manual_compose"
                or task.get("context", {}).get("manual_compose", {}).get("auto_resume_required")):
            return None
        # Diagnosis uses the persisted checkpoint. continue_task rehashes its
        # source, current RGB/Alpha, background and approved composition before
        # it can queue work. Polling must not hash the same large mother every 5s.
        first = production["first_composition"]
        person = next((a for a in state["assets"] if a["id"] == production.get("current_person_asset_id")
            and a["task_id"] == task_id and a["type"] == "person" and a.get("registry_status") == "registered"
            and a.get("status") not in {"failed", "rejected"}), None)
        reviews = [r for r in state["reviews"] if r["task_id"] == task_id]
        if (not person or first.get("person_asset_id") != person["id"]
                or first.get("rgb_sha256") != person.get("sha256")
                or first.get("alpha_sha256") != person.get("legacy_reference", {}).get("alpha_sha256")
                or not self._person_review_approved(task_id, person)
                or not next((r for r in reversed(reviews) if r["asset_id"] == first.get("composition_asset_id") and r["status"] == "approved"), None)):
            return None
        prompts = {row.get("ordinal"): row for row in state["prompts"] if row["task_id"] == task_id and row.get("status") == "READY"}
        if set(prompts) != set(range(1, 21)):
            return None
        pending, missing_backgrounds = [], []
        for ordinal in range(2, 21):
            prompt = prompts[ordinal]
            def recorded(kind):
                return next((a for a in reversed(state["assets"]) if a["task_id"] == task_id and a["type"] == kind
                    and a.get("registry_status") == "registered" and a.get("status") not in {"failed", "rejected"}
                    and a.get("legacy_reference", {}).get("prompt_id") == prompt["id"]
                    and (kind == "background" or a.get("legacy_reference", {}).get("person_asset_id") == person["id"])), None)
            background = recorded("background")
            if background is None:
                missing_backgrounds.append(ordinal)
            composition = recorded("compose")
            if (background is None or composition is None
                    or composition.get("legacy_reference", {}).get("background_asset_id") != background["id"]):
                pending.append(ordinal)
        if not pending:
            return None
        busy = any(row.get("status") in {"QUEUED", "RUNNING"} for row in state.get("batches", [])) or any(
            row.get("status") in {"queued", "running"} for row in state.get("runs", []))
        authorization = self._external_authorization(task_id, "background") if missing_backgrounds else {"ready": True}
        ready = not busy and authorization.get("ready", False)
        return {"status": "READY_TO_REPAIR" if ready else "WAITING_QUEUE" if busy else "WAITING_MANUAL",
            "can_auto_repair": bool(ready), "action": "CONTINUE_APPROVED_BACKGROUNDS", "task_id": task_id,
            "stage": "background", "person_asset_id": person["id"], "pending_ordinals": pending,
            "missing_background_ordinals": missing_backgrounds, "paid_request": bool(missing_backgrounds),
            "error_code": None if authorization.get("ready") else authorization.get("error_code"),
            "message": ("BG01 已批准，可一键恢复剩余背景及合成；复用当前母资产和20条提示词，历史暂停批次保持原状。"
                if ready else "等待串行执行槽空闲；BG01 审核与已有结果保留。" if busy else authorization.get("error_message", "背景授权未就绪"))}

    def _request_external_recovery(self, task_id, stage, prompt_id=None):
        """Persist a user-requested external recovery without submitting work."""
        requested_at = now()

        def save(state):
            task = find(state, "tasks", task_id)
            production = task.setdefault("context", {}).setdefault("production", {})
            current = production.get("external_recovery", {})
            same = (current.get("status") == "PENDING" and current.get("stage") == stage
                    and current.get("prompt_id") == prompt_id)
            production["external_recovery"] = {
                **current,
                "status": "PENDING",
                "stage": stage,
                "prompt_id": prompt_id,
                "requested_at": current.get("requested_at") or requested_at,
                "last_requested_at": requested_at,
                "auto_resume": True,
                "reason": "USER_REQUESTED_EXTERNAL_RECOVERY",
            }
            waiting = production.setdefault("waiting", {})
            waiting.update(status="WAITING_MANUAL", reason="EXTERNAL_RECOVERY_PENDING", stage=stage,
                           prompt_id=prompt_id,
                           message="已登记一键修复请求；等待当前队列空闲及该任务的外部授权。授权就绪后自动续跑，不重新抠像或重复已确认请求。",
                           resume="无需再次点击；队列空闲且授权包含当前 task_id 后，系统只提交尚未发送的阶段。")
            task.update(status="WAITING_MANUAL", current_stage=stage, updated_at=requested_at)
            if not same:
                audit(state, "production.external_recovery_requested", task_id,
                      "用户请求外部阶段安全恢复；等待队列空闲和当前任务授权，未提交外部请求", task_id)

        self.repository.mutate(save)

    async def _resume_pending_external_recoveries(self):
        # Some recovery paths construct the service from a persisted runtime
        # snapshot rather than through __init__. Treat a missing guard as idle.
        if getattr(self, "external_recovery_resuming", False):
            return
        self.external_recovery_resuming = True
        try:
            await self._resume_pending_external_recoveries_once()
        finally:
            self.external_recovery_resuming = False

    async def _resume_pending_external_recoveries_once(self):
        """Release explicit external-recovery intents after the serial queue is idle."""
        state = await asyncio.to_thread(self.repository.state)
        await self._resume_background_dependency_intents(state)
        if any(batch.get("status") in ACTIVE_BATCHES and self._batch_lane(state, batch) == "production"
               for batch in state.get("batches", [])):
            return
        pending = []
        for task in state.get("tasks", []):
            if self._history_disabled(state, task_id=task["id"]):
                continue
            recovery = task.get("context", {}).get("production", {}).get("external_recovery", {})
            if recovery.get("status") != "PENDING" or not recovery.get("auto_resume"):
                continue
            if task.get("status") in {"CANCELLED", "REJECTED", "SKIPPED", "QUARANTINED"}:
                continue
            pending.append((task["id"], recovery.get("stage"), recovery.get("prompt_id")))
        for task_id, _stage, _prompt_id in pending:
            live_state = await asyncio.to_thread(self.repository.state)
            if any(batch.get("status") in ACTIVE_BATCHES and self._batch_lane(live_state, batch) == "production"
                   for batch in live_state.get("batches", [])):
                return
            task = find(await asyncio.to_thread(self.repository.state), "tasks", task_id)
            production = task.get("context", {}).get("production", {})
            stage = _stage or production.get("waiting", {}).get("stage") or task.get("current_stage")
            prompt_id = _prompt_id or production.get("waiting", {}).get("prompt_id")
            if stage not in {"prompt", "background"}:
                continue
            verified_result = False
            if stage == "prompt":
                ready = [row for row in (await asyncio.to_thread(self.repository.state)).get("prompts", [])
                         if row.get("task_id") == task_id and row.get("status") == "READY"]
                verified_result = {row.get("ordinal") for row in ready} == set(range(1, 21))
            elif stage == "background" and prompt_id:
                try:
                    verified_result = bool(self._asset(task_id, "background", prompt_id))
                except (HTTPException, OSError, ValueError, KeyError):
                    verified_result = False
            if not verified_result and not self._external_authorization(task_id, stage).get("ready"):
                continue
            result = await self.reconcile_failure(task_id, _from_pending=True)
            if result.get("accepted") and result.get("batch_id"):
                await self.launch(result["batch_id"])

    async def _resume_completed_system_backgrounds(self):
        state = await asyncio.to_thread(self.repository.state)
        for task in state.get('tasks', []):
            if self._history_disabled(state, task_id=task["id"]):
                continue
            intent = task.get('context', {}).get('production', {}).get('system_background_recovery', {})
            if intent.get('status') != 'PENDING': continue
            run = next((r for r in state.get('runs', []) if r.get('id')==intent.get('run_id') and r.get('task_id')==task['id']),None)
            if not run: continue
            try:
                proof = await asyncio.to_thread(bound_download_proof,self.settings,state,task,run)
                if (not proof or not proof.get('completed') or not proof.get('system_recovery_completed')
                        or any(proof.get(k)!=intent.get(k) for k in ('identity','execution_id','prompt_id'))):
                    continue
                bound={**proof,**{k:intent[k] for k in ('run_id','queue_id','cursor')}}
                outcome=await self.continue_task(task['id'],stage='background',prompt_id=intent['prompt_id'],
                                                 explicit=True,verified_bound_background=bound)
                if outcome.get('accepted') and outcome.get('batch_id'):
                    await self.launch(outcome['batch_id'])
            except (HTTPException,OSError,ValueError,KeyError,TypeError):
                continue  # Preserve evidence and the pending intent; never resend.

    async def _resume_completed_bound_downloads(self):
        state=await asyncio.to_thread(self.repository.state)
        policy={**DEFAULT_POLICY,**state.get('settings',{}).get('production_policy',{})}
        if not policy.get('auto_resume') or not policy.get('auto_advance'):
            return
        if any(r.get('status') in {'queued','running','verifying'} for r in state.get('runs',[])):return
        for task in state.get('tasks',[]):
            if self._history_disabled(state, task_id=task["id"]):
                continue
            intent=task.get('context',{}).get('production',{}).get('bound_download_recovery',{})
            if intent.get('status')!='PENDING' or intent.get('person_asset_id')!=task.get('context',{}).get('production',{}).get('current_person_asset_id'):continue
            adoption=task.get('context',{}).get('production',{}).get('existing_background_adoption',{})
            if (adoption.get('decision')=='ADOPT_EXISTING_IMAGE' and adoption.get('confirmation_id')
                    and adoption.get('status') in {'PENDING_CAPTURE','CAPTURE_READY','CONSUMED'}
                    and adoption.get('basis',{}).get('run_id')==intent.get('run_id')):
                continue  # Preserve the old PENDING record; its failed lookup cannot compete with the explicit new choice.
            run=next((r for r in state.get('runs',[]) if r.get('id')==intent.get('run_id') and r.get('task_id')==task['id']),None)
            if not run:continue
            try:
                proof=await asyncio.to_thread(bound_download_proof,self.settings,state,task,run)
                if not proof or not proof.get('completed') or any(proof.get(k)!=intent.get(k) for k in ('identity','execution_id','prompt_id')):continue
                if proof.get('late_bound_image_recovery'):
                    outcome=await self._resume_late_bound_background(task['id'],run['id'],proof)
                    if outcome.get('accepted') and outcome.get('batch_id'):
                        await self.launch(outcome['batch_id'])
                    continue
                outcome=await self.continue_task(task['id'],stage='background',prompt_id=intent['prompt_id'],explicit=True)
                if outcome.get('accepted') and outcome.get('batch_id'):
                    await asyncio.to_thread(self._consume_bound_download_intent,task['id'],proof,outcome['batch_id'])
                    await self.launch(outcome['batch_id'])
            except (HTTPException,OSError,ValueError,KeyError,TypeError):continue

    def _consume_bound_download_intent(self,task_id,proof,batch_id):
        def consume(state):
            intent=find(state,'tasks',task_id).get('context',{}).get('production',{}).get('bound_download_recovery',{})
            if intent.get('status')=='PENDING' and all(intent.get(k)==proof.get(k) for k in ('identity','execution_id','prompt_id')):
                intent.update(status='CONSUMED',batch_id=batch_id,consumed_at=now(),image_sha256=proof.get('image_sha256'))
        self.repository.mutate(consume)

    async def _resume_known_empty_history(self):
        state=await asyncio.to_thread(self.repository.state)
        if any(r.get('status') in {'queued','running','verifying'} for r in state.get('runs',[])) or any(b.get('status') in {'QUEUED','RUNNING'} for b in state.get('batches',[])):return
        group=self._serial_active(state)
        if not group:return
        task_id=group['items'][group['cursor']]['task_id'];task=find(state,'tasks',task_id)
        setting=task.get('context',{}).get('production',{}).get('empty_history_auto_repair',{})
        if not setting.get('enabled') or setting.get('person_asset_id')!=task.get('context',{}).get('production',{}).get('current_person_asset_id'):return
        last=setting.get('last_attempt_at')
        if last:
            from datetime import datetime,timezone
            if (datetime.now(timezone.utc)-datetime.fromisoformat(last)).total_seconds()<120:return
        plan=await asyncio.to_thread(self.repair_plan,task_id)
        if plan.get('action')!='REARM_EMPTY_HISTORY':return
        outcome=await self.repair(task_id)
        if outcome.get('accepted') and outcome.get('batch_id'):await self.launch(outcome['batch_id'])

    async def _watch_pending_external_recoveries(self):
        """Notice a newly-ready authorization without requiring a second UI click."""
        while not self.closing:
            try:
                await asyncio.sleep(15)
                await self._resume_pending_external_recoveries()
                await self._resume_completed_system_backgrounds()
                await self._resume_completed_bound_downloads()
                await self._resume_ready_existing_background_adoptions()
                await self._resume_known_empty_history()
            except asyncio.CancelledError:
                raise
            except Exception:
                continue

    async def _resume_ready_existing_background_adoptions(self):
        state=await asyncio.to_thread(self.repository.state)
        await self._observe_explicit_bg10_retry(state)
        await self._observe_explicit_bg10_image_recovery(state)
        if any(r.get('status') in {'queued','running','verifying'} for r in state.get('runs',[])):
            return
        for task in state.get('tasks',[]):
            if self._history_disabled(state, task_id=task["id"]):
                continue
            record=task.get('context',{}).get('production',{}).get('existing_background_adoption') or {}
            if record.get('status')!='PENDING_CAPTURE' or record.get('verification_error'):continue
            request=Path(record.get('export_request_path') or '')
            if not request.is_absolute() or not (request.parent/'rpa_response.json').is_file():continue
            try:
                outcome=await self._resume_existing_background_adoption(task['id'])
                if outcome.get('accepted') and outcome.get('batch_id'):
                    await self.launch(outcome['batch_id'])
            except json.JSONDecodeError:
                continue  # The consumer may still be writing its new response.
            except (HTTPException,ValueError,KeyError,TypeError) as exc:
                code=exc.detail if isinstance(exc,HTTPException) and isinstance(exc.detail,str) else 'EXISTING_BACKGROUND_VALIDATION_FAILED'
                if not str(code).startswith('EXISTING_BACKGROUND_'):
                    continue
                def hold(current):
                    selected=find(current,'tasks',task['id'])['context']['production'].get('existing_background_adoption') or {}
                    if (selected.get('status')=='PENDING_CAPTURE' and selected.get('confirmation_id')==record.get('confirmation_id')
                            and not selected.get('verification_error')):
                        selected['verification_error']=str(code)
                        audit(current,'production.existing_background_verification_failed',record['confirmation_id'],
                              '独立图片核验未通过；保留原回执，不重复采集或生成',task['id'])
                await asyncio.to_thread(self.repository.mutate,hold)
            except OSError:
                continue

    async def repair(self, task_id, *, repair_provider=None, expected_check_key=None, expected_probe_recheck=None, expected_skip_run_id=None):
        """One button: match history, execute the bounded fix, persist its outcome."""
        # Retired local/cloud matting repair may still be named by preserved
        # history, but it must never create a new foreground-processing path.
        # The caller has to use the canonical embedded Jianying queue instead.
        if repair_provider is not None:
            raise HTTPException(409, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED")
        self._history_guard(task_ids=[task_id])
        snapshot = await asyncio.to_thread(self.repository.state)
        task = find(snapshot, "tasks", task_id)
        if self._legacy_cutout_requires_retirement(snapshot, task):
            await asyncio.to_thread(
                self._retire_legacy_cutout_execution,
                task_id,
                "LEGACY_CUTOUT_REPAIR_RETIRED",
            )
            return {
                "accepted": False,
                "status": "WAITING_MANUAL",
                "can_auto_repair": False,
                "action": "NONE",
                "task_id": task_id,
                "stage": "cutout",
                "error_code": "LEGACY_CUTOUT_RECORD_RETIRED",
                "message": "历史本地/云端/Comfy/RVM 抠像记录已退役；未启动旧修复。请通过剪映精细抠像队列创建新的真实回执。",
            }
        plan = await asyncio.to_thread(self.repair_plan, task_id, skip_interrupted_background=True) if expected_skip_run_id else await asyncio.to_thread(self.repair_plan, task_id)
        if expected_skip_run_id and (plan.get('action')!='SKIP_INTERRUPTED_BACKGROUND' or plan.get('run_id')!=expected_skip_run_id):
            raise HTTPException(409,'BACKGROUND_SKIP_STATE_CHANGED：中断编号已变化，请刷新任务状态')
        if (plan.get('probe_recheck_of') or expected_probe_recheck is not None) and (
                not expected_probe_recheck or plan.get('probe_recheck_of') != expected_probe_recheck):
            raise HTTPException(409, 'RPA_PROBE_RECHECK_PLAN_CHANGED')
        if expected_check_key is not None:
            raise HTTPException(409, "LEGACY_CUTOUT_RECORD_RETIRED")
        dispatch_plan = plan
        outcome = (await self._skip_interrupted_background(task_id, dispatch_plan) if expected_skip_run_id
                   else await self._apply_repair_plan(task_id, dispatch_plan, repair_provider=repair_provider, expected_probe_recheck=expected_probe_recheck))
        result = {**dispatch_plan, **outcome}
        if result.get("accepted") and result.get("batch_id"):
            result.update(status="QUEUED", error_code=None)
        # This action seals its accepted receipt before publishing its sidecar.
        # Do not reopen the whole database after the consumer can start.
        if (result.get('action') in {'RESUME_EXPLICIT_BG10_GUARD','RECOVER_EXPLICIT_BG10_IMAGE'}
                and result.get('accepted') and isinstance(result.get('repair_receipt'),dict)):
            return result
        # Running work is observed only; clicking twice must not add a second job.
        if plan.get("status") in {"RUNNING", "BLOCKED", "NONE"}:
            return result
        receipt = {key: result.get(key) for key in ("known_bug_id", "known_bug_title", "repair_strategy",
            "action", "run_id", "stage", "status", "error_code", "accepted", "batch_id", "message",
            "repair_source_run_id", "ai_provider", "source_asset_id", "source_sha256")}
        if repair_provider is not None:
            receipt.update({key: result.get(key) for key in (
                "repair_provider", "parent_ai_provider", "repair_provider_explicit", "paid_request")})
        receipt["accepted"] = bool(receipt.get("accepted"))
        fingerprint = hashlib.sha256(json.dumps(receipt, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        def save(state):
            production = find(state, "tasks", task_id)["context"].setdefault("production", {})
            previous = production.get("one_click_repair", {})
            if previous.get("fingerprint") == fingerprint:
                return previous
            record = {**receipt, "fingerprint": fingerprint, "checked_at": now()}
            production["one_click_repair"] = record
            history = production.setdefault("repair_history", [])
            history.append(record)
            del history[:-20]
            audit(state, "production.one_click_repair", task_id, json.dumps(record, ensure_ascii=False), task_id)
            return record
        result["repair_receipt"] = await asyncio.to_thread(self.repository.mutate, save)
        return result

    def _composition_time_repair_plan(self, state, task, ordered):
        """Expose a retired Comfy clock record without creating a repair job."""
        latest = ordered[-1] if ordered else {}
        saved = task.get('context', {}).get('production', {}).get('composition_time_repair', {})
        legacy_run = (
            latest.get('provider') == 'FactoryCompositionTimeRepair'
            or latest.get('stage') == 'compose'
            and latest.get('error_message') == 'composition_time_alignment_failed'
            and latest.get('error_code') == 'COMFY_ASSET_RUNTIMEERROR'
        )
        if not saved and not legacy_run:
            return None
        return {
            'repair_domain': 'retired_composition',
            'status': 'WAITING_MANUAL',
            'can_auto_repair': False,
            'action': 'NONE',
            'task_id': task['id'],
            'stage': 'compose',
            'run_id': latest.get('id') or saved.get('child_run_id') or saved.get('parent_run_id'),
            'error_code': 'LEGACY_COMFY_COMPOSITION_RETIRED',
            'message': '旧 Comfy 时钟修复记录已保留，但执行器已永久退役；不会启动 worker 或创建新输出。',
        }

    @staticmethod
    def _studio_repair_policy(plan):
        action = plan.get("action")
        if action in {"REPAIR_AI_CUTOUT", "REPAIR_AI_COMPOSITION_PIXELS", "RESUME_AI_PERSON_HANDOFF"}:
            return {
                **plan,
                "repair_domain": "retired_cutout",
                "status": "WAITING_MANUAL",
                "action": "NONE",
                "can_auto_repair": False,
                "accepted": False,
                "paid_requests": 0,
                "error_code": "LEGACY_CUTOUT_RECORD_RETIRED",
                "message": "旧本地/云端/Comfy/RVM 抠像修复已永久停用；未启动任何旧执行器。请通过剪映精细抠像队列生成新的真实回执。",
            }
        if action == "RECOVER_COMPOSITION_CLOCK":
            return {
                **plan,
                "repair_domain": "retired_composition",
                "status": "WAITING_MANUAL",
                "action": "NONE",
                "can_auto_repair": False,
                "accepted": False,
                "paid_requests": 0,
                "error_code": "LEGACY_COMFY_COMPOSITION_RETIRED",
                "message": "旧 Comfy 时钟修复已永久停用；保留历史回执，不启动旧 worker。",
            }
        return plan

    async def _apply_repair_plan(self, task_id, plan, *, repair_provider=None, expected_probe_recheck=None):
        governed_plan = self._studio_repair_policy(plan)
        if governed_plan is not plan:
            return governed_plan
        if plan.get("action") == "OPEN_CUTOUT_WORKBENCH":
            return plan
        if plan.get("action") == "RETRY_LOCAL_SEQUENCE_COMPOSE":
            if not plan.get("can_auto_repair"):
                return plan
            res = await self.continue_task(task_id, stage="background", explicit=True)
            return {
                "accepted": bool(res.get("accepted")),
                "status": "QUEUED" if res.get("accepted") else "WAITING_QUEUE",
                "task_id": task_id,
                "batch_id": res.get("batch_id"),
                "paid_requests": 0,
                "message": res.get("message", "已排队从缺失序号继续本地合成。"),
            }
        if repair_provider is not None:
            raise HTTPException(409, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED")
        if plan.get("action") == "RESUME_SKIPPED_BACKGROUND":
            return await self._skip_interrupted_background(task_id, plan)
        if plan.get('action') == 'ADOPT_EXISTING_BACKGROUND':
            return await self._queue_existing_background_capture(task_id,plan)
        if plan.get('action') == 'RETRY_EXISTING_BACKGROUND_LOCAL_VALIDATION':
            return await self._retry_existing_background_local_validation(task_id,plan)
        if plan.get('action') == 'RECOVER_EXPLICIT_BG10_IMAGE':
            return await self._queue_explicit_bg10_image_recovery(task_id,plan)
        if plan.get('action') == 'RESUME_EXPLICIT_BG10_GUARD':
            return await self._resume_explicit_bg10_guard(task_id,plan)
        if plan.get('action') == 'RESUME_EXPLICIT_BG10_PREFLIGHT':
            return await self._resume_explicit_bg10_preflight(task_id,plan)
        if plan.get('action') == 'RETRY_EXPLICIT_BG10_ONCE':
            return await self._dispatch_explicit_bg10_retry(task_id, plan)
        if plan.get('action') == 'RESUME_ADOPTED_SOURCE_REVIEW':
            if not plan.get('can_auto_repair'):
                return plan
            async with self.start_lock:
                state = await asyncio.to_thread(self.repository.state)
                task = find(state, 'tasks', task_id)
                expected = self._consumed_adoption_source_recovery_plan(state, task)
                keys = ('error_id', 'batch_id', 'prompt_id', 'image_asset_id', 'adoption_key')
                if not expected or not expected.get('can_auto_repair') or any(expected.get(k) != plan.get(k) for k in keys):
                    raise HTTPException(409, 'ADOPTED_SOURCE_RECOVERY_CHANGED')
                if await asyncio.to_thread(unresolved_business_tickets, self.settings.storage_root):
                    raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST：存在其他未确认外部票据')
                def requeue(current):
                    selected = find(current, 'tasks', task_id)
                    fresh = self._consumed_adoption_source_recovery_plan(current, selected)
                    if (not fresh or not fresh.get('can_auto_repair') or any(fresh.get(k) != plan.get(k) for k in keys)
                            or unresolved_business_tickets(self.settings.storage_root)):
                        raise HTTPException(409, 'ADOPTED_SOURCE_RECOVERY_CHANGED')
                    production = selected['context']['production']
                    production.setdefault('source_review_adoption_retries', []).append({
                        'error_id':plan['error_id'], 'batch_id':plan['batch_id'], 'prompt_id':plan['prompt_id'],
                        'image_asset_id':plan['image_asset_id'], 'adoption_key':plan['adoption_key'], 'requested_at':now()})
                    production.update(requested_stage='background', requested_prompt_id=plan['prompt_id'], retry=False, automatic=True)
                    production.pop('waiting', None)
                    batch = find(current, 'batches', plan['batch_id'])
                    batch.update(status='QUEUED', active_task_id=None, updated_at=now())
                    batch['items'][0].update(status='QUEUED', stage='background')
                    selected.update(status='QUEUED', current_stage='background', updated_at=now())
                    audit(current, 'production.adopted_source_review_recovery', plan['error_id'],
                          '原水印审核与独立采纳背景重新核验；复用原批次和已登记图片', task_id)
                await asyncio.to_thread(self.repository.mutate, requeue)
            return {'accepted':True, 'status':'QUEUED', 'task_id':task_id, 'batch_id':plan['batch_id'],
                    'prompt_id':plan['prompt_id'], 'paid_requests':0, 'message':'已排队复用原背景并继续原批次。'}
        if plan.get('action') == 'OPEN_PERSON_SERIAL_QUEUE' or plan.get('known_bug_id') == 'AI-UNKNOWN-REQUEST':
            return {**plan, 'accepted':False, 'reconciled':False, 'paid_requests':0}
        if plan.get("action") == "RESTORE_APPROVED_FIRST_REVIEW":
            restored = await asyncio.to_thread(self._restore_approved_first_review, task_id)
            if not restored:
                raise HTTPException(409, "APPROVED_FIRST_REVIEW_EVIDENCE_CHANGED：当前素材或审核不一致，未继续")
            return {**plan, **await self.continue_task(task_id, stage="background", explicit=True)}
        if plan.get('action') == 'RESUME_PERSON_SERIAL_QUEUE':
            queue_id, cursor, error_code = plan.get('queue_id'), plan.get('cursor'), plan.get('error_code')
            if not queue_id or error_code not in EXTERNAL_AUTHORIZATION_ERRORS:
                raise HTTPException(409, 'PERSON_SERIAL_REPAIR_PLAN_CHANGED')
            if not all(self._external_authorization(task_id, stage).get('ready') for stage in ('prompt', 'background')):
                raise HTTPException(409, 'PERSON_SERIAL_AUTHORIZATION_CHANGED')
            if unresolved_business_tickets(self.settings.storage_root):
                raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST：存在未确认外部票据，不自动重发')
            def save_serial_intent(current):
                live = self._serial_active(current)
                if (not live or live.get('id') != queue_id or live.get('cursor') != cursor
                        or live['items'][cursor].get('task_id') != task_id
                        or (live.get('last_error') or {}).get('code') != error_code):
                    raise HTTPException(409, 'PERSON_SERIAL_REPAIR_PLAN_CHANGED')
                if _serial_unknown_run_blocks(current, task_id, self.settings.storage_root):
                    raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST：存在未确认外部请求，不自动重发')
                if any(b.get('status') in {'QUEUED','RUNNING'} for b in current.get('batches', [])) or any(
                        r.get('status') in {'queued','running','verifying'} for r in current.get('runs', [])):
                    raise HTTPException(409, 'PERSON_SERIAL_OTHER_TASK_ACTIVE')
                preflight = self._serial_preflight_authorization_wait(current, live)
                if plan.get('preflight_binding'):
                    item = live['items'][cursor]
                    expected = {**(preflight or {}), 'person_asset_id':item['person_asset_id'],
                        'source_asset_id':item['source_asset_id'], 'rgb_sha256':item['rgb_sha256'],
                        'alpha_sha256':item['alpha_sha256'], 'source_sha256':item['source_sha256']}
                    if not preflight or expected != plan['preflight_binding']:
                        raise HTTPException(409, 'PERSON_SERIAL_PREFLIGHT_IDENTITY_CHANGED')
                if preflight:
                    # Migrate the old preflight-only refusal atomically with this
                    # explicit click, never while merely reading the repair plan.
                    saved_wait = find(current, 'tasks', task_id).get('context', {}).get('production', {}).get('external_authorization_wait', {})
                    self._save_external_authorization_wait(current, task_id, preflight['stage'], error_code,
                        (live.get('last_error') or {}).get('message') or '外部生产许可等待处理',
                        preflight.get('prompt_id'), saved_wait.get('authorization_sha256'))
                live['authorization_retry_intent'] = {'queue_id':queue_id, 'cursor':cursor,
                    'error_code':error_code, 'requested_at':now()}
                audit(current, 'production.person_serial_authorization_retry', queue_id,
                      '用户点击一键修复，重新核验许可并唤醒原队列；不重建任务或重发未知请求', task_id)
            await asyncio.to_thread(self.repository.mutate, save_serial_intent)
            self._schedule_person_serial_resume(queue_id)
            return {'accepted':True, 'status':'QUEUED', 'queue_id':queue_id, 'paid_requests':0,
                    'message':'已登记原队列的安全续跑；后台将重新核验文件、许可和依赖后继续。'}
        if plan.get('action') == 'RECONCILE_PROMPT_SYNC':
            return await self._reconcile_unconfirmed_prompt_sync(task_id, plan['run_id'])
        if plan.get('action') == 'RESTORE_RPA_PROBE_ONLY':
            return await self._restore_rpa_probe_only(task_id, expected_probe_recheck=expected_probe_recheck)
        if plan.get('action')=='REARM_EMPTY_HISTORY':
            from app.integrations import empty_history_repair as empty_repair
            async with self.start_lock:
                state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id);run=find(state,'runs',plan['run_id'])
                if (task.get('status') in {'CANCELLED','REJECTED','SKIPPED','QUARANTINED','COMPLETED','PAUSED'}
                    or any(r.get('status') in {'queued','running','verifying'} for r in state['runs'])
                    or any(b.get('status') in {'QUEUED','RUNNING'} for b in state['batches'])):
                    return {'accepted':False,'status':'WAITING_QUEUE','paid_requests':0,'message':'已有执行或任务已停止，保留恢复证据。'}
                proof=plan['download_proof'];journal=await asyncio.to_thread(empty_repair.read,self.settings.storage_root,run['id'])
                if not journal:
                    actual=await asyncio.to_thread(bound_download_proof,self.settings,state,task,run)
                    if actual!=proof or not actual.get('empty_history_rearm'):raise HTTPException(409,'EMPTY_HISTORY_EVIDENCE_CHANGED')
                group=self._serial_active(state)
                if not group or group['items'][group['cursor']].get('task_id')!=task_id:raise HTTPException(409,'PERSON_SERIAL_WAITING_TURN')
                item=group['items'][group['cursor']]
                await asyncio.to_thread(self._manual_person_review_evidence,state,task_id,item['person_asset_id'],require_approved=True)
                if not self._external_authorization(task_id,'background').get('ready'):raise HTTPException(409,'EXTERNAL_AUTHORIZATION_REQUIRED')
                journal=await asyncio.to_thread(empty_repair.rearm,self.settings.storage_root,task_id,run['id'],proof)
                def classify(current):
                    live=find(current,'tasks',task_id);row=find(current,'runs',run['id']);production=live['context'].setdefault('production',{})
                    if (live.get('status') in {'CANCELLED','REJECTED','SKIPPED','QUARANTINED','COMPLETED','PAUSED'}
                        or self._serial_active(current)!=group or production.get('current_person_asset_id')!=item['person_asset_id']
                        or any(r.get('status') in {'queued','running','verifying'} for r in current['runs'])
                        or any(b.get('status') in {'QUEUED','RUNNING'} for b in current['batches'])):raise HTTPException(409,'EMPTY_HISTORY_STATE_CHANGED')
                    records=production.setdefault('empty_history_repairs',[])
                    if not any(x.get('run_id')==run['id'] for x in records):
                        if row.get('error_code')!='UNKNOWN_EXTERNAL_REQUEST':raise HTTPException(409,'EMPTY_HISTORY_RUN_CHANGED')
                        records.append({'run_id':run['id'],'original_status':row['status'],'original_error_code':row['error_code'],
                            'original_error_message':row.get('error_message'),'source_response_sha256':journal['source_response_sha256'],
                            'identity':journal['identity'],'execution_id':journal['execution_id'],'original_waiting':production.get('waiting'),'repaired_at':now()})
                        row.update(status='failed',error_code='BACKGROUND_HISTORY_NOT_READY')
                        if production.get('waiting',{}).get('stage')=='background' and production.get('waiting',{}).get('reason') in {'UNKNOWN_EXTERNAL_REQUEST','EXTERNAL_RESULT_REQUIRES_CONFIRMATION'}:
                            production.pop('waiting',None)
                        row.setdefault('logs',[]).append('一键核实为历史加载阶段、输入前失败；原UNKNOWN分类与回执已归档，未发生外部提交。')
                        audit(current,'production.empty_history_reclassified',run['id'],'证据确认输入前失败，修正UNKNOWN误分类；保留原回执、请求身份和费用预留',task_id)
                    production['empty_history_auto_repair']={'enabled':True,'person_asset_id':item['person_asset_id'],'last_attempt_at':now()}
                    live.update(status='FAILED',current_stage='background',updated_at=now())
                await asyncio.to_thread(self.repository.mutate,classify)
            outcome=await self.continue_task(task_id,stage='background',prompt_id=proof['prompt_id'],explicit=True)
            if outcome.get('accepted') and outcome.get('batch_id'):
                await asyncio.to_thread(empty_repair.consumed,self.settings.storage_root,run['id'])
            return {**outcome,'paid_requests':0,'message':outcome.get('message','原输入前失败票据已恢复，未重复创建费用预留。')}
        if plan.get('action') == 'REARM_APPROVED_HISTORY':
            from app.integrations import approved_history_retry as approved_retry
            async with self.start_lock:
                state = await asyncio.to_thread(self.repository.state)
                task = find(state, 'tasks', task_id)
                run = find(state, 'runs', plan['run_id'])
                proof = plan['download_proof']
                if task.get('status') not in {'FAILED','WAITING_MANUAL'}:
                    raise HTTPException(409, 'APPROVED_RETRY_TASK_CHANGED')
                if (any(r.get('status') in {'queued','running','verifying'} for r in state['runs'])
                    or any(b.get('status') in {'QUEUED','RUNNING'} or b.get('status')=='PAUSED' and task_id in b.get('task_ids',[]) for b in state['batches'])):
                    raise HTTPException(409, 'APPROVED_RETRY_QUEUE_BUSY')
                self._assert_prompt_sync_no_unknown(state, task_id)
                await asyncio.to_thread(self._serial_guard, state, [task_id])
                if _serial_unknown_run_blocks(state,task_id,self.settings.storage_root) or not self._external_authorization(task_id,'background').get('ready'):
                    raise HTTPException(409, 'APPROVED_RETRY_AUTHORIZATION_OR_STATE_CHANGED')
                if unresolved_business_tickets(self.settings.storage_root,allowed_history_hold=proof):
                    raise HTTPException(409,'UNKNOWN_EXTERNAL_REQUEST：存在其他未确认业务票据')
                group=self._serial_active(state)
                if not group or group['items'][group['cursor']].get('task_id')!=task_id:
                    raise HTTPException(409,'APPROVED_RETRY_QUEUE_CHANGED')
                item=group['items'][group['cursor']]
                await asyncio.to_thread(self._manual_person_review_evidence,state,task_id,item['person_asset_id'],require_approved=True)
                fresh=await asyncio.to_thread(self.repository.state)
                self._assert_prompt_sync_no_unknown(fresh,task_id)
                if (_serial_unknown_run_blocks(fresh,task_id,self.settings.storage_root) or not self._external_authorization(task_id,'background').get('ready')
                    or self._serial_active(fresh)!=group or find(fresh,'tasks',task_id)!=task
                    or any(r.get('status') in {'queued','running','verifying'} for r in fresh['runs'])
                    or any(b.get('status') in {'QUEUED','RUNNING'} or b.get('status')=='PAUSED' and task_id in b.get('task_ids',[]) for b in fresh['batches'])
                    or unresolved_business_tickets(self.settings.storage_root,allowed_history_hold=proof)):
                    raise HTTPException(409,'APPROVED_RETRY_STATE_CHANGED_DURING_VERIFICATION')
                if proof.get('status')!='PREPARED':
                    actual=await asyncio.to_thread(bound_download_proof,self.settings,fresh,task,run)
                    if actual!=proof:raise HTTPException(409,'APPROVED_RETRY_RECEIPT_CHANGED')
                    await asyncio.to_thread(approved_retry.prepare,self.settings.storage_root,task_id,run['id'],proof)
                await asyncio.to_thread(approved_retry.resume,self.settings.storage_root,proof['execution_id'])
                rebound=await asyncio.to_thread(bound_download_proof,self.settings,fresh,task,run)
                if not rebound or not rebound.get('system_presubmit'):
                    raise HTTPException(409,'APPROVED_RETRY_REARM_INCOMPLETE')
            return await self._recover_bound_background(task_id,{'run_id':run['id'],'download_proof':rebound})
        if plan.get('action') == 'DIAGNOSE_SYSTEM_HISTORY_HOLD':
            state=await asyncio.to_thread(self.repository.state)
            task=find(state,'tasks',task_id); run=find(state,'runs',plan['run_id'])
            proof=await asyncio.to_thread(bound_download_proof,self.settings,state,task,run)
            if not proof or not proof.get('history_hold') or proof != plan.get('download_proof'):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'RPA_HISTORY_EVIDENCE_CHANGED',
                        'message':'原票据证据发生变化；保留阻断，不重新发送。','paid_requests':0}
            return {'accepted':False,'status':'WAITING_MANUAL','error_code':'RPA_HISTORY_UNCONFIRMED',
                    'message':'已核验本次恢复停在输入前；固定对话历史是否完整及先前是否存在同样提示词未确认，原票据和额度保留，不重发。','paid_requests':0}
        if plan.get("action") == "RESTORE_BACKGROUND_DEPENDENCY":
            probe_options = {"expected_probe_recheck": expected_probe_recheck} if expected_probe_recheck else {}
            if plan.get('dependency_binding'):
                if not plan.get('can_auto_repair'):return plan
                binding=plan['dependency_binding']
                await asyncio.to_thread(self._remember_background_dependency,task_id,expected=binding)
                repairing=getattr(self,'_background_dependency_repairing',None)
                if repairing is None:self._background_dependency_repairing=repairing=set()
                repairing.add(task_id)
                try:
                    if not self._external_authorization(task_id,'background').get('ready'):
                        return {'accepted':False,'status':'WAITING_MANUAL','error_code':'EXTERNAL_TASK_NOT_AUTHORIZED',
                                'automatic_resume_pending':True,'paid_requests':0}
                    dependency=await self._repair_rpa_dependency(task_id, **probe_options)
                    if dependency:
                        def retain_prompt(current):
                            production=find(current,'tasks',task_id)['context']['production']
                            saved=production.get('background_dependency_recovery',{});waiting=production.get('waiting',{})
                            if (saved.get('status')=='PENDING' and saved.get('binding')==binding
                                    and waiting.get('reason')=='DEPENDENCY_NOT_READY' and waiting.get('stage')=='background'):
                                waiting.setdefault('prompt_id',binding['prompt_id'])
                        await asyncio.to_thread(self.repository.mutate,retain_prompt)
                        return {**dependency,'automatic_resume_pending':True}
                    return await self._resume_background_dependency(task_id,binding)
                finally:repairing.discard(task_id)
            if not self._external_authorization(task_id, "background").get("ready"):
                return {**plan, "accepted": False, "status": "WAITING_MANUAL", "message": "当前任务费用许可未就绪；未请求背景"}
            dependency = await self._repair_rpa_dependency(task_id, **probe_options)
            if dependency:
                return dependency
            return await self.continue_task(task_id, stage="background", prompt_id=plan["prompt_id"], explicit=True)
        if plan.get("action") == "RECOVER_BOUND_BACKGROUND":
            return await self._recover_bound_background(task_id, plan)
        if plan.get("action") == "CONFIRM_EXTERNAL":
            # Only a proven pre-submission authorization wait can start a consumer.
            if plan.get("error_code") in EXTERNAL_AUTHORIZATION_ERRORS and self._external_authorization(task_id, plan["stage"]).get("ready"):
                dependency = await self._repair_rpa_dependency(task_id)
                if dependency:
                    return dependency
            return await self.reconcile_failure(task_id)
        if plan.get("action") == "RECOVER_SAVED_BACKGROUND_STATE":
            outcome = await self.recover_current_background(task_id)
            if (outcome.get("registered_prompts") == 20 and outcome.get("reason") == "BACKGROUND_GENERATION_NOT_AUTHORIZED"
                    and self._external_authorization(task_id, "background").get("ready")):
                dependency = await self._repair_rpa_dependency(
                    task_id,
                    **({"expected_probe_recheck": expected_probe_recheck} if expected_probe_recheck else {}),
                )
                if dependency:
                    return {**outcome, **dependency}
                return {**outcome, **await self.continue_task(task_id, stage="background", explicit=True)}
            return outcome
        if plan.get("action") == "CONTINUE_APPROVED_BACKGROUNDS":
            if not plan.get("can_auto_repair"):
                return plan
            if plan.get("missing_background_ordinals"):
                dependency = await self._repair_rpa_dependency(task_id)
                if dependency:
                    return dependency
            outcome = await self.continue_task(task_id, stage="background", explicit=True)
            return {**plan, **outcome}
        if plan.get("action") == "RESTORE_EXTERNAL_WAIT":
            outcome = await asyncio.to_thread(self._restore_authorization_wait, task_id, plan["run_id"], plan["receipt_sha256"])
            authorization = await asyncio.to_thread(self._external_authorization, task_id, plan["stage"])
            if authorization.get("ready"):
                dependency = await self._repair_rpa_dependency(task_id)
                if dependency:
                    return {**outcome, **dependency}
                return {**outcome, **await self.reconcile_failure(task_id)}
            return {**outcome, "error_code": authorization.get("error_code"),
                "requires_authorization": True,
                "message": "已匹配历史故障并核验原回执；" + authorization.get("error_message", "等待当前任务费用许可")}
        if not plan.get("can_auto_repair"):
            return plan
        result = await self.start([task_id], retry=True, stage=plan["stage"],
                                  prompt_id=plan.get("prompt_id"), person_asset_id=plan.get("person_asset_id"))
        return {**plan, "accepted": True, "batch_id": result.get("batch_id"), "message": "已提交本地失败阶段修复；旧 Run 和媒体保留，新版本完成后再进入质量检查。"}

    def _system_presubmit_recovery_unsupported(self, state, task_id, proof):
        # The consumer's DB validation currently accepts human-adopted persons
        # only. Never register a permit for an identity it cannot validate.
        if not (proof.get('system_presubmit') or proof.get('system_send_recovery')) or proof.get('completed'):
            return None
        group = self._serial_active(state)
        if group:
            item = group['items'][group['cursor']]
            if item.get('task_id') == task_id and item.get('manual_review_id'):
                return None
        return {'status':'WAITING_MANUAL', 'can_auto_repair':False,
                'action':'NONE', 'task_id':task_id, 'stage':'background',
                'error_code':'SYSTEM_PRESUBMIT_PERSON_EVIDENCE_UNSUPPORTED', 'paid_requests':0,
                'message':'原票据已保留；当前影刀恢复仅支持本人采纳的人像，当前人像证据尚不支持恢复，未发送请求。'}

    def _explicit_bg10_basis(self, state, task_id, *, verify_media=False):
        """Derive this single approved retry from the unchanged real old ticket."""
        from app.integrations import explicit_background_retry as contract
        from app.integrations.existing_background_adoption import _matching_reservation, _canonical_digest
        if task_id != contract.TASK:
            raise HTTPException(409, 'EXPLICIT_BACKGROUND_RETRY_SCOPE_CHANGED')
        task=find(state,'tasks',task_id); run=find(state,'runs',contract.ORIGINAL_RUN)
        proof=bound_download_proof(self.settings,state,task,run)
        if (not proof or proof.get('late_bound_image_recovery') is not True or proof.get('lookup_only') is not True
                or proof.get('completed') is not False or proof.get('execution_id')!=contract.ORIGINAL_EXEC
                or proof.get('identity')!=contract.ORIGINAL_IDENTITY or proof.get('prompt_id')!=contract.PROMPT
                or proof.get('ordinal')!=10 or proof.get('prompt_turn_key')!='5f6d6fda-732c-4bc2-8283-7270e308a217'):
            raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_ORIGINAL_CHANGED')
        binding=self._late_bound_background_binding(state,task,run,proof,verify_media=verify_media)
        if not binding or not binding.get('manual_review_id'):
            raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_PERSON_CHANGED')
        group=self._serial_active(state);first=task['context']['production'].get('first_composition',{})
        if not group or first.get('review_id')!='review-20261104002120410209-83f962f8' or first.get('human_review')!='APPROVED':
            raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_FIRST_REVIEW_CHANGED')
        watermark=[w for w in task['context'].get('source_watermark_reviews',[]) if w.get('status')=='approved'
                   and w.get('asset_id')==binding['source_asset_id'] and w.get('confirmed_full_video_watermark_free') is True]
        if len(watermark)!=1:
            raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_WATERMARK_CHANGED')
        state_review=next((r for r in state['reviews'] if r.get('id')==watermark[0].get('review_id')
            and r.get('task_id')==task_id and r.get('asset_id')==binding['source_asset_id']
            and r.get('status')=='approved' and r.get('issues')==['WATERMARK_UNVERIFIED']),None)
        if not state_review:raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_WATERMARK_CHANGED')
        path,request=desktop.read_request(Path(proof['request_path']))
        if request.get('chatgpt_url')!=contract.CHAT or hashlib.sha256(' '.join(request.get('instruction','').split()).encode()).hexdigest()!=contract.INSTRUCTION_SHA:
            raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_INSTRUCTION_CHANGED')
        directory=path.parent;queue=Path(self.settings.storage_root).resolve()/'rpa/rpa_queue'
        files={'request':path,'ack':directory/'rpa_submit_receipt.json','checkpoint':directory/'rpa_presubmit_checkpoint.json',
            'ui':directory/'rpa_ui_state.json','ticket':queue/(contract.ORIGINAL_EXEC+'.json'),'claim':queue/(contract.ORIGINAL_EXEC+'.claim.json'),
            'diagnostic':directory/'rpa_dom_diagnostic_1793802066435834000.json',
            'response':directory/'rpa_response.json',
            'archived_response':directory/'rpa_response_download_recovery_483c64d578746dc1.json',
            'initial_diagnostic':directory/'rpa_dom_diagnostic_1793792515841696000.json',
            'download_claim':queue/(contract.ORIGINAL_EXEC+'.download-recovery.claim.json'),
            'version_claim':queue/(contract.ORIGINAL_EXEC+'.download-recovery-907b78c51b2f.claim.json')}
        if any(not x.is_file() or x.is_symlink() for x in files.values()):raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_EVIDENCE_MISSING')
        _,_,_,entry=_matching_reservation(self.settings.storage_root,proof)
        values={'task_id':task_id,'prompt_id':contract.PROMPT,'original_run_id':contract.ORIGINAL_RUN,
            'original_execution_id':contract.ORIGINAL_EXEC,'original_identity':contract.ORIGINAL_IDENTITY,
            'original_prompt_turn_key':'5f6d6fda-732c-4bc2-8283-7270e308a217','instruction_sha256':contract.INSTRUCTION_SHA,'conversation_url':contract.CHAT,
            'first_review_id':first['review_id'],'watermark_review_id':watermark[0]['review_id'],
            'watermark_fingerprint':watermark[0]['fingerprint'],
            'original_reservation_authorization_id':proof['reservation_authorization_id'],
            'original_reservation_key':proof['reservation_key'],'original_reservation_entry_sha256':_canonical_digest(entry),
            'original_request_path':str(path),'original_files':{k:str(v) for k,v in files.items()},
            **{('original_'+k+'_sha256'):file_hash(v) for k,v in files.items()}}
        values.update({k:binding[k] for k in ('batch_id','queue_id','cursor','source_asset_id','source_sha256',
            'person_asset_id','rgb_sha256','alpha_sha256','manifest_sha256','manual_review_id')})
        values['once_key']=contract.once_key(values)
        return values

    async def confirm_explicit_bg10_retry(self,task_id,confirmed,user_message):
        """Persist the exact user choice, without reservation, queue or provider work."""
        self._history_guard(task_ids=[task_id])
        from app.integrations.explicit_background_retry import POLICY
        if confirmed is not True or user_message!='允许 BG10 重新提交一次':
            raise HTTPException(422,'EXPLICIT_BACKGROUND_RETRY_CONFIRMATION_REQUIRED')
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state)
            basis=await asyncio.to_thread(self._explicit_bg10_basis,state,task_id,verify_media=True)
            def save(current):
                fresh=self._explicit_bg10_basis(current,task_id,verify_media=False)
                if fresh!=basis:raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_BASIS_CHANGED')
                task=find(current,'tasks',task_id);production=task['context']['production']
                old=production.get('explicit_background_retry')
                if old:
                    if old.get('status')=='CONSENTED' and old.get('basis')==basis:return old
                    raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_ALREADY_CONSUMED')
                record={'status':'CONSENTED','policy':POLICY,'authority':'EXPLICIT_USER_CHOICE',
                    'scope':'BG10_SAME_PROMPT_NEW_REQUEST_DUPLICATE_RISK_ACCEPTED',
                    'user_message':user_message,'consent_id':new_id('bg10-retry-consent'),
                    'once_key':basis['once_key'],'basis':basis,'created_at':now()}
                production['explicit_background_retry']=record
                audit(current,'production.bg10_explicit_retry_consented',record['consent_id'],
                    '用户明确允许当前 BG10 同提示词新提交一次，可能重复生成及计费；旧未知请求保留',task_id)
                return record
            record=await asyncio.to_thread(self.repository.mutate,save)
        return {'status':record['status'],'task_id':task_id,'consent_id':record['consent_id'],'once_key':record['once_key'],
                'message':'已记录一次明确许可；尚未预留或提交任何请求。'}

    def _image_recovery_global_gate(self,state,task,proof,*,authorized=False):
        """Permit only the proven old BG10 ticket and this single submitted attempt."""
        binding=task['context']['production']['explicit_background_retry']['binding']
        old=bound_download_proof(self.settings,state,task,find(state,'runs',binding['original_run_id']))
        if (not old or old.get('execution_id')!=binding.get('original_execution_id')
                or old.get('identity')!=binding.get('original_identity') or old.get('completed') is not False):
            raise HTTPException(409,'IMAGE_RECOVERY_ORIGINAL_REQUEST_CHANGED')
        extra={'allowed_authorized_image_recovery':proof} if authorized else {'allowed_sent_image_maintenance':proof}
        blocked=unresolved_business_tickets(self.settings.storage_root,allowed_system_presubmit=old,
            require_recovery_permit=False,**extra)
        if blocked:raise HTTPException(409,'IMAGE_RECOVERY_OTHER_TICKET:'+blocked)
        return True

    def _explicit_bg10_image_recovery_plan(self,state,task):
        record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {}
        if record.get('status')!='UNKNOWN' or record.get('image_recovery'):return None
        try:
            from app.integrations.explicit_background_retry import sent_image_recovery_proof
            proof=sent_image_recovery_proof(state,task,storage_root=self.settings.storage_root)
            if not proof:return None
            self._image_recovery_global_gate(state,task,proof)
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RECOVER_EXPLICIT_BG10_IMAGE',
                'task_id':task['id'],'stage':'background','run_id':proof['run_id'],'prompt_id':proof['prompt_id'],
                'image_recovery_key':proof['key'],'paid_requests':0,
                'message':'已提交的唯一请求可只读核查既有回复和图片，不重新发送。'}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError,IndexError):return None

    async def _queue_explicit_bg10_image_recovery(self,task_id,plan):
        """Publish one independent read-only lookup, never another submission."""
        from app.integrations import explicit_background_retry as contract
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            proof=await asyncio.to_thread(contract.sent_image_recovery_proof,state,task,storage_root=self.settings.storage_root)
            if (not proof or proof.get('key')!=plan.get('image_recovery_key') or proof.get('run_id')!=plan.get('run_id')
                    or proof.get('task_id')!=task_id):raise HTTPException(409,'IMAGE_RECOVERY_PLAN_CHANGED')
            await asyncio.to_thread(self._image_recovery_global_gate,state,task,proof)
            if not await asyncio.to_thread(self._existing_background_consumer_ready):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'RPA_CONSUMER_NOT_RUNNING','paid_requests':0,
                        'message':'原消费者未就绪；保留原失败回执，不重复请求。'}
            binding=proof['binding'];directory=Path(binding['new_request_path']).parent
            original=Path(proof['original_response_path']);archive=Path(proof['failed_response_path'])
            fixed=directory/'image_recovery_permit.json'
            claim=Path(self.settings.storage_root).resolve()/'rpa/approved_background_retry_claims'/(binding['once_key']+'.image-recovery.claim.json')
            def authorize(current):
                selected=find(current,'tasks',task_id)
                fresh=contract.sent_image_recovery_proof(current,selected,storage_root=self.settings.storage_root)
                if fresh!=proof:raise HTTPException(409,'IMAGE_RECOVERY_EVIDENCE_CHANGED')
                self._image_recovery_global_gate(current,selected,fresh)
                run=find(current,'runs',binding['new_run_id']);record=selected['context']['production']['explicit_background_retry']
                record['image_recovery']={**proof,'status':'AUTHORIZED','old_run_snapshot':copy.deepcopy(run),'authorized_at':now()}
                audit(current,'production.bg10_image_recovery_authorized',binding['new_run_id'],
                      '保留已发送请求及全部回执，只读核查现有回复',task_id)
            await asyncio.to_thread(self.repository.mutate,authorize)
            def sync(path):
                fd=os.open(path,os.O_RDONLY)
                try:os.fsync(fd)
                finally:os.close(fd)
            temporary=directory/('.image-recovery-'+uuid.uuid4().hex+'.tmp')
            try:
                if (directory.is_symlink() or original.is_symlink() or archive.exists() or archive.is_symlink()
                        or fixed.exists() or fixed.is_symlink() or claim.exists() or claim.is_symlink()
                        or not original.is_file() or file_hash(original)!=proof['failed_response_sha256']):
                    raise HTTPException(409,'IMAGE_RECOVERY_EVIDENCE_CHANGED')
                os.link(original,archive);sync(directory)
                if file_hash(archive)!=proof['failed_response_sha256'] or file_hash(original)!=proof['failed_response_sha256']:
                    raise HTTPException(409,'IMAGE_RECOVERY_ARCHIVE_CHANGED')
                os.unlink(original);sync(directory)
                permit={'schema':'factory.approved-background-retry-image-recovery.v1',
                        'action':'resume_approved_background_retry_image_recovery',**proof,
                        'max_submissions':0,'paid_requests':0,'new_external_submissions':0,
                        'download_only':True,'no_new_reservation':True}
                raw=json.dumps(permit,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
                fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'wb') as handle:handle.write(raw);handle.flush();os.fsync(handle.fileno())
                permit_sha=hashlib.sha256(raw).hexdigest()
                def queue_same_run(current):
                    selected=find(current,'tasks',task_id);production=selected['context']['production']
                    record=production['explicit_background_retry'];saved=record.get('image_recovery') or {}
                    run=find(current,'runs',binding['new_run_id'])
                    if (record.get('status')!='UNKNOWN' or record.get('binding')!=binding or saved.get('status')!='AUTHORIZED'
                            or saved.get('old_run_snapshot')!=run or any(saved.get(k)!=v for k,v in proof.items())
                            or archive.is_symlink() or not archive.is_file() or file_hash(archive)!=proof['failed_response_sha256']
                            or original.exists() or original.is_symlink() or fixed.exists() or fixed.is_symlink()
                            or claim.exists() or claim.is_symlink() or not temporary.is_file() or file_hash(temporary)!=permit_sha):
                        raise HTTPException(409,'IMAGE_RECOVERY_STATE_CHANGED')
                    verified=contract.authorized_image_recovery_proof(current,selected,storage_root=self.settings.storage_root)
                    if not verified or any(verified.get(k)!=v for k,v in proof.items()):
                        raise HTTPException(409,'IMAGE_RECOVERY_AUTHORIZED_PROOF_CHANGED')
                    self._image_recovery_global_gate(current,selected,verified,authorized=True)
                    saved.update(status='PENDING',permit_path=str(fixed),permit_sha256=permit_sha,queued_at=now())
                    record.update(status='PENDING_IMAGE_RECOVERY')
                    run.update(status='queued',error_code=None,error_message=None,finished_at=None)
                    audit(current,'production.bg10_image_recovery_queued',binding['new_run_id'],
                          '只读核查已发送请求，保留原 Run 与费用预留',task_id)
                    outcome={'accepted':True,'status':'PENDING_IMAGE_RECOVERY','task_id':task_id,'run_id':binding['new_run_id'],
                             'execution_id':binding['new_execution_id'],'image_recovery_key':proof['key'],'paid_requests':0,
                             'message':'已启动对已提交请求的只读结果核查，不重新发送。'}
                    result={**plan,**outcome}
                    receipt={key:result.get(key) for key in ('known_bug_id','known_bug_title','repair_strategy','action','run_id',
                        'stage','status','error_code','accepted','batch_id','message','repair_source_run_id','ai_provider',
                        'source_asset_id','source_sha256')};receipt['accepted']=True
                    fingerprint=hashlib.sha256(json.dumps(receipt,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                    saved_receipt={**receipt,'fingerprint':fingerprint,'checked_at':now()}
                    production['one_click_repair']=saved_receipt;history=production.setdefault('repair_history',[])
                    history.append(saved_receipt);del history[:-20]
                    audit(current,'production.one_click_repair',task_id,json.dumps(saved_receipt,ensure_ascii=False),task_id)
                    return saved_receipt
                receipt=await asyncio.to_thread(self.repository.mutate,queue_same_run)
                os.link(temporary,fixed);sync(directory);temporary.unlink(missing_ok=True);sync(directory)
            except Exception:
                temporary.unlink(missing_ok=True)
                def hold(current):
                    selected=find(current,'tasks',task_id);production=selected['context']['production']
                    record=production.get('explicit_background_retry') or {};saved=record.get('image_recovery') or {}
                    if record.get('binding')!=binding or saved.get('key')!=proof['key']:return False
                    if saved.get('status') in {'AUTHORIZED','PENDING'}:
                        saved.update(status='UNKNOWN',error_code='IMAGE_RECOVERY_UNCONFIRMED',failed_at=now());record['status']='UNKNOWN'
                        run=find(current,'runs',binding['new_run_id']);run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',
                            error_message='只读结果核查的发布状态未确认；保留所有回执，不自动重复',finished_at=now())
                        previous=production.get('one_click_repair') or {}
                        if previous.get('action')=='RECOVER_EXPLICIT_BG10_IMAGE' and previous.get('run_id')==binding['new_run_id']:
                            receipt={k:v for k,v in previous.items() if k not in {'fingerprint','checked_at'}}
                            receipt.update(status='WAITING_MANUAL',accepted=False,error_code='IMAGE_RECOVERY_UNCONFIRMED',
                                message='只读结果核查发布状态未确认；保留回执，不自动重复。')
                            receipt['fingerprint']=hashlib.sha256(json.dumps(receipt,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                            receipt['checked_at']=now();production['one_click_repair']=receipt
                            history=production.setdefault('repair_history',[]);history.append(receipt);del history[:-20]
                        audit(current,'production.bg10_image_recovery_unknown',binding['new_run_id'],'只读核查发布状态未确认，不重试',task_id)
                    return True
                await asyncio.to_thread(self.repository.mutate,hold)
                raise
        return {'accepted':True,'status':'PENDING_IMAGE_RECOVERY','task_id':task_id,'run_id':binding['new_run_id'],
                'execution_id':binding['new_execution_id'],'image_recovery_key':proof['key'],'paid_requests':0,
                'message':'已启动对已提交请求的只读结果核查，不重新发送。','repair_receipt':receipt}

    def _guard_resume_global_gate(self,state,task,proof,*,authorized=False):
        """Fresh inventory check with exactly the two separately proven tickets."""
        binding=task['context']['production']['explicit_background_retry']['binding']
        old=bound_download_proof(self.settings,state,task,find(state,'runs',binding['original_run_id']))
        if (not old or old.get('execution_id')!=binding.get('original_execution_id')
                or old.get('identity')!=binding.get('original_identity') or old.get('completed') is not False):
            raise HTTPException(409,'GUARD_RESUME_ORIGINAL_REQUEST_CHANGED')
        checked={**proof,'response_sha256':proof['failed_response_sha256'],'claim_sha256':proof['prior_claim_sha256']}
        extra={'allowed_authorized_preflight':checked} if authorized else {'allowed_zero_submit_maintenance':checked}
        blocked=unresolved_business_tickets(self.settings.storage_root,allowed_system_presubmit=old,
            require_recovery_permit=False,**extra)
        if blocked:raise HTTPException(409,'GUARD_RESUME_OTHER_TICKET:'+blocked)
        return True

    def _explicit_bg10_guard_plan(self,state,task):
        record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {}
        if record.get('status')!='UNKNOWN' or record.get('guard_resume'):return None
        try:
            from app.integrations.explicit_background_retry import guard_failure_evidence
            proof=guard_failure_evidence(state,task,self.settings.storage_root)
            self._guard_resume_global_gate(state,task,proof)
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RESUME_EXPLICIT_BG10_GUARD',
                'task_id':task['id'],'stage':'background','run_id':proof['run_id'],'prompt_id':proof['prompt_id'],
                'guard_key':proof['key'],'paid_requests':0,
                'message':'已确认上次全局核查被本地数据库锁阻断、未发送；复用原执行和费用预留继续。'}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError,IndexError):return None

    async def _resume_explicit_bg10_guard(self,task_id,plan):
        """Bounded continuation of the same authorized execution; no new fee or Run."""
        if self.repository.execution_disabled(task_id):
            return {"accepted": False, "code": "HISTORY_RETIRED"}
        from app.integrations import explicit_background_retry as contract
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            proof=await asyncio.to_thread(contract.guard_failure_evidence,state,task,self.settings.storage_root)
            if (not proof or proof.get('key')!=plan.get('guard_key') or proof.get('run_id')!=plan.get('run_id')
                    or proof.get('task_id')!=task_id):raise HTTPException(409,'GUARD_RESUME_PLAN_CHANGED')
            await asyncio.to_thread(self._guard_resume_global_gate,state,task,proof)
            if not await asyncio.to_thread(self._existing_background_consumer_ready):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'RPA_CONSUMER_NOT_RUNNING',
                        'message':'原消费者未就绪；保留原失败回执，不重复请求。'}
            binding=proof['binding'];directory=Path(binding['new_request_path']).parent
            prior_preflight=copy.deepcopy(task['context']['production']['explicit_background_retry']['preflight_resume'])
            original=Path(proof['original_response_path']);archive=Path(proof['failed_response_path'])
            fixed=directory/'guard_resume_permit.json'
            guard_claim=Path(self.settings.storage_root).resolve()/'rpa/approved_background_retry_claims'/(binding['once_key']+'.guard-resume.claim.json')
            def authorize(current):
                selected=find(current,'tasks',task_id)
                fresh=contract.guard_failure_evidence(current,selected,self.settings.storage_root)
                if fresh!=proof:raise HTTPException(409,'GUARD_RESUME_EVIDENCE_CHANGED')
                self._guard_resume_global_gate(current,selected,fresh)
                run=find(current,'runs',binding['new_run_id']);record=selected['context']['production']['explicit_background_retry']
                if record.get('preflight_resume')!=prior_preflight:raise HTTPException(409,'GUARD_RESUME_EVIDENCE_CHANGED')
                record['guard_resume']={**proof,'status':'AUTHORIZED','old_run_snapshot':copy.deepcopy(run),
                    'prior_preflight_resume':copy.deepcopy(prior_preflight),'authorized_at':now()}
                audit(current,'production.bg10_guard_resume_authorized',binding['new_run_id'],
                      '保留第二次零发送失败与完整运行快照，恢复同一执行',task_id)
            await asyncio.to_thread(self.repository.mutate,authorize)
            def sync(path):
                fd=os.open(path,os.O_RDONLY)
                try:os.fsync(fd)
                finally:os.close(fd)
            temporary=directory/('.guard-resume-'+uuid.uuid4().hex+'.tmp')
            try:
                if (directory.is_symlink() or original.is_symlink() or archive.exists() or archive.is_symlink()
                        or fixed.exists() or fixed.is_symlink() or guard_claim.exists() or guard_claim.is_symlink()
                        or not original.is_file() or file_hash(original)!=proof['failed_response_sha256']):
                    raise HTTPException(409,'GUARD_RESUME_EVIDENCE_CHANGED')
                os.link(original,archive);sync(directory)
                if file_hash(archive)!=proof['failed_response_sha256'] or file_hash(original)!=proof['failed_response_sha256']:
                    raise HTTPException(409,'GUARD_RESUME_ARCHIVE_CHANGED')
                os.unlink(original);sync(directory)
                permit={'schema':'factory.approved-background-retry-guard-resume.v1',
                        'action':'resume_approved_background_retry_guard',**proof,
                        'prior_preflight_resume':prior_preflight,'max_submissions':1,'no_new_reservation':True}
                raw=json.dumps(permit,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
                fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'wb') as handle:handle.write(raw);handle.flush();os.fsync(handle.fileno())
                permit_sha=hashlib.sha256(raw).hexdigest()
                def queue_same_run(current):
                    selected=find(current,'tasks',task_id);production=selected['context']['production']
                    record=production['explicit_background_retry'];saved=record.get('guard_resume') or {}
                    run=find(current,'runs',binding['new_run_id'])
                    if (record.get('status')!='UNKNOWN' or record.get('binding')!=binding or saved.get('status')!='AUTHORIZED'
                            or saved.get('old_run_snapshot')!=run or record.get('preflight_resume')!=prior_preflight
                            or saved.get('prior_preflight_resume')!=prior_preflight or any(saved.get(k)!=v for k,v in proof.items())
                            or archive.is_symlink() or not archive.is_file() or file_hash(archive)!=proof['failed_response_sha256']
                            or original.exists() or original.is_symlink() or fixed.exists() or fixed.is_symlink()
                            or guard_claim.exists() or guard_claim.is_symlink() or not temporary.is_file() or file_hash(temporary)!=permit_sha):
                        raise HTTPException(409,'GUARD_RESUME_STATE_CHANGED')
                    verified=contract.authorized_guard_resume_proof(current,selected,storage_root=self.settings.storage_root)
                    if not verified or any(verified.get(k)!=v for k,v in proof.items()):
                        raise HTTPException(409,'GUARD_RESUME_AUTHORIZED_PROOF_CHANGED')
                    self._guard_resume_global_gate(current,selected,verified,authorized=True)
                    saved.update(status='PENDING',permit_path=str(fixed),permit_sha256=permit_sha,queued_at=now())
                    record.update(status='PENDING_SUBMISSION')
                    run.update(status='queued',error_code=None,error_message=None,finished_at=None)
                    audit(current,'production.bg10_guard_resume_queued',binding['new_run_id'],
                          '复用原 Run、三份旧 claim 和原费用预留；等待唯一新 guard claim',task_id)
                    outcome={'accepted':True,'status':'PENDING_SUBMISSION','task_id':task_id,'run_id':binding['new_run_id'],
                             'execution_id':binding['new_execution_id'],'guard_key':proof['key'],'paid_requests':0,
                             'message':'已登记同一执行的零发送核查恢复；原票据和费用预留保留。'}
                    result={**plan,**outcome}
                    receipt={key:result.get(key) for key in ('known_bug_id','known_bug_title','repair_strategy','action','run_id',
                        'stage','status','error_code','accepted','batch_id','message','repair_source_run_id','ai_provider',
                        'source_asset_id','source_sha256')}
                    receipt['accepted']=True
                    fingerprint=hashlib.sha256(json.dumps(receipt,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                    saved_receipt={**receipt,'fingerprint':fingerprint,'checked_at':now()}
                    production['one_click_repair']=saved_receipt
                    history=production.setdefault('repair_history',[]);history.append(saved_receipt);del history[:-20]
                    audit(current,'production.one_click_repair',task_id,json.dumps(saved_receipt,ensure_ascii=False),task_id)
                    return saved_receipt
                receipt=await asyncio.to_thread(self.repository.mutate,queue_same_run)
                os.link(temporary,fixed);sync(directory)
                temporary.unlink(missing_ok=True);sync(directory)
            except Exception:
                temporary.unlink(missing_ok=True)
                def hold(current):
                    selected=find(current,'tasks',task_id);record=selected['context']['production'].get('explicit_background_retry') or {}
                    resume=record.get('guard_resume') or {}
                    if record.get('binding')!=binding or resume.get('key')!=proof['key']:return False
                    if resume.get('status') in {'AUTHORIZED','PENDING'}:
                        resume.update(status='UNKNOWN',error_code='GUARD_RESUME_UNCONFIRMED',failed_at=now());record['status']='UNKNOWN'
                        run=find(current,'runs',binding['new_run_id']);run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',
                            error_message='同执行核查恢复发布状态未确认；保留档案，不自动重试',finished_at=now())
                        audit(current,'production.bg10_guard_resume_unknown',binding['new_run_id'],'恢复发布状态未确认，不重试',task_id)
                        production=selected['context']['production'];previous=production.get('one_click_repair') or {}
                        if previous.get('action')=='RESUME_EXPLICIT_BG10_GUARD' and previous.get('run_id')==binding['new_run_id']:
                            receipt={k:v for k,v in previous.items() if k not in {'fingerprint','checked_at'}}
                            receipt.update(status='WAITING_MANUAL',accepted=False,error_code='GUARD_RESUME_UNCONFIRMED',
                                message='恢复发布状态未确认；保留回执和原额度，不自动重试。')
                            receipt['fingerprint']=hashlib.sha256(json.dumps(receipt,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                            receipt['checked_at']=now();production['one_click_repair']=receipt
                            history=production.setdefault('repair_history',[]);history.append(receipt);del history[:-20]
                            audit(current,'production.one_click_repair',task_id,json.dumps(receipt,ensure_ascii=False),task_id)
                    return True
                await asyncio.to_thread(self.repository.mutate,hold)
                raise
        return {'accepted':True,'status':'PENDING_SUBMISSION','task_id':task_id,'run_id':binding['new_run_id'],
                'execution_id':binding['new_execution_id'],'guard_key':proof['key'],'paid_requests':0,
                'message':'已登记同一执行的零发送核查恢复；原票据和费用预留保留。','repair_receipt':receipt}

    def _preflight_resume_global_gate(self,state,task,proof,*,authorized=False):
        """Check all other tickets while allowing only the two proven originals."""
        record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {}
        binding=record.get('binding') or {}
        old_run=find(state,'runs',binding['original_run_id'])
        old_proof=bound_download_proof(self.settings,state,task,old_run)
        if (not old_proof or old_proof.get('execution_id')!=binding.get('original_execution_id')
                or old_proof.get('identity')!=binding.get('original_identity') or old_proof.get('completed') is not False):
            raise HTTPException(409,'PREFLIGHT_RESUME_ORIGINAL_REQUEST_CHANGED')
        extra=({'allowed_authorized_preflight':proof} if authorized else {'allowed_zero_submit_maintenance':{**proof,
                'response_sha256':proof['failed_response_sha256'],'claim_sha256':proof['base_claim_sha256']}})
        blocked=unresolved_business_tickets(self.settings.storage_root,allowed_system_presubmit=old_proof,
            require_recovery_permit=False,**extra)
        if blocked:raise HTTPException(409,'PREFLIGHT_RESUME_OTHER_TICKET:'+blocked)
        return True

    async def _resume_explicit_bg10_preflight(self,task_id,plan):
        """One local zero-send recovery of the same Run, claim and reservation."""
        if self.repository.execution_disabled(task_id):
            return {"accepted": False, "code": "HISTORY_RETIRED"}
        from app.integrations import explicit_background_retry as contract
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            proof=await asyncio.to_thread(contract.preflight_failure_evidence,state,task,self.settings.storage_root)
            if (proof.get('key')!=plan.get('preflight_key') or proof.get('run_id')!=plan.get('run_id')
                    or proof.get('task_id')!=task_id):
                raise HTTPException(409,'PREFLIGHT_RESUME_PLAN_CHANGED')
            await asyncio.to_thread(self._preflight_resume_global_gate,state,task,proof)
            if not await asyncio.to_thread(self._existing_background_consumer_ready):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'RPA_CONSUMER_NOT_RUNNING',
                        'message':'原消费者未就绪；保留原失败回执，不重复请求。'}
            binding=proof['binding'];directory=Path(binding['new_request_path']).parent
            original=Path(proof['original_response_path']);archive=Path(proof['failed_response_path'])
            fixed_permit=directory/'preflight_resume_permit.json'
            queue=Path(self.settings.storage_root).resolve()/'rpa/rpa_queue'
            claims=Path(self.settings.storage_root).resolve()/'rpa/approved_background_retry_claims'
            base_claim=queue/(binding['new_execution_id']+'.claim.json')
            once_claim=claims/(binding['once_key']+'.claim.json')
            resume_claim=claims/(binding['once_key']+'.preflight-resume.claim.json')
            subset={k:proof[k] for k in ('key','policy','failed_response_path','failed_response_sha256',
                                           'base_claim_sha256','request_sha256','original_permit_sha256')}
            def authorize(current):
                selected=find(current,'tasks',task_id);current_proof=contract.preflight_failure_evidence(current,selected,self.settings.storage_root)
                if current_proof!=proof:raise HTTPException(409,'PREFLIGHT_RESUME_EVIDENCE_CHANGED')
                self._preflight_resume_global_gate(current,selected,current_proof)
                run=find(current,'runs',binding['new_run_id']);record=selected['context']['production']['explicit_background_retry']
                record['preflight_resume']={**subset,'status':'AUTHORIZED','original_response_path':str(original),
                    'old_run_snapshot':copy.deepcopy(run),'authorized_at':now()}
                audit(current,'production.bg10_preflight_resume_authorized',binding['new_run_id'],
                      '数据库锁定前置校验已证明零发送；保留原 Run 快照、原回执和原额度，仅恢复同一执行',task_id)
            await asyncio.to_thread(self.repository.mutate,authorize)
            def sync(path):
                fd=os.open(path,os.O_RDONLY)
                try:os.fsync(fd)
                finally:os.close(fd)
            temporary=directory/('.preflight-resume-'+uuid.uuid4().hex+'.tmp')
            try:
                if (directory.is_symlink() or original.is_symlink() or archive.exists() or archive.is_symlink()
                        or fixed_permit.exists() or fixed_permit.is_symlink() or resume_claim.exists() or resume_claim.is_symlink()
                        or not original.is_file() or file_hash(original)!=subset['failed_response_sha256']):
                    raise HTTPException(409,'PREFLIGHT_RESUME_EVIDENCE_CHANGED')
                os.link(original,archive);sync(directory)
                if file_hash(archive)!=subset['failed_response_sha256'] or file_hash(original)!=subset['failed_response_sha256']:
                    raise HTTPException(409,'PREFLIGHT_RESUME_ARCHIVE_CHANGED')
                os.unlink(original);sync(directory)
                if file_hash(archive)!=subset['failed_response_sha256']:
                    raise HTTPException(409,'PREFLIGHT_RESUME_ARCHIVE_CHANGED')
                permit={'schema':'factory.approved-background-retry-preflight-resume.v1',
                    'action':contract.PREFLIGHT_RESUME_ACTION,**subset,'binding':binding,
                    'identity':binding['new_identity'],'execution_id':binding['new_execution_id'],
                    'once_key':binding['once_key'],'consent_id':binding['consent_id'],'task_id':task_id,
                    'prompt_id':binding['prompt_id'],'request_path':str(Path(binding['new_request_path'])),
                    'original_permit_path':str(directory/'approved_background_retry_permit.json'),
                    'base_claim_path':str(base_claim),'once_claim_path':str(once_claim),
                    'once_claim_sha256':subset['base_claim_sha256'],'max_submissions':1,'no_new_reservation':True}
                raw=json.dumps(permit,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
                fd=os.open(temporary,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'wb') as handle:handle.write(raw);handle.flush();os.fsync(handle.fileno())
                permit_sha=hashlib.sha256(raw).hexdigest()
                def queue_same_run(current):
                    selected=find(current,'tasks',task_id);record=selected['context']['production']['explicit_background_retry']
                    saved=record.get('preflight_resume') or {};run=find(current,'runs',binding['new_run_id'])
                    if (record.get('status')!='UNKNOWN' or record.get('binding')!=binding or saved.get('status')!='AUTHORIZED'
                            or saved.get('old_run_snapshot')!=run or any(saved.get(k)!=v for k,v in subset.items())
                            or archive.is_symlink() or not archive.is_file() or file_hash(archive)!=subset['failed_response_sha256']
                            or original.exists() or original.is_symlink() or fixed_permit.exists() or fixed_permit.is_symlink()
                            or resume_claim.exists() or resume_claim.is_symlink() or not temporary.is_file()
                            or file_hash(temporary)!=permit_sha):
                        raise HTTPException(409,'PREFLIGHT_RESUME_STATE_CHANGED')
                    # Re-evaluate the production gate on a private projected
                    # snapshot; preserve the real failed Run in old_run_snapshot.
                    selected_copy={**selected,'context':{**selected.get('context',{}),'production':{**selected['context']['production']}}}
                    prior={**record,'status':'PENDING_SUBMISSION'};prior.pop('preflight_resume',None)
                    selected_copy['context']['production']['explicit_background_retry']=prior
                    run_copy={**run,'status':'queued','error_code':None,'error_message':None}
                    projected={**current,'tasks':[selected_copy if t.get('id')==task_id else t for t in current['tasks']],
                        'runs':[run_copy if r.get('id')==run['id'] else r for r in current['runs']]}
                    if contract.validate_retry_state(projected,selected_copy,binding,self.settings.storage_root) is not True:
                        raise HTTPException(409,'PREFLIGHT_RESUME_STATE_CHANGED')
                    archived=contract._preflight_original_receipt(binding['new_request_path'],binding,archive)
                    if any(archived.get(k)!=v for k,v in subset.items()):raise HTTPException(409,'PREFLIGHT_RESUME_ARCHIVE_CHANGED')
                    authorized_proof=contract.authorized_preflight_resume_proof(current,selected,storage_root=self.settings.storage_root)
                    if not authorized_proof or any(authorized_proof.get(k)!=v for k,v in subset.items()):
                        raise HTTPException(409,'PREFLIGHT_RESUME_AUTHORIZED_PROOF_CHANGED')
                    self._preflight_resume_global_gate(current,selected,authorized_proof,authorized=True)
                    saved.update(status='PENDING',permit_path=str(fixed_permit),permit_sha256=permit_sha,queued_at=now())
                    record.update(status='PENDING_SUBMISSION')
                    run.update(status='queued',error_code=None,error_message=None,finished_at=None)
                    audit(current,'production.bg10_preflight_resume_queued',binding['new_run_id'],
                          '仅复用已授权 Run、原 claim 和费用预留；零新建执行、零新预留',task_id)
                await asyncio.to_thread(self.repository.mutate,queue_same_run)
                os.link(temporary,fixed_permit);sync(directory)
                temporary.unlink(missing_ok=True);sync(directory)
            except Exception:
                temporary.unlink(missing_ok=True)
                def hold(current):
                    selected=find(current,'tasks',task_id);record=selected['context']['production'].get('explicit_background_retry') or {}
                    resume=record.get('preflight_resume') or {}
                    if record.get('binding')!=binding or resume.get('key')!=subset['key']:return False
                    if resume.get('status') in {'AUTHORIZED','PENDING'}:
                        resume.update(status='UNKNOWN',error_code='PREFLIGHT_RESUME_UNCONFIRMED',failed_at=now())
                        record['status']='UNKNOWN'
                        run=find(current,'runs',binding['new_run_id'])
                        run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',
                            error_message='同执行恢复发布状态未确认；保留档案，不自动重试',finished_at=now())
                        audit(current,'production.bg10_preflight_resume_unknown',binding['new_run_id'],
                              '恢复发布状态未确认；原记录和费用保留，不重试',task_id)
                    return True
                await asyncio.to_thread(self.repository.mutate,hold)
                raise
        return {'accepted':True,'status':'PENDING_SUBMISSION','task_id':task_id,'run_id':binding['new_run_id'],
                'execution_id':binding['new_execution_id'],'preflight_key':subset['key'],'paid_requests':0,
                'message':'已登记同一执行的零发送前置故障恢复；原票据和费用预留保留。'}

    def _explicit_bg10_preflight_plan(self,state,task):
        """Recognize only the proven zero-send SQLite preflight failure."""
        record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {}
        if record.get('status')!='UNKNOWN' or record.get('preflight_resume'):
            return None
        try:
            from app.integrations.explicit_background_retry import preflight_failure_evidence
            proof=preflight_failure_evidence(state,task,self.settings.storage_root)
            self._preflight_resume_global_gate(state,task,proof)
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RESUME_EXPLICIT_BG10_PREFLIGHT',
                'task_id':task['id'],'stage':'background','run_id':proof['run_id'],'prompt_id':proof['prompt_id'],
                'preflight_key':proof['key'],'paid_requests':0,
                'message':'已确认上次本地数据库锁定、未执行发送；复用已授权的同一执行继续，旧失败与费用记录保留。'}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError,IndexError):
            return None

    def _explicit_bg10_retry_plan(self,state,task):
        record=task.get('context',{}).get('production',{}).get('explicit_background_retry')
        if not record:return None
        if record.get('status')=='CONSUMED':return None
        hold={'status':'WAITING_MANUAL','can_auto_repair':False,'action':'NONE','task_id':task['id'],
            'stage':'background','error_code':'EXPLICIT_BACKGROUND_RETRY_ALREADY_CONSUMED',
            'message':'已保存的一次性许可正在执行或已消费；不会重新预留、提交。'}
        if record.get('status')=='VALIDATION_FAILED':
            return {**hold,'error_code':'EXPLICIT_BACKGROUND_RETRY_RESULT_UNVERIFIED',
                'message':'独立请求的结果验证未通过；保留回执和旧未知记录，不重复提交。'}
        if record.get('status')!='CONSENTED' or record.get('authority')!='EXPLICIT_USER_CHOICE':return hold
        try:
            basis=self._explicit_bg10_basis(state,task['id'])
            if basis!=record.get('basis') or basis['once_key']!=record.get('once_key'):return hold
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RETRY_EXPLICIT_BG10_ONCE',
                'task_id':task['id'],'stage':'background','run_id':basis['original_run_id'],
                'prompt_id':basis['prompt_id'],'consent_id':record['consent_id'],'once_key':basis['once_key'],
                'message':'本人明确允许 BG10 同提示词新提交一次；原结果仍未知，可能重复生成和计费。'}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError):return hold

    async def _observe_explicit_bg10_retry(self,state):
        """Inspect only an already-authorized ticket; never create or resend it."""
        for task in state.get('tasks',[]):
            if self._history_disabled(state, task_id=task["id"]):
                continue
            record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {}
            if record.get('status')!='PENDING_SUBMISSION':continue
            binding=record.get('binding') or {};request_path=Path(binding.get('new_request_path') or '')
            if not request_path.is_absolute():continue
            response_path=request_path.parent/'rpa_response.json'
            if not response_path.is_file() or response_path.is_symlink():
                # A consumer must not claim an invalid permission.  When this
                # happens, identify a definite local hold without extra polling
                # of the full database or repeatedly hashing unchanged media.
                try:
                    authorized=datetime.fromisoformat(str(record['authorized_at']).replace('Z','+00:00'))
                    elapsed=(datetime.now(timezone.utc)-authorized).total_seconds()
                    claim=Path(self.settings.storage_root)/'rpa/rpa_queue'/(binding['new_execution_id']+'.claim.json')
                    once_claim=Path(self.settings.storage_root)/'rpa/approved_background_retry_claims'/(binding['once_key']+'.claim.json')
                    if elapsed<30 or claim.exists() or once_claim.exists():continue
                    unknown_ids={r.get('task_id') for r in state.get('runs',[]) if str(r.get('error_code') or '').upper().startswith('UNKNOWN_EXTERNAL') or str(r.get('status') or '').upper().startswith('UNKNOWN_EXTERNAL')}
                    summary={'task_status':task.get('status'),'stage':task.get('current_stage'),
                        'production':{k:task.get('context',{}).get('production',{}).get(k) for k in ('requested_action','waiting','current_person_asset_id','manual_person_review','first_composition')},
                        'reviews':[{k:r.get(k) for k in ('id','status','asset_id')} for r in state.get('reviews',[]) if r.get('task_id')==task['id']],
                        'watermark':task.get('context',{}).get('source_watermark_reviews'),
                        'assets':[{k:a.get(k) for k in ('id','status','registry_status','sha256','legacy_reference')} for a in state.get('assets',[]) if a.get('id') in {binding.get('person_asset_id'),binding.get('source_asset_id'),task.get('context',{}).get('production',{}).get('first_composition',{}).get('composition_asset_id'),task.get('context',{}).get('production',{}).get('first_composition',{}).get('background_asset_id')}],
                        'unknown_task_status':[{k:t.get(k) for k in ('id','status')} for t in state.get('tasks',[]) if t.get('id') in unknown_ids],
                        'runs':[{k:r.get(k) for k in ('id','status','error_code')} for r in state.get('runs',[]) if r.get('task_id')==task['id'] or r.get('status') in {'queued','running','verifying'} or str(r.get('error_code') or '').upper().startswith('UNKNOWN_EXTERNAL') or str(r.get('status') or '').upper().startswith('UNKNOWN_EXTERNAL')],
                        'batches':[{k:b.get(k) for k in ('id','status','task_ids')} for b in state.get('batches',[]) if b.get('status') in {'QUEUED','RUNNING','PAUSED'} or task['id'] in b.get('task_ids',[])]}
                    signature=hashlib.sha256(json.dumps(summary,ensure_ascii=False,sort_keys=True,default=str).encode()).hexdigest()
                    seen=getattr(self,'_explicit_bg10_preclaim_signatures',None)
                    if seen is None:self._explicit_bg10_preclaim_signatures={};seen=self._explicit_bg10_preclaim_signatures
                    prior=seen.get(binding['once_key']) or {}
                    if prior.get('signature')==signature and time.monotonic()-prior.get('checked_at',0)<300:continue
                    seen[binding['once_key']]={'signature':signature,'checked_at':time.monotonic()}
                    from app.integrations.explicit_background_retry import validate_retry_state
                    try:
                        await asyncio.to_thread(validate_retry_state,state,task,binding,self.settings.storage_root)
                    except (OSError,ValueError,KeyError,TypeError,AttributeError):
                        def hold_preclaim(current):
                            if claim.exists() or once_claim.exists() or response_path.exists():return False
                            selected=find(current,'tasks',task['id']);saved=selected['context']['production'].get('explicit_background_retry') or {}
                            if saved.get('status')!='PENDING_SUBMISSION' or saved.get('binding')!=binding:return False
                            run=find(current,'runs',binding['new_run_id'])
                            if run.get('status') not in {'queued','running'}:return False
                            saved.update(status='UNKNOWN',finished_at=now(),error_code='UNKNOWN_EXTERNAL_REQUEST')
                            run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',finished_at=now(),
                                error_message='新请求领取前凭据或状态未通过；保留记录，不自动重新发送')
                            audit(current,'production.bg10_explicit_retry_preclaim_unverified',binding['new_run_id'],
                                  '领取前校验未通过；保留原票据和已创建意图，不自动重复发送',task['id'])
                            return True
                        await asyncio.to_thread(self.repository.mutate,hold_preclaim)
                except (OSError,ValueError,KeyError,TypeError,AttributeError):
                    pass
                continue
            try:
                response=json.loads(response_path.read_text())
            except (OSError,ValueError):continue
            common={'action':'approved_background_retry','identity':binding.get('new_identity'),
                'execution_id':binding.get('new_execution_id'),'once_key':binding.get('once_key'),
                'consent_id':binding.get('consent_id'),'task_id':task['id'],'prompt_id':binding.get('prompt_id')}
            if (response.get('schema')!='factory.approved-background-retry-result.v1'
                    or any(response.get(k)!=v for k,v in common.items())):
                continue
            if response.get('status')=='UNKNOWN':
                def hold(current):
                    selected=find(current,'tasks',task['id']);saved=selected['context']['production'].get('explicit_background_retry') or {}
                    if saved.get('status')!='PENDING_SUBMISSION' or saved.get('binding')!=binding:return False
                    run=find(current,'runs',binding['new_run_id'])
                    if run.get('status') not in {'queued','running'}:return False
                    saved.update(status='UNKNOWN',finished_at=now(),error_code='UNKNOWN_EXTERNAL_REQUEST')
                    run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',finished_at=now(),
                        error_message='新请求结果未知；保留原记录，不自动再次发送')
                    audit(current,'production.bg10_explicit_retry_unknown',binding['new_run_id'],
                          '独立新请求结果未知；旧与新记录均保留，不重复发送',task['id'])
                    return True
                await asyncio.to_thread(self.repository.mutate,hold)
            elif response.get('status')=='NO_SUBMISSION_ORIGINAL_AVAILABLE':
                def original_available(current):
                    selected=find(current,'tasks',task['id']);saved=selected['context']['production'].get('explicit_background_retry') or {}
                    if saved.get('status')!='PENDING_SUBMISSION' or saved.get('binding')!=binding:return False
                    run=find(current,'runs',binding['new_run_id'])
                    if run.get('status') not in {'queued','running'}:return False
                    saved.update(status='UNKNOWN',finished_at=now(),error_code='UNKNOWN_EXTERNAL_REQUEST')
                    run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',finished_at=now(),
                        error_message='检测到原请求可能已有图片；独立请求状态及原图待核实，不自动发送')
                    audit(current,'production.bg10_original_result_available',binding['new_run_id'],
                          '返回原结果候选；保留记录等待核实，不自动发送',task['id'])
                    return True
                await asyncio.to_thread(self.repository.mutate,original_available)
            elif response.get('status')=='READY':
                policy={**DEFAULT_POLICY,**state.get('settings',{}).get('production_policy',{})}
                if not policy.get('auto_advance') or not policy.get('auto_resume'):continue
                try:
                    outcome=await self._complete_explicit_bg10_retry(task['id'])
                    if outcome.get('accepted') and outcome.get('batch_id'):await self.launch(outcome['batch_id'])
                except (HTTPException,OSError,ValueError,KeyError,TypeError) as exc:
                    # Expose a local validation hold, without repeated expensive
                    # replay or a second submission. Keep all artifacts intact.
                    detail=exc.detail if isinstance(exc,HTTPException) and isinstance(exc.detail,str) else type(exc).__name__
                    def hold_invalid(current):
                        selected=find(current,'tasks',task['id']);saved=selected['context']['production'].get('explicit_background_retry') or {}
                        if saved.get('status')!='PENDING_SUBMISSION' or saved.get('binding')!=binding:return False
                        saved.update(status='VALIDATION_FAILED',verification_error=str(detail),finished_at=now())
                        run=find(current,'runs',binding['new_run_id'])
                        if run.get('status') in {'queued','running'}:
                            run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',finished_at=now(),
                                error_message='独立结果验证未通过；保留证据，不重复请求')
                        audit(current,'production.bg10_explicit_retry_validation_failed',binding['new_run_id'],
                              '本地结果验证未通过，原记录保留且不重复发送',task['id'])
                        return True
                    await asyncio.to_thread(self.repository.mutate,hold_invalid)

    async def _observe_explicit_bg10_image_recovery(self,state):
        """Consume one read-only result without recreating a ticket or sending."""
        for task in state.get('tasks',[]):
            if self._history_disabled(state, task_id=task["id"]):
                continue
            record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {}
            image=record.get('image_recovery') or {}
            if record.get('status')!='PENDING_IMAGE_RECOVERY' or image.get('status')!='PENDING':continue
            binding=record.get('binding') or {};path=Path(binding.get('new_request_path') or '')
            if not path.is_absolute():continue
            response_path=path.parent/'rpa_response.json'
            if not response_path.is_file() or response_path.is_symlink():continue
            try:response=json.loads(response_path.read_text())
            except (OSError,ValueError):continue
            common={'action':'approved_background_retry','identity':binding.get('new_identity'),
                'execution_id':binding.get('new_execution_id'),'once_key':binding.get('once_key'),
                'consent_id':binding.get('consent_id'),'task_id':task['id'],'prompt_id':binding.get('prompt_id')}
            if (response.get('schema')!='factory.approved-background-retry-result.v1'
                    or any(response.get(k)!=v for k,v in common.items())
                    or not isinstance(response.get('image_recovery'),dict)):continue
            if response.get('status')=='UNKNOWN':
                def hold(current):
                    selected=find(current,'tasks',task['id']);saved=selected['context']['production'].get('explicit_background_retry') or {}
                    rec=saved.get('image_recovery') or {}
                    if saved.get('status')!='PENDING_IMAGE_RECOVERY' or saved.get('binding')!=binding or rec.get('status')!='PENDING':return False
                    run=find(current,'runs',binding['new_run_id'])
                    if run.get('status') not in {'queued','running'}:return False
                    rec.update(status='UNKNOWN',finished_at=now(),error_code='UNKNOWN_EXTERNAL_REQUEST')
                    saved.update(status='UNKNOWN',finished_at=now(),error_code='UNKNOWN_EXTERNAL_REQUEST')
                    run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',finished_at=now(),
                        error_message='只读核查未能唯一确认图片；保留回执，不自动重复')
                    audit(current,'production.bg10_image_recovery_unknown',binding['new_run_id'],
                          '只读核查结果未确认，不自动再查或重新发送',task['id'])
                    return True
                await asyncio.to_thread(self.repository.mutate,hold)
            elif response.get('status')=='READY':
                policy={**DEFAULT_POLICY,**state.get('settings',{}).get('production_policy',{})}
                if not policy.get('auto_advance') or not policy.get('auto_resume'):continue
                try:
                    outcome=await self._complete_explicit_bg10_retry(task['id'])
                    if outcome.get('accepted') and outcome.get('batch_id'):await self.launch(outcome['batch_id'])
                except (HTTPException,OSError,ValueError,KeyError,TypeError) as exc:
                    detail=exc.detail if isinstance(exc,HTTPException) and isinstance(exc.detail,str) else type(exc).__name__
                    def hold_invalid(current):
                        selected=find(current,'tasks',task['id']);saved=selected['context']['production'].get('explicit_background_retry') or {}
                        rec=saved.get('image_recovery') or {}
                        if saved.get('status')!='PENDING_IMAGE_RECOVERY' or saved.get('binding')!=binding or rec.get('status')!='PENDING':return False
                        rec.update(status='UNKNOWN',verification_error=str(detail),finished_at=now());saved.update(status='UNKNOWN',finished_at=now())
                        run=find(current,'runs',binding['new_run_id'])
                        if run.get('status') in {'queued','running'}:
                            run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',finished_at=now(),
                                error_message='只读结果验证未通过；保留回执，不自动重复')
                        audit(current,'production.bg10_image_recovery_validation_failed',binding['new_run_id'],
                              '只读图片来源验证未通过，不自动重复查找或发送',task['id'])
                        return True
                    await asyncio.to_thread(self.repository.mutate,hold_invalid)

    async def _complete_explicit_bg10_retry(self,task_id):
        """Replay the one independent result and resume its original batch."""
        from app.integrations import explicit_background_retry as contract
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {}
            if record.get('status') not in {'PENDING_SUBMISSION','PENDING_IMAGE_RECOVERY'}:return {'accepted':False,'status':'WAITING_MANUAL'}
            image_recovery=record.get('status')=='PENDING_IMAGE_RECOVERY'
            policy={**DEFAULT_POLICY,**state.get('settings',{}).get('production_policy',{})}
            if not policy.get('auto_advance') or not policy.get('auto_resume'):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'AUTO_ADVANCE_DISABLED'}
            binding=record.get('binding') or {};request_path=Path(binding['new_request_path']);directory=request_path.parent
            response_path=directory/'rpa_response.json'
            if not response_path.is_file() or response_path.is_symlink():return {'accepted':False,'status':'WAITING_RESULT'}
            response_raw=response_path.read_bytes();response=json.loads(response_raw)
            if response.get('status')!='READY':return {'accepted':False,'status':'WAITING_MANUAL'}
            response_sha=hashlib.sha256(response_raw).hexdigest();image_path=Path(response.get('image') or '')
            validator=contract.validate_image_recovery_state if image_recovery else contract.validate_retry_state
            await asyncio.to_thread(validator,state,task,binding,self.settings.storage_root)
            await asyncio.to_thread(contract.validate_retry_permission,request_path,directory/'approved_background_retry_permit.json',binding)
            verified=await asyncio.to_thread(contract.validate_retry_result,binding,response,image_path)
            if not verified or verified.get('status')!='VALIDATED':raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_RESULT_INVALID')
            kwargs={'allowed_image_recovery':{'binding':binding}} if image_recovery else {'allowed_explicit_retry':{'binding':binding}}
            blocked=await asyncio.to_thread(unresolved_business_tickets,self.settings.storage_root,**kwargs)
            if blocked:raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_BLOCKED:'+blocked)
            provenance={k:binding[k] for k in ('consent_id','once_key','original_run_id','original_execution_id','new_run_id','new_execution_id')}
            provenance.update(result_key=verified['result_key'],response_path=str(response_path),response_sha256=response_sha)
            reference={'factory_fingerprint':self._fingerprint(task,'background',binding['prompt_id']),
                       'explicit_background_retry':provenance}
            fresh=await asyncio.to_thread(self.repository.state)
            existing=[a for a in fresh.get('assets',[]) if a.get('task_id')==task_id and a.get('type')=='background'
                and (a.get('legacy_reference') or {}).get('explicit_background_retry')==provenance]
            if len(existing)>1:raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_DUPLICATE_ASSET')
            asset=existing[0] if existing else await asyncio.to_thread(self.registry.register,task,{'path':str(image_path),
                'sha256':verified['image_sha256'],'source_system':'FACTORY_EXPLICIT_BG_RETRY','legacy_reference':reference},
                'background',binding['new_run_id'],prompt_id=binding['prompt_id'])
            if (asset.get('source_system')!='FACTORY_EXPLICIT_BG_RETRY' or asset.get('sha256')!=verified['image_sha256']
                    or asset.get('legacy_reference',{}).get('explicit_background_retry')!=provenance):
                raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_ASSET_CHANGED')
            resolution={'schema':'factory.explicit-background-retry-resolution.v1',**provenance,
                'new_identity':binding['new_identity'],'image_asset_id':asset['id'],'image_sha256':asset['sha256'],
                'new_ack_turn_key':verified['new_ack_turn_key'],'validated_at':now()}
            def commit(current):
                selected=find(current,'tasks',task_id);production=selected['context']['production'];saved=production.get('explicit_background_retry') or {}
                run=find(current,'runs',binding['new_run_id']);image=find(current,'assets',asset['id'])
                policy={**DEFAULT_POLICY,**current.get('settings',{}).get('production_policy',{})}
                if (not policy.get('auto_advance') or not policy.get('auto_resume')):
                    raise HTTPException(409,'AUTO_ADVANCE_DISABLED')
                if (saved!=record or run.get('status') not in {'queued','running'} or run.get('error_code')
                        or file_hash(response_path)!=response_sha or contract.validate_retry_result(binding,response,image_path)!=verified
                        or image.get('source_system')!='FACTORY_EXPLICIT_BG_RETRY' or image.get('sha256')!=verified['image_sha256']
                        or image.get('legacy_reference',{}).get('explicit_background_retry')!=provenance):
                    raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_RESULT_CHANGED')
                validator(current,selected,binding,self.settings.storage_root)
                if unresolved_business_tickets(self.settings.storage_root,**kwargs):
                    raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_UNKNOWN_TICKET')
                group=self._serial_active(current);batch=find(current,'batches',binding['batch_id']);waiting=production.get('waiting') or {}
                if (not group or group.get('id')!=binding['queue_id'] or group.get('cursor')!=binding['cursor']
                        or group['items'][group['cursor']].get('task_id')!=task_id
                        or batch.get('status')!='COMPLETED_WITH_ERRORS' or batch.get('task_ids')!=[task_id]
                        or waiting.get('reason')!='UNKNOWN_EXTERNAL_REQUEST' or waiting.get('prompt_id')!=binding['prompt_id']
                        or production.get('requested_action') in {'pause','cancel','stop'}
                        or any(b.get('status') in {'QUEUED','RUNNING'} or b.get('status')=='PAUSED' and task_id in b.get('task_ids',[]) for b in current['batches'])
                        or any(r.get('status') in {'queued','running','verifying'} and r.get('id')!=binding['new_run_id'] for r in current['runs'])):
                    raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_STATE_CHANGED')
                run.update(status='success',progress=100,finished_at=now(),exit_code=0,error_code=None,error_message=None)
                saved.update(status='CONSUMED',resolution=resolution,consumed_at=now())
                if image_recovery:saved['image_recovery'].update(status='CONSUMED',consumed_at=now())
                proof=contract.reconciled_explicit_background_retry(current,selected,storage_root=self.settings.storage_root,verify_media=True)
                if (not proof or proof.get('original_run_id')!=binding['original_run_id']
                        or proof.get('new_run_id')!=binding['new_run_id'] or proof.get('image_asset_id')!=asset['id']):
                    raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_RECONCILIATION_INVALID')
                if _serial_unknown_run_blocks(current,task_id,self.settings.storage_root):
                    raise HTTPException(409,'UNKNOWN_EXTERNAL_REQUEST')
                if any(check.get('status') in {'STARTED','UNKNOWN'} for check in production.get('ai_composition_checks',[])):
                    raise HTTPException(409,'PERSON_SERIAL_WAIT_CHANGED')
                refusal=group.get('last_error') or {}
                # The existing serial guard records this exact generic message
                # without prompt_id.  The current waiting marker is already
                # bound to BG10 above, and all other UNKNOWN Runs were checked.
                unscoped_serial_unknown=(refusal.get('code')=='UNKNOWN_EXTERNAL_RESULT'
                    and refusal.get('prompt_id') is None
                    and refusal.get('message')=='UNKNOWN_EXTERNAL_RESULT：存在未确认外部结果，保留回执并停止')
                if refusal and (refusal.get('code') not in {'UNKNOWN_EXTERNAL_REQUEST','UNKNOWN_EXTERNAL_RESULT'}
                        or refusal.get('prompt_id')!=binding['prompt_id'] and not unscoped_serial_unknown):
                    raise HTTPException(409,'PERSON_SERIAL_WAIT_CHANGED')
                if refusal:group.setdefault('last_error_history',[]).append({**group.pop('last_error'),
                    'resolution':'EXPLICIT_BG10_NEW_REQUEST','resolved_at':now()})
                previous=production.get('bound_download_recovery') or {}
                if previous.get('status')=='PENDING' and previous.get('run_id')==binding['original_run_id']:
                    previous.update(status='SUPERSEDED_BY_EXPLICIT_RETRY',superseded_at=now(),consent_id=binding['consent_id'])
                production.update(requested_stage='background',requested_prompt_id=binding['prompt_id'],retry=False,automatic=True)
                production.pop('waiting',None);batch.update(status='QUEUED',active_task_id=None,updated_at=now())
                batch['items'][0].update(status='QUEUED',stage='background');selected.update(status='QUEUED',current_stage='background',updated_at=now())
                audit(current,'production.bg10_explicit_retry_consumed',binding['new_run_id'],
                      '独立新图已核验；原未知记录保留，复用原任务原批次合成',task_id)
            await asyncio.to_thread(self.repository.mutate,commit)
        return {'accepted':True,'status':'QUEUED','task_id':task_id,'batch_id':binding['batch_id'],
                'prompt_id':binding['prompt_id'],'asset_id':asset['id']}

    async def _dispatch_explicit_bg10_retry(self,task_id,plan):
        """Consume one approved attempt; never re-arm a partial/unknown attempt."""
        from app.integrations import explicit_background_retry as contract
        from app.integrations.external_budget import reserve
        from app.integrations.existing_background_adoption import _matching_reservation, _canonical_digest
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            record=task.get('context',{}).get('production',{}).get('explicit_background_retry') or {}
            checked=await asyncio.to_thread(self._explicit_bg10_retry_plan,state,task)
            if (not checked or not checked.get('can_auto_repair') or checked.get('action')!='RETRY_EXPLICIT_BG10_ONCE'
                    or any(checked.get(k)!=plan.get(k) for k in ('once_key','consent_id','run_id','prompt_id'))):
                raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_PLAN_CHANGED')
            basis=await asyncio.to_thread(self._explicit_bg10_basis,state,task_id,verify_media=True)
            if basis!=record.get('basis'):
                raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_BASIS_CHANGED')
            proof=await asyncio.to_thread(bound_download_proof,self.settings,state,task,find(state,'runs',basis['original_run_id']))
            blocked=await asyncio.to_thread(unresolved_business_tickets,self.settings.storage_root,
                allowed_system_presubmit=proof,require_recovery_permit=False)
            if blocked:return {'accepted':False,'status':'WAITING_MANUAL','error_code':blocked,'paid_requests':0}
            if not self._external_authorization(task_id,'background').get('ready'):
                raise HTTPException(409,'EXTERNAL_AUTHORIZATION_REQUIRED')
            if not await asyncio.to_thread(self._existing_background_consumer_ready):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'RPA_CONSUMER_NOT_RUNNING','paid_requests':0}
            active=json.loads((Path(self.settings.storage_root)/'external_budget/active.json').read_text())
            authorization_id=active.get('id')
            if not authorization_id:raise HTTPException(409,'EXTERNAL_AUTHORIZATION_REQUIRED')
            execution_id=uuid.uuid4().hex;run_id=new_id('run');root=Path(self.settings.storage_root).resolve()
            directory=root/'rpa/approved_background_retries'/task_id/basis['once_key']/execution_id
            request_path=directory/'background_image_request.json';queue=root/'rpa/rpa_queue'
            once_claim=root/'rpa/approved_background_retry_claims'/(basis['once_key']+'.claim.json')
            if (once_claim.exists() or once_claim.is_symlink() or request_path.exists() or directory.is_symlink()
                    or (queue/(execution_id+'.json')).exists() or (queue/(execution_id+'.claim.json')).exists()):
                raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_ALREADY_CONSUMED')
            def consume(current):
                selected=find(current,'tasks',task_id);saved=selected['context']['production'].get('explicit_background_retry') or {}
                fresh=self._explicit_bg10_retry_plan(current,selected)
                if (saved!=record or not fresh or not fresh.get('can_auto_repair')
                        or any(fresh.get(k)!=plan.get(k) for k in ('once_key','consent_id','run_id','prompt_id'))):
                    raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_PLAN_CHANGED')
                saved.update(status='RESERVING',new_execution_id=execution_id,new_run_id=run_id,started_at=now())
                audit(current,'production.bg10_explicit_retry_reserved_intent',saved['consent_id'],
                    '一次性许可已消费；若预留或请求结果不明，禁止重复提交',task_id)
            await asyncio.to_thread(self.repository.mutate,consume)
            # From this point all failures stay consumed.  Snapshot the old
            # authorization ledger in the independent directory before reserve;
            # the live ledger may later grow normally for BG11 and beyond.
            _,old_ledger_raw,old_ledger,old_entry=await asyncio.to_thread(_matching_reservation,self.settings.storage_root,
                {'reservation_authorization_id':basis['original_reservation_authorization_id'],
                 'reservation_key':basis['original_reservation_key']})
            if (_canonical_digest(old_entry)!=basis['original_reservation_entry_sha256']
                    or old_ledger.get('authorization_id')!=basis['original_reservation_authorization_id']):
                raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_ORIGINAL_LEDGER_CHANGED')
            directory.mkdir(parents=True,exist_ok=False)
            if directory.is_symlink() or not queue.is_dir() or queue.is_symlink():
                raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_DIRECTORY_INVALID')
            snapshot=directory/'original-ledger-snapshot.json'
            fd=os.open(snapshot,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'wb') as handle:
                handle.write(old_ledger_raw);handle.flush();os.fsync(handle.fileno())
            snapshot_sha=hashlib.sha256(old_ledger_raw).hexdigest()
            def sync_directory(path):
                descriptor=os.open(path,os.O_RDONLY)
                try:os.fsync(descriptor)
                finally:os.close(descriptor)
            # Persist the snapshot and each newly created directory before
            # consuming a paid reservation.
            for parent in (directory,directory.parent,directory.parent.parent,directory.parent.parent.parent):
                sync_directory(parent)
            # Reserve is deliberately never retried, including after a crash.
            reservation_key=task_id+':approved-bg10-retry:'+basis['once_key']
            reservation=await asyncio.to_thread(reserve,self.settings.storage_root,'background',reservation_key)
            _,_,ledger,entry=await asyncio.to_thread(_matching_reservation,self.settings.storage_root,
                {'reservation_authorization_id':authorization_id,'reservation_key':reservation_key})
            if entry!=reservation or ledger.get('authorization_id')!=authorization_id:
                raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_RESERVATION_CHANGED')
            binding={**basis,'consent_id':record['consent_id'],'new_execution_id':execution_id,'new_run_id':run_id,
                'new_identity':basis['original_identity'],'new_request_path':str(request_path),
                'original_ledger_snapshot_path':str(snapshot),'original_ledger_snapshot_sha256':snapshot_sha,
                'new_reservation_key':reservation_key,'new_reservation_authorization_id':authorization_id,
                'new_reservation_entry_sha256':_canonical_digest(entry)}
            request_old_path,request_old=desktop.read_request(Path(basis['original_files']['request']))
            if request_old_path!=Path(basis['original_files']['request']):
                raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_ORIGINAL_CHANGED')
            request=desktop.build_approved_background_retry_request(binding,request_old['instruction'],directory)
            def write_new(path,value):
                raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
                fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'wb') as handle:
                    handle.write(raw);handle.flush();os.fsync(handle.fileno())
                return hashlib.sha256(raw).hexdigest()
            request_sha=write_new(request_path,request)
            common={k:request[k] for k in ('action','identity','execution_id','once_key','consent_id','task_id','prompt_id')}
            permit={'schema':'factory.approved-background-retry-permit.v1',**common,'binding':binding,
                'request_sha256':request_sha,'max_submissions':1,**{k:binding[k] for k in
                ('new_reservation_key','new_reservation_authorization_id','new_reservation_entry_sha256')}}
            permit_path=directory/'approved_background_retry_permit.json';write_new(permit_path,permit)
            sync_directory(directory)
            await asyncio.to_thread(contract.validate_retry_permission,request_path,permit_path,binding)
            def authorize(current):
                selected=find(current,'tasks',task_id);production=selected['context']['production']
                saved=production.get('explicit_background_retry') or {}
                if (saved.get('status')!='RESERVING' or saved.get('once_key')!=basis['once_key']
                        or saved.get('new_execution_id')!=execution_id or saved.get('new_run_id')!=run_id
                        or self._explicit_bg10_basis(current,task_id)!=basis
                        or any(r.get('status') in {'queued','running','verifying'} for r in current['runs'])
                        or any(b.get('status') in {'QUEUED','RUNNING'} or b.get('status')=='PAUSED' and task_id in b.get('task_ids',[]) for b in current['batches'])):
                    raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_STATE_CHANGED')
                if any(r.get('id')==run_id for r in current['runs']):raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_RUN_CHANGED')
                saved.update(status='PENDING_SUBMISSION',binding=binding,new_request_path=str(request_path),authorized_at=now())
                current['runs'].append({'id':run_id,'task_id':task_id,'stage':'background','provider':'BackgroundRPAAdapter',
                    'status':'queued','progress':0,'created_at':now(),'logs':['用户明确授权独立新请求一次，原 UNKNOWN 保留'],
                    'resource_info':{'explicit_background_retry':{'once_key':basis['once_key'],'execution_id':execution_id}}})
                audit(current,'production.bg10_explicit_retry_authorized',run_id,
                    '新预留与原票据隔离，等待现有影刀消费者最终复核后最多发送一次',task_id)
            await asyncio.to_thread(self.repository.mutate,authorize)
            try:
                fresh=await asyncio.to_thread(self.repository.state);selected=find(fresh,'tasks',task_id)
                await asyncio.to_thread(contract.validate_retry_state,fresh,selected,binding,self.settings.storage_root)
                blocked=await asyncio.to_thread(unresolved_business_tickets,self.settings.storage_root,allowed_explicit_retry={'binding':binding})
                if blocked:raise HTTPException(409,'EXPLICIT_BACKGROUND_RETRY_BLOCKED:'+blocked)
                ticket={**common,'request_path':str(request_path)}
                temporary=queue/('.'+execution_id+'.'+uuid.uuid4().hex+'.tmp');write_new(temporary,ticket)
                try:os.link(temporary,queue/(execution_id+'.json'))
                finally:temporary.unlink(missing_ok=True)
                sync_directory(queue)
            except Exception:
                # Publication may have raced an active consumer.  Do not assert
                # whether a click occurred or ever re-arm this consumed attempt.
                def hold(current):
                    selected=find(current,'tasks',task_id);saved=selected['context']['production'].get('explicit_background_retry') or {}
                    run=find(current,'runs',run_id)
                    if saved.get('status')!='PENDING_SUBMISSION' or saved.get('binding')!=binding:return False
                    saved.update(status='UNKNOWN',finished_at=now(),error_code='UNKNOWN_EXTERNAL_REQUEST')
                    if run.get('status') in {'queued','running'}:
                        run.update(status='waiting_review',error_code='UNKNOWN_EXTERNAL_REQUEST',finished_at=now(),
                                   error_message='独立请求发布状态未确认；不自动重复提交')
                    audit(current,'production.bg10_explicit_retry_publication_unknown',run_id,
                          '发布或核验结果未确认；保留全部记录，不重复发送',task_id)
                    return True
                await asyncio.to_thread(self.repository.mutate,hold)
                raise
        return {'accepted':True,'status':'PENDING_SUBMISSION','task_id':task_id,'run_id':run_id,
            'execution_id':execution_id,'once_key':basis['once_key'],'paid_requests':1,
            'message':'已登记一次独立请求；保留原未知结果和费用记录，等待消费者核验。'}

    def _existing_background_basis(self, state, task_id, *, verify_media=False):
        """Bind the one user-selected later turn, without resolving its original UNKNOWN."""
        target=EXISTING_BACKGROUND_TARGET
        if task_id != target['task_id']:
            raise HTTPException(409,'EXISTING_BACKGROUND_SELECTION_NOT_AUTHORIZED')
        task, run=find(state,'tasks',task_id), find(state,'runs',target['run_id'])
        proof=bound_download_proof(self.settings,state,task,run)
        if (not proof or proof.get('late_bound_image_recovery') is not True
                or proof.get('completed') is not False or proof.get('lookup_only') is not True
                or proof.get('execution_id')!=target['execution_id']
                or proof.get('prompt_id')!=target['prompt_id'] or proof.get('prompt_turn_key')!=target['original_turn']
                or target['adopted_turn']==target['original_turn']
                or target['adopted_turn'] in proof.get('baseline_turn_keys',[])):
            raise HTTPException(409,'EXISTING_BACKGROUND_ORIGINAL_EVIDENCE_CHANGED')
        binding=self._late_bound_background_binding(state,task,run,proof,verify_media=verify_media)
        if not binding or any(binding.get(k)!=target[k] for k in (
                'person_asset_id','source_asset_id','rgb_sha256','alpha_sha256','source_sha256',
                'manifest_sha256','manual_review_id') if k in target):
            raise HTTPException(409,'EXISTING_BACKGROUND_PERSON_EVIDENCE_CHANGED')
        checkpoint=task.get('context',{}).get('production',{}).get('first_composition',{})
        if (checkpoint.get('review_id')!=target['first_review_id'] or checkpoint.get('human_review')!='APPROVED'
                or checkpoint.get('person_asset_id')!=binding['person_asset_id']):
            raise HTTPException(409,'EXISTING_BACKGROUND_FIRST_REVIEW_CHANGED')
        _,request=desktop.read_request(Path(proof['request_path']))
        if request.get('chatgpt_url','').rstrip('/')!=target['conversation'].rstrip('/'):
            raise HTTPException(409,'EXISTING_BACKGROUND_CONVERSATION_CHANGED')
        instruction=request.get('instruction')
        if not isinstance(instruction,str) or not instruction.strip():
            raise HTTPException(409,'EXISTING_BACKGROUND_INSTRUCTION_CHANGED')
        return {**binding,'original_turn':target['original_turn'],'adopted_turn':target['adopted_turn'],
            'conversation':target['conversation'],'first_review_id':target['first_review_id'],
            'request_path':proof['request_path'],
            'instruction_sha256':hashlib.sha256(' '.join(instruction.split()).encode()).hexdigest()}

    async def confirm_existing_background(self, task_id, confirmed):
        """Record the user's one precise choice; no capture, generation, or queue work."""
        self._history_guard(task_ids=[task_id])
        if confirmed is not True:
            raise HTTPException(422,'EXISTING_BACKGROUND_CONFIRMATION_REQUIRED')
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state)
            basis=await asyncio.to_thread(self._existing_background_basis,state,task_id,verify_media=True)
            def save(current):
                live=self._existing_background_basis(current,task_id,verify_media=False)
                if live!=basis:
                    raise HTTPException(409,'EXISTING_BACKGROUND_EVIDENCE_CHANGED')
                task=find(current,'tasks',task_id);production=task['context']['production']
                previous=production.get('existing_background_adoption')
                if previous:
                    if previous.get('status')!='PENDING_CAPTURE' or previous.get('basis')!=basis:
                        raise HTTPException(409,'EXISTING_BACKGROUND_CONFIRMATION_CHANGED')
                    return previous
                confirmation_id=new_id('existing-bg-consent');execution_id=uuid.uuid4().hex
                material={'action':'adopt_approved_existing_image','execution_id':execution_id,
                    'confirmation_id':confirmation_id,'task_id':task_id,'prompt_id':basis['prompt_id'],
                    'original_execution_id':basis['execution_id'],'original_prompt_turn_key':basis['original_turn'],
                    'adopted_turn_key':basis['adopted_turn'],'instruction_sha256':basis['instruction_sha256'],
                    'conversation_url':basis['conversation']}
                identity=hashlib.sha256(json.dumps(material,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
                binding={**basis,'decision':'ADOPT_EXISTING_IMAGE','confirmation_id':confirmation_id,
                    'export_execution_id':execution_id,'export_identity':identity,
                    'original_execution_id':basis['execution_id'],'original_prompt_turn_key':basis['original_turn'],
                    'adopted_turn_key':basis['adopted_turn'],'conversation_url':basis['conversation']}
                record={'status':'PENDING_CAPTURE','confirmation_id':confirmation_id,'basis':basis,
                    'binding':binding,'original_turn':basis['original_turn'],'adopted_turn':basis['adopted_turn'],
                    'decision':'ADOPT_EXISTING_IMAGE','authority':'EXPLICIT_USER_CHOICE','created_at':now(),'paid_requests':0,
                    'capture_handler_sha256':file_hash(Path(desktop.__file__)),
                    'export_request_path':str(Path(self.settings.storage_root).resolve()/'rpa/existing_image_adoptions'/task_id/execution_id/'background_image_request.json')}
                production['existing_background_adoption']=record
                audit(current,'production.existing_background_confirmed',record['confirmation_id'],
                    '本人采纳后续独立对话图片作为当前背景；保留原请求结果与费用账本，不重新生成',task_id)
                return record
            record=await asyncio.to_thread(self.repository.mutate,save)
        return {'status':'PENDING_CAPTURE','task_id':task_id,'confirmation_id':record['confirmation_id'],'paid_requests':0}

    def _existing_background_capture_plan(self,state,task):
        """Read-only one-click plan for the user's single independent image choice."""
        record=task.get('context',{}).get('production',{}).get('existing_background_adoption')
        if not record or task.get('id')!=EXISTING_BACKGROUND_TARGET['task_id']:
            return None
        if record.get('status')=='CONSUMED':
            return None
        fallback={'status':'WAITING_MANUAL','can_auto_repair':False,'action':'NONE',
            'task_id':task['id'],'stage':'background','paid_requests':0,
            'message':'已保存本人采纳选择；原票据或审核证据变化，保留全部记录并等待核对。'}
        try:
            if record.get('verification_error'):
                retry=self._existing_background_local_retry_plan(state,task,record)
                return retry or {**fallback,'error_code':record['verification_error'],
                    'message':'独立图片登记核验未通过；保留回执，不自动重复采集或生成。'}
            if (record.get('status')!='PENDING_CAPTURE' or record.get('decision')!='ADOPT_EXISTING_IMAGE'
                    or record.get('authority')!='EXPLICIT_USER_CHOICE' or not record.get('confirmation_id')):
                return fallback
            basis=self._existing_background_basis(state,task['id'])
            binding=record.get('binding') or {}
            if record.get('basis')!=basis or any(binding.get(k)!=v for k,v in basis.items()):
                return fallback
            execution=binding['export_execution_id']
            if not isinstance(execution,str) or len(execution)!=32 or any(c not in '0123456789abcdef' for c in execution):
                return fallback
            material={'action':'adopt_approved_existing_image','execution_id':execution,
                'confirmation_id':record['confirmation_id'],'task_id':task['id'],'prompt_id':basis['prompt_id'],
                'original_execution_id':basis['execution_id'],'original_prompt_turn_key':basis['original_turn'],
                'adopted_turn_key':basis['adopted_turn'],'instruction_sha256':basis['instruction_sha256'],
                'conversation_url':basis['conversation']}
            identity=hashlib.sha256(json.dumps(material,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
            extra={'decision':'ADOPT_EXISTING_IMAGE','confirmation_id':record['confirmation_id'],
                'original_execution_id':basis['execution_id'],'original_prompt_turn_key':basis['original_turn'],
                'adopted_turn_key':basis['adopted_turn'],'conversation_url':basis['conversation'],'export_identity':identity}
            expected_path=Path(self.settings.storage_root).resolve()/'rpa/existing_image_adoptions'/task['id']/execution/'background_image_request.json'
            if (execution==basis['execution_id'] or any(binding.get(k)!=v for k,v in extra.items())
                    or record.get('export_request_path')!=str(expected_path)):
                return fallback
            claim=Path(self.settings.storage_root)/'rpa/rpa_queue'/(execution+'.claim.json')
            ticket=claim.with_name(execution+'.json')
            response_path=expected_path.parent/'rpa_response.json'
            if (claim.exists() or claim.is_symlink() or ticket.exists() or ticket.is_symlink()
                    or response_path.exists() or response_path.is_symlink()):
                if response_path.is_symlink():return fallback
                if response_path.is_file():
                    response=json.loads(response_path.read_text())
                    if response.get('status')!='READY':
                        return {**fallback,'error_code':'EXISTING_BACKGROUND_CAPTURE_UNCONFIRMED',
                            'message':'独立图片核验未确认；保留回执，不自动重复采集。'}
                return {'status':'RUNNING','can_auto_repair':False,'action':'NONE',
                    'task_id':task['id'],'stage':'background','run_id':basis['run_id'],'paid_requests':0,
                    'message':'独立图片核验已领取或等待登记；不重复提交。'}
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'ADOPT_EXISTING_BACKGROUND',
                'task_id':task['id'],'stage':'background','run_id':basis['run_id'],
                'confirmation_id':record['confirmation_id'],'prompt_id':basis['prompt_id'],'paid_requests':0,
                'message':'本人已选择后续独立对话图片；仅核验并提取该图片，不重新生成，原请求记录保留。'}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError):
            return fallback

    def _existing_background_local_retry_plan(self,state,task,record,*,verify_media=False):
        """Permit one local-only replay after the target-ledger selection fix."""
        from app.integrations.existing_background_adoption import LEDGER_SELECTION_POLICY,validate_adoption,capture_original_ledger
        if (record.get('status')!='PENDING_CAPTURE' or record.get('verification_error')!='EXISTING_BACKGROUND_VALIDATION_FAILED'
                or LEDGER_SELECTION_POLICY!='target-authorization-first-v1'):
            return None
        try:
            basis=self._existing_background_basis(state,task['id'],verify_media=verify_media)
            if basis!=record.get('basis') or record.get('decision')!='ADOPT_EXISTING_IMAGE' or record.get('authority')!='EXPLICIT_USER_CHOICE':
                return None
            binding=record['binding']; directory=Path(record['export_request_path']).parent
            expected=Path(self.settings.storage_root).resolve()/'rpa/existing_image_adoptions'/task['id']/binding['export_execution_id']
            if directory.is_symlink() or directory.resolve()!=expected:return None
            response_path=directory/'rpa_response.json';image=directory/'adopted_background.png'
            if any(p.is_symlink() or not p.is_file() for p in (response_path,image)):return None
            response=json.loads(response_path.read_text())
            if (response.get('status')!='READY' or response.get('capture_handler_sha256')!=record.get('capture_handler_sha256')
                    or response.get('capture_policy')!='approved-existing-turn-pair-capture-v1'):
                return None
            original=bound_download_proof(self.settings,state,task,find(state,'runs',basis['run_id']))
            verified=validate_adoption(binding,original,response,image)
            capture_original_ledger(self.settings.storage_root,original)
            allowed={'binding':binding,'original':original,'export_response':response}
            if unresolved_business_tickets(self.settings.storage_root,allowed_completed_adoption=allowed):return None
            material={'policy':LEDGER_SELECTION_POLICY,'task_id':task['id'],'confirmation_id':record['confirmation_id'],
                'original_run_id':basis['run_id'],'export_execution_id':binding['export_execution_id'],
                'response_sha256':file_hash(response_path),'image_sha256':file_hash(image),'adoption_key':verified['adoption_key']}
            key=hashlib.sha256(json.dumps(material,sort_keys=True,separators=(',',':')).encode()).hexdigest()
            if any(r.get('key')==key for r in record.get('local_validation_replays',[])):
                return None
            return {'status':'READY_TO_REPAIR','can_auto_repair':True,'action':'RETRY_EXISTING_BACKGROUND_LOCAL_VALIDATION',
                'task_id':task['id'],'stage':'background','run_id':basis['run_id'],'confirmation_id':record['confirmation_id'],
                'local_replay_key':key,'paid_requests':0,
                'known_bug_id':'BG-ADOPTION-LEDGER-APPROVAL-DOC','known_bug_title':'授权目录混有审批文件导致背景登记失败',
                'repair_strategy':'只重新校验目标授权账本和已捕获图片，保留原记录并继续登记',
                'message':'已修复授权账本识别；一键只重验已捕获的同一图片并登记，不重新导出或生成。'}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError):
            return None

    async def _retry_existing_background_local_validation(self,task_id,plan):
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            record=task['context']['production'].get('existing_background_adoption') or {}
            checked=await asyncio.to_thread(self._existing_background_local_retry_plan,state,task,record,verify_media=True)
            if not checked or checked.get('local_replay_key')!=plan.get('local_replay_key'):
                raise HTTPException(409,'EXISTING_BACKGROUND_REPLAY_EVIDENCE_CHANGED')
            def save(current):
                selected=find(current,'tasks',task_id);saved=selected['context']['production']['existing_background_adoption']
                live=self._existing_background_local_retry_plan(current,selected,saved)
                if not live or live.get('local_replay_key')!=checked['local_replay_key']:
                    raise HTTPException(409,'EXISTING_BACKGROUND_REPLAY_EVIDENCE_CHANGED')
                saved.setdefault('verification_error_history',[]).append({'error_code':saved['verification_error'],'preserved_at':now()})
                saved.pop('verification_error')
                saved.setdefault('local_validation_replays',[]).append({'key':checked['local_replay_key'],
                    'policy':'target-authorization-first-v1','status':'AUTHORIZED','authorized_at':now(),'paid_requests':0})
                audit(current,'production.existing_background_local_replay',saved['confirmation_id'],
                    '重新核验原已捕获图片及原授权账本；不重导、不重发、不更改原失败',task_id)
            await asyncio.to_thread(self.repository.mutate,save)
        return {'accepted':True,'status':'WAITING_CAPTURE','task_id':task_id,'run_id':checked['run_id'],
            'confirmation_id':checked['confirmation_id'],'paid_requests':0,
            'message':'已登记同一图片的本地核验；不重新导出或生成。'}

    def _existing_background_consumer_ready(self):
        from app.integrations.shadowbot_runtime_repair import ShadowbotLocalClient, _accepted_empty_name_consumer
        from app.integrations.shadowbot_runtime_repair import APP_ID,APP_NAME
        state=ShadowbotLocalClient().request('GET','/api/v1/system/state')
        slot=state.get('task') or {};running=slot.get('running');queue_length=slot.get('queueLength')
        if (state.get('loggedIn') is not True or not isinstance(running,dict)
                or running.get('appId')!=APP_ID or running.get('appName') not in {APP_NAME,''}
                or str(running.get('status','')).lower()!='running'
                or type(queue_length) is not int or queue_length!=0):
            return False
        receipt=Path(self.settings.storage_root)/'rpa/consumer-repair.json'
        return bool(_accepted_empty_name_consumer(running,receipt,Path(__file__).resolve().parents[3],allow_named=True))

    async def _queue_existing_background_capture(self,task_id,plan):
        """Publish exactly one unpaid export ticket after rechecking the saved choice."""
        from app.integrations.existing_background_adoption import validate_capture_permission
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            check=await asyncio.to_thread(self._existing_background_capture_plan,state,task)
            if (not check or not check.get('can_auto_repair') or check.get('action')!='ADOPT_EXISTING_BACKGROUND'
                    or check.get('confirmation_id')!=plan.get('confirmation_id')):
                raise HTTPException(409,'EXISTING_BACKGROUND_PLAN_CHANGED')
            basis=await asyncio.to_thread(self._existing_background_basis,state,task_id,verify_media=True)
            record=task['context']['production']['existing_background_adoption'];binding=record['binding']
            if (basis!=record['basis'] or record.get('capture_handler_sha256')!=file_hash(Path(desktop.__file__))
                    or not record['capture_handler_sha256'].startswith(desktop.HANDLER_FINGERPRINT)):
                raise HTTPException(409,'EXISTING_BACKGROUND_EVIDENCE_CHANGED')
            original=await asyncio.to_thread(bound_download_proof,self.settings,state,task,find(state,'runs',basis['run_id']))
            blocked=await asyncio.to_thread(unresolved_business_tickets,self.settings.storage_root,
                allowed_system_presubmit=original,require_recovery_permit=False)
            if blocked:
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':blocked,'paid_requests':0}
            if not await asyncio.to_thread(self._existing_background_consumer_ready):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'EXISTING_BACKGROUND_CONSUMER_NOT_RUNNING','paid_requests':0}
            original_path,old_request=desktop.read_request(Path(basis['request_path']))
            directory=Path(record['export_request_path']).parent
            root=Path(self.settings.storage_root).resolve();queue=root/'rpa/rpa_queue'
            if (directory.resolve()!=root/'rpa/existing_image_adoptions'/task_id/binding['export_execution_id']
                    or any(p.is_symlink() for p in (root/'rpa',root/'rpa/existing_image_adoptions',directory.parent,queue))
                    or not queue.is_dir()):
                raise HTTPException(409,'EXISTING_BACKGROUND_OUTPUT_BOUNDARY')
            request=desktop.build_approved_existing_image_request(binding,original_path,old_request['instruction'],directory)
            if request.get('identity')!=binding['export_identity']:
                raise HTTPException(409,'EXISTING_BACKGROUND_IDENTITY_CHANGED')
            directory.mkdir(parents=True,exist_ok=False)
            def write_new(path,value):
                raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
                fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'wb') as handle:
                    handle.write(raw);handle.flush();os.fsync(handle.fileno())
                return hashlib.sha256(raw).hexdigest()
            request_path=directory/'background_image_request.json';request_sha=write_new(request_path,request)
            permit={'schema':'factory.approved-existing-image-permit.v1','action':'adopt_approved_existing_image',
                **{k:request[k] for k in ('identity','execution_id','confirmation_id','task_id','prompt_id')},
                'binding':binding,'request_sha256':request_sha,'paid_requests':0}
            permit_path=directory/'approved_existing_image_permit.json';write_new(permit_path,permit)
            validate_capture_permission(request_path,permit_path,binding)
            fresh=await asyncio.to_thread(self.repository.state);selected=find(fresh,'tasks',task_id)
            if (self._existing_background_capture_plan(fresh,selected)!=check
                    or await asyncio.to_thread(unresolved_business_tickets,self.settings.storage_root,
                        allowed_system_presubmit=original,require_recovery_permit=False)):
                raise HTTPException(409,'EXISTING_BACKGROUND_EVIDENCE_CHANGED')
            ticket={'action':'adopt_approved_existing_image',**{k:request[k] for k in
                ('identity','execution_id','confirmation_id','task_id','prompt_id')},'request_path':str(request_path)}
            temporary=queue/('.'+binding['export_execution_id']+'.'+uuid.uuid4().hex+'.tmp')
            write_new(temporary,ticket)
            try:
                os.link(temporary,queue/(binding['export_execution_id']+'.json'))
            finally:
                temporary.unlink(missing_ok=True)
        return {'accepted':True,'status':'WAITING_CAPTURE','task_id':task_id,
            'execution_id':binding['export_execution_id'],'confirmation_id':record['confirmation_id'],
            'paid_requests':0,'message':'已登记独立图片核验请求；不重新生成，原失败票据和费用账本保留。'}

    async def _resume_existing_background_adoption(self,task_id):
        """Verify the independent capture, register it, and requeue its original batch."""
        if self.repository.execution_disabled(task_id):
            return {"accepted": False, "code": "HISTORY_RETIRED"}
        from app.integrations.existing_background_adoption import validate_adoption,capture_original_ledger
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state);task=find(state,'tasks',task_id)
            record=task.get('context',{}).get('production',{}).get('existing_background_adoption') or {}
            if record.get('status')!='PENDING_CAPTURE':return {'accepted':False,'status':'WAITING_MANUAL'}
            policy={**DEFAULT_POLICY,**state.get('settings',{}).get('production_policy',{})}
            if not policy.get('auto_advance') or not policy.get('auto_resume'):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'AUTO_ADVANCE_DISABLED'}
            binding=record['binding'];directory=Path(record['export_request_path']).parent
            response_path=directory/'rpa_response.json';image_path=directory/'adopted_background.png'
            if (not response_path.is_file() or response_path.is_symlink() or not image_path.is_file()
                    or image_path.is_symlink() or directory.is_symlink()):
                return {'accepted':False,'status':'WAITING_CAPTURE'}
            raw=response_path.read_bytes();response=json.loads(raw);response_sha=hashlib.sha256(raw).hexdigest()
            if response.get('status')!='READY':
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'EXISTING_BACKGROUND_CAPTURE_UNCONFIRMED'}
            basis=await asyncio.to_thread(self._existing_background_basis,state,task_id,verify_media=True)
            if basis!=record.get('basis'):
                raise HTTPException(409,'EXISTING_BACKGROUND_EVIDENCE_CHANGED')
            if (response.get('capture_handler_sha256')!=record.get('capture_handler_sha256')
                    or response.get('capture_policy')!='approved-existing-turn-pair-capture-v1'):
                raise HTTPException(409,'EXISTING_BACKGROUND_CAPTURE_PRODUCER_CHANGED')
            original=await asyncio.to_thread(bound_download_proof,self.settings,state,task,find(state,'runs',basis['run_id']))
            verified=await asyncio.to_thread(validate_adoption,binding,original,response,image_path)
            allowed={'binding':binding,'original':original,'export_response':response}
            blocked=await asyncio.to_thread(unresolved_business_tickets,self.settings.storage_root,allowed_completed_adoption=allowed)
            if blocked:raise HTTPException(409,blocked)
            ledger_raw,ledger_entry_sha=await asyncio.to_thread(capture_original_ledger,self.settings.storage_root,original)
            snapshot=directory/'original-ledger-snapshot.json'
            if snapshot.exists():
                if snapshot.is_symlink() or snapshot.read_bytes()!=ledger_raw:
                    raise HTTPException(409,'EXISTING_BACKGROUND_LEDGER_SNAPSHOT_CHANGED')
            else:
                fd=os.open(snapshot,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
                with os.fdopen(fd,'wb') as handle:
                    handle.write(ledger_raw);handle.flush();os.fsync(handle.fileno())
            capture_run_id='run-existing-image-'+binding['export_execution_id']
            def record_run(current):
                selected=find(current,'tasks',task_id)
                if (selected['context']['production'].get('existing_background_adoption')!=record
                        or self._existing_background_basis(current,task_id)!=basis):
                    raise HTTPException(409,'EXISTING_BACKGROUND_EVIDENCE_CHANGED')
                prior=next((r for r in current['runs'] if r.get('id')==capture_run_id),None)
                if prior:
                    if prior.get('task_id')!=task_id or prior.get('provider')!='FactoryExistingImageAdoption' or prior.get('status')!='success':
                        raise HTTPException(409,'EXISTING_BACKGROUND_CAPTURE_RUN_CHANGED')
                    return
                current['runs'].append({'id':capture_run_id,'task_id':task_id,'stage':'background',
                    'provider':'FactoryExistingImageAdoption','status':'success','progress':100,'created_at':now(),
                    'started_at':now(),'finished_at':now(),'logs':['已核验用户采纳的独立现有图片；未重新生成']})
            await asyncio.to_thread(self.repository.mutate,record_run)
            provenance={'confirmation_id':record['confirmation_id'],'original_run_id':basis['run_id'],
                'original_execution_id':basis['execution_id'],'export_execution_id':binding['export_execution_id'],
                'adoption_key':verified['adoption_key'],'response_path':str(response_path),'response_sha256':response_sha}
            reference={'factory_fingerprint':self._fingerprint(task,'background',basis['prompt_id']),
                'manual_external_retry':provenance}
            asset=await asyncio.to_thread(self.registry.register,task,{'path':str(image_path),
                'sha256':verified['image_sha256'],'source_system':'MANUAL_EXTERNAL_RETRY','legacy_reference':reference},
                'background',capture_run_id,prompt_id=basis['prompt_id'])
            if (asset.get('source_system')!='MANUAL_EXTERNAL_RETRY' or asset.get('sha256')!=verified['image_sha256']
                    or asset.get('legacy_reference',{}).get('manual_external_retry')!=provenance):
                raise HTTPException(409,'EXISTING_BACKGROUND_REGISTERED_ASSET_CHANGED')
            resolution={'schema':'factory.manual-external-retry-resolution.v1','original_run_id':basis['run_id'],
                'original_execution_id':basis['execution_id'],'export_execution_id':binding['export_execution_id'],
                'image_asset_id':asset['id'],'image_sha256':asset['sha256'],'adoption_key':verified['adoption_key'],
                'response_path':str(response_path),'response_sha256':response_sha,
                'ledger_snapshot_path':str(snapshot),'ledger_snapshot_sha256':hashlib.sha256(ledger_raw).hexdigest(),
                'ledger_entry_sha256':ledger_entry_sha,'validated_at':now()}
            def commit(current):
                selected=find(current,'tasks',task_id);production=selected['context']['production']
                if (production.get('existing_background_adoption')!=record
                        or self._existing_background_basis(current,task_id)!=basis
                        or file_hash(response_path)!=response_sha or file_hash(image_path)!=asset['sha256']
                        or validate_adoption(binding,original,response,image_path)!=verified):
                    raise HTTPException(409,'EXISTING_BACKGROUND_EVIDENCE_CHANGED')
                saved=find(current,'assets',asset['id'])
                if (saved.get('source_system')!='MANUAL_EXTERNAL_RETRY' or saved.get('sha256')!=asset['sha256']
                        or saved.get('legacy_reference',{}).get('manual_external_retry')!=provenance):
                    raise HTTPException(409,'EXISTING_BACKGROUND_REGISTERED_ASSET_CHANGED')
                raw_now,entry_now=capture_original_ledger(self.settings.storage_root,original)
                if (raw_now!=ledger_raw or entry_now!=ledger_entry_sha
                        or unresolved_business_tickets(self.settings.storage_root,allowed_completed_adoption=allowed)):
                    raise HTTPException(409,'EXISTING_BACKGROUND_LEDGER_CHANGED')
                group=self._serial_active(current);refusal=group.get('last_error') or {}
                if refusal and refusal.get('code') not in {'UNKNOWN_EXTERNAL_REQUEST','UNKNOWN_EXTERNAL_RESULT'}:
                    raise HTTPException(409,'PERSON_SERIAL_WAIT_CHANGED')
                if refusal:group.setdefault('last_error_history',[]).append({**group.pop('last_error'),
                    'resolution':'MANUAL_EXTERNAL_RETRY','resolved_at':now()})
                previous=production.get('bound_download_recovery',{})
                if previous.get('status')=='PENDING' and previous.get('run_id')==basis['run_id']:
                    previous.update(status='SUPERSEDED_BY_MANUAL_ADOPTION',superseded_at=now(),confirmation_id=record['confirmation_id'])
                production['existing_background_adoption'].update(status='CONSUMED',resolution=resolution,consumed_at=now())
                from app.integrations.existing_background_adoption import reconciled_existing_background
                canonical=reconciled_existing_background(current,selected,storage_root=self.settings.storage_root)
                if (not canonical or canonical.get('original_run_id')!=basis['run_id']
                        or canonical.get('image_asset_id')!=asset['id'] or canonical.get('adoption_key')!=verified['adoption_key']):
                    raise HTTPException(409,'EXISTING_BACKGROUND_RECONCILIATION_INVALID')
                production.update(requested_stage='background',requested_prompt_id=basis['prompt_id'],retry=False,automatic=True)
                production.pop('waiting',None)
                batch=find(current,'batches',basis['batch_id']);batch.update(status='QUEUED',active_task_id=None,updated_at=now())
                batch['items'][0].update(status='QUEUED',stage='background')
                selected.update(status='QUEUED',current_stage='background',updated_at=now())
                audit(current,'production.existing_background_adopted',record['confirmation_id'],
                    '采纳独立后续对话图片，原额度失败、请求及费用账本保留；继续原批次',task_id)
            await asyncio.to_thread(self.repository.mutate,commit)
        return {'accepted':True,'status':'QUEUED','task_id':task_id,'batch_id':basis['batch_id'],
            'prompt_id':basis['prompt_id'],'asset_id':asset['id'],'paid_requests':0}

    def _late_bound_background_binding(self, state, task, run, proof, *, verify_media=False):
        """Bind a download-only recovery to its original person, FIFO and batch.

        The selected request remains UNKNOWN until its completed image is
        verified. A temporary copy ignores only that exact request when checking
        the person admission; no persisted error is changed by lookup admission.
        """
        if not proof.get('late_bound_image_recovery'):
            return None
        try:
            production=task.get('context',{}).get('production',{})
            group=self._serial_active(state)
            if (not group or task.get('status') not in {'WAITING_MANUAL','WAITING_REVIEW','COLLECTED'}
                    or task.get('execution_mode')!='integration' or production.get('asset_family_deleted')
                    or run.get('task_id')!=task['id'] or run.get('id')!=production.get('active_run_id')
                    or run.get('status') not in {'failed','waiting_review'}
                    or (run.get('error_code') not in {'UNKNOWN_EXTERNAL_REQUEST','BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION'}
                        and not (run.get('error_code')=='LEGACY_STAGE_FAILED'
                            and proof.get('acknowledged_browser_frame_error')
                            and desktop.browser_frame_error(run.get('error_message'))))):
                return None
            item=group['items'][group['cursor']]
            if (item.get('task_id')!=task['id']
                    or sum(bool(item.get(k)) for k in ('ordinary_review_id','manual_review_id','automatic_videofusion_receipt_id')) != 1
                    or not self._serial_member_matches(task,item)):
                return None
            person=find(state,'assets',item['person_asset_id'])
            reference=person.get('legacy_reference',{})
            expected_statuses={'READY','approved'} if item.get('automatic_videofusion_receipt_id') else {'approved'}
            if (person.get('status') not in expected_statuses or person.get('registry_status')!='registered'
                    or len(reference.get('manifest_sha256',''))!=64):
                return None
            prompts=[p for p in state.get('prompts',[]) if p.get('id')==proof.get('prompt_id')
                     and p.get('task_id')==task['id'] and p.get('status')=='READY']
            if len(prompts)!=1 or prompts[0].get('ordinal')!=proof.get('ordinal'):
                return None
            if prompts[0]['ordinal']>1 and not self._first_composition_release_allowed(task['id'],person):
                return None
            batch=find(state,'batches',production.get('batch_id'))
            if (batch.get('task_ids')!=[task['id']] or batch.get('status') not in {'COMPLETED','COMPLETED_WITH_ERRORS'}
                    or len(batch.get('items',[]))!=1 or batch['items'][0].get('task_id')!=task['id']
                    or batch['items'][0].get('status') not in {'WAITING_MANUAL','WAITING_REVIEW','FAILED'}
                    or any(b.get('status')=='PAUSED' and task['id'] in b.get('task_ids',[]) for b in state.get('batches',[]))
                    or any(b.get('status') in {'QUEUED','RUNNING'} for b in state.get('batches',[]))
                    or any(r.get('status') in {'queued','running','verifying'} for r in state.get('runs',[]))):
                return None
            # The guard only reads these rows. Copy the two dictionaries we
            # temporarily adjust, rather than the database's large historical
            # contexts and run resource reports on every workbench poll.
            selected={**task,'context':{**task.get('context',{}),'production':{**production}}}
            own={**run,'error_code':'ACKNOWLEDGED_DOWNLOAD_LOOKUP_ONLY'}
            guarded={**state,
                'tasks':[selected if row.get('id')==task['id'] else row for row in state.get('tasks',[])],
                'runs':[own if row.get('id')==run['id'] else row for row in state.get('runs',[])]}
            if _serial_unknown_run_blocks(guarded,task['id'],self.settings.storage_root):
                return None
            waiting=selected.get('context',{}).get('production',{}).get('waiting',{})
            if (waiting.get('stage')=='background' and waiting.get('prompt_id')==proof['prompt_id']
                    and waiting.get('reason') in {'UNKNOWN_EXTERNAL_REQUEST','UNKNOWN_EXTERNAL_RESULT','EXTERNAL_RESULT_REQUIRES_CONFIRMATION'}):
                selected['context']['production'].pop('waiting',None)
            self._serial_guard(guarded,[task['id']],verify_media=verify_media)
            if verify_media and not self._person_review_approved(task['id'],person):
                return None
            return {'version':'late-bound-background-v1','task_id':task['id'],'run_id':run['id'],
                'batch_id':batch['id'],'queue_id':group['id'],'cursor':group['cursor'],
                'person_asset_id':person['id'],'rgb_sha256':item['rgb_sha256'],'alpha_sha256':item['alpha_sha256'],
                'manifest_sha256':reference['manifest_sha256'],'source_asset_id':item['source_asset_id'],
                'source_sha256':item['source_sha256'],'ordinary_review_id':item.get('ordinary_review_id'),
                **({'manual_review_id':item['manual_review_id']} if item.get('manual_review_id') else {}),
                **({'automatic_videofusion_receipt_id':item['automatic_videofusion_receipt_id']} if item.get('automatic_videofusion_receipt_id') else {}),
                'prompt_id':proof['prompt_id'],**{k:proof[k] for k in desktop.LATE_DOWNLOAD_PROOF_KEYS}}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError):
            return None

    def _late_bound_background_reused(self,state,task,run,proof):
        """Recognize only the exact completed intent another watcher queued."""
        try:
            production=task['context']['production'];intent=production.get('bound_download_recovery',{})
            binding=intent.get('late_download_binding') or {}
            if (intent.get('status')!='CONSUMED' or intent.get('run_id')!=run['id']
                    or not proof.get('completed') or not proof.get('late_bound_image_recovery')
                    or intent.get('image_sha256')!=proof.get('image_sha256')
                    or production.get('batch_id')!=binding.get('batch_id')
                    or task.get('status') not in {'QUEUED','RUNNING'}
                    or production.get('current_person_asset_id')!=binding.get('person_asset_id')
                    or production.get('requested_prompt_id') not in {None,proof.get('prompt_id')}
                    or any(binding.get(k)!=proof.get(k) for k in desktop.LATE_DOWNLOAD_PROOF_KEYS)):
                return None
            batch=find(state,'batches',binding['batch_id']);group=self._serial_active(state)
            if (batch.get('status') not in {'QUEUED','RUNNING'} or batch.get('task_ids')!=[task['id']]
                    or not group or group['id']!=binding.get('queue_id') or group['cursor']!=binding.get('cursor')):
                return None
            item=group['items'][group['cursor']]
            if any(item.get(k)!=binding.get(k) for k in ('task_id','person_asset_id','rgb_sha256','alpha_sha256',
                                                        'source_asset_id','source_sha256','ordinary_review_id','manual_review_id',
                                                        'automatic_videofusion_receipt_id')):
                return None
            person=find(state,'assets',binding['person_asset_id'])
            if person.get('legacy_reference',{}).get('manifest_sha256')!=binding.get('manifest_sha256'):
                return None
            if not any(r.get('run_id')==run['id'] and r.get('execution_id')==proof['execution_id']
                       and r.get('image_sha256')==proof['image_sha256'] and r.get('response_sha256')==proof['response_sha256']
                       for r in production.get('verified_background_results',[])):
                return None
            self._serial_guard(state,[task['id']])
            if not self._person_review_approved(task['id'],person):
                return None
            return {'accepted':True,'reused':True,'status':batch['status'],'batch_id':batch['id'],
                    'task_id':task['id'],'prompt_id':proof['prompt_id'],'paid_requests':0}
        except (HTTPException,OSError,ValueError,KeyError,TypeError,AttributeError):
            return None

    async def _resume_late_bound_background(self, task_id, run_id, proof):
        """Import a verified late download by requeueing the original batch only."""
        if self.repository.execution_disabled(task_id):
            return {"accepted": False, "code": "HISTORY_RETIRED"}
        async with self.start_lock:
            state=await asyncio.to_thread(self.repository.state)
            policy={**DEFAULT_POLICY,**state.get('settings',{}).get('production_policy',{})}
            if not policy.get('auto_advance'):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'AUTO_ADVANCE_DISABLED'}
            task=find(state,'tasks',task_id);run=find(state,'runs',run_id)
            intent=task.get('context',{}).get('production',{}).get('bound_download_recovery',{})
            actual=await asyncio.to_thread(bound_download_proof,self.settings,state,task,run)
            if not actual or not actual.get('completed') or not actual.get('late_bound_image_recovery'):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'BACKGROUND_DOWNLOAD_FILE_UNVERIFIED'}
            reused=await asyncio.to_thread(self._late_bound_background_reused,state,task,run,actual)
            if reused:
                return reused
            binding=await asyncio.to_thread(self._late_bound_background_binding,state,task,run,actual,verify_media=True)
            if not binding or intent.get('status')!='PENDING' or intent.get('late_download_binding')!=binding:
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'LATE_DOWNLOAD_IDENTITY_CHANGED'}
            if not self._external_authorization(task_id,'background').get('ready'):
                return {'accepted':False,'status':'WAITING_MANUAL','error_code':'EXTERNAL_AUTHORIZATION_REQUIRED'}
            if run.get('error_code') in {'UNKNOWN_EXTERNAL_REQUEST','LEGACY_STAGE_FAILED'}:
                await asyncio.to_thread(self._classify_verified_background_result,task_id,run_id,actual)
            def queue(current):
                task=find(current,'tasks',task_id);production=task['context']['production']
                run=find(current,'runs',run_id)
                check=bound_download_proof(self.settings,current,task,run)
                live=self._late_bound_background_binding(current,task,run,check or {})
                saved=production.get('bound_download_recovery',{})
                if (not check or not check.get('completed') or live!=binding or saved.get('status')!='PENDING'
                        or saved.get('late_download_binding')!=binding):
                    raise HTTPException(409,'LATE_DOWNLOAD_IDENTITY_CHANGED')
                group=self._serial_active(current)
                refusal=group.get('last_error') or {}
                if refusal and refusal.get('code') not in {'UNKNOWN_EXTERNAL_REQUEST','UNKNOWN_EXTERNAL_RESULT'}:
                    raise HTTPException(409,'PERSON_SERIAL_WAIT_CHANGED')
                if refusal:
                    group.setdefault('last_error_history',[]).append({**group.pop('last_error'),'resolved_by_run_id':run_id,'resolved_at':now()})
                production.update(requested_stage='background',requested_prompt_id=actual['prompt_id'],retry=False,automatic=True)
                production.pop('waiting',None)
                saved.update(status='CONSUMED',batch_id=binding['batch_id'],consumed_at=now(),image_sha256=actual['image_sha256'])
                batch=find(current,'batches',binding['batch_id'])
                batch.update(status='QUEUED',active_task_id=None,updated_at=now())
                batch['items'][0].update(status='QUEUED',stage='background')
                task.update(status='QUEUED',current_stage='background',updated_at=now())
                audit(current,'production.late_background_download_resumed',run_id,
                      '同一ACK票据唯一图片已核验；原批次原提示词续接，保留原超时与下载失败回执，未重复生成',task_id)
            await asyncio.to_thread(self.repository.mutate,queue)
            return {'accepted':True,'status':'QUEUED','task_id':task_id,'batch_id':binding['batch_id'],
                'prompt_id':actual['prompt_id'],'paid_requests':0}

    async def _recover_bound_background(self, task_id, plan):
        # Keep intent creation serial with batch creation and repeated clicks.
        async with self.start_lock:
            state = self.repository.state()
            late_binding=plan.get('late_download_binding')
            late_recovery=bool(plan.get('download_proof',{}).get('late_bound_image_recovery'))
            system_recovery = bool(plan.get('download_proof', {}).get('system_presubmit') or plan.get('download_proof', {}).get('system_send_recovery') or plan.get('download_proof', {}).get('system_recovery_completed'))
            unsupported = self._system_presubmit_recovery_unsupported(state, task_id, plan.get('download_proof', {}))
            if unsupported:
                return {**unsupported, 'accepted':False}
            if (any(b.get("status") in {'QUEUED','RUNNING'} or (b.get('status')=='PAUSED'
                    and (not (system_recovery or late_recovery) or task_id in b.get('task_ids', []))) for b in state["batches"])
                    or any(r.get("status") in {"running", "queued", "verifying"} for r in state["runs"])):
                return {"accepted": False, "status": "WAITING_QUEUE", "message": "已有真实任务运行或当前任务暂停；保留原票据，等待串行执行槽"}
            task, run = find(state, "tasks", task_id), find(state, "runs", plan["run_id"])
            if system_recovery:
                self._assert_prompt_sync_no_unknown(state, task_id)
                await asyncio.to_thread(self._serial_guard, state, [task_id])
                if _serial_unknown_run_blocks(state, task_id, self.settings.storage_root):
                    raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST：存在未确认的外部请求，不自动重发')
                if not self._external_authorization(task_id, 'background').get('ready'):
                    raise HTTPException(409, 'EXTERNAL_AUTHORIZATION_REQUIRED：当前任务背景许可未就绪')
            if task["status"] in {"COMPLETED", "CANCELLED", "REJECTED", "SKIPPED", "QUARANTINED"} or task["context"].get("production", {}).get("asset_family_deleted"):
                return {"accepted": False, "status": "BLOCKED", "message": "任务已停止；保留原回执"}
            proof = await asyncio.to_thread(bound_download_proof, self.settings, state, task, run)
            if late_recovery:
                actual_binding=await asyncio.to_thread(self._late_bound_background_binding,state,task,run,proof or {},verify_media=True)
                if not late_binding or actual_binding!=late_binding:
                    raise HTTPException(409,'LATE_DOWNLOAD_IDENTITY_CHANGED')
            if not proof or any(proof.get(k) != plan.get("download_proof", {}).get(k)
                    for k in ("request_path", "identity", "execution_id", "prompt_id", "handler_fingerprint", "system_presubmit", "system_send_recovery", "lookup_only",
                              "multiple_images_recovery",
                              "source_handler_fingerprint", "source_response_sha256", "reservation_key",
                              "reservation_authorization_id", "reservation_ledger_sha256",
                              "reconnect_turn_key", "reconnect_diagnostic_sha256")):
                raise HTTPException(409, "BACKGROUND_DOWNLOAD_EVIDENCE_CHANGED：原票据证据变化，未恢复或重新生成")
            if not proof["completed"]:
                if late_recovery:
                    blocked=await asyncio.to_thread(unresolved_business_tickets,self.settings.storage_root,
                        allowed_system_presubmit=proof,require_recovery_permit=False)
                    if blocked:
                        return {'accepted':False,'status':'WAITING_MANUAL','error_code':blocked,'paid_requests':0,
                                'message':'存在其它未确认票据；未登记原图片下载许可。'}
                if system_recovery:
                    initial_group = self._serial_active(state)
                    blocked = await asyncio.to_thread(unresolved_business_tickets, self.settings.storage_root,
                        allowed_system_presubmit=proof, require_recovery_permit=False)
                    if blocked:
                        return {'accepted':False,'status':'WAITING_MANUAL','error_code':blocked,'paid_requests':0,
                                'message':'存在其它未确认业务或原票据变化；未创建恢复意图。'}
                    fresh = await asyncio.to_thread(self.repository.state)
                    live_group = self._serial_active(fresh)
                    if (not initial_group or not live_group or live_group.get('id') != initial_group.get('id')
                            or live_group.get('cursor') != initial_group.get('cursor')
                            or live_group['items'][live_group['cursor']].get('task_id') != task_id
                            or not self._serial_member_matches(find(fresh,'tasks',task_id),live_group['items'][live_group['cursor']])
                            or _serial_unknown_run_blocks(fresh,task_id,self.settings.storage_root)
                            or any(b.get('status') in {'QUEUED','RUNNING'} or (b.get('status')=='PAUSED' and task_id in b.get('task_ids',[])) for b in fresh.get('batches',[]))
                            or any(r.get('status') in {'queued','running','verifying'} for r in fresh.get('runs',[]))
                            or not self._external_authorization(task_id,'background').get('ready')):
                        return {'accepted':False,'status':'WAITING_MANUAL','error_code':'BACKGROUND_RECOVERY_STATE_CHANGED','paid_requests':0,
                                'message':'核验期间队列、任务或许可已变化；未创建恢复意图。'}
                    self._assert_prompt_sync_no_unknown(fresh,task_id)
                    item=live_group['items'][live_group['cursor']]
                    if item.get('manual_review_id'):
                        self._manual_person_review_evidence(fresh,task_id,item['person_asset_id'],require_approved=True,verify_media=False)
                    if not blocked:
                        blocked = await asyncio.to_thread(unresolved_business_tickets, self.settings.storage_root,
                            allowed_system_presubmit=proof, require_recovery_permit=False)
                    if blocked:
                        return {'accepted':False,'status':'WAITING_MANUAL','error_code':blocked,'paid_requests':0,
                                'message':'存在其它未确认业务或原票据变化；未创建恢复意图。'}
                    intent={'status':'PENDING','run_id':plan['run_id'],'queue_id':live_group['id'],
                            'cursor':live_group['cursor'],'identity':proof['identity'],'execution_id':proof['execution_id'],
                            'prompt_id':proof['prompt_id'],'source_response_sha256':proof['source_response_sha256'],
                            'created_at':now()}
                    def save_intent(current):
                        live = self._serial_active(current)
                        if (not live or live.get('id')!=intent['queue_id'] or live.get('cursor')!=intent['cursor']
                                or live['items'][live['cursor']].get('task_id')!=task_id
                                or _serial_unknown_run_blocks(current,task_id,self.settings.storage_root)):
                            raise HTTPException(409,'BACKGROUND_RECOVERY_STATE_CHANGED')
                        self._assert_prompt_sync_no_unknown(current,task_id)
                        production=find(current,'tasks',task_id)['context'].setdefault('production',{})
                        old=production.get('system_background_recovery')
                        if old and old.get('status')=='CONSUMED':
                            raise HTTPException(409,'BACKGROUND_RECOVERY_ALREADY_CONSUMED')
                        if old and any(old.get(k)!=intent.get(k) for k in ('run_id','queue_id','cursor','identity','execution_id','prompt_id','source_response_sha256')):
                            raise HTTPException(409,'BACKGROUND_RECOVERY_INTENT_CHANGED')
                        if not old:
                            production['system_background_recovery']=intent
                            audit(current,'production.system_background_recovery',proof['execution_id'],
                                  '一键登记原系统页发送前票据；仅在原图片完成并核验后继续',task_id)
                    await asyncio.to_thread(self.repository.mutate,save_intent)
                    proof = {**proof,'recovery_run_id':plan['run_id'], 'recovery_queue_id':live_group['id'],
                             'recovery_cursor':live_group['cursor']}
                if proof.get('lookup_only'):
                    def save_download_intent(current):
                        row=find(current,'tasks',task_id);production=row.setdefault('context',{}).setdefault('production',{})
                        intent={'status':'PENDING','run_id':plan['run_id'],'identity':proof['identity'],'execution_id':proof['execution_id'],
                            'prompt_id':proof['prompt_id'],'person_asset_id':production.get('current_person_asset_id'),'requested_at':now()}
                        if late_recovery:
                            check=bound_download_proof(self.settings,current,row,find(current,'runs',plan['run_id']))
                            if self._late_bound_background_binding(current,row,find(current,'runs',plan['run_id']),check or {})!=late_binding:
                                raise HTTPException(409,'LATE_DOWNLOAD_IDENTITY_CHANGED')
                            intent['late_download_binding']=late_binding
                        old=production.get('bound_download_recovery',{})
                        if old and old.get('status')=='PENDING' and any(old.get(k)!=intent.get(k) for k in ('run_id','identity','execution_id','prompt_id','person_asset_id')):
                            raise HTTPException(409,'BOUND_DOWNLOAD_INTENT_CHANGED')
                        if not old or old.get('status')!='PENDING':production['bound_download_recovery']=intent
                        audit(current,'production.bound_download_recovery',proof['execution_id'],'一键登记原图片仅下载恢复；仅在原票据成功后自动登记合成，不重发提示词',task_id)
                    await asyncio.to_thread(self.repository.mutate,save_download_intent)
                if late_recovery:
                    fresh=await asyncio.to_thread(self.repository.state)
                    fresh_task=find(fresh,'tasks',task_id);fresh_run=find(fresh,'runs',plan['run_id'])
                    current=await asyncio.to_thread(bound_download_proof,self.settings,fresh,fresh_task,fresh_run)
                    if self._late_bound_background_binding(fresh,fresh_task,fresh_run,current or {})!=late_binding:
                        raise HTTPException(409,'LATE_DOWNLOAD_IDENTITY_CHANGED')
                    blocked=await asyncio.to_thread(unresolved_business_tickets,self.settings.storage_root,
                        allowed_system_presubmit=proof,require_recovery_permit=False)
                    if blocked:
                        return {'accepted':False,'status':'WAITING_MANUAL','error_code':blocked,'paid_requests':0,
                                'message':'核验期间出现未确认票据；未登记下载许可。'}
                await asyncio.to_thread(permit_bound_download, proof)
        if not proof["completed"]:
            if system_recovery:
                handler = getattr(self, 'rpa_runtime_repair', None)
                if not handler:
                    return {'accepted':False,'status':'WAITING_MANUAL','error_code':'RPA_RUNTIME_REPAIR_UNAVAILABLE','paid_requests':0,
                            'message':'原票据恢复意图已保存；影刀消费者不可用，不创建新的请求。'}
                try:
                    dependency = await asyncio.to_thread(handler, self.settings.storage_root, Path(__file__).resolve().parents[3],
                        task_id, expected_business_recovery=proof)
                except (OSError, ValueError, KeyError) as exc:
                    return {'accepted':False,'status':'WAITING_MANUAL','error_code':'RPA_RUNTIME_REPAIR_'+type(exc).__name__.upper(),
                            'paid_requests':0,'message':'影刀恢复未确认；保留原票据，不重复启动。'}
                if not (dependency.get('started') or dependency.get('observe_recovery') or dependency.get('ready')):
                    return {**dependency,'accepted':False,'status':'WAITING_MANUAL','paid_requests':0}
            elif proof.get('lookup_only'):
                handler=getattr(self,'rpa_runtime_repair',None)
                if not handler:raise HTTPException(409,'RPA_RUNTIME_REPAIR_UNAVAILABLE')
                if late_recovery:
                    def verify_late_download():
                        # The runtime may start the idle consumer only while the
                        # exact one-click intent, approved person, first-review,
                        # ticket, reservation and download permit remain valid.
                        # This is read-only and runs at the runtime boundary.
                        try:
                            current=self.repository.state()
                            selected=find(current,'tasks',task_id)
                            original=find(current,'runs',plan['run_id'])
                            actual=bound_download_proof(self.settings,current,selected,original)
                            saved=selected.get('context',{}).get('production',{}).get('bound_download_recovery',{})
                            expected={'status':'PENDING','run_id':plan['run_id'],
                                'identity':proof['identity'],'execution_id':proof['execution_id'],
                                'prompt_id':proof['prompt_id'],'person_asset_id':late_binding['person_asset_id'],
                                'late_download_binding':late_binding}
                            keys=(*desktop.LATE_DOWNLOAD_PROOF_KEYS,'request_path','prompt_id','ordinal',
                                  'handler_fingerprint','reservation_key','reservation_authorization_id','reservation_ledger_sha256')
                            return bool(actual and actual.get('late_bound_image_recovery') is True
                                and actual.get('lookup_only') is True and actual.get('completed') is False
                                and all(actual.get(key)==proof.get(key) for key in keys)
                                and all(saved.get(key)==value for key,value in expected.items())
                                and self._late_bound_background_binding(current,selected,original,actual,verify_media=True)==late_binding
                                and not unresolved_business_tickets(self.settings.storage_root,allowed_system_presubmit=actual))
                        except Exception:
                            return False
                    dependency=await asyncio.to_thread(handler,self.settings.storage_root,Path(__file__).resolve().parents[3],task_id,
                        expected_business_recovery=proof,verify_late_download=verify_late_download)
                else:
                    dependency=await asyncio.to_thread(handler,self.settings.storage_root,Path(__file__).resolve().parents[3],task_id,expected_business_recovery=proof)
                if not (dependency.get('started') or dependency.get('observe_recovery') or dependency.get('ready')):
                    # The polling consumer can finish before the official local
                    # API returns. Prefer exact receipt evidence over a stale
                    # consumer-readiness result; never start another worker.
                    if not proof.get('acknowledged_browser_frame_error'):
                        return {**dependency,'accepted':False}
                    saved=await asyncio.to_thread(lambda: json.loads((Path(proof['request_path']).parent/'rpa_response.json').read_text()))
                    if (any(saved.get(k)!=proof[k] for k in ('identity','execution_id'))
                            or saved.get('handler_fingerprint') != proof['handler_fingerprint']
                            or saved.get('recovery') != 'download_only' or saved.get('paid_requests') != 0
                            or saved.get('frame_recovery_claim_suffix') not in {desktop.ACK_FRAME_CLAIM_SUFFIX,desktop.ACK_REBIND_CLAIM_SUFFIX}):
                        return {**dependency,'accepted':False}
            else:
                dependency = await self._repair_rpa_dependency(task_id)
                if dependency:
                    return dependency
            deadline = time.monotonic()+55
            response_path = Path(proof["request_path"]).parent/"rpa_response.json"
            while True:
                raw = await asyncio.to_thread(response_path.read_bytes)
                response = json.loads(raw)
                if response.get("identity") != proof["identity"] or response.get("execution_id") != proof["execution_id"]:
                    raise HTTPException(409, "BACKGROUND_DOWNLOAD_RESPONSE_CHANGED")
                if response.get("status") == "completed":
                    break
                if ((response.get("handler_fingerprint") == proof["handler_fingerprint"]
                        and (not proof.get('acknowledged_browser_frame_error')
                             or hashlib.sha256(raw).hexdigest() != proof['current_response_sha256']))
                        or time.monotonic() >= deadline):
                    return {"accepted": False, "status": "WAITING_MANUAL", "paid_requests": 0,
                        "message": "原票据下载尚未完成；已保存一键恢复意图和诊断，不重新发送提示词。"}
                await asyncio.sleep(1)
        # Recheck file/hash and the current configuration before the normal stage
        # imports its completed response and the scheduler continues missing jobs.
        state = self.repository.state()
        verified = await asyncio.to_thread(bound_download_proof, self.settings, state,
            find(state, "tasks", task_id), find(state, "runs", plan["run_id"]))
        if not verified or not verified["completed"]:
            raise HTTPException(409, "BACKGROUND_DOWNLOAD_FILE_UNVERIFIED")
        if verified.get('late_bound_image_recovery'):
            outcome=await self._resume_late_bound_background(task_id,plan['run_id'],verified)
            return {**outcome,'paid_requests':0,'recovered_execution_id':proof['execution_id'],
                'message':'原票据图片已核验；仅恢复原批次和原提示词，不重新生成背景。'}
        run = find(state, "runs", plan["run_id"])
        if run.get('error_code') == 'UNKNOWN_EXTERNAL_REQUEST':
            await asyncio.to_thread(self._classify_verified_background_result, task_id, run['id'], verified)
            state = self.repository.state()
            verified = await asyncio.to_thread(bound_download_proof, self.settings, state,
                find(state, "tasks", task_id), find(state, "runs", plan["run_id"]))
            if not verified or not verified.get('completed'):
                raise HTTPException(409, "BACKGROUND_DOWNLOAD_FILE_UNVERIFIED")
        if verified.get('system_recovery_completed'):
            group = self._serial_active(state)
            if not group or group['items'][group['cursor']].get('task_id') != task_id:
                return {'accepted':False,'status':'WAITING_QUEUE','paid_requests':0,'message':'等待当前人物队列，不重新生成背景。'}
            bound = {**verified,'queue_id':group['id'],'cursor':group['cursor'],'run_id':plan['run_id']}
            outcome = await self.continue_task(task_id, stage="background", prompt_id=proof["prompt_id"], explicit=True,
                                               verified_bound_background=bound)
        else:
            outcome = await self.continue_task(task_id, stage="background", prompt_id=proof["prompt_id"], explicit=True)
        if (outcome.get('accepted') and outcome.get('batch_id') and find(state,'tasks',task_id).get('context',{}).get('production',{}).get('bound_download_recovery',{}).get('status')=='PENDING'):
            await asyncio.to_thread(self._consume_bound_download_intent,task_id,verified,outcome['batch_id'])
        return {**outcome, "paid_requests": 0, "recovered_execution_id": proof["execution_id"],
            "message": outcome.get("message", "原票据背景已下载并校验，继续登记与合成；未重复生成该背景。")}

    def _classify_verified_background_result(self, task_id, run_id, proof):
        """Archive UNKNOWN only after the exact original download is fully verified."""
        expected = {key: proof.get(key) for key in
            ('request_path', 'identity', 'execution_id', 'prompt_id', 'image_sha256', 'response_sha256')}
        def classify(state):
            task, run = find(state, 'tasks', task_id), find(state, 'runs', run_id)
            actual = bound_download_proof(self.settings, state, task, run)
            if (not actual or not actual.get('completed')
                    or any(actual.get(key) != value for key, value in expected.items())):
                raise HTTPException(409, 'BACKGROUND_DOWNLOAD_EVIDENCE_CHANGED')
            legacy_frame = (run.get('error_code') == 'LEGACY_STAGE_FAILED'
                            and desktop.browser_frame_error(run.get('error_message'))
                            and actual.get('acknowledged_browser_frame_error'))
            if run.get('error_code') != 'UNKNOWN_EXTERNAL_REQUEST' and not legacy_frame:
                if run.get('error_code') != 'BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION':
                    raise HTTPException(409, 'BACKGROUND_RUN_CLASSIFICATION_CHANGED')
                return
            production = task.setdefault('context', {}).setdefault('production', {})
            history = production.setdefault('verified_background_results', [])
            if not any(row.get('run_id') == run_id and row.get('identity') == actual['identity']
                    and row.get('execution_id') == actual['execution_id'] for row in history):
                history.append({'run_id': run_id, 'task_id': task_id, 'identity': actual['identity'],
                    'execution_id': actual['execution_id'], 'prompt_id': actual['prompt_id'],
                    'image_sha256': actual['image_sha256'], 'response_sha256': actual['response_sha256'],
                    'original_status': run.get('status'), 'original_error_code': run.get('error_code'),
                    'original_error_message': run.get('error_message'), 'verified_at': now()})
            run.update(error_code='BACKGROUND_RESULT_VERIFIED_PENDING_CONTINUATION',
                error_message='原未知请求已由同一票据、已完成下载回执与图片哈希核验；等待登记背景并继续合成。')
            run.setdefault('logs', []).append('一键修复已核验原背景票据与图片哈希；保留原 UNKNOWN_EXTERNAL_REQUEST 历史，未重发外部请求。')
            waiting = production.get('waiting', {})
            if (waiting.get('stage') == 'background' and waiting.get('prompt_id') == actual['prompt_id']
                    and waiting.get('reason') in {'UNKNOWN_EXTERNAL_REQUEST', 'EXTERNAL_RESULT_REQUIRES_CONFIRMATION'}):
                production.pop('waiting', None)
            audit(state, 'production.background_result_verified', run_id,
                '原背景下载票据、响应身份和图片 SHA-256 已核验；归档 UNKNOWN 并继续当前背景合成，未重发请求', task_id)
        return self.repository.mutate(classify)

    async def _restore_rpa_probe_only(self, task_id, *, expected_probe_recheck=None):
        """Verify the existing consumer without resuming a failed task."""
        async with self.start_lock:
            current = await asyncio.to_thread(self.repair_plan, task_id)
            if current.get('action') != 'RESTORE_RPA_PROBE_ONLY' or not current.get('can_auto_repair'):
                return {'accepted':False,'status':'WAITING_MANUAL','paid_requests':0,
                        'message':'影刀或任务状态已变化；未启动消费者，也未恢复生产。'}
            if (current.get('probe_recheck_of') or expected_probe_recheck is not None) and current.get('probe_recheck_of') != expected_probe_recheck:
                raise HTTPException(409, 'RPA_PROBE_RECHECK_PLAN_CHANGED')
            handler = getattr(self, 'rpa_runtime_repair', None)
            if not handler:
                return {'accepted':False,'status':'WAITING_MANUAL','paid_requests':0,
                        'error_code':'RPA_RUNTIME_REPAIR_UNAVAILABLE','message':'影刀本机恢复不可用；人物状态保持不变。'}
            try:
                legacy_root = self.settings.legacy_video_auto_root
                config_path = legacy_root / 'config.yaml'
                prepare = lambda **options: prepare_probe_for_consumer(self.settings.storage_root, config_path,
                                                               legacy_root / 'shadowbot_chatgpt.py', explicit_recheck_of=expected_probe_recheck, **options)
                outcome = await asyncio.to_thread(handler, self.settings.storage_root,
                    Path(__file__).resolve().parents[3], task_id, probe_only=True, prepare_probe=prepare)
            except (OSError, ValueError, KeyError) as exc:
                outcome = {'error_code':'RPA_RUNTIME_REPAIR_'+type(exc).__name__.upper(),
                           'message':'影刀本机恢复未确认；未重新发送业务请求。'}
            # A running consumer can finish the same unpaid probe; do not start
            # another, and never issue production continuation from this path.
            wait = outcome.get('started') or outcome.get('observe_probe') or outcome.get('error_code') == 'RPA_TASK_ALREADY_RUNNING'
            deadline = time.monotonic() + (95 if wait else 0)
            while True:
                probe = await asyncio.to_thread(probe_status, self.settings.storage_root)
                try:
                    same_chat = await asyncio.to_thread(probe_matches_config, self.settings.storage_root,
                                                        self.settings.legacy_video_auto_root / 'config.yaml')
                except (OSError, ValueError, KeyError, TypeError):
                    same_chat = False
                if probe.get('status') == 'READY' and same_chat:
                    self.readiness.cached = None
                    return {'accepted':False,'status':'READY','paid_requests':0,'dependency_repair':outcome,
                            'message':'影刀已领取无付费探针；人物失败状态保持不变，未启动背景生产。'}
                terminal_probe_errors = {'CHATGPT_VERIFICATION_REQUIRED', 'CHATGPT_LIMIT_REACHED', 'CHATGPT_IMAGE_LIMIT_REACHED', 'CHATGPT_LOGIN_REQUIRED',
                    'CHATGPT_PAGE_ERROR', 'CHATGPT_EXISTING_DRAFT', 'CHATGPT_COMPOSER_UNVERIFIED',
                    'CHATGPT_COMPOSER_AMBIGUOUS', 'CHATGPT_EDITOR_DISABLED'}
                if same_chat and (probe.get('status') == 'ERROR' or str(probe.get('error_code') or '').upper() in terminal_probe_errors):
                    return {'accepted':False,'status':'WAITING_MANUAL','paid_requests':0,'dependency_repair':outcome,
                            'error_code':probe.get('error_code') or 'RPA_PROBE_EVIDENCE_INVALID',
                            'message':probe.get('message', '影刀探针状态未确认') + '；人物状态与原业务请求保持不变。'}
                if time.monotonic() >= deadline or (not same_chat and not outcome.get('started')):
                    return {'accepted':False,'status':'WAITING_MANUAL','paid_requests':0,'dependency_repair':outcome,
                            'error_code':outcome.get('error_code') or ('RPA_FIXED_CHAT_CHANGED' if not same_chat else None) or probe.get('error_code') or 'RPA_PROBE_UNCONFIRMED',
                            'message':(probe.get('message') if probe.get('error_code') in {'RPA_PROBE_SYSTEM_PAGE_RETRY_EXHAUSTED', 'CHATGPT_PAGE_LOADING', 'CHATGPT_PROBE_RECHECK_REQUIRED'}
                                       else outcome.get('message', '影刀探针尚未确认')) + '；人物状态与原业务请求保持不变。'}
                await asyncio.sleep(1)

    async def _repair_rpa_dependency(self, task_id, *, active_batch_id=None, expected_probe_recheck=None):
        handler = getattr(self, "rpa_runtime_repair", None)
        if not handler or self.policy().get("background_strategy") != "chatgpt_rpa":
            return None
        # Inspect persisted status without creating an unguarded replacement
        # probe. The consumer repair prepares it only after queue checks.
        self.readiness.cached = None
        missing = await self._future_background_dependency_checks(task_id, refresh=False)
        if not missing:
            try:
                same_chat = await asyncio.to_thread(probe_matches_config, self.settings.storage_root,
                    self.settings.legacy_video_auto_root / 'config.yaml')
            except (OSError, ValueError, KeyError, TypeError):
                same_chat = False
            if same_chat:
                return None
            missing = [{'name':'RPA', 'status':'WAITING_MANUAL', 'message':'固定对话已更改或探针身份未确认'}]
        outcome = {}
        if all(row["name"] == "RPA" for row in missing):
            state = self.repository.state()
            if any(row.get('stage') == 'background' and str(row.get('error_code', '')).startswith('UNKNOWN_EXTERNAL')
                   and not _resolved_adoption_run(state, row, self.settings.storage_root) for row in state.get('runs', [])):
                outcome = {'error_code':'UNKNOWN_EXTERNAL_REQUEST',
                    'message':'背景外部请求结果未知；保留原票据，未启动消费者或重发请求'}
            elif any(row.get('status') in {'queued', 'running', 'verifying'} for row in state.get('runs', [])) or any(
                    row.get('status') in {'QUEUED', 'RUNNING'} and not (active_batch_id and row.get('id')==active_batch_id
                        and row.get('task_ids')==[task_id] and row.get('active_task_id')==task_id) for row in state.get('batches', [])):
                outcome = {'error_code':'RPA_TASK_ALREADY_RUNNING',
                    'message':'生产任务仍在运行；保留原票据，不并行启动消费者'}
            else:
                try:
                    legacy_root = self.settings.legacy_video_auto_root
                    prepare = lambda **options: prepare_probe_for_consumer(self.settings.storage_root,
                        legacy_root / 'config.yaml', legacy_root / 'shadowbot_chatgpt.py',
                        explicit_recheck_of=expected_probe_recheck, **options)
                    outcome = await asyncio.to_thread(handler, self.settings.storage_root,
                        Path(__file__).resolve().parents[3], task_id, probe_only=True, prepare_probe=prepare)
                except (OSError, ValueError, KeyError) as exc:
                    outcome = {"error_code": "RPA_RUNTIME_REPAIR_"+type(exc).__name__.upper(),
                        "message": "影刀本机恢复未确认；保留窗口与原队列，不重复启动"}
            deadline = time.monotonic()+25
            while outcome.get("started") or outcome.get("observe_probe"):
                self.readiness.cached = None
                missing = await self._future_background_dependency_checks(task_id, refresh=False)
                if not missing:
                    try:
                        same_chat = await asyncio.to_thread(probe_matches_config, self.settings.storage_root,
                            self.settings.legacy_video_auto_root / 'config.yaml')
                    except (OSError, ValueError, KeyError, TypeError):
                        same_chat = False
                    if same_chat:
                        return None
                    missing = [{'name':'RPA', 'status':'WAITING_MANUAL', 'message':'固定对话已更改或探针身份未确认'}]
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(1)
        message = outcome.get("message", "背景依赖尚未就绪") + "；" + "；".join(row.get("message", row["name"]) for row in missing)
        self._wait(task_id, "DEPENDENCY_NOT_READY", "background", message)
        return {"accepted": False, "status": "WAITING_MANUAL", "error_code": outcome.get("error_code", "DEPENDENCY_NOT_READY"),
            "known_bug_id": "BG-RPA-CONSUMER", "known_bug_title": "影刀消费者未运行或未连接固定对话",
            "repair_strategy": "启动已核验的 Factory 主流程并核验无付费探针", "dependency_repair": outcome,
            "message": message}

    def _reconcile_saved_prompt_response(self, state, task):
        """Validate and register an already-saved prompt_response.json with zero external requests."""
        import importlib.util
        import sys

        task_id = task["id"]
        task_ctx = (task.get("context") or {}).get("task_context") or {}
        if not task_ctx.get("context_id"):
            return None
        source = next((a for a in reversed(state.get("assets", []))
                       if a.get("task_id") == task_id and a.get("type") == "source"
                       and a.get("registry_status") == "registered" and a.get("sha256")), None)
        if not source:
            return None
        root = Path(self.settings.storage_root).resolve()
        project_id = task.get("project_id") or "proj-local"
        cache_root = (root / "projects" / project_id / "tasks" / task_id
                      / "metadata" / "production" / "shared" / "prompt" / "cache").resolve()
        if not cache_root.is_relative_to(root) or not cache_root.is_dir():
            return None
        prompts_mod_path = (Path(self.settings.legacy_video_auto_root) / "prompts.py").resolve()
        if not prompts_mod_path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("_studio_reconcile_prompts", str(prompts_mod_path))
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        legacy_dir = str(prompts_mod_path.parent)
        added_sys_path = legacy_dir not in sys.path
        if added_sys_path:
            sys.path.insert(0, legacy_dir)
        try:
            spec.loader.exec_module(mod)
        finally:
            if added_sys_path and legacy_dir in sys.path:
                sys.path.remove(legacy_dir)

        unknown_prompt_runs = [
            r for r in state.get("runs", [])
            if r.get("task_id") == task_id and r.get("stage") == "prompt"
            and r.get("provider") == "LegacyPromptAdapter"
            and r.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST"
        ]
        if not unknown_prompt_runs:
            return None
        latest_run_id = unknown_prompt_runs[-1]["id"]

        for resp_path in sorted(cache_root.glob("*/prompt_response.json"), reverse=True):
            req_path = resp_path.with_name("prompt_request.json")
            if not resp_path.resolve().is_relative_to(root) or not req_path.is_file():
                continue
            try:
                req_data = json.loads(req_path.read_text(encoding="utf-8"))
                resp_data = json.loads(resp_path.read_text(encoding="utf-8"))
                identity = resp_data.get("identity") or {}
                if (req_data.get("status") != "response_saved"
                        or req_data.get("identity") != identity
                        or identity.get("context_id") != task_ctx.get("context_id")
                        or identity.get("source_sha256") != source["sha256"]):
                    continue
                observations, jobs = mod._validate_response(resp_data["response"], identity["planning_options"])
            except Exception:
                continue
            cache_dir = resp_path.parent
            cache_id = cache_dir.name
            prompts_json_path = cache_dir / "prompts.json"
            if not prompts_json_path.is_file():
                prompts_payload = {
                    "identity": identity,
                    "context": {k: task_ctx.get(k) for k in ("task_id", "context_id", "country", "keyword", "product_id", "video_id", "source_document", "source_row") if k in task_ctx},
                    "method": "vision_api",
                    "model": identity.get("model", ""),
                    "endpoint": identity.get("endpoint", ""),
                    "visual_observations": observations,
                    "contact_sheet": str(cache_dir / "prompt_contact_sheet.jpg"),
                    "limitation": "Observations are model interpretations of sampled frames, not complete video verification.",
                    "jobs": jobs,
                }
                mod.save_json(prompts_json_path, prompts_payload)
            records_dir = cache_dir / "records"
            records_dir.mkdir(parents=True, exist_ok=True)
            records = []
            for job in jobs:
                rec_payload = {
                    "task_id": task_id,
                    "context_id": task_ctx.get("context_id", ""),
                    "country": task_ctx.get("country", task.get("country", "")),
                    "keyword": task_ctx.get("keyword", task.get("keyword", "")),
                    "product_id": task_ctx.get("product_id", task.get("product_id", "")),
                    "video_id": task_ctx.get("video_id", ""),
                    "source_document": task_ctx.get("source_document", ""),
                    "source_row": task_ctx.get("source_row"),
                    "id": job["id"],
                    "scene": job["scene"],
                    "prompt": job["prompt"],
                    "negative_prompt": job["negative_prompt"],
                    "status": "READY",
                    "cache_identity": cache_id,
                }
                rec_file = records_dir / f"{job['id']}.json"
                if not rec_file.is_file():
                    mod.save_json(rec_file, rec_payload)
                records.append(rec_payload)

            resp_sha = file_hash(resp_path)
            resolved_ids = [r["id"] for r in unknown_prompt_runs]

            def apply_reconcile(current):
                live_task = find(current, "tasks", task_id)
                live_prod = live_task.setdefault("context", {}).setdefault("production", {})
                added = 0
                for rec in records:
                    fp = hashlib.sha256(json.dumps(
                        {k: rec.get(k) for k in ("cache_identity", "id", "prompt", "negative_prompt")},
                        sort_keys=True,
                    ).encode()).hexdigest()
                    if any(p["task_id"] == task_id and p.get("fingerprint") == fp for p in current["prompts"]):
                        continue
                    current["prompts"].append({
                        "id": new_id("prompt"), "task_id": task_id, "prompt": rec["prompt"],
                        "negative_prompt": rec["negative_prompt"], "provider": "chatgpt_rpa",
                        "scene_type": rec.get("scene", ""), "style": "", "lighting": "", "color": "",
                        "aspect_ratio": "9:16", "created_at": now(), "ordinal": int(rec["id"][2:]),
                        "status": "READY", "processing_run_id": latest_run_id, "fingerprint": fp,
                    })
                    added += 1
                live_prod["reconciled_prompt_response"] = {
                    "status": "RECONCILED",
                    "cache_identity": cache_id,
                    "response_sha256": resp_sha,
                    "resolved_run_ids": resolved_ids,
                    "registered_prompts": 20,
                    "added_prompts": added,
                    "paid_requests": 0,
                    "reconciled_at": now(),
                }
                live_prod.pop("waiting", None)
                live_task.update(current_stage="background", updated_at=now())
                task_stage(current, task_id, "prompt").update(status="success")
                audit(current, "production.prompt_response_reconciled", latest_run_id,
                      f"零费用核对已落盘 prompt_response.json（{cache_id[:12]}），入库 20 条提示词，未重发外部请求", task_id)
            self.repository.mutate(apply_reconcile)
            return {"cache_identity": cache_id, "response_sha256": resp_sha, "resolved_run_ids": resolved_ids}
        return None

    def _reconcile_dead_local_compose(self, task_id, run_id):
        """Mark a confirmed-dead local zero-cost compose run as interrupted."""
        def change(state):
            run = next((row for row in state["runs"] if row["id"] == run_id and row["task_id"] == task_id), None)
            if (run is None or run.get("stage") != "compose"
                    or run.get("provider") != "VideoFusionComposeAdapter"
                    or run.get("status") not in {"queued", "running"}):
                return False
            pid = run.get("pid")
            if not isinstance(pid, int) or pid <= 0:
                return False
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            except PermissionError:
                return False
            else:
                return False
            run.update(
                status="failed",
                error_code="LOCAL_EXECUTION_INTERRUPTED",
                error_message="本地合成进程已退出；保留运行记录与已验证资产，通过当前恢复流程继续",
                finished_at=now(),
            )
            audit(
                state,
                "production.dead_local_compose_reconciled",
                run_id,
                f"已核实本地零付费合成进程 PID {pid} 已退出，标记 LOCAL_EXECUTION_INTERRUPTED，允许继续",
                task_id,
            )
            return True
        return self.repository.mutate(change)

    async def reconcile_failure(self, task_id, *, _from_pending=False):
        """Reconcile an external failure without resubmitting a paid request.

        This is intentionally narrower than ``repair``.  A background or prompt
        failure may have left a verifiable prompt/background asset behind; only
        that evidence can release the saved pipeline.  Otherwise the task is
        kept in WAITING_MANUAL and the existing request remains untouched.
        """
        self._history_guard(task_ids=[task_id])
        plan = await asyncio.to_thread(self.repair_plan, task_id)
        if plan.get("status") == "RUNNING" and plan.get("stage") == "compose" and plan.get("run_id"):
            cleared = await asyncio.to_thread(self._reconcile_dead_local_compose, task_id, plan["run_id"])
            if cleared:
                plan = await asyncio.to_thread(self.repair_plan, task_id)
        if plan.get('action') == 'OPEN_PERSON_SERIAL_QUEUE' or plan.get('known_bug_id') == 'AI-UNKNOWN-REQUEST':
            return {**plan, 'accepted':False, 'reconciled':False, 'paid_requests':0}
        if plan.get("status") != "WAITING_MANUAL":
            return {**plan, "reconciled": False, "message": plan.get("message", "当前失败不属于外部回执核对")}
        state = await asyncio.to_thread(self.repository.state)
        task = find(state, "tasks", task_id)
        production = task.get("context", {}).get("production", {})
        if task.get("status") in {"CANCELLED", "REJECTED", "QUARANTINED", "SKIPPED"} or production.get("asset_family_deleted"):
            return {**plan, "reconciled": False, "message": "任务已停止或素材家族已删除；只保留历史，不会重新提交外部请求"}
        stage = plan.get("stage")
        prompt_id = (production.get("waiting", {}).get("prompt_id")
                     or production.get("external_recovery", {}).get("prompt_id")
                     or plan.get("prompt_id"))
        authorization_error = plan.get("error_code") in EXTERNAL_AUTHORIZATION_ERRORS
        if authorization_error and not _from_pending:
            self._request_external_recovery(task_id, stage, prompt_id)
        if any(batch.get("status") in ACTIVE_BATCHES and self._batch_lane(state, batch) == "production"
               for batch in state.get("batches", [])):
            return {**plan, "reconciled": False, "status": "WAITING_QUEUE", "pending_recovery": authorization_error,
                    "message": "已有生产队列正在运行；一键修复请求已保存，队列空闲且当前任务授权就绪后自动继续，不重复提交外部请求"}
        if stage == "prompt":
            ready = [row for row in state.get("prompts", []) if row.get("task_id") == task_id and row.get("status") == "READY"]
            if {row.get("ordinal") for row in ready} != set(range(1, 21)):
                reconciled_prompt = await asyncio.to_thread(self._reconcile_saved_prompt_response, state, task)
                if reconciled_prompt:
                    state = await asyncio.to_thread(self.repository.state)
                    ready = [row for row in state.get("prompts", []) if row.get("task_id") == task_id and row.get("status") == "READY"]
            if {row.get("ordinal") for row in ready} == set(range(1, 21)):
                outcome = await self.continue_task(task_id, stage="background", explicit=True)
                return {**plan, **outcome, "reconciled": True,
                        "message": outcome.get("message", "已核实 20 条提示词，继续背景阶段；未重新请求提示词")}
        if stage == "background" and prompt_id:
            background = self._asset(task_id, "background", prompt_id)
            if background and background.get("registry_status") == "registered":
                outcome = await self.continue_task(task_id, stage="compose", explicit=True)
                return {**plan, **outcome, "reconciled": True,
                        "message": outcome.get("message", "已核实已有背景文件，继续合成；未重新生成背景")}
        if authorization_error:
            authorization = self._external_authorization(task_id, stage)
            if authorization.get("ready"):
                if stage == "prompt":
                    missing = await self._future_background_dependency_checks(task_id)
                    if missing:
                        message = "背景阶段依赖尚未就绪；未提交提示词请求，完成背景依赖后自动继续。" \
                                  + "；".join(row.get("message", row["name"]) for row in missing)
                        self._wait(task_id, "DEPENDENCY_NOT_READY", "background", message)
                        return {**plan, "reconciled": False, "status": "WAITING_MANUAL", "pending_recovery": True,
                                "error_code": "DEPENDENCY_NOT_READY", "message": message}
                outcome = await self.continue_task(task_id, stage=stage, prompt_id=prompt_id, explicit=True)
                return {**plan, **outcome, "reconciled": True, "pending_recovery": False,
                        "message": outcome.get("message", "当前任务授权已核验，已继续原阶段；只提交此前未发送的请求")}
            # A verified pre-submission denial is not an unknown response.
            self._wait_external(task_id, stage, authorization, prompt_id)
            return {**plan, "accepted": False, "reconciled": True, "status": "WAITING_MANUAL",
                "pending_recovery": True, "requires_authorization": True,
                "error_code": authorization.get("error_code"),
                "message": "已匹配授权等待并保存续跑请求；" + authorization.get("error_message", "等待费用许可")}
        def save_wait(current):
            selected = find(current, "tasks", task_id)
            selected_production = selected.setdefault("context", {}).setdefault("production", {})
            selected_production["waiting"] = {"status": "WAITING_MANUAL", "reason": "EXTERNAL_RESULT_REQUIRES_CONFIRMATION",
                "stage": stage or selected.get("current_stage") or "prompt", "next_step": stage or selected.get("current_stage") or "prompt",
                "prompt_id": prompt_id,
                "message": "只读核对未发现可验证的提示词或背景文件；未重发请求、未重复计费。请完成外部对话/授权处理后再次核对。",
                "resume": "外部回执或背景文件可验证后，点击核对并继续；已完成的抠像与历史 Run 保留。", "saved_at": now()}
            selected.update(status="WAITING_MANUAL", updated_at=now())
            audit(current, "production.external_reconcile", plan.get("run_id") or new_id("reconcile"),
                "只读核对外部结果：无可验证资产，保持等待；未重发请求", task_id)
        await asyncio.to_thread(self.repository.mutate, save_wait)
        return {**plan, "reconciled": True, "status": "WAITING_MANUAL",
                "message": "只读核对完成：没有可验证的外部回执或背景文件，未重发请求；请处理外部前置条件后再次核对"}

    async def _future_background_dependency_checks(self, task_id, *, refresh=True):
        if self.policy().get("background_strategy") != "chatgpt_rpa":
            return []
        readiness = await self.readiness.check(refresh=refresh, stage="background", task_id=task_id)
        required = STAGE_REQUIREMENTS["background"]
        checks = [row for row in readiness["checks"] if row.get("name") in required]
        present = {row.get("name") for row in checks}
        checks.extend({"name": name, "status": "MISSING", "message": "背景阶段依赖未返回可验证检查结果"}
                      for name in sorted(required - present))
        return [row for row in checks if row.get("status") != "READY"]

    @staticmethod
    def business_asset(asset):
        return asset.get("legacy_reference", {}).get("execution_scope") != "TECHNICAL_VALIDATION"

    @staticmethod
    def _run_lane(run):
        return "collector" if (run or {}).get("stage") == "collector" else "production"

    def _request_lane(self, state, task_ids, stage):
        if stage is not None and stage != "collector":
            return "production"
        if not task_ids:
            return "production"
        tasks_by_id = {row["id"]: row for row in state.get("tasks", [])}
        for tid in task_ids:
            task = tasks_by_id.get(tid)
            if not task:
                return "production"
            selected = stage or self.next_stage(task)
            if selected != "collector":
                return "production"
        return "collector"

    def _batch_lane(self, state, batch):
        summary = batch.get("summary") or {}
        if isinstance(summary, dict) and summary.get("lane") in {"collector", "production"}:
            return summary["lane"]
        items = batch.get("items") or []
        if items and any(item.get("stage") not in {None, "collector"} for item in items):
            return "production"
        task_ids = batch.get("task_ids") or []
        if not task_ids:
            return "production"
        tasks_by_id = {row["id"]: row for row in state.get("tasks", [])}
        for tid in task_ids:
            task = tasks_by_id.get(tid)
            if not task:
                return "production"
            prod = (task.get("context") or {}).get("production") or {}
            req_stage = prod.get("requested_stage")
            if req_stage is not None:
                if req_stage != "collector":
                    return "production"
            elif task.get("current_stage") != "collector" or task.get("collector_result"):
                return "production"
        return "collector"

    async def start(self, task_ids, *, retry=False, stage=None, prompt_id=None, person_asset_id=None, ai_handoff_run_id=None, ai_handoff_quality_recovery_error_id=None, serial_queue_id=None, _serial_authorization_retry=None):
        if self.settings.app_mode != "integration":
            raise HTTPException(409, "INTEGRATION_MODE_REQUIRED")
        if not isinstance(task_ids, list) or not task_ids or len(task_ids) > 200 or any(not isinstance(value, str) for value in task_ids):
            raise HTTPException(422, "请选择 1–200 个已创建的正常任务")
        task_ids = list(dict.fromkeys(task_ids))
        if stage is not None and stage not in STAGE_REQUIREMENTS:
            raise HTTPException(422, "INVALID_PRODUCTION_STAGE")
        if (prompt_id or person_asset_id) and len(task_ids) != 1:
            raise HTTPException(422, "ASSET_SELECTION_REQUIRES_SINGLE_TASK")
        if stage == "background" and not prompt_id:
            raise HTTPException(422, "BACKGROUND_PROMPT_SELECTION_REQUIRED")
        if ai_handoff_run_id is not None or ai_handoff_quality_recovery_error_id is not None:
            raise HTTPException(409, 'LEGACY_CUTOUT_RECEIPT_RETIRED')
        async with self.start_lock:
            state = self.repository.state()
            self._history_guard(task_ids=task_ids, state=state)
            group = self._serial_active(state)
            self._validate_serial_authorization_retry(group, _serial_authorization_retry)
            if serial_queue_id and (not group or group['id'] != serial_queue_id):
                raise HTTPException(409, 'PERSON_SERIAL_QUEUE_CANCELLED')
            if not self._allow_duplicate_billing() and serial_queue_id and (_serial_unknown_run_blocks(state, task_ids[0],self.settings.storage_root)
                    or unresolved_business_tickets(self.settings.storage_root)):
                raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST：存在未确认外部请求或票据，不自动重发')
            request_lane = self._request_lane(state, task_ids, stage)
            if request_lane != "collector" and group and (group.get('last_error') or {}).get('code') in EXTERNAL_AUTHORIZATION_ERRORS:
                retry_intent = group.get('authorization_retry_intent') or {}
                if (serial_queue_id != group['id'] or not retry_intent or _serial_authorization_retry != retry_intent
                        or retry_intent.get('queue_id') != group['id'] or retry_intent.get('cursor') != group['cursor']
                        or retry_intent.get('error_code') != (group.get('last_error') or {}).get('code')):
                    raise HTTPException(409, 'PERSON_SERIAL_AUTHORIZATION_REQUIRES_REPAIR')
            if request_lane != "collector":
                self._serial_guard(state, task_ids)
            if any(batch["status"] in ACTIVE_BATCHES and self._batch_lane(state, batch) == request_lane and not (
                    serial_queue_id and group
                    and (group["items"][group["cursor"]].get("manual_review_id")
                         or group["items"][group["cursor"]].get("ordinary_review_id")
                         or group["items"][group["cursor"]].get("automatic_videofusion_receipt_id"))
                    and batch["status"] == "PAUSED"
                    and task_ids[0] not in batch.get("task_ids", [])
                ) for batch in state["batches"]):
                raise HTTPException(409, "BATCH_ALREADY_ACTIVE")
            external_blockers = []
            for task_id in task_ids:
                task = find(state, "tasks", task_id)
                if task["status"] == "QUARANTINED":
                    raise HTTPException(409, "COLLECTOR_QUARANTINED：采集证据不确定，已隔离且不会自动续跑或重复外部请求")
                if task["status"] == "CANCELLED":
                    raise HTTPException(409, {"code": "TASK_CANCELLED", "message": "任务已取消；不会从背景工作台重复提交生产，请创建新任务"})
                if task["context"].get("production", {}).get("asset_family_deleted"):
                    raise HTTPException(409, "ASSET_FAMILY_DELETED：素材家族已明确删除，原任务仅保留记录；不会重新生成已删除媒体，请创建新任务")
                if task["execution_mode"] != "integration":
                    raise HTTPException(409, "MOCK_TASK_NOT_ALLOWED")
                if self._legacy_cutout_requires_retirement(state, task):
                    await asyncio.to_thread(
                        self._retire_legacy_cutout_execution,
                        task_id,
                        "LEGACY_CUTOUT_START_RETIRED",
                    )
                    raise HTTPException(
                        409,
                        "VIDEOFUSION_JIANYING_QUEUE_REQUIRED：旧本地/云端/Comfy/RVM 抠像上下文已退役；请从素材入口重新进入剪映精细抠像队列。",
                    )
                selected_stage = stage or self.next_stage(task)
                if selected_stage in {"cutout", "person"}:
                    raise HTTPException(409, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED：原始视频必须通过素材入口进入剪映精细抠像队列；未创建旧抠像批次。")
                if selected_stage == "background":
                    person = self._asset(task_id, "person")
                    if person is None or not self._person_review_approved(task_id, person):
                        raise HTTPException(409, "PERSON_REVIEW_REQUIRED：先审核当前有效 RGB + Alpha 母资产，尚未请求付费背景")
                if stage not in {"cutout", "person", "quality", "compose"}:
                    held = self._external_authorization_hold(task)
                    if held:
                        self._wait_external(task_id, held["stage"], held["result"], held.get("prompt_id"))
                        raise HTTPException(409, {"code": held["result"]["error_code"], "message": held["result"]["error_message"]})
                selected_person = next((row for row in state["assets"] if row["id"] == task["context"].get("production", {}).get("current_person_asset_id") and row["task_id"] == task_id and row["type"] == "person"), None)
                if is_retired_manual_asset(selected_person) or self._manual_compose_execution_pending(task):
                    raise HTTPException(409, "MANUAL_COMPOSE_RETIRED：旧手动合成路径已永久停用；请使用剪映精细抠像当前版本重新入队。")
                if any(run["task_id"] == task_id and run["status"] in {"queued", "running"} for run in state["runs"]):
                    raise HTTPException(409, "ALREADY_RUNNING")
                if task["status"] in {"COMPLETED", "REJECTED"} and not retry:
                    raise HTTPException(409, "ALREADY_COMPLETED")
                if not self._allow_duplicate_billing() and stage != "compose" and any(run["task_id"] == task_id and run.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST"
                        and not _resolved_adoption_run(state,run,self.settings.storage_root) for run in state["runs"]):
                    raise HTTPException(409, "UNKNOWN_EXTERNAL_REQUEST：确认外部结果后再恢复，禁止重复计费")
                if stage not in {"prompt", "background"} and task["status"] == "WAITING_REVIEW" and not retry and not task["context"].get("production", {}).get("review_approved") and not self._download_resume(task_id):
                    raise HTTPException(409, "WAITING_REVIEW：请先在审核中心处理")
                if task["status"] == "FAILED" and not retry:
                    raise HTTPException(409, "FAILED_TASK_REQUIRES_RETRY")
                if prompt_id:
                    prompt = find(state, "prompts", prompt_id)
                    if prompt["task_id"] != task_id or prompt["status"] != "READY":
                        raise HTTPException(409, "PROMPT_NOT_READY_FOR_TASK")
                    if stage in {"background", "compose"} and prompt.get("ordinal", 1) > 1 and not self._first_composition_release_allowed(task_id):
                        raise HTTPException(409, "FIRST_COMPOSITION_REVIEW_REQUIRED：先审核背景01成片，再扩展02–20")
                    if stage == "compose" and self._asset(task_id, "background", prompt_id) is None:
                        raise HTTPException(409, "BACKGROUND_ASSET_REQUIRED：当前提示词没有已核验背景；先完成背景生成或上传，再启动合成")
                if person_asset_id:
                    person = find(state, "assets", person_asset_id)
                    if (person["task_id"] != task_id or person["type"] != "person" or not self.business_asset(person)
                            or person["registry_status"] != "registered" or person["status"] in {"rejected", "failed"}
                            or person.get("legacy_reference", {}).get("superseded_by_person_asset_id")
                            or task["context"].get("production", {}).get("current_person_asset_id", person_asset_id) != person_asset_id):
                        raise HTTPException(409, "PERSON_ASSET_NOT_ELIGIBLE")
                    self.registry.content(person_asset_id)
                    if not self._alpha_available(person):
                        raise HTTPException(409, "PERSON_ALPHA_NOT_VERIFIED")
            if external_blockers:
                first = external_blockers[0]
                raise HTTPException(409, {"code": first["error_code"] or "EXTERNAL_AUTHORIZATION_REQUIRED",
                    "message": "外部提示词/背景授权未就绪，未创建生产批次；完成对应授权后再开始，避免生成失败 Run 或重复计费",
                    "checks": external_blockers})
            required, ready = [], True
            for task_id in task_ids:
                selected_stage = stage or self.next_stage(find(state, "tasks", task_id))
                required_names = stage_requirements(selected_stage, videofusion=self.videofusion_composition,
                                                    jianying=self.jianying_cutout_only)
                readiness = await self.readiness.check(refresh=True, stage=selected_stage, task_id=task_id)
                if selected_stage in {"collector", "analysis"}:
                    record_collector_environment(self.repository, task_id, readiness)
                current_checks = [row for row in readiness["checks"] if row.get("name") in required_names]
                required.extend({**row, "task_id": task_id} for row in current_checks)
                ready = ready and required_names <= {row["name"] for row in current_checks} and all(row["status"] == "READY" for row in current_checks)
            if not ready:
                raise HTTPException(409, {"code": "PRODUCTION_NOT_READY", "message": "缺失当前操作所需依赖，尚未启动任何任务", "checks": required})
            if stage == "background":
                for task_id in task_ids:
                    person = self._asset(task_id, "person")
                    if person is None or not self._person_review_approved(task_id, person):
                        raise HTTPException(409, "PERSON_REVIEW_REQUIRED：当前母资产审核或文件已变化，尚未请求付费背景")
            for task_id in task_ids:
                task = find(self.repository.state(), "tasks", task_id)
                selected_stage = stage or self.next_stage(task)
                needs_external_authorization = selected_stage == "prompt"
                if selected_stage == "background":
                    prompts = [row for row in self._prompts_for_context(task) if row.get("status") == "READY"]
                    selected_prompt = prompt_id or task["context"].get("production", {}).get("requested_prompt_id")
                    needs_external_authorization = any(
                        self._asset(task_id, "background", selected_prompt or prompt["id"]) is None
                        for prompt in prompts
                        if not selected_prompt or prompt["id"] == selected_prompt
                    )
                if needs_external_authorization:
                    authorization = self._external_authorization(task_id, selected_stage)
                    if not authorization.get("ready"):
                        external_blockers.append({"task_id": task_id, "stage": selected_stage,
                            "name": "external_authorization", "status": "WAITING_MANUAL",
                            "error_code": authorization.get("error_code"),
                            "message": authorization.get("error_message")})
            if external_blockers:
                first = external_blockers[0]
                raise HTTPException(409, {"code": first["error_code"] or "EXTERNAL_AUTHORIZATION_REQUIRED",
                    "message": "外部提示词/背景授权未就绪，未创建生产批次；完成对应授权后再开始，避免生成失败 Run 或重复计费",
                    "checks": external_blockers})
            if stage is None and self.policy().get("background_strategy") == "chatgpt_rpa":
                future_checks = []
                for task_id in task_ids:
                    task = find(self.repository.state(), "tasks", task_id)
                    if self.next_stage(task) != "prompt":
                        continue
                    future_checks.extend({**row, "task_id": task_id}
                                         for row in await self._future_background_dependency_checks(task_id))
                future_missing = [row for row in future_checks if row.get("status") != "READY"]
                if future_missing:
                    raise HTTPException(409, {"code": "PRODUCTION_NOT_READY",
                        "message": "自动生产的背景阶段依赖尚未就绪；未提交提示词请求，完成背景依赖后再开始",
                        "checks": future_missing})
            batch_id = new_id("batch")
            def change(current):
                group = self._serial_active(current)
                self._validate_serial_authorization_retry(group, _serial_authorization_retry)
                if serial_queue_id and (not group or group['id'] != serial_queue_id):
                    raise HTTPException(409, 'PERSON_SERIAL_QUEUE_CANCELLED')
                if not self._allow_duplicate_billing() and serial_queue_id and (_serial_unknown_run_blocks(current, task_ids[0],self.settings.storage_root)
                        or unresolved_business_tickets(self.settings.storage_root)):
                    raise HTTPException(409, 'UNKNOWN_EXTERNAL_REQUEST：存在未确认外部请求或票据，不自动重发')
                current_lane = self._request_lane(current, task_ids, stage)
                if current_lane != "collector" and group and (group.get('last_error') or {}).get('code') in EXTERNAL_AUTHORIZATION_ERRORS:
                    retry_intent = group.get('authorization_retry_intent') or {}
                    if (serial_queue_id != group['id'] or not retry_intent or _serial_authorization_retry != retry_intent
                            or retry_intent.get('queue_id') != group['id'] or retry_intent.get('cursor') != group['cursor']
                            or retry_intent.get('error_code') != (group.get('last_error') or {}).get('code')):
                        raise HTTPException(409, 'PERSON_SERIAL_AUTHORIZATION_REQUIRES_REPAIR')
                if current_lane != "collector":
                    self._serial_guard(current, task_ids)
                if any(batch["status"] in ACTIVE_BATCHES and self._batch_lane(current, batch) == current_lane and not (
                        serial_queue_id and group
                        and (group["items"][group["cursor"]].get("manual_review_id")
                             or group["items"][group["cursor"]].get("ordinary_review_id")
                             or group["items"][group["cursor"]].get("automatic_videofusion_receipt_id"))
                        and batch["status"] == "PAUSED"
                        and task_ids[0] not in batch.get("task_ids", [])
                    ) for batch in current["batches"]):
                    raise HTTPException(409, "BATCH_ALREADY_ACTIVE")
                if any(run["provider"] != "mock" and run["status"] in {"queued", "running"}
                       and self._run_lane(run) == current_lane for run in current["runs"]):
                    raise HTTPException(409, "ALREADY_RUNNING")
                for task_id in task_ids:
                    previous = find(state, "tasks", task_id)
                    if find(current, "tasks", task_id)["status"] != previous["status"]:
                        raise HTTPException(409, "TASK_CHANGED：任务状态已更新，请刷新后再试")
                serial_group = self._serial_active(current)
                if serial_group and serial_group['items'][serial_group['cursor']]['task_id'] in task_ids:
                    serial_group.pop('last_error', None)
                    serial_group.pop('authorization_retry_intent', None)
                current["batches"].append({"id": batch_id, "status": "QUEUED", "task_ids": task_ids,
                    "items": [{"task_id": task_id, "status": "QUEUED", "stage": "collector"} for task_id in task_ids],
                    "active_task_id": None, "summary": {"lane": current_lane}, "created_at": now(), "updated_at": now()})
                for task_id in task_ids:
                    task = find(current, "tasks", task_id)
                    production = task["context"].setdefault("production", {})
                    production.update(batch_id=batch_id, previous_status=task["status"], requested_stage=stage,
                                      requested_prompt_id=prompt_id, requested_person_asset_id=person_asset_id, retry=retry, queued_at=now())
                    production["automatic"] = stage is None or bool(self.policy()["auto_advance"])
                    production["policy_snapshot"] = self.policy()
                    production.pop("waiting", None)
                    rejected = bool(production.get("rejected_review"))
                    if retry and stage == "compose" and rejected:
                        production.setdefault("rejected_review_history", []).append(production.pop("rejected_review"))
                    if retry and stage == "compose" and (rejected or task.get("status") == "COMPLETED"):
                        production["compose_generation"] = production.get("compose_generation", 1) + 1
                    task.update(status="QUEUED", updated_at=now())
                    present = {row["name"] for row in current["stages"] if row["task_id"] == task_id}
                    for name in PRODUCTION_STAGES:
                        if name not in present:
                            current["stages"].append({"id": task_id + "-" + name, "task_id": task_id, "name": name, "status": "not_connected" if name == "publish" else "pending",
                                "start_time": None, "end_time": None, "duration": 0, "retry_count": 0, "error": None})
                    audit(current, "production.queued", batch_id, "正常生产任务进入串行队列；并发数 1", task_id)
            self.repository.mutate(change)
            return {"accepted": True, "batch_id": batch_id, "task_ids": task_ids, "status": "queued", "message": "已加入生产队列"}

    def _validate_ai_person_handoff(self, state, task_id, run_id, person_id, *, allowed_status="PENDING", allow_review_wait=False, allow_failed=False):
        """Keep a retired handoff auditable without reloading its executor."""
        del state, task_id, run_id, person_id, allowed_status, allow_review_wait, allow_failed
        raise HTTPException(409, "LEGACY_CUTOUT_RECEIPT_RETIRED")

    def _validate_ai_person_quality_recovery(self, state, task_id, run_id, expected_error_id=None):
        """Only one identity-bound local retry of an actual failed handoff quality stage."""
        del state, task_id, run_id, expected_error_id
        raise HTTPException(409, "LEGACY_CUTOUT_RECEIPT_RETIRED")

    async def recover_ai_person_quality(self, task_id, run_id, error_id):
        del task_id, run_id, error_id
        raise HTTPException(409, "LEGACY_CUTOUT_RECEIPT_RETIRED")

    async def queue_ai_person_handoff(self, task_id, run_id, *, expected_serial_queue_id=None, allow_serial_cancelled=False, _serial_authorization_retry=None):
        del task_id, run_id, expected_serial_queue_id, allow_serial_cancelled, _serial_authorization_retry
        raise HTTPException(409, "LEGACY_CUTOUT_RECEIPT_RETIRED")

    async def launch(self, batch_id):
        if self.repository.execution_disabled(batch_id=batch_id):
            return
        if batch_id in self.jobs:
            return
        batch = find((await asyncio.to_thread(self.repository.state)), "batches", batch_id)
        if batch_id in self.jobs or batch["status"] == "CANCELLED":
            return
        self.cancels[batch_id] = threading.Event()
        job = asyncio.create_task(self.run(batch_id))
        self.jobs[batch_id] = job
        job.add_done_callback(lambda _: self.jobs.pop(batch_id, None))

    async def event(self, task_id, stage, message, status=None, run_id=None, data=None, *, progress=None):
        await self.hub.broadcast(ProductionEvent(type="STAGE_PROGRESS", task_id=task_id, stage=stage, status=status,
                                                message=message, run_id=run_id, data=data, progress=progress))

    async def run(self, batch_id):
        if self.repository.execution_disabled(batch_id=batch_id):
            return
        initial = find((await asyncio.to_thread(self.repository.state)), "batches", batch_id)
        if initial["status"] == "CANCELLED":
            return
        try:
            while True:
                await self._checkpoint(batch_id)
                task_id = await asyncio.to_thread(self._claim_next, batch_id)
                if task_id is None:
                    await self._checkpoint(batch_id)
                    batch = find((await asyncio.to_thread(self.repository.state)), "batches", batch_id)
                    if any(item["status"] == "QUEUED" for item in batch["items"]):
                        continue
                    break
                try:
                    await self._task_checkpoint(batch_id, task_id)
                    await self._task(batch_id, task_id)
                except ProductionStopped:
                    raise
                except TaskStopped:
                    pass
                except HTTPException as exc:
                    if isinstance(exc.detail, dict) and exc.detail.get("code") in {"INTEGRATION_NOT_READY", "PRODUCTION_NOT_READY"} | EXTERNAL_AUTHORIZATION_ERRORS:
                        task = find((await asyncio.to_thread(self.repository.state)), "tasks", task_id)
                        if task["status"] == "QUARANTINED":
                            await asyncio.to_thread(self._item_update, batch_id, task_id, "QUARANTINED", task["current_stage"])
                            continue
                        await asyncio.to_thread(self._pause_dependency, batch_id, task_id, task["current_stage"], exc.detail)
                        await self.event(task_id, task["current_stage"], exc.detail.get("message", "等待生产依赖"),
                            "WAITING_MANUAL", data={"checks": exc.detail.get("checks", [])})
                        return
                    await self._checkpoint(batch_id)
                    code = exc.detail.get("code", "PRODUCTION_ERROR") if isinstance(exc.detail, dict) else "PRODUCTION_ERROR"
                    await asyncio.to_thread(self._task_failure, task_id, code, str(exc.detail))
                except Exception as exc:
                    await self._checkpoint(batch_id)
                    await asyncio.to_thread(self._task_failure, task_id, "PRODUCTION_ERROR", "生产阶段异常：" + type(exc).__name__)
                task = await asyncio.to_thread(self.repository.read_task, task_id)
                task = find({"tasks": [task] if task is not None else []}, "tasks", task_id)
                await asyncio.to_thread(self._item_update, batch_id, task_id, task["status"], task["current_stage"])
                if self._batch_lane({}, initial) == "collector":
                    handoff = getattr(self.collector, "_auto_handoff_source", None)
                    if handoff is not None:
                        await handoff(task_id)
                await self.event(task_id, task["current_stage"], "当前任务结束，继续队列", task["status"])
            await self._checkpoint(batch_id)
            batch = find((await asyncio.to_thread(self.repository.state)), "batches", batch_id)
            issues = any(item["status"] in {"FAILED", "WAITING_REVIEW", "WAITING_MANUAL", "CANCELLED", "QUARANTINED"} for item in batch["items"])
            await asyncio.to_thread(self._batch_update, batch_id, status="COMPLETED_WITH_ERRORS" if issues else "COMPLETED", active_task_id=None,
                               summary=await asyncio.to_thread(self.summary, batch["task_ids"]))
            await self._resume_pending_external_recoveries()
            await self.resume_person_serial_queue()
        except HistoryRetiredStopped:
            return
        except (ProductionStopped, asyncio.CancelledError):
            if self.repository.execution_disabled(batch_id=batch_id):
                return
            batch = find((await asyncio.to_thread(self.repository.state)), "batches", batch_id)
            shutdown_pause = self.closing and batch["status"] != "CANCELLED"
            for item in batch["items"]:
                if item["status"] in {"QUEUED", "RUNNING"}:
                    if shutdown_pause and item["status"] == "QUEUED":
                        continue
                    task = find((await asyncio.to_thread(self.repository.state)), "tasks", item["task_id"])
                    if task["status"] == "QUARANTINED":
                        await asyncio.to_thread(self._item_update, batch_id, task["id"], "QUARANTINED", task["current_stage"])
                        continue
                    if shutdown_pause:
                        runs = [row for row in (await asyncio.to_thread(self.repository.state))["runs"] if row["task_id"] == task["id"]]
                        safe_boundary = not any(row["status"] in {"queued", "running"} or row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST" for row in runs)
                        status = "QUEUED" if task["status"] == "RUNNING" and safe_boundary else task["status"]
                        if status == "RUNNING":
                            status = "WAITING_REVIEW"
                    else:
                        status = "WAITING_REVIEW" if task["status"] == "WAITING_REVIEW" else "CANCELLED"
                    await asyncio.to_thread(self._item_update, batch_id, task["id"], status, task["current_stage"])
                    if task["status"] != status:
                        await asyncio.to_thread(self._task_status, task["id"], status)
            if shutdown_pause:
                await asyncio.to_thread(self.repository.mutate, lambda state: audit(state, "production.shutdown_pause", batch_id,
                    "服务受控关闭；阶段边界保留原队列和已验证资产，暂停批次需显式恢复"))
            await asyncio.to_thread(self._batch_update, batch_id, status="PAUSED" if shutdown_pause else "CANCELLED", active_task_id=None,
                               summary=await asyncio.to_thread(self.summary, batch["task_ids"]))
        finally:
            self.cancels.pop(batch_id, None)

    async def _checkpoint(self, batch_id):
        while True:
            if await asyncio.to_thread(self.repository.execution_disabled, batch_id=batch_id):
                raise HistoryRetiredStopped()
            status = await asyncio.to_thread(self.repository.read_batch_status, batch_id)
            if status is None:
                find({"batches": []}, "batches", batch_id)
            if self.closing or self.cancels[batch_id].is_set() or status == "CANCELLED":
                raise ProductionStopped()
            if status != "PAUSED":
                return
            await asyncio.sleep(.25)

    async def _task_checkpoint(self, batch_id, task_id):
        await self._checkpoint(batch_id)
        if await asyncio.to_thread(self.repository.execution_disabled, task_id):
            raise HistoryRetiredStopped()
        task = await asyncio.to_thread(self.repository.read_task, task_id)
        task = find({"tasks": [task] if task is not None else []}, "tasks", task_id)
        if task["status"] in {"SKIPPED", "CANCELLED", "QUARANTINED"}:
            raise TaskStopped()
        production = task["context"].get("production", {})
        rejected = production.get("rejected_review", {})
        current = production.get("current_person_asset_id")
        active_rejection = bool(rejected and (not current or rejected.get("asset_id") == current
            or rejected.get("asset_id") == production.get("first_composition", {}).get("composition_asset_id")))
        if task["status"] == "REJECTED" or active_rejection:
            await asyncio.to_thread(self._task_status, task_id, "REJECTED", "review")
            raise TaskStopped()

    def _retire_legacy_composition_clock_intent(self, batch_id, task_id):
        """Stop a preserved Comfy-clock intent without invoking its worker.

        Old databases can contain an already-authorized clock-repair intent.
        That intent used a dynamically loaded Comfy-derived worker, so merely
        hiding its UI is not enough: a resumed scheduler must fail closed
        before it reaches the legacy worker.  The original receipt remains in
        the task context for auditability, but it can never be executed again.
        """
        def retire(state):
            task = find(state, "tasks", task_id)
            production = task.get("context", {}).get("production", {})
            intent = production.get("composition_time_repair", {})
            if intent.get("status") not in {"AUTHORIZED", "PENDING", "RUNNING"}:
                return
            stamp = now()
            intent.update(
                status="RETIRED",
                retired_at=stamp,
                error_code="LEGACY_COMFY_COMPOSITION_RETIRED",
                message="旧 Comfy 时钟修复已永久停用；未启动旧 worker，原回执已保留。",
            )
            task.update(status="FAILED", current_stage="compose", updated_at=stamp)
            batch = next((row for row in state.get("batches", []) if row.get("id") == batch_id), None)
            if batch and batch.get("status") not in {"CANCELLED", "COMPLETED"}:
                batch.update(status="PAUSED", active_task_id=None, updated_at=stamp)
                item = next((row for row in batch.get("items", []) if row.get("task_id") == task_id), None)
                if item:
                    item.update(status="PAUSED", stage="compose")
            audit(state, "production.legacy_composition_clock_retired", task_id,
                  "已拦截旧 Comfy 时钟修复；仅剪映精细抠像和 Factory 合成路径可运行。", task_id)
        self.repository.mutate(retire)

    async def _task(self, batch_id, task_id):
        await self._task_checkpoint(batch_id, task_id)
        state = (await asyncio.to_thread(self.repository.state))
        task = find(state, "tasks", task_id)
        production = task["context"]["production"]
        if task["context"].get("collection_identity", {}).get("status") == "DUPLICATE_SKIPPED":
            return
        if self._legacy_cutout_requires_retirement(state, task):
            await asyncio.to_thread(
                self._retire_legacy_cutout_execution,
                task_id,
                "LEGACY_CUTOUT_WORKER_RETIRED",
                batch_id=batch_id,
            )
            return
        if production.get("asset_family_deleted"):
            await asyncio.to_thread(self._item_update, batch_id, task_id, "CANCELLED")
            return
        if production.get('composition_time_repair', {}).get('status') in {'AUTHORIZED', 'PENDING', 'RUNNING'}:
            await asyncio.to_thread(self._retire_legacy_composition_clock_intent, batch_id, task_id)
            return
        if self._manual_background_context_present(task):
            resumed = await asyncio.to_thread(
                self._retire_manual_background_execution,
                task_id,
                "MANUAL_BACKGROUND_WORKER_RETIRED",
                batch_id=batch_id,
            )
            if resumed:
                return
        selected_person = next((row for row in state["assets"] if row["id"] == production.get("current_person_asset_id") and row["task_id"] == task_id and row["type"] == "person"), None)
        if production.get("requested_stage") == "saved_background_compose":
            await asyncio.to_thread(self._retire_legacy_manual_execution, task_id,
                                    "SAVED_BACKGROUND_COMPOSE_RETIRED", batch_id=batch_id)
            return
        if is_retired_manual_asset(selected_person) or self._manual_compose_execution_pending(task):
            await asyncio.to_thread(self._retire_legacy_manual_execution, task_id,
                                    "RETIRED_MANUAL_EXECUTION_BLOCKED", batch_id=batch_id)
            return
        if self._uses_videofusion_policy(production, selected_person):
            if production.get("requested_stage") != "compose":
                serial = self._serial_active(state)
                if not serial or serial["items"][serial["cursor"]]["task_id"] != task_id:
                    self._wait(task_id, "VIDEOFUSION_SERIAL_QUEUE_REQUIRED", "person", "当前人物没有对应的生产队列，未提交背景请求。")
                    return
            if production.get("requested_stage") in {"cutout", "person"}:
                self._wait(task_id, "VIDEOFUSION_CUTOUT_REQUIRED", "person", "此任务的人像由 VideoFusion Studio 处理和审核。")
                return
            held = self._external_authorization_hold(task)
            if held:
                await asyncio.to_thread(self._wait_external, task_id, held["stage"], held["result"], held.get("prompt_id"))
                return
            try:
                source, context = await self._saved_context(task)
                intake = task["context"].get(FACTORY_OPERATOR_ADOPTION_KEY) or task["context"].get("videofusion_source_admission", {})
                references = intake.get("reference_images")
                if references is not None and (not references or
                        [ref["path"] for ref in references] != context.get("product_images") or
                        any(file_hash(self.registry.allowed_path(ref["path"])) != ref["sha256"] for ref in references)):
                    raise ValueError("VIDEOFUSION_PRODUCT_REFERENCE_CHANGED")
            except (HTTPException, OSError, ValueError, KeyError, TypeError):
                self._wait(task_id, "VIDEOFUSION_SOURCE_NOT_VERIFIED", "person", "VideoFusion 原片绑定不可用；保留原证据。")
                return
            await self._post_person_pipeline(batch_id, task, source, selected_person, context)
            return
        if production.get("requested_stage") == "compose":
            await self._recompose_saved(batch_id, task)
            return
        if production.get("requested_stage") in {"cutout", "person", "prompt", "background", "quality"}:
            await self._requested_stage(batch_id, task)
            return
        held = self._external_authorization_hold(task)
        if held:
            await asyncio.to_thread(self._wait_external, task_id, held["stage"], held["result"], held.get("prompt_id"))
            return
        result = task["collector_result"]
        if not result and not task["context"].get("task_context", {}).get("video_id"):
            expanded = await self.collector.expand_search(task_id, cancel_event=self.cancels[batch_id])
            if expanded.get("status") != "READY":
                await asyncio.to_thread(self._wait, task_id, expanded.get("error_code", "SEARCH_NOT_READY"), "collector",
                           expanded.get("error_message", "搜索尚未返回可处理来源；保留发现记录"))
                return
            await asyncio.to_thread(self._append_discovered, batch_id, task_id, expanded["task_ids"])
            task = find((await asyncio.to_thread(self.repository.state)), "tasks", task_id)
            production = task["context"]["production"]
            if task["context"].get("collection_identity", {}).get("status") == "DUPLICATE_SKIPPED":
                return
        semantic_check = getattr(self.collector, "can_retry_semantic", None)
        if production.get("detection_resume", {}).get("status") == "QUEUED":
            await self._task_checkpoint(batch_id, task_id)
            queued = await self.collector.queue(task_id, detection_resume=True, cancel_event=self.cancels[batch_id])
            if queued.get("status") == "duplicate":
                return
            await self.collector.run(task_id, queued["run_id"])
            await asyncio.to_thread(self.repository.mutate, lambda current:
                find(current, "tasks", task_id)["context"]["production"]["detection_resume"].update(status="COMPLETED", completed_at=now()))
            task = find((await asyncio.to_thread(self.repository.state)), "tasks", task_id)
            result = task["collector_result"]
        elif production.get("retry") and semantic_check and await asyncio.to_thread(semantic_check, task_id):
            await self._task_checkpoint(batch_id, task_id)
            queued = await self.collector.queue(task_id, semantic_retry=True, cancel_event=self.cancels[batch_id])
            if queued.get("status") == "duplicate":
                return
            await self.collector.run(task_id, queued["run_id"])
            task = find((await asyncio.to_thread(self.repository.state)), "tasks", task_id)
            result = task["collector_result"]
        elif await asyncio.to_thread(self._download_resume, task_id):
            await self._task_checkpoint(batch_id, task_id)
            queued = await self.collector.queue(task_id, resume_download=True, cancel_event=self.cancels[batch_id])
            if queued.get("status") == "duplicate":
                return
            await self.collector.run(task_id, queued["run_id"])
            task = find((await asyncio.to_thread(self.repository.state)), "tasks", task_id)
            result = task["collector_result"]
        elif not result or result.get("error_code"):
            await asyncio.to_thread(self._task_status, task_id, "FAILED" if production["previous_status"] == "FAILED" else "CREATED")
            await self._task_checkpoint(batch_id, task_id)
            queued = await self.collector.queue(task_id, production["previous_status"] == "FAILED", cancel_event=self.cancels[batch_id])
            if queued.get("status") == "duplicate":
                return
            await self.collector.run(task_id, queued["run_id"])
            task = find((await asyncio.to_thread(self.repository.state)), "tasks", task_id)
            result = task["collector_result"]
        if task["status"] == "QUARANTINED" or task["context"].get("collection_identity", {}).get("status") == "DUPLICATE_SKIPPED":
            return
        approved_source = False
        if result.get("decision") == "manual_review" and result.get("decision_reason") == "watermark_unverified" and await asyncio.to_thread(self.source_review.approval_record, task_id):
            try:
                approved_source = await self.source_review.validate_approval(task_id, allow_active=True)
            except (HTTPException, OSError, ValueError, KeyError, TypeError):
                await asyncio.to_thread(self._task_status, task_id, "WAITING_REVIEW")
                await self.event(task_id, "review", "原片人工水印证据失效；未重复采集、下载或调用付费接口", status="WAITING_REVIEW")
                return
        if result.get("error_code") or result.get("decision") == "manual_review" and not approved_source:
            await asyncio.to_thread(self._task_status, task_id, "WAITING_REVIEW" if task["status"] != "FAILED" else "FAILED")
            return
        if result.get("decision") == "rejected":
            await asyncio.to_thread(self._task_status, task_id, "REJECTED")
            return
        if result.get("decision") != "accepted" and not approved_source:
            await asyncio.to_thread(self._task_failure, task_id, "DECISION_NOT_CONFIRMED", "旧采集结果未确认通过")
            return
        await asyncio.to_thread(self._stage_status, task_id, "analysis", "success")
        if (production.get("requested_stage") in {"collector", "analysis"}
                or ("batches" in state and self._batch_lane(state, find(state, "batches", batch_id)) == "collector")):
            await asyncio.to_thread(self._task_status, task_id, "COLLECTED", "collector")
            return
        await self._checkpoint(batch_id)
        source = next((asset for asset in reversed(self.repository.state()["assets"]) if asset["task_id"] == task_id and asset["type"] == "source" and asset["registry_status"] == "registered" and self.business_asset(asset)), None)
        if not source:
            self._task_failure(task_id, "OUTPUT_NOT_FOUND", "通过的结果没有已验证原始视频")
            return
        row = {"video_id": result["video_id"], "url": result["video_url"], "context_id": result["context_id"],
               "vidbee_task_id": result["legacy_vidbee_task_id"], "download_path": source["external_path"] or source["storage_path"],
               "download_source_sha256": source["sha256"], "download_source_type": "vidbee_automation"}
        context = {**self.collector.context(task_id), "video_id": result["video_id"], "source_video": row["download_path"]}
        managed_source = bool(source.get("probe_metadata", {}).get("source_snapshot"))
        checked = await self._stage(batch_id, task_id, "download", "ManagedSourceSnapshot" if managed_source else "VidbeeDownloaderAdapter",
            (lambda run_id, directory, callback: self.collector.verify_frozen_download(task_id, source["id"], directory / run_id)) if managed_source else
            (lambda run_id, directory, callback: self.vidbee.verify(context, row, directory / run_id, callback, self.cancels[batch_id])))
        if not checked or checked["status"] != "READY":
            return
        if production.get("requested_stage") == "download":
            self._task_status(task_id, "COLLECTED", "download")
            return
        requested = production.get("requested_stage")
        person = self._asset(task_id, "person")
        if not person or requested in {"cutout", "person"}:
            outcome = await self._video_stage(batch_id, task_id, "cutout", context)
            if not outcome or outcome["status"] != "READY":
                return
            person = self._asset(task_id, "person")
            if not person:
                self._task_failure(task_id, "CUTOUT_OUTPUT_BOUNDARY", "工作流没有输出可复用的人像及 Alpha")
                return
        self._stage_status(task_id, "person", "success")
        quality = self._resolved_person_quality(task_id, person)
        if quality is None:
            quality = await self._quality(batch_id, task_id, person)
        if not self._person_review_approved(task_id, person):
            self._ensure_person_review(task_id, person, quality)
            self._wait(task_id, "PERSON_QUALITY_REVIEW_REQUIRED", "review", "当前 Alpha 质量不确定或有异常；请修复或审核当前母资产版本")
            await self.event(task_id, "review", "母资产与真实 Alpha 质检已保存；等待当前 Person 版本人工审核，未调用提示词、背景或合成", status="WAITING_REVIEW")
            return
        await self._post_person_pipeline(batch_id, task, source, person, context)

    async def _post_person_pipeline(self, batch_id, task, source, person, context):
        task_id = task["id"]
        production = task["context"]["production"]
        requested = production.get("requested_stage")
        automatic_videofusion = self._uses_videofusion_policy(production, person)
        if automatic_videofusion:
            if (not await asyncio.to_thread(self._videofusion_auto_composition_policy, task_id, person)
                    or not await asyncio.to_thread(self._person_review_approved, task_id, person)
                    or source["id"] != production.get("videofusion_policy", {}).get("source_asset_id")):
                self._wait(task_id, "VIDEOFUSION_PERSON_EVIDENCE_CHANGED", "person", "当前纯人像审核与原片绑定无法核实，已暂停背景生产。")
                return
            verified_quality = await asyncio.to_thread(self._resolved_person_quality, task_id, person)
            if self._quality_recheck_required(production, verified_quality):
                await self._quality(batch_id, task_id, person)
                verified_quality = await asyncio.to_thread(self._resolved_person_quality, task_id, person)
            if not await asyncio.to_thread(self._videofusion_person_quality_accepted, task_id, person, verified_quality):
                self._wait(task_id, "VIDEOFUSION_PERSON_QUALITY_NOT_PASS", "quality", "人物 Alpha 质检未通过或结果未知；保留记录，停止背景生产。")
                await asyncio.to_thread(self._release_serial_quality_blocked, task_id, person, verified_quality)
                return
        saved_prompts = {row.get("ordinal"): row for row in self._prompts_for_context(task) if row["status"] == "READY"}
        if set(saved_prompts) != set(range(1, 21)):
            prompt_result = await self._video_stage(batch_id, task_id, "prompt", context)
            if not prompt_result or prompt_result["status"] != "READY":
                return
        task = find(self.repository.state(), "tasks", task_id)
        skip_records=task['context']['production'].get('background_skips',{}) if automatic_videofusion else {}
        prompts = sorted((row for row in self._prompts_for_context(task) if row["status"] != "MOCK"), key=lambda row: row.get("ordinal") or 0)
        latest = {row["ordinal"]: row for row in prompts}
        if set(latest) != set(range(1, 21)) or any(row["status"] != "READY" for row in latest.values()):
            self._task_failure(task_id, "PROMPT_SET_INVALID", "正常生产只允许已保存的 Prompt01–20；未生成背景")
            return
        completed = []
        serial_evidence = []
        skipped_ordinals = tuple(i for i,p in sorted(latest.items()) if p['id'] in skip_records
                             and skip_records[p['id']].get('ordinal')==i
                             and skip_records[p['id']].get('batch_id')==batch_id
                             and skip_records[p['id']].get('person_asset_id')==person['id'])
        first_ordinal=next((i for i in range(1,21) if i not in skipped_ordinals),None)
        refresh_after_skip=bool(skipped_ordinals)

        async def _prepare_background_step(ordinal, prompt):
            nonlocal refresh_after_skip
            await self._task_checkpoint(batch_id, task_id)
            if automatic_videofusion and not await asyncio.to_thread(self._videofusion_auto_composition_policy, task_id, person):
                return ("wait_policy", None)
            job = {"id": f"BG{ordinal:02d}", "prompt": prompt["prompt"], "negative_prompt": prompt["negative_prompt"], "scene": prompt["scene_type"]}
            background = self._asset(task_id, "background", prompt["id"])
            if not background:
                if refresh_after_skip:
                    refresh_after_skip = False
                    wait = await self._repair_rpa_dependency(task_id, active_batch_id=batch_id)
                    if wait:
                        return ("wait_rpa_dep", {**wait, "error_code": "DEPENDENCY_NOT_READY"})
                outcome = await self._video_stage(batch_id, task_id, "background", {**context, "job": job}, prompt=prompt)
                if not outcome or outcome["status"] != "READY":
                    if outcome and (outcome.get("status") in {"WAITING_MANUAL", "WAITING_REVIEW", "UNKNOWN", "NOT_CONNECTED"}
                            or self._external_wait_code(outcome) in EXTERNAL_WAIT_ERRORS):
                        return ("wait_external_bg", outcome)
                    return ("bg_failed", outcome)
                background = self._asset(task_id, "background", prompt["id"])
            if background is None:
                return ("bg_failed", {"error_code": "BACKGROUND_ASSET_NOT_VERIFIED"})
            return ("ok", (job, background))

        async def _execute_compose_step(ordinal, prompt, job, background, *, stop_flag=None):
            await self._task_checkpoint(batch_id, task_id)
            if stop_flag is not None and stop_flag.is_set():
                return ("stopped", None)
            composition = self._asset(task_id, "compose", prompt["id"], person=person, background=background)
            rendered = composition is None or (requested == "compose" and not automatic_videofusion)
            if rendered:
                if stop_flag is not None and stop_flag.is_set():
                    return ("stopped", None)
                compose_context = {**context, "job": job, "person_asset": person, "background_asset": background}
                if self.faceswap is not None:
                    live_state = self.repository.state()
                    compose_context["faceswap"] = self.faceswap.build_compose_payload(find(live_state, "tasks", task_id), person, prompt, state=live_state)
                outcome = await self._video_stage(batch_id, task_id, "compose", compose_context, prompt=prompt)
                if not outcome or outcome["status"] != "READY":
                    return ("compose_failed", outcome)
                composition = self._asset(task_id, "compose", prompt["id"], person=person, background=background)
            if not composition:
                return ("compose_failed", {"error_code": "COMPOSITION_ASSET_NOT_VERIFIED"})
            quality = self._resolved_person_quality(task_id, person)
            if quality is None and not automatic_videofusion:
                quality = await self._quality(batch_id, task_id, person, composition)
            quality_accepted = (await asyncio.to_thread(self._videofusion_person_quality_accepted, task_id, person, quality)
                                if automatic_videofusion else self._composition_person_quality_accepted(task_id, person, quality))
            if not quality_accepted:
                return ("quality_failed", {"error_code": "FIRST_COMPOSITION_QUALITY_NOT_PASS"})
            handoff = task.get('context', {}).get('production', {}).get('ai_person_handoff', {})
            if handoff:
                # A stale Factory AI handoff can coexist with a newer,
                # verified Jianying person.  Preserve it for audit but
                # never route current composition work through its old
                # service or quality dispatcher.
                await asyncio.to_thread(
                    self._retire_legacy_cutout_receipt,
                    task_id,
                    "LEGACY_CUTOUT_COMPOSITION_HANDOFF_RETIRED",
                )
            if not automatic_videofusion:
                self._ensure_composition_review(task_id, composition)
            if ordinal == first_ordinal:
                try:
                    await asyncio.to_thread(self._first_composition_checkpoint, task_id, source, person, background, composition, quality)
                except (OSError, ValueError, KeyError) as exc:
                    return ("first_checkpoint_failed", {"error_code": "FIRST_COMPOSITION_NOT_VERIFIED", "error_type": type(exc).__name__})
                if automatic_videofusion and not await asyncio.to_thread(self._videofusion_first_composition_verified, task_id, person):
                    return ("first_policy_changed", {"error_code": "VIDEOFUSION_COMPOSITION_EVIDENCE_CHANGED"})
                if not automatic_videofusion and not self._first_review_approved(task_id, person):
                    return ("first_human_review_wait", None)
            row = {'ordinal': ordinal, 'prompt_id': prompt['id'],
                   'background_id': background['id'], 'background_sha256': background['sha256'],
                   'composition_id': composition['id'], 'composition_sha256': composition['sha256']}
            if automatic_videofusion:
                try:
                    row["manifest_sha256"] = await asyncio.to_thread(self._verified_composition_manifest, task, source, person, background, composition)
                except (OSError, ValueError, KeyError, TypeError, HTTPException):
                    return ("manifest_failed", {"error_code": "COMPOSITION_MANIFEST_NOT_VERIFIED"})
            return ("ok", row)

        async def _apply_ordinal_error(ordinal, kind, prompt, outcome):
            if kind == "wait_policy":
                self._wait(task_id, "VIDEOFUSION_COMPOSITION_EVIDENCE_CHANGED", "quality", "人物审核证据已变化，已停止后续背景。")
                return
            if kind == "wait_rpa_dep":
                self._wait_external(task_id, 'background', outcome, prompt['id'])
                try:
                    await asyncio.to_thread(self._remember_background_dependency, task_id)
                except (HTTPException, OSError, ValueError, KeyError, TypeError):
                    pass
                return
            if kind == "wait_external_bg":
                self._wait_external(task_id, "background", outcome, prompt["id"])
                return
            if kind == "bg_failed":
                if ordinal == 1:
                    self._hold_first_composition(task_id, "background", prompt, outcome)
                else:
                    self._sequence_failure(task_id, ordinal, prompt, 'background', outcome)
                return
            if kind == "compose_failed":
                if ordinal == 1:
                    self._hold_first_composition(task_id, "compose", prompt, outcome)
                else:
                    self._sequence_failure(task_id, ordinal, prompt, 'compose', outcome)
                return
            if kind == "quality_failed":
                if ordinal == 1:
                    self._hold_first_composition(task_id, "quality", prompt, outcome)
                else:
                    self._wait(task_id, 'COMPOSITION_PERSON_QUALITY_NOT_PASS', 'quality', f'BG{ordinal:02d} 人物质量未通过；保留已有文件并停止后续背景。')
                return
            if kind == "first_checkpoint_failed":
                self._hold_first_composition(task_id, "compose", prompt, outcome)
                return
            if kind == "first_policy_changed":
                self._hold_first_composition(task_id, "quality", prompt, outcome)
                return
            if kind == "first_human_review_wait":
                self._wait(task_id, "FIRST_COMPOSITION_REVIEW_REQUIRED", "review", "首条真实成片已保存；请验收，批准后自动生成并合成背景02–20")
                await self.event(task_id, "review", "首条真实成片已保存；等待人工审核后才扩展同一母资产的背景02–20", status="WAITING_REVIEW")
                return
            if kind == "manifest_failed":
                self._sequence_failure(task_id, ordinal, prompt, "compose", outcome)

        active_ordinals = [i for i in sorted(latest) if i not in skipped_ordinals]
        if active_ordinals:
            # Gate 1: first_ordinal MUST always complete and pass verification strictly sequentially before expanding ordinals 2..20.
            first_ord = active_ordinals[0]
            first_prompt = latest[first_ord]
            bg_status, bg_payload = await _prepare_background_step(first_ord, first_prompt)
            if bg_status != "ok":
                await _apply_ordinal_error(first_ord, bg_status, first_prompt, bg_payload)
                return
            first_job, first_bg = bg_payload
            comp_status, comp_payload = await _execute_compose_step(first_ord, first_prompt, first_job, first_bg)
            if comp_status != "ok":
                await _apply_ordinal_error(first_ord, comp_status, first_prompt, comp_payload)
                return
            completed.append(first_ord)
            serial_evidence.append(comp_payload)

        remaining_ordinals = active_ordinals[1:]
        faceswap_active = bool(self.faceswap is not None and self.faceswap.is_enabled())
        configured_workers = int(getattr(self, "compose_parallel_workers", 0) or 0)
        compose_workers = configured_workers if configured_workers > 0 else (
            2 if (automatic_videofusion and faceswap_active) else 1
        )

        if compose_workers <= 1 or len(remaining_ordinals) <= 1:
            for ordinal in remaining_ordinals:
                prompt = latest[ordinal]
                bg_status, bg_payload = await _prepare_background_step(ordinal, prompt)
                if bg_status != "ok":
                    await _apply_ordinal_error(ordinal, bg_status, prompt, bg_payload)
                    return
                job, background = bg_payload
                comp_status, comp_payload = await _execute_compose_step(ordinal, prompt, job, background)
                if comp_status != "ok":
                    await _apply_ordinal_error(ordinal, comp_status, prompt, comp_payload)
                    return
                completed.append(ordinal)
                serial_evidence.append(comp_payload)
        else:
            # Plan B Pipelined Mode: 1 single-stream background RPA prefetch producer + N local compose workers (GPU lane 0 + ANE lane 1).
            ready_queue: asyncio.Queue = asyncio.Queue()
            stop_pipeline = asyncio.Event()
            pipeline_errors: list[tuple[int, str, dict, object]] = []
            completed_rows: dict[int, dict] = {}

            async def _bg_producer():
                try:
                    for ordinal in remaining_ordinals:
                        if stop_pipeline.is_set():
                            break
                        prompt = latest[ordinal]
                        bg_status, bg_payload = await _prepare_background_step(ordinal, prompt)
                        if bg_status != "ok":
                            pipeline_errors.append((ordinal, bg_status, prompt, bg_payload))
                            stop_pipeline.set()
                            break
                        if stop_pipeline.is_set():
                            break
                        job, background = bg_payload
                        ready_queue.put_nowait((ordinal, prompt, job, background))
                except BaseException:
                    stop_pipeline.set()
                    raise
                finally:
                    for _ in range(compose_workers):
                        ready_queue.put_nowait(None)

            async def _compose_consumer():
                try:
                    while True:
                        item = await ready_queue.get()
                        if item is None:
                            break
                        if stop_pipeline.is_set():
                            continue
                        ordinal, prompt, job, background = item
                        comp_status, comp_payload = await _execute_compose_step(
                            ordinal, prompt, job, background, stop_flag=stop_pipeline
                        )
                        if comp_status == "stopped":
                            continue
                        if comp_status != "ok":
                            pipeline_errors.append((ordinal, comp_status, prompt, comp_payload))
                            stop_pipeline.set()
                            continue
                        completed_rows[ordinal] = comp_payload
                except BaseException:
                    stop_pipeline.set()
                    raise

            tasks = [
                asyncio.create_task(_bg_producer()),
                *(asyncio.create_task(_compose_consumer()) for _ in range(compose_workers)),
            ]
            results_or_excs = await asyncio.gather(*tasks, return_exceptions=True)
            for res in results_or_excs:
                if isinstance(res, BaseException):
                    raise res
            if pipeline_errors:
                err_ord, err_kind, err_prompt, err_outcome = min(pipeline_errors, key=lambda entry: entry[0])
                await _apply_ordinal_error(err_ord, err_kind, err_prompt, err_outcome)
                return
            for ord_num in sorted(completed_rows):
                completed.append(ord_num)
                serial_evidence.append(completed_rows[ord_num])
        if completed != [i for i in range(1,21) if i not in skipped_ordinals]:
            self._task_failure(task_id, 'BACKGROUND_SEQUENCE_INCOMPLETE', '尚未核验全部 20 个背景成片；保留已完成结果')
            return
        if automatic_videofusion and requested == "compose" and self._serial_active(self.repository.state()) is None:
            def finish_recompose(current):
                live_task = find(current, "tasks", task_id)
                live_batch = next((b for b in current.get("batches", []) if b.get("id") == batch_id), None)
                finished_at = now()
                live_task.update(status="COMPLETED", current_stage="final", progress=100, updated_at=finished_at)
                if live_batch:
                    live_batch.update(status="COMPLETED", active_task_id=None, updated_at=finished_at)
                    for b_item in live_batch.get("items", []):
                        if b_item.get("task_id") == task_id:
                            b_item.update(status="COMPLETED", stage="final")
                audit(current, "production.recompose_completed", batch_id,
                      f"已复用纯人像与已保存背景重新合成 {len(serial_evidence)} 条成片", task_id)
            self.repository.mutate(finish_recompose)
            return
        if skipped_ordinals:
            self._serial_complete(task_id, person, serial_evidence,skipped_ordinals=skipped_ordinals)
        else:
            self._serial_complete(task_id, person, serial_evidence)
        latest_task = find(self.repository.state(), "tasks", task_id)
        if latest_task["status"] not in {"COMPLETED", "WAITING_REVIEW", "FAILED"}:
            self._task_status(task_id, "WAITING_REVIEW", "review")

    def _sequence_failure(self, task_id, ordinal, prompt, stage, outcome):
        """Stop on the exact missing result; the next attempt may reuse earlier assets."""
        result = outcome or {}
        code = result.get('error_code') or ('BACKGROUND_FAILED' if stage == 'background' else 'COMPOSITION_FAILED')
        def record(state):
            production = find(state, 'tasks', task_id)['context']['production']
            production['background_sequence_failure'] = {'ordinal':ordinal, 'prompt_id':prompt['id'],
                'stage':stage, 'error_code':code, 'at':now()}
        self.repository.mutate(record)
        self._task_failure(task_id, code, f'BG{ordinal:02d} {stage} 未完成；已保存前序结果，等待修复后从缺失方案继续。')

    def _append_discovered(self, batch_id, parent_id, task_ids):
        def change(state):
            batch = find(state, "batches", batch_id)
            parent = find(state, "tasks", parent_id)
            for identifier in task_ids:
                if identifier in batch["task_ids"]:
                    continue
                task = find(state, "tasks", identifier)
                if task["status"] not in {"CREATED", "FAILED", "CANCELLED"}:
                    continue
                task["context"]["production"] = {**parent["context"]["production"], "previous_status": task["status"], "retry": False}
                task.update(status="QUEUED", updated_at=now())
                batch["task_ids"].append(identifier)
                batch["items"].append({"task_id": identifier, "status": "QUEUED", "stage": "collector"})
                present = {row["name"] for row in state["stages"] if row["task_id"] == identifier}
                for name in PRODUCTION_STAGES:
                    if name not in present:
                        state["stages"].append({"id": identifier + "-" + name, "task_id": identifier, "name": name,
                            "status": "not_connected" if name == "publish" else "pending", "start_time": None,
                            "end_time": None, "duration": 0, "retry_count": 0, "error": None})
            batch["updated_at"] = now()
        self.repository.mutate(change)

    def _prompts_for_context(self, task):
        state = self.repository.state()
        prod = task.get("context", {}).get("production", {})
        round_no = int(prod.get("fission_round") or 1)
        fission_map = prod.get("fission_prompt_ids") or {}
        if round_no > 1:
            allowed = set(fission_map.get(str(round_no)) or ())
            return [row for row in state["prompts"] if row["task_id"] == task["id"] and row["id"] in allowed]
        later_ids = {pid for key, ids in fission_map.items() if str(key) != "1" for pid in (ids or ())}
        # Prompt rows are normal production records.  Historic local-cutout
        # context must neither filter them nor be used to rebuild a second
        # background path.
        return [row for row in state["prompts"] if row["task_id"] == task["id"] and row["id"] not in later_ids]

    async def _saved_context(self, task):
        task_id = task["id"]
        result = task.get("collector_result") or {}
        source = next((asset for asset in reversed(self.repository.state()["assets"]) if asset["task_id"] == task_id
            and asset["type"] == "source" and asset["registry_status"] == "registered" and self.business_asset(asset)), None)
        adopted = source is not None and operator_source_adopted(task, source)
        approved = False
        if not adopted and result.get("decision") == "manual_review" and result.get("decision_reason") == "watermark_unverified":
            approved = await self.source_review.validate_approval(task_id, allow_active=True)
        if result.get("decision") != "accepted" and not adopted and not approved:
            raise HTTPException(409, "SOURCE_NOT_APPROVED：请先审核真实原片，不会重新采集")
        if source is None:
            raise HTTPException(409, "SOURCE_VIDEO_NOT_REGISTERED")
        state = await asyncio.to_thread(self.repository.state)
        group = self._serial_active(state)
        if group and group['items'][group['cursor']].get('task_id') == task_id:
            item = group['items'][group['cursor']]
            if source.get('id') != item.get('source_asset_id') or source.get('sha256') != item.get('source_sha256'):
                raise HTTPException(409, 'PERSON_SERIAL_SOURCE_CHANGED：当前来源与排队人物不一致，已停止')
        path, _ = self.registry.content(source["id"])
        if file_hash(path) != source["sha256"]:
            raise HTTPException(409, "SOURCE_VIDEO_HASH_CHANGED")
        return source, {**self.collector.context(task_id), "video_id": source.get("legacy_video_id") or result.get("video_id"), "source_video": str(path)}

    def _saved_person_quality(self, task_id, person):
        state = self.repository.state()
        result = find(state, "tasks", task_id)["context"].get("production", {}).get("results", {}).get("quality", {})
        assessment = next((row for row in reversed(state["quality_assessments"]) if row["task_id"] == task_id
            and row["asset_id"] == person["id"] and row["processing_run_id"] == result.get("run_id")), None)
        run = next((row for row in state["runs"] if assessment and row["id"] == assessment["processing_run_id"]), None)
        if (not assessment or assessment["status"] not in {"PASS", "FAIL"} or not run
                or run["task_id"] != task_id or run["stage"] != "quality" or run["provider"] != "OpenCVCutoutQualityAnalyzer"
                or run["status"] != ("success" if assessment["status"] == "PASS" else "failed")
                or result.get("status") != assessment["status"] or not assessment["fingerprint"]
                or result.get("fingerprint") != assessment["fingerprint"] or not self._alpha_available(person)):
            return None
        try:
            path = self.registry.allowed_path(result["report_path"])
            report = json.loads(path.read_text())
            if (not path.is_relative_to(self.settings.storage_root.resolve()) or report.get("mode") != "REAL"
                    or report.get("provider") != "OpenCVCutoutQualityAnalyzer" or report.get("status") != assessment["status"]
                    or report.get("fingerprint") != assessment["fingerprint"]
                    or report.get("input_sha256") != person["legacy_reference"]["alpha_sha256"]
                    or result.get("input_sha256") != person["legacy_reference"]["alpha_sha256"]):
                return None
        except (OSError, ValueError, KeyError, HTTPException):
            return None
        return assessment

    def _composition_person_quality_accepted(self, task_id, person, quality):
        # An explicit approval of this exact mother can accept a recorded FAIL;
        # UNKNOWN / missing evidence never becomes PASS and is never bypassed.
        return bool(quality and (quality.get("status") == "PASS" or
            quality.get("status") == "FAIL" and self._person_review_approved(task_id, person)))

    def _approved_first_review_inputs(self, state, task):
        production = task.get("context", {}).get("production", {})
        if (task.get("execution_mode") != "integration" or task.get("status") in
                {"PAUSED", "CANCELLED", "REJECTED", "QUARANTINED", "SKIPPED", "COMPLETED"}
                or production.get("asset_family_deleted") or production.get("first_composition", {}).get("human_review") == "APPROVED"
                or production.get("requested_stage") in {"cutout", "person", "quality", "saved_background_compose"}
                or task.get("context", {}).get("production_strategy") == "manual_compose"):
            return None
        assets = [a for a in state["assets"] if a["task_id"] == task["id"] and a.get("registry_status") == "registered"
                  and a.get("status") not in {"failed", "rejected"} and self.business_asset(a)
                  and not a.get("legacy_reference", {}).get("superseded_by_person_asset_id")]
        person = next((a for a in assets if a["id"] == production.get("current_person_asset_id") and a["type"] == "person"), None)
        if not person or self._uses_videofusion_policy(production, person):
            return None
        prompts = [p for p in self._prompts_for_context(task) if p.get("ordinal") == 1 and p.get("status") == "READY"]
        if len(prompts) != 1:
            return None
        compositions = [a for a in assets if a["type"] == "compose" and a.get("legacy_reference", {}).get("prompt_id") == prompts[0]["id"]
                        and a["legacy_reference"].get("person_asset_id") == person["id"]]
        if not compositions:
            return None
        composition = compositions[-1]
        reviews = [r for r in state["reviews"] if r["task_id"] == task["id"] and r["asset_id"] == composition["id"]]
        def order(row):
            parts = row.get("id", "").split("-")
            return ''.join(c for c in str(row.get("created_at") or "") if c.isdigit())[:20] or (parts[1] if len(parts) > 1 else "")
        # Database insertion order breaks identical timestamps, like review approval elsewhere.
        if not reviews or max(enumerate(reviews), key=lambda pair:(str(order(pair[1])), pair[0]))[1].get("status") != "approved":
            return None
        background = next((a for a in assets if a["type"] == "background" and a["id"] == composition["legacy_reference"].get("background_asset_id")
                           and a["legacy_reference"].get("prompt_id") == prompts[0]["id"]), None)
        source = next((a for a in assets if a["type"] == "source" and a.get("sha256") == person["legacy_reference"].get("source_sha256")), None)
        if not source or not background:
            return None
        return source, person, background, composition

    def _restore_approved_first_review(self, task_id):
        state = self.repository.state()
        task = find(state, "tasks", task_id)
        inputs = self._approved_first_review_inputs(state, task)
        if not inputs:
            return False
        source, person, background, composition = inputs
        quality = self._resolved_person_quality(task_id, person)
        if not self._person_review_approved(task_id, person) or not self._composition_person_quality_accepted(task_id, person, quality):
            return False
        # Rehash all media and the original report; never create a passing AI result.
        self._first_composition_checkpoint(task_id, source, person, background, composition, quality)
        return self._first_review_approved(task_id, person)

    def _resolved_person_quality(self, task_id, person):
        # Quality for an active Jianying person is recorded by the current
        # quality stage.  The former Factory-AI PERSON_READY receipt is history
        # only and cannot act as a substitute for a real current assessment.
        return self._saved_person_quality(task_id, person)

    @staticmethod
    def _quality_recheck_required(production, quality):
        return quality is None or (
            production.get("retry")
            and production.get("requested_stage") == "quality"
            and quality.get("status") != "PASS"
        )

    def _ensure_composition_review(self, task_id, composition):
        def change(state):
            if not any(row['task_id'] == task_id and row['asset_id'] == composition['id'] for row in state['reviews']):
                state['reviews'].append({'id':new_id('review'), 'task_id':task_id, 'asset_id':composition['id'],
                    'status':'pending', 'issues':[], 'note':'已复用人物质量凭据；请审核此真实成片。'})
            task_stage(state, task_id, 'review').update(status='waiting_review')
        self.repository.mutate(change)

    def _ensure_person_review(self, task_id, person, quality):
        def change(state):
            if not any(row["task_id"] == task_id and row["asset_id"] == person["id"] for row in state["reviews"]):
                state["reviews"].append({"id": new_id("review"), "task_id": task_id, "asset_id": person["id"],
                    "status": "pending", "issues": [row.get("issue", row.get("type", "UNKNOWN")) for row in (quality or {}).get("issue_segments", [])],
                    "note": "当前母资产需人工确认；几何质检 " + (quality or {}).get("status", "UNKNOWN") + "，保留原始质检记录"})
            task_stage(state, task_id, "review").update(status="waiting_review")
        self.repository.mutate(change)

    def _person_review_approved(self, task_id, person, *, allow_ai_failed=False):
        state = self.repository.state()
        task = find(state, "tasks", task_id)
        production = task["context"].get("production", {})
        rejection = production.get("rejected_review", {})
        if (task["status"] == "REJECTED" or rejection.get("asset_id") == person["id"] or not self.business_asset(person)
                or person["task_id"] != task_id or person["type"] != "person" or person["registry_status"] != "registered"
                or person["status"] in {"rejected", "failed"} or person["legacy_reference"].get("superseded_by_person_asset_id")
                or production.get("current_person_asset_id", person["id"]) != person["id"] or not self._alpha_available(person)):
            return False
        try:
            path, _ = self.registry.content(person["id"])
            manifest = self.registry.allowed_path(person["legacy_reference"]["manifest_path"])
            if file_hash(path) != person["sha256"] or file_hash(manifest) != person["legacy_reference"]["manifest_sha256"]:
                return False
        except (OSError, ValueError, KeyError, HTTPException):
            return False
        try:
            policy = production.get("videofusion_policy", {})
            # Ordinary approved person versions have no VideoFusion receipt.
            # Enter the strict automatic branch only when its v2 policy is
            # actually present, then otherwise evaluate the real review below.
            if policy.get("schema") == AUTOMATIC_POLICY_SCHEMA and policy.get("source_asset_id"):
                source = find(state, "assets", policy["source_asset_id"])
                if self._automatic_videofusion_receipt_valid(state, task, person, source):
                    return True
        except (HTTPException, KeyError, TypeError, ValueError):
            return False
        reviews = [row for row in state["reviews"] if row["task_id"] == task_id and row["asset_id"] == person["id"]]
        if reviews:
            def review_order(pair):
                parts = pair[1].get("id", "").split("-")
                timestamp = parts[1] if len(parts) > 1 and parts[1].isdigit() else ""
                created = "".join(character for character in str(pair[1].get("created_at") or "") if character.isdigit())[:20]
                return created or timestamp, pair[0]
            latest = max(enumerate(reviews), key=review_order)[1]
            return latest["status"] == "approved"
        del allow_ai_failed
        quality = self._resolved_person_quality(task_id, person)
        return bool(quality and quality["status"] == "PASS" and not self.policy()["person_review_required"])

    async def _requested_stage(self, batch_id, task):
        task_id = task["id"]
        production = task["context"]["production"]
        stage = production["requested_stage"]
        try:
            source, context = await self._saved_context(task)
        except (HTTPException, OSError, ValueError, KeyError) as exc:
            self._task_failure(task_id, "SAVED_SOURCE_NOT_VERIFIED", str(exc.detail) if isinstance(exc, HTTPException) else "原片证据不可用；不会重新采集或下载")
            return
        if stage in {"cutout", "person"}:
            person = None if production.get("retry") else self._asset(task_id, "person")
            if person is None:
                outcome = await self._video_stage(batch_id, task_id, "cutout", context)
                if not outcome or outcome["status"] != "READY":
                    return
                person = self._asset(task_id, "person")
            if person is None:
                self._task_failure(task_id, "CUTOUT_OUTPUT_BOUNDARY", "未登记真实 RGB + Alpha 母资产")
                return
            self._stage_status(task_id, "person", "success")
            await self._quality(batch_id, task_id, person)
            if production.get("automatic") and self._person_review_approved(task_id, person):
                self.repository.mutate(lambda state: find(state, "tasks", task_id)["context"]["production"].update(requested_stage=None, retry=False))
                await self._task(batch_id, task_id)
            else:
                self._ensure_person_review(task_id, person, self._resolved_person_quality(task_id, person))
                self._wait(task_id, "PERSON_QUALITY_REVIEW_REQUIRED", "review", "质检异常区间已保存；修复或审核后自动继续背景和合成")
            return
        if stage == "quality":
            person = self._asset(task_id, "person")
            if person is None:
                self._task_failure(task_id, "PERSON_ASSET_REQUIRED", "需要已保存 RGB + Alpha 母资产；未自动抠像")
                return
            quality = self._resolved_person_quality(task_id, person)
            # A scoped quality retry must re-evaluate the immutable saved
            # Alpha when the last report failed.  Reusing that failed report
            # leaves a task stuck after the analyzer itself has been fixed.
            # This branch deliberately does not enter the Jianying cutout
            # stage or invoke any external background provider.
            if self._quality_recheck_required(production, quality):
                await self._quality(batch_id, task_id, person)
            if production.get("automatic") and self._person_review_approved(task_id, person):
                self.repository.mutate(lambda state: find(state, "tasks", task_id)["context"]["production"].update(requested_stage=None, retry=False))
                await self._task(batch_id, task_id)
            else:
                self._ensure_person_review(task_id, person, self._resolved_person_quality(task_id, person))
                self._wait(task_id, "PERSON_QUALITY_REVIEW_REQUIRED", "review", "质检已保存；需要审核当前母资产版本")
            return
        if stage == "prompt":
            current = find(self.repository.state(), "tasks", task_id)
            selected = current.get("context", {}).get("production", {}).get("current_person_asset_id")
            if selected:
                person = self._asset(task_id, "person")
                if person is None or not self._person_review_approved(task_id, person):
                    self._wait(task_id, "PERSON_QUALITY_REVIEW_REQUIRED", "review", "当前人物尚未审核通过；未请求提示词或背景")
                    return
            outcome = await self._video_stage(batch_id, task_id, "prompt", context)
            if outcome and outcome["status"] == "READY":
                prompts = {row.get("ordinal"): row for row in self._prompts_for_context(find(self.repository.state(), "tasks", task_id)) if row["status"] != "MOCK"}
                if set(prompts) != set(range(1, 21)) or any(row["status"] != "READY" for row in prompts.values()):
                    self._task_failure(task_id, "PROMPT_SET_INVALID", "未保存完整的20组真实提示词；不会自动生成背景")
                else:
                    current = find(self.repository.state(), "tasks", task_id)
                    if current["status"] == "REJECTED" or current["context"]["production"].get("rejected_review"):
                        self._task_status(task_id, "REJECTED", "review")
                        return
                    person = self._asset(task_id, "person")
                    if (person is not None and not self._person_review_approved(task_id, person)
                            or person is None and current["context"]["production"].get("current_person_asset_id")):
                        self._task_status(task_id, "WAITING_REVIEW", "review")
                        await self.event(task_id, "review", "20组提示词已保存；当前母资产仍待人工审核，未生成背景或合成", status="WAITING_REVIEW")
                    else:
                        if production.get("automatic") and person is not None:
                            self.repository.mutate(lambda state: find(state, "tasks", task_id)["context"]["production"].update(
                                requested_stage=None, requested_prompt_id=None, retry=False))
                            current = find(self.repository.state(), "tasks", task_id)
                            await self._post_person_pipeline(batch_id, current, source, person, context)
                        else:
                            self._task_status(task_id, "COLLECTED", "prompt")
            return
        person = self._asset(task_id, "person")
        if person is None or not self._person_review_approved(task_id, person):
            current = find(self.repository.state(), "tasks", task_id)
            status = "REJECTED" if current["status"] == "REJECTED" or current["context"]["production"].get("rejected_review") else "WAITING_REVIEW"
            self._task_status(task_id, status, "review")
            await self.event(task_id, "review", "PERSON_REVIEW_REQUIRED：当前母资产未批准或证据已变化，未请求付费背景", status=status)
            return
        prompt_id = production.get("requested_prompt_id")
        prompts = [row for row in self._prompts_for_context(task) if row["status"] == "READY"]
        prompt = next((row for row in prompts if row["id"] == prompt_id), None) if prompt_id else next((row for row in prompts if row.get("ordinal") == 1), None)
        if prompt is None:
            self._task_failure(task_id, "PROMPT_REQUIRED", "请选择该任务已保存的提示词；未自动生成提示词")
            return
        job = {"id": f"BG{prompt['ordinal']:02d}", "prompt": prompt["prompt"], "negative_prompt": prompt["negative_prompt"], "scene": prompt["scene_type"]}
        background = self._asset(task_id, "background", prompt["id"])
        if background is None:
            outcome = await self._video_stage(batch_id, task_id, "background", {**context, "job": job}, prompt=prompt)
            if not outcome or outcome["status"] != "READY":
                return
            background = self._asset(task_id, "background", prompt["id"])
        if background is None:
            self._task_failure(task_id, "BACKGROUND_ASSET_NOT_VERIFIED", "请求没有真实背景文件，未登记完成")
            return
        if production.get("automatic"):
            self.repository.mutate(lambda state: find(state, "tasks", task_id)["context"]["production"].update(
                requested_stage=None, requested_prompt_id=None, retry=False))
            current = find(self.repository.state(), "tasks", task_id)
            await self._post_person_pipeline(batch_id, current, source, person, context)
        else:
            self._task_status(task_id, "COLLECTED", "background")

    def _hold_first_composition(self, task_id, stage, prompt, outcome):
        code = (outcome or {}).get("error_code") or "FIRST_COMPOSITION_FAILED"
        self._wait(task_id, code, stage, (outcome or {}).get("error_message") or "首条成片未通过当前阶段；已有母资产、背景与成片保留，修复后继续原任务")
        def change(state):
            task = find(state, "tasks", task_id)
            if task["status"] == "QUARANTINED":
                return
            task["context"]["production"]["first_composition"] = {"status": "BLOCKED", "stage": stage,
                "prompt_id": prompt["id"], "error_code": code, "updated_at": now(), "background_limit": 20}
            task["context"]["production"]["waiting"]["prompt_id"] = prompt["id"]
        self.repository.mutate(change)

    def _first_review_approved(self, task_id, person=None):
        state = self.repository.state()
        production = find(state, "tasks", task_id)["context"].get("production", {})
        checkpoint = production.get("first_composition", {})
        rejection = production.get("rejected_review", {})
        if checkpoint.get("status") not in {"PASS", "VERIFIED"} or rejection.get("asset_id") in {
                checkpoint.get("composition_asset_id"), production.get("current_person_asset_id")} and rejection:
            return False
        person_id = person["id"] if person else production.get("current_person_asset_id")
        if person_id and checkpoint.get("person_asset_id") != person_id:
            return False
        asset = next((row for row in state["assets"] if row["id"] == checkpoint.get("composition_asset_id")), None)
        if (not asset or not self.business_asset(asset) or asset.get("sha256") != checkpoint.get("composition_sha256")
                or asset.get("legacy_reference", {}).get("superseded_by_person_asset_id")):
            return False
        try:
            source = next((row for row in state["assets"] if row["task_id"] == task_id and row["type"] == "source" and self.business_asset(row)
                and row["registry_status"] == "registered" and row.get("sha256") == checkpoint.get("source_sha256")), None)
            if not source or file_hash(self.registry.content(source["id"])[0]) != checkpoint.get("source_sha256"):
                return False
            for kind, identifier, expected in (("compose", checkpoint.get("composition_asset_id"), checkpoint.get("composition_sha256")),
                    ("person", checkpoint.get("person_asset_id"), checkpoint.get("rgb_sha256")),
                    ("background", checkpoint.get("background_asset_id"), checkpoint.get("background_sha256"))):
                item = next((row for row in state["assets"] if row["id"] == identifier), None)
                if (not item or item["task_id"] != task_id or item["type"] != kind or item["registry_status"] != "registered"
                        or not self.business_asset(item) or item["status"] in {"rejected", "failed"}
                        or item["sha256"] != expected or file_hash(self.registry.content(identifier)[0]) != expected):
                    return False
                if kind == "person" and (item["legacy_reference"].get("alpha_sha256") != checkpoint.get("alpha_sha256") or not self._alpha_available(item)):
                    return False
        except (HTTPException, OSError, ValueError, KeyError):
            return False
        reviews = [row for row in state["reviews"] if row["task_id"] == task_id and row["asset_id"] == asset["id"]]
        def review_order(pair):
            parts = pair[1].get("id", "").split("-")
            timestamp = parts[1] if len(parts) > 1 and parts[1].isdigit() else ""
            created = "".join(character for character in str(pair[1].get("created_at") or "") if character.isdigit())[:20]
            return created or timestamp, pair[0]
        return bool(reviews and max(enumerate(reviews), key=review_order)[1]["status"] == "approved")

    @staticmethod
    def _uses_videofusion_policy(production, person):
        policy = production.get("videofusion_policy", {})
        return bool(person and person.get("source_system") == "VideoFusionStudio"
                    and production.get("current_person_asset_id") == person.get("id")
                    and policy.get("person_asset_id") == person.get("id")
                    and policy.get("schema") in {"factory.videofusion-policy.v1", AUTOMATIC_POLICY_SCHEMA})

    def _first_composition_release_allowed(self, task_id, person=None):
        state = self.repository.state()
        production = find(state, "tasks", task_id)["context"].get("production", {})
        if person is None:
            person = next((a for a in state.get("assets", []) if a.get("id") == production.get("current_person_asset_id")), None)
        if self._uses_videofusion_policy(production, person):
            return self._videofusion_first_composition_verified(task_id, person)
        return self._first_review_approved(task_id, person)

    def _videofusion_first_composition_verified(self, task_id, person):
        try:
            state = self.repository.state()
            task = find(state, "tasks", task_id)
            production = task["context"]["production"]
            checkpoint = production["first_composition"]
            policy = production["videofusion_policy"]
            if (not self._videofusion_auto_composition_policy(task_id, person)
                    or not self._person_review_approved(task_id, person)
                    or checkpoint.get("policy_id") != policy["handoff_id"]
                    or checkpoint.get("composition_review_mode") != "AUTOMATIC_POLICY"
                    or checkpoint.get("human_review") != "NOT_REQUIRED"
                    or not verified_person_quality_checkpoint(policy, checkpoint)
                    or checkpoint.get("full_decode_verified") is not True
                    or checkpoint.get("person_asset_id") != person["id"]
                    or checkpoint.get("rgb_sha256") != person["sha256"]
                    or checkpoint.get("alpha_sha256") != person["legacy_reference"]["alpha_sha256"]):
                return False
            source = find(state, "assets", policy["source_asset_id"])
            background = find(state, "assets", checkpoint["background_asset_id"])
            composition = find(state, "assets", checkpoint["composition_asset_id"])
            if (checkpoint["source_sha256"] != policy["source_sha256"] or source["sha256"] != policy["source_sha256"]
                    or checkpoint["background_sha256"] != background["sha256"]
                    or checkpoint["composition_sha256"] != composition["sha256"]
                    or any(row.get("task_id") == task_id and row.get("asset_id") == composition["id"]
                           and row.get("status") == "rejected" for row in state["reviews"])):
                return False
            for asset, kind in ((source, "source"), (background, "background"), (composition, "compose")):
                if (asset["type"] != kind or asset["task_id"] != task_id or asset["registry_status"] != "registered"
                        or asset["status"].lower() in {"failed", "rejected", "media_deleted"}
                        or asset["legacy_reference"].get("superseded_by_person_asset_id")
                        or not self.business_asset(asset) or file_hash(self.registry.content(asset["id"])[0]) != asset["sha256"]):
                    return False
            quality = self._resolved_person_quality(task_id, person)
            if (not quality or quality.get("status") != checkpoint["geometry_status"] or quality.get("id") != checkpoint["quality_id"]
                    or quality.get("fingerprint") != checkpoint["quality_fingerprint"]
                    or quality.get("processing_run_id") != checkpoint["quality_processing_run_id"]):
                return False
            report = self.registry.allowed_path(checkpoint["quality_report_path"])
            return bool(report.is_relative_to(self.settings.storage_root.resolve())
                and file_hash(report) == checkpoint["quality_report_sha256"]
                and self._verified_composition_manifest(task, source, person, background, composition) == checkpoint["manifest_sha256"])
        except (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError):
            return False

    def _videofusion_auto_composition_policy(self, task_id, person):
        if not person or person.get("source_system") != "VideoFusionStudio" or person.get("task_id") != task_id:
            return False
        state = self.repository.state()
        task = next((row for row in state.get("tasks", []) if row.get("id") == task_id), None)
        if not task:
            return False
        production = task.get("context", {}).get("production", {})
        policy = production.get("videofusion_policy", {})
        proof = person.get("legacy_reference", {}).get("videofusion_handoff", {})
        if policy.get("schema") == AUTOMATIC_POLICY_SCHEMA:
            try:
                source = find(state, "assets", policy["source_asset_id"])
            except (HTTPException, KeyError, TypeError):
                return False
            return self._automatic_videofusion_receipt_valid(state, task, person, source)
        review = next((row for row in state.get("reviews", []) if row.get("id") == policy.get("person_review_id")
                       and row.get("task_id") == task_id and row.get("asset_id") == person.get("id")), None)
        return bool(policy.get("schema") == "factory.videofusion-policy.v1"
            and policy.get("composition_review") in COMPOSITION_REVIEW_POLICIES
            and policy.get("cutout_review") == "HUMAN_REQUIRED"
            and policy.get("person_asset_id") == person.get("id")
            and proof.get("schema") == "videofusion.person-approved.v1"
            and policy.get("handoff_id") and proof.get("bound_source_sha256") == policy.get("source_sha256")
            and policy.get("person_review_id") and policy.get("source_asset_id") == proof.get("source_asset_id")
            and policy.get("source_sha256") == proof.get("source_sha256")
            and policy.get("handoff_id") == proof.get("handoff_id")
            and proof.get("registered_rgb_sha256") == person.get("sha256")
            and proof.get("registered_alpha_sha256") == person.get("legacy_reference", {}).get("alpha_sha256")
            and production.get("current_person_asset_id") == person.get("id")
            and review and review.get("status") == "approved"
            and person.get("status") == "approved"
            and not any(r.get("task_id") == task_id and r.get("asset_id") == person["id"]
                        and r.get("status") == "rejected" for r in state["reviews"])
            and any(a.get("task_id") == task_id and a.get("action") == "review.approve"
                    and a.get("entity_id") == review["id"] for a in state.get("audits", [])))

    def _videofusion_person_quality_accepted(self, task_id, person, quality):
        if not quality or quality.get("status") not in {"PASS", "FAIL"}:
            return False
        if quality["status"] == "PASS":
            return True
        task = find(self.repository.state(), "tasks", task_id)
        policy = task["context"]["production"].get("videofusion_policy", {})
        # New fully automatic exports never convert a diagnostic geometry FAIL
        # into a pass.  A real first-composition alpha quality pass is required
        # before BG02–20 or the completion archive can advance.
        if policy.get("schema") == AUTOMATIC_POLICY_SCHEMA:
            return False
        return (policy.get("composition_review") == PERSON_APPROVAL_POLICY
                and self._videofusion_auto_composition_policy(task_id, person))

    def _verified_composition_manifest(self, task, source, person, background, composition):
        from app.integrations.completed_videos import verified_composition_manifest

        return verified_composition_manifest(self.settings.storage_root, task, source, person, background, composition)

    def _first_composition_checkpoint(self, task_id, source, person, background, composition, quality):
        for asset in (source, person, background, composition):
            if asset.get("task_id") != task_id or asset.get("registry_status") != "registered" or not self.business_asset(asset):
                raise ValueError("FIRST_COMPOSITION_ASSET_NOT_REAL")
            path, _ = self.registry.content(asset["id"])
            if file_hash(path) != asset["sha256"]:
                raise ValueError("FIRST_COMPOSITION_ASSET_HASH_MISMATCH")
        reference = person["legacy_reference"]
        alpha_path = self.registry.allowed_path(reference["alpha_path"])
        person_manifest = self.registry.allowed_path(reference["manifest_path"])
        if file_hash(alpha_path) != reference["alpha_sha256"] or file_hash(person_manifest) != reference["manifest_sha256"]:
            raise ValueError("FIRST_COMPOSITION_PERSON_EVIDENCE_CHANGED")
        state = self.repository.state()
        task = find(state, "tasks", task_id)
        manifest_sha256 = self._verified_composition_manifest(task, source, person, background, composition)
        manifest_path = self.registry.allowed_path(composition["legacy_reference"]["manifest_path"])
        if quality.get('quality_source') == 'PERSON_READY':
            raise ValueError('LEGACY_CUTOUT_QUALITY_RECEIPT_RETIRED')
        persisted_quality = next((row for row in state["quality_assessments"] if row["id"] == quality["id"]), None)
        run = next((row for row in state["runs"] if row["id"] == quality["processing_run_id"]), None)
        result = task["context"]["production"].get("results", {}).get("quality", {})
        if (not persisted_quality or persisted_quality["task_id"] != task_id or persisted_quality["asset_id"] != person["id"]
                or persisted_quality["status"] not in {"PASS", "FAIL"} or not run or run["task_id"] != task_id or run["stage"] != "quality"
                or run["status"] != ("success" if persisted_quality["status"] == "PASS" else "failed")
                or persisted_quality["status"] == "FAIL" and not self._person_review_approved(task_id, person)
                or result.get("status") != persisted_quality["status"] or result.get("run_id") != run["id"] or result.get("input_sha256") != reference["alpha_sha256"]
                or not persisted_quality["fingerprint"] or result.get("fingerprint") != persisted_quality["fingerprint"]):
            raise ValueError("FIRST_COMPOSITION_QUALITY_EVIDENCE_MISMATCH")
        report_path = self.registry.allowed_path(result["report_path"])
        report = json.loads(report_path.read_text())
        if (not report_path.is_relative_to(self.settings.storage_root.resolve()) or report.get("status") != persisted_quality["status"]
                or report.get("fingerprint") != persisted_quality["fingerprint"] or report.get("input_sha256") != reference["alpha_sha256"]):
            raise ValueError("FIRST_COMPOSITION_QUALITY_REPORT_MISMATCH")
        basis = {"source_sha256": source["sha256"], "person_asset_id": person["id"], "rgb_sha256": person["sha256"],
            "alpha_sha256": person["legacy_reference"]["alpha_sha256"], "background_asset_id": background["id"], "background_sha256": background["sha256"],
            "composition_asset_id": composition["id"], "composition_sha256": composition["sha256"], "manifest_sha256": manifest_sha256,
            "quality_fingerprint": persisted_quality["fingerprint"], "quality_report_sha256": file_hash(report_path)}
        fingerprint = hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()
        automatic_videofusion = (self._videofusion_auto_composition_policy(task_id, person)
            and self._videofusion_person_quality_accepted(task_id, person, persisted_quality))
        policy = task["context"]["production"].get("videofusion_policy", {})
        if (policy.get("schema") == AUTOMATIC_POLICY_SCHEMA and persisted_quality["status"] != "PASS"):
            raise ValueError("VIDEOFUSION_AUTOMATIC_FIRST_COMPOSITION_QUALITY_NOT_PASS")
        adopted_geometry = (automatic_videofusion and persisted_quality["status"] == "FAIL"
                            and policy.get("schema") == "factory.videofusion-policy.v1")
        checkpoint = {**basis, "fingerprint": fingerprint, "status": "PASS" if persisted_quality["status"] == "PASS" else "VERIFIED",
            "geometry_status": persisted_quality["status"],
            "semantic_status": "NOT_REVIEWED" if automatic_videofusion else "WAITING_HUMAN_REVIEW",
            "composition_review_mode": "AUTOMATIC_POLICY" if automatic_videofusion else "HUMAN_REQUIRED",
            "policy_id": task["context"]["production"].get("videofusion_policy", {}).get("handoff_id") if automatic_videofusion else None,
            "quality_id": quality["id"], "quality_processing_run_id": run["id"],
            "composition_processing_run_id": composition["legacy_reference"]["processing_run_id"], "manifest_path": str(manifest_path),
            "full_decode_verified": True, "background_limit": 20,
            "human_review": "NOT_REQUIRED" if automatic_videofusion else "PENDING",
            "quality_report_path": str(report_path), "verified_at": now()}
        if adopted_geometry:
            checkpoint.update(person_quality_acceptance="HUMAN_APPROVAL",
                person_quality_review_id=task["context"]["production"]["videofusion_policy"]["person_review_id"])
        def change(current):
            production = find(current, "tasks", task_id)["context"]["production"]
            checkpoints = production.setdefault("first_composition_checkpoints", [])
            saved = next((row for row in checkpoints if row["fingerprint"] == fingerprint), None)
            if saved is None:
                checkpoints.append(checkpoint)
            selected = production.get("first_composition", {})
            if automatic_videofusion:
                if saved is not None and saved.get("composition_review_mode") != "AUTOMATIC_POLICY":
                    checkpoints.append(checkpoint)
                production["first_composition"] = checkpoint
            else:
                production["first_composition"] = selected if selected.get("fingerprint") == fingerprint and selected.get("human_review") == "APPROVED" else saved or checkpoint
            if production.get("current_person_asset_id", person["id"]) != person["id"]:
                raise ValueError("FIRST_COMPOSITION_PERSON_CHANGED")
            decisions = [r for r in current["reviews"] if r["task_id"] == task_id and r["asset_id"] == composition["id"]]
            def review_order(pair):
                row = pair[1]
                stamp = ''.join(c for c in str(row.get("created_at") or "") if c.isdigit())[:20]
                parts = row.get("id", "").split("-")
                return stamp or (parts[1] if len(parts) > 1 else ""), pair[0]
            latest = max(enumerate(decisions), key=review_order)[1] if decisions else None
            if not automatic_videofusion and latest and latest.get("status") == "approved" and production["first_composition"].get("human_review") != "APPROVED":
                production["first_composition"].update(human_review="APPROVED", review_id=latest.get("id"), approved_at=now())

        self.repository.mutate(change)

    async def _recompose_saved(self, batch_id, task):
        """A review repair cannot restart search, download, prompt or background requests."""
        task_id = task["id"]
        state = self.repository.state()
        production = task["context"].get("production", {})
        current_person = production.get("requested_person_asset_id") or production.get("current_person_asset_id")
        person = next((asset for asset in reversed(state["assets"]) if asset["task_id"] == task_id and asset["type"] == "person"
                       and (not current_person or asset["id"] == current_person) and asset["registry_status"] == "registered" and self.business_asset(asset)), None)
        source = next((asset for asset in state["assets"] if asset["task_id"] == task_id and asset["type"] == "source" and asset["registry_status"] == "registered" and self.business_asset(asset)), None)
        backgrounds = [asset for asset in state["assets"] if asset["task_id"] == task_id and asset["type"] == "background" and asset["registry_status"] == "registered" and self.business_asset(asset)]
        if not person or not source or not backgrounds or not self._alpha_available(person):
            self._task_failure(task_id, "SAVED_COMPOSE_INPUT_REQUIRED", "需要已验证原片、RGB/Alpha 母资产和已有背景；不会自动生成或重新采集")
            return
        self.registry.content(person["id"])
        self.registry.content(source["id"])
        try:
            source, context = await self._saved_context(task)
        except (HTTPException, OSError, ValueError, KeyError):
            self._task_failure(task_id, "SAVED_SOURCE_NOT_VERIFIED", "原片证据不可用；未重新采集或下载")
            return
        latest = {asset["legacy_reference"].get("prompt_id"): asset for asset in backgrounds}
        if production.get("requested_prompt_id"):
            latest = {key: value for key, value in latest.items() if key == production["requested_prompt_id"]}
        completed = 0
        for prompt_id, background in sorted(latest.items(), key=lambda pair: next((row.get("ordinal", 0) for row in state["prompts"] if row["id"] == pair[0]), 0)):
            await self._task_checkpoint(batch_id, task_id)
            prompt = next((row for row in state["prompts"] if row["id"] == prompt_id), None)
            if not prompt or prompt["status"] == "MOCK":
                self._task_failure(task_id, "BACKGROUND_PROMPT_ASSOCIATION_MISSING", "已有背景缺少真实 Prompt 关联；没有发送新的外部请求")
                continue
            if prompt.get("ordinal", 1) > 1 and not self._first_composition_release_allowed(task_id, person):
                self._task_status(task_id, "WAITING_REVIEW", "review")
                return
            job = {"id": f"BG{prompt['ordinal']:02d}", "prompt": prompt["prompt"], "negative_prompt": prompt["negative_prompt"], "scene": prompt["scene_type"]}
            compose_context = {**context, "job": job, "person_asset": person, "background_asset": background}
            if self.faceswap is not None:
                live_state = self.repository.state()
                compose_context["faceswap"] = self.faceswap.build_compose_payload(find(live_state, "tasks", task_id), person, prompt, state=live_state)
            outcome = await self._video_stage(batch_id, task_id, "compose", compose_context, prompt=prompt)
            if outcome and outcome["status"] == "READY":
                composition = self._asset(task_id, "compose", prompt_id, person=person, background=background)
                if composition:
                    quality = await self._quality(batch_id, task_id, person, composition)
                    if prompt.get("ordinal") == 1:
                        if not self._composition_person_quality_accepted(task_id, person, quality):
                            self._hold_first_composition(task_id, "quality", prompt, {"error_code": "FIRST_COMPOSITION_QUALITY_NOT_PASS"})
                            return
                        try:
                            self._first_composition_checkpoint(task_id, source, person, background, composition, quality)
                        except (OSError, ValueError, KeyError):
                            self._hold_first_composition(task_id, "compose", prompt, {"error_code": "FIRST_COMPOSITION_NOT_VERIFIED"})
                            return
                        if not self._first_review_approved(task_id, person):
                            self._task_status(task_id, "WAITING_REVIEW", "review")
                            return
                    completed += 1
        if completed:
            self._task_status(task_id, "WAITING_REVIEW", "review")
        else:
            self._task_failure(task_id, "SAVED_COMPOSITIONS_NOT_COMPLETED", "未生成可核验的新成片；原母资产、背景与失败执行记录保留")

    async def _video_stage(self, batch_id, task_id, stage, context, prompt=None):
        # Do not permit an environment flag or a partially constructed service
        # to revive a Factory/Comfy/RVM cutout provider.
        if stage in {"cutout", "person"}:
            self._wait(task_id, "VIDEOFUSION_JIANYING_QUEUE_REQUIRED", stage,
                       "请从素材入口提交原始视频到嵌入式剪映精细抠像队列；旧 Factory/Comfy/RVM 抠像不会执行。")
            return {"status": "WAITING_MANUAL", "error_code": "VIDEOFUSION_JIANYING_QUEUE_REQUIRED", "retryable": False}
        # The alpha-passed embedded Jianying receipt is a deliberately narrow
        # no-fee authorization for prompt/background only.  All ordinary
        # production stays on the existing budget ledger.
        authorization = (self._external_authorization(task_id, stage)
                         if stage in {"prompt", "background"} else None)
        automatic_authorization = authorization if authorization and authorization.get("automatic_videofusion") else None
        allow_dup = self._allow_duplicate_billing()
        fission_round = int(find(self.repository.state(), "tasks", task_id).get("context", {}).get("production", {}).get("fission_round") or 1)
        context = {**context,
                   "allow_duplicate_billing": allow_dup,
                   "external_budget_required": automatic_authorization is None,
                   "external_budget_root": str(self.settings.storage_root),
                   **({"fission_round": fission_round} if fission_round > 1 else {})}
        if automatic_authorization is not None:
            context["automatic_videofusion_authorization"] = automatic_authorization
        names = stage_requirements(stage, videofusion=self.videofusion_composition,
                                   jianying=self.jianying_cutout_only)
        checked = await self.readiness.check(refresh=True, stage=stage, task_id=task_id)
        missing = [row for row in checked["checks"] if row.get("name") in names and row["status"] != "READY"]
        if missing or not names <= {row["name"] for row in checked["checks"]}:
            self._wait(task_id, "DEPENDENCY_NOT_READY", stage, "；".join(row.get("message", row["name"]) for row in missing) or "缺少当前阶段依赖")
            if stage=='background' and prompt:
                def remember_prompt(current):
                    production=find(current,'tasks',task_id)['context']['production']
                    if production.get('waiting',{}).get('reason')=='DEPENDENCY_NOT_READY':
                        production['waiting']['prompt_id']=prompt['id']
                await asyncio.to_thread(self.repository.mutate,remember_prompt)
                try:await asyncio.to_thread(self._remember_background_dependency,task_id)
                except (HTTPException,OSError,ValueError,KeyError,TypeError):pass
            await self.event(task_id, stage, "等待当前阶段依赖；已完成步骤和资产保留", status="WAITING_MANUAL", data={"checks": missing})
            return {"status": "WAITING_MANUAL", "error_code": "DEPENDENCY_NOT_READY", "retryable": False}
        provider = self.providers[stage]
        attempts = self.policy()["retry_limit"] if (stage == "compose" or (allow_dup and stage == "prompt")) else 0
        for attempt in range(attempts + 1):
            result = await self._stage(batch_id, task_id, stage, type(provider).__name__,
                lambda run_id, directory, callback: provider.execute(stage, {**context, "run_id": run_id}, directory,
                    callback, self.cancels[batch_id]), prompt=prompt, context=context)
            wait_code = self._external_wait_code(result)
            if stage in {"prompt", "background"} and wait_code in EXTERNAL_WAIT_ERRORS:
                if not (allow_dup and wait_code == "UNKNOWN_EXTERNAL_REQUEST"):
                    self._wait_external(task_id, stage, result, prompt["id"] if prompt else None)
                    return result
            if (result.get("status") != "FAILED" or not result.get("retryable")
                    or (result.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST" and not allow_dup)
                    or attempt == attempts):
                return result
            label = "允许重复计费，重试当前阶段" if allow_dup and stage in {"prompt", "background"} else "本地可重试错误，安全恢复"
            await self.event(task_id, stage, f"{label} {attempt + 1}/{attempts}；沿用 journal 与输入指纹")
            await asyncio.sleep(min(2 ** attempt, 5))

    @staticmethod
    def _external_wait_code(result):
        if not isinstance(result, dict):
            return ""
        code = str(result.get("error_code") or "")
        message = str(result.get("error_message") or result.get("message") or "")
        text = f"{code} {message}".casefold()
        if any(marker in text for marker in EXTERNAL_DOWNLOAD_MARKERS):
            return "BACKGROUND_DOWNLOAD_PENDING"
        if any(marker in text for marker in EXTERNAL_IDENTITY_MARKERS):
            return "BACKGROUND_IMAGE_IDENTITY_UNCONFIRMED"
        for marker in EXTERNAL_AUTHORIZATION_ERRORS:
            if code.split(":", 1)[0] == marker or marker.casefold() in text:
                return marker
        if any(marker in text for marker in EXTERNAL_UNKNOWN_MARKERS):
            return "UNKNOWN_EXTERNAL_REQUEST"
        return code

    @classmethod
    def _normalize_external_result(cls, stage, result, *, allow_duplicate_billing=False):
        """Keep an uncertain paid/external outcome resumable and never terminal."""
        if stage not in {"prompt", "background"} or not isinstance(result, dict):
            return result
        message = result.get('error_message') or result.get('message')
        wait_code = ('UNKNOWN_EXTERNAL_REQUEST' if stage == 'background' and desktop.browser_frame_error(message)
                     else cls._external_wait_code(result))
        if wait_code not in EXTERNAL_WAIT_ERRORS:
            return result
        if result.get("status") not in {"FAILED", "CANCELLED", "ERROR"}:
            return result
        normalized = dict(result)
        original_code = normalized.get("error_code")
        if allow_duplicate_billing and wait_code == "UNKNOWN_EXTERNAL_REQUEST":
            normalized.update(status="FAILED", error_code=wait_code, retryable=True)
        else:
            normalized.update(status="WAITING_REVIEW", error_code=wait_code, retryable=False)
        if original_code and original_code != wait_code:
            normalized["external_original_error_code"] = original_code
        normalized["error_message"] = normalized.get("error_message") or normalized.get("message") or wait_code
        return normalized

    def _external_authorization(self, task_id, stage):
        automatic = self._automatic_external_authorization(task_id, stage)
        if automatic is not None:
            return automatic
        family = "prompt" if stage == "prompt" else "background"
        if configured_cloud_api_policy(self.settings.storage_root, family) is not None:
            status = authorization_status(self.settings.storage_root, family, task_id)
            return {"ready": status["ready"], "sha256": status.get("sha256", "MISSING"),
                    "error_code": status["error_code"],
                    "error_message": None if status["ready"] else "无法读取提示词模型 API 的本机调用设置。"}
        directory = self.settings.storage_root / "external_budget"
        fingerprint = "MISSING"
        try:
            raw = (directory / "active.json").read_bytes()
            fingerprint = hashlib.sha256(raw).hexdigest()
            authorized = json.loads(raw)
            limits = authorized.get("limits", {})
            if authorized.get("status") != "APPROVED" or not isinstance(limits, dict) or family not in limits:
                raise ValueError("authorization missing required family")
            tasks = _family_task_ids(authorized, family)
            if tasks is not None and (not isinstance(tasks, list) or task_id not in tasks):
                return {"ready": False, "sha256": fingerprint, "error_code": "EXTERNAL_TASK_NOT_AUTHORIZED",
                    "error_message": "当前费用授权不包含此任务；已完成的媒体与审核保留，不重复提交或占用生产队列"}
            limit = limits[family]
            if limit is None:
                if authorized.get("limit_policy") != "UNLIMITED_USER_AUTHORIZED":
                    raise ValueError("unlimited authorization not approved")
            elif not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
                raise ValueError("invalid authorization limit")
            used = 0
            for path in directory.glob("*.json"):
                if path.name == "active.json":
                    continue
                ledger = json.loads(path.read_text())
                if ledger.get("authorization_id") == authorized.get("id"):
                    used += sum(row.get("family") == family for row in ledger.get("requests", []))
            if limit is not None and used >= limit:
                return {"ready": False, "sha256": fingerprint, "error_code": "EXTERNAL_BUDGET_EXHAUSTED",
                    "error_message": f"当前{family}授权额度已用尽；请明确授权后再继续。已生成资产及首条审核保留，不会逐项重复失败或重新抠像"}
            return {"ready": True, "sha256": fingerprint}
        except (OSError, ValueError, TypeError, AttributeError, ExternalBudgetExceeded):
            return {"ready": False, "sha256": fingerprint, "error_code": "EXTERNAL_AUTHORIZATION_REQUIRED",
                "error_message": f"缺少此任务可用的{family}费用授权；其它接口授权不能替代背景或提示词授权，已完成资产保留"}

    def _automatic_external_authorization(self, task_id, stage, *, state=None):
        """Return the narrow, immutable no-fee authorization for Jianying exports.

        This is intentionally not a blanket replacement for the external
        budget ledger.  It applies only to the two externally-backed stages of
        a current, verified ``jianying-fine-export-v1`` receipt.  Any damaged
        or replaced receipt fails closed instead of falling back to a legacy
        Factory/RVM or generic-budget route.
        """
        if stage not in {"prompt", "background"}:
            return None
        try:
            state = self.repository.state() if state is None else state
            task = find(state, "tasks", task_id)
            production = task.get("context", {}).get("production", {})
            policy = production.get("videofusion_policy", {})
            is_automatic = (policy.get("schema") == AUTOMATIC_POLICY_SCHEMA
                            or production.get("automatic_alpha_passed") is True)
            if not is_automatic:
                return None
            person = find(state, "assets", production["current_person_asset_id"])
            source = find(state, "assets", policy["source_asset_id"])
            if not self._automatic_videofusion_receipt_valid(state, task, person, source):
                return {"ready": False, "sha256": policy.get("receipt_sha256", "INVALID"),
                        "error_code": "VIDEOFUSION_AUTOMATIC_RECEIPT_INVALID",
                        "error_message": "剪映 Alpha 自动验收回执已变化；没有回退到旧抠像或外部费用路径"}
            authorization = production["automatic_production_authorized"]
            if stage not in authorization.get("stages", []):
                return {"ready": False, "sha256": policy["receipt_sha256"],
                        "error_code": "VIDEOFUSION_AUTOMATIC_STAGE_NOT_AUTHORIZED",
                        "error_message": "自动交接回执未授权当前阶段；没有提交外部请求"}
            return {"ready": True, "sha256": policy["receipt_sha256"],
                    "automatic_videofusion": True,
                    "authorization_id": policy["approval_version_id"],
                    "policy_id": AUTOMATIC_POLICY_ID,
                    "receipt_sha256": policy["receipt_sha256"],
                    "source_entry_sha256": policy["source_entry_sha256"],
                    "person_asset_id": person["id"], "source_asset_id": source["id"],
                    "source_sha256": source["sha256"], "stage": stage}
        except (HTTPException, KeyError, TypeError, ValueError):
            # An automatic marker must never silently fall back to the
            # ordinary budget authorization if its proof can no longer be
            # verified.
            return {"ready": False, "sha256": "INVALID",
                    "error_code": "VIDEOFUSION_AUTOMATIC_RECEIPT_INVALID",
                    "error_message": "剪映 Alpha 自动验收回执不可核验；未提交任何外部请求"}

    def _reserve_automatic_external_request(self, state, task, stage, run_id, prompt, context):
        """Persist an immutable intent before an automatic external call.

        The regular paid-budget reservation remains untouched for every other
        pipeline.  The automatic policy has no billable permit, so it records
        an equivalent Factory-local intent tied to the alpha-passed receipt.
        A crash after this point is an unknown outcome and is never replayed
        automatically.
        """
        authorization = (context or {}).get("automatic_videofusion_authorization")
        if not isinstance(authorization, dict):
            return None
        current = self._automatic_external_authorization(task["id"], stage, state=state)
        required = ("ready", "automatic_videofusion", "authorization_id", "policy_id",
                    "receipt_sha256", "source_entry_sha256", "person_asset_id",
                    "source_asset_id", "source_sha256", "stage")
        if (not current or any(current.get(key) != authorization.get(key) for key in required)
                or context.get("external_budget_required") is not False):
            raise HTTPException(409, "VIDEOFUSION_AUTOMATIC_RECEIPT_CHANGED")
        prompt_id = prompt.get("id") if isinstance(prompt, dict) else None
        round_no = int(task.get("context", {}).get("production", {}).get("fission_round") or 1)
        request = {"schema": "factory.videofusion-automatic-external-request.v1",
                   "authorization_id": authorization["authorization_id"],
                   "policy_id": authorization["policy_id"],
                   "receipt_sha256": authorization["receipt_sha256"],
                   "source_entry_sha256": authorization["source_entry_sha256"],
                   "task_id": task["id"], "person_asset_id": authorization["person_asset_id"],
                   "source_asset_id": authorization["source_asset_id"],
                   "source_sha256": authorization["source_sha256"],
                   "stage": stage, "prompt_id": prompt_id,
                   **({"fission_round": round_no} if round_no > 1 else {})}
        request_key = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        production = task["context"].setdefault("production", {})
        requests = production.setdefault("automatic_external_requests", [])
        existing = [row for row in requests if row.get("request_key") == request_key]
        if existing and not self._allow_duplicate_billing():
            # A terminal success will have its registered asset/prompt and
            # will not normally reach this stage again.  Treat every retained
            # attempt as non-repeatable so stale retries can never charge or
            # submit the same automatic request twice.
            raise HTTPException(409, "UNKNOWN_EXTERNAL_REQUEST：自动交接的外部请求已有回执或结果不明，禁止重复提交")
        record = {**request, "request_key": request_key, "run_id": run_id,
                  "status": "RESERVED", "reserved_at": now()}
        requests.append(record)
        audit(state, "production.automatic_external_reserved", request_key,
              "剪映 Alpha 自动验收回执已绑定本次外部阶段；若结果不明将停止，不会自动重复提交", task["id"])
        return record

    @staticmethod
    def _finish_automatic_external_request(state, task_id, stage, run_id, prompt, context, result):
        authorization = (context or {}).get("automatic_videofusion_authorization")
        if stage not in {"prompt", "background"} or not isinstance(authorization, dict):
            return
        task = find(state, "tasks", task_id)
        production = task.get("context", {}).get("production", {})
        records = [row for row in production.get("automatic_external_requests", [])
                   if row.get("run_id") == run_id and row.get("stage") == stage
                   and row.get("prompt_id") == (prompt.get("id") if isinstance(prompt, dict) else None)]
        if len(records) != 1:
            raise ValueError("VIDEOFUSION_AUTOMATIC_EXTERNAL_RECEIPT_MISSING")
        record = records[0]
        ready = isinstance(result, dict) and result.get("status") in {"READY", "PASS"}
        record.update(status="COMPLETED" if ready else "UNKNOWN", finished_at=now(),
                      result_status=result.get("status") if isinstance(result, dict) else None,
                      error_code=result.get("error_code") if isinstance(result, dict) else "STAGE_RESULT_INVALID")
        audit(state, "production.automatic_external_finished", record["request_key"],
              "自动外部阶段已核验完成" if ready else "自动外部阶段结果不明或失败，保留回执并停止，不会重发", task_id)

    def _save_external_authorization_wait(self, state, task_id, stage, code, message, prompt_id, authorization_sha256):
        """Persist the task's visible wait and its matching FIFO gate together."""
        task = find(state, 'tasks', task_id)
        task.update(status='WAITING_MANUAL', current_stage=stage, updated_at=now())
        production = task['context'].setdefault('production', {})
        production['waiting'] = {'status':'WAITING_MANUAL', 'reason':code, 'stage':stage,
            'message':message, 'next_step':stage, 'saved_at':now(), 'prompt_id':prompt_id,
            'resume':'处理后继续原任务；已核实的采集、下载、RGB/Alpha、提示词和背景不会重复执行'}
        production['external_authorization_wait'] = {'stage':stage, 'prompt_id':prompt_id, 'error_code':code,
            'authorization_sha256':authorization_sha256, 'saved_at':now()}
        group = self._serial_active(state)
        if group and group['items'][group['cursor']]['task_id'] == task_id and stage in {'prompt', 'background'}:
            group['last_error'] = {'code':code, 'stage':stage, 'prompt_id':prompt_id, 'message':message, 'at':now()}
            group.pop('authorization_retry_intent', None)
        pending = production.get('deferred_continue', {})
        if pending.get('status') == 'PENDING':
            pending.update(status='BLOCKED', reason=code, checked_at=now())

    def _wait_external(self, task_id, stage, result, prompt_id=None):
        code = self._external_wait_code(result) or "EXTERNAL_RESULT_REQUIRES_CONFIRMATION"
        message = result.get("error_message") or result.get("message") or "当前外部步骤需处理前置条件；保留原请求，不重复提交"
        if code not in EXTERNAL_AUTHORIZATION_ERRORS:
            self._wait(task_id, code, stage, message)
        def save(state):
            if code in EXTERNAL_AUTHORIZATION_ERRORS:
                self._save_external_authorization_wait(state, task_id, stage, code, message, prompt_id,
                    self._external_authorization(task_id, stage).get('sha256'))
                return
            task = find(state, "tasks", task_id)
            task.update(status="WAITING_MANUAL", current_stage=stage, updated_at=now())
            production = task["context"].setdefault("production", {})
            production["waiting"].update(prompt_id=prompt_id)
            pending = production.get("deferred_continue", {})
            if pending.get("status") == "PENDING":
                pending.update(status="BLOCKED", reason=code, checked_at=now())
        self.repository.mutate(save)

    def _external_authorization_hold(self, task):
        if task["status"] in {"CANCELLED", "REJECTED", "SKIPPED", "PAUSED", "QUARANTINED"}:
            return None
        production = task["context"].get("production", {})
        candidates = []
        saved = production.get("external_authorization_wait", {})
        if saved.get("error_code") in EXTERNAL_AUTHORIZATION_ERRORS:
            candidates.append((saved["stage"], saved.get("prompt_id"), saved.get("authorization_sha256")))
        failed = [(key, result) for key, result in production.get("results", {}).items()
            if self._external_wait_code(result) in EXTERNAL_AUTHORIZATION_ERRORS]
        if not candidates and not failed:
            return None
        valid_prompts = {row["id"] for row in self._prompts_for_context(task)}
        for key, result in failed:
            stage, _, prompt_id = key.partition(":")
            if stage in {"prompt", "background"} and (stage == "prompt" or prompt_id in valid_prompts):
                candidates.append((stage, prompt_id or None, None))
        for stage, prompt_id, previous in candidates:
            if stage == "prompt" and {row.get("ordinal") for row in self._prompts_for_context(task) if row["status"] == "READY"} == set(range(1, 21)):
                continue
            if stage == "background" and prompt_id and self._asset(task["id"], "background", prompt_id):
                continue
            current = self._external_authorization(task["id"], stage)
            if not current["ready"] or previous == current["sha256"]:
                code = current.get("error_code") or saved.get("error_code") or "EXTERNAL_AUTHORIZATION_REQUIRED"
                return {"stage": stage, "prompt_id": prompt_id, "result": {"status": "WAITING_MANUAL", "error_code": code,
                    "error_message": current.get("error_message") or "原授权未变化；请明确更新对应任务与接口费用授权后再继续，不重复创建运行"}}
        return None

    async def _stage(self, batch_id, task_id, stage, provider, invoke, *, prompt=None, context=None):
        # ``_video_stage`` rejects these before it reaches this lower-level
        # runner.  Keep the same fail-closed boundary here as well: callers
        # such as an old recovery hook must never be able to bypass the
        # Jianying queue by invoking the generic Factory stage runner.
        if stage in {"cutout", "person"}:
            raise HistoryRetiredStopped("VIDEOFUSION_JIANYING_QUEUE_REQUIRED")
        await self._task_checkpoint(batch_id, task_id)
        run_id, started = new_id("run"), time.monotonic()
        task = find(self.repository.state(), "tasks", task_id)
        paths = StoragePaths(self.settings.storage_root).task_paths(task["project_id"], task_id)
        # Only the current Factory composition path uses a generation.  The
        # former cutout-generation value is retained only in historical task
        # documents and must never influence a runnable directory or cache.
        generation = task["context"]["production"].get("compose_generation", 1)
        round_no = int(task["context"]["production"].get("fission_round") or 1)
        cache_scope = (f"r{round_no}" if round_no > 1 else "shared") if stage in {"prompt", "background"} else f"v{generation}"
        directory = Path(paths["metadata"]) / "production" / cache_scope / stage
        if prompt:
            directory = directory / prompt["fingerprint"]
        def begin(state):
            task = find(state, "tasks", task_id)
            if task["status"] == "QUARANTINED":
                raise TaskStopped()
            self._reserve_automatic_external_request(state, task, stage, run_id, prompt, context)
            task["context"]["production"].update(active_stage=stage, active_run_id=run_id,
                active_prompt_id=prompt["id"] if prompt else None)
            stage_row = task_stage(state, task_id, stage)
            retry = sum(run["task_id"] == task_id and run["stage"] == stage for run in state["runs"])
            stage_row.update(status="running", start_time=now(), end_time=None, error=None, retry_count=retry)
            task.update(status="RUNNING", current_stage=stage, updated_at=now(), progress=PRODUCTION_STAGES.index(stage) / 11 * 100)
            state["runs"].append({"id": run_id, "task_id": task_id, "stage": stage, "provider": provider, "status": "running",
                "progress": 0, "logs": [], "created_at": now(), "started_at": now(), "retry_count": retry,
                "idempotency_key": f"{task_id}:{stage}:" + hashlib.sha256(json.dumps({"context": context,
                    "generation": generation, "prompt": prompt.get("fingerprint") if prompt else None,
                    **({"fission_round": round_no} if round_no > 1 else {})}, sort_keys=True, default=str).encode()).hexdigest(),
                "last_heartbeat": now()})
        self.repository.mutate(begin)
        self._item_update(batch_id, task_id, "RUNNING", stage)
        loop = asyncio.get_running_loop()
        event_lock, event_futures, process = asyncio.Lock(), [], {}
        async def persist_event(value):
            async with event_lock:
                await self._process_event(task_id, run_id, stage, value)
        def callback(value):
            if value.get("type") in {"PROCESS_STARTED", "process_finished"}:
                process.update({key: value[key] for key in ("command", "cwd", "pid", "stdout_log_path", "stderr_log_path",
                    "exit_code", "termination_signal", "timed_out", "resource_info") if key in value})
            event_futures.append(asyncio.run_coroutine_threadsafe(persist_event(dict(value)), loop))
        async def drain_events():
            completed = await asyncio.gather(*(asyncio.wrap_future(future) for future in event_futures), return_exceptions=True)
            return [value for value in completed if isinstance(value, BaseException)]
        result = None
        event_errors = []
        try:
            await self._task_checkpoint(batch_id, task_id)
            result = await invoke(run_id, directory, callback)
            result = self._normalize_external_result(stage, result, allow_duplicate_billing=self._allow_duplicate_billing())
            process.update(result.pop("_process", {}))
            event_errors = await drain_events()
            if event_errors:
                raise event_errors[0]
            await asyncio.to_thread(self._record_result, task_id, run_id, stage, result, process, started, prompt, context)
            if self.cancels[batch_id].is_set():
                raise ProductionStopped()
            return result
        except (ProductionStopped, HistoryRetiredStopped):
            raise
        except Exception as exc:
            if not event_errors:
                event_errors = await drain_events()
            external_unknown = (result is None and stage in {"prompt", "background"} and provider != "ManualUpload") or (
                isinstance(result, dict) and result.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST")
            allow_dup = self._allow_duplicate_billing()
            result = {"status": "FAILED" if (external_unknown and allow_dup) else ("WAITING_REVIEW" if external_unknown else "FAILED"),
                      "error_code": "UNKNOWN_EXTERNAL_REQUEST" if external_unknown else "PROCESS_EVENT_PERSISTENCE_FAILED" if event_errors else "STAGE_RESULT_INVALID",
                      "error_message": ("外部请求结果未确认，允许重复计费重试" if allow_dup else "外部请求结果未确认，禁止自动重新提交") if external_unknown else type(exc).__name__,
                      "retryable": bool(external_unknown and allow_dup)}
            await asyncio.to_thread(self._record_result, task_id, run_id, stage, result, process, started, prompt, context)
            return result

    async def _process_event(self, task_id, run_id, stage, value):
        message = value.get("text") or value.get("message") or value.get("stage") or value.get("type", "")
        fields = {"last_heartbeat": now()}
        if value.get("progress") is not None:
            fields["progress"] = value["progress"]
        if value.get("type") == "PROCESS_STARTED":
            fields.update({key: value[key] for key in ("command", "cwd", "pid", "stdout_log_path", "stderr_log_path")
                           if value.get(key)})
        if value.get("type") == "process_finished":
            fields.update(termination_signal=value.get("termination_signal"), timed_out=value.get("timed_out", False),
                          resource_info=value.get("resource_info", {}))
        await asyncio.to_thread(self.repository.update_processing_run_event, task_id, run_id, fields,
            log_message=None if value.get("type") == "PROCESS_HEARTBEAT" else str(message))
        if value.get("type") != "PROCESS_HEARTBEAT":
            await self.event(task_id, stage, str(message), run_id=run_id, progress=value.get("progress"))

    def save_snapshot(self, task_id, run_id, snapshot):
        self._history_guard(task_ids=[task_id])
        if not snapshot:
            return None
        root = self.settings.storage_root.resolve()
        path = Path(snapshot["path"]).resolve()
        if (not path.is_relative_to(root) or not path.is_file() or file_hash(path) != snapshot["sha256"]
                or snapshot.get("task_id") != task_id or snapshot.get("processing_run_id") != run_id):
            raise ValueError("WORKFLOW_SNAPSHOT_NOT_VERIFIED")
        graph = json.loads(path.read_text())
        if not isinstance(graph, dict) or not graph:
            raise ValueError("WORKFLOW_SNAPSHOT_GRAPH_INVALID")
        for node in graph.values():
            if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
                raise ValueError("WORKFLOW_SNAPSHOT_GRAPH_INVALID")
            if any(credential_field(name, value) for name, value in node["inputs"].items()):
                raise ValueError("WORKFLOW_SNAPSHOT_CONTAINS_SECRET")
        keys = ("submitted", "cache_hit", "origin_processing_run_id", "origin_task_id", "origin_history_path", "origin_history_sha256")
        execution = {key: snapshot[key] for key in keys if key in snapshot}
        execution.update(path=str(path), sha256=snapshot["sha256"])
        if any(key in execution and type(execution[key]) is not bool for key in ("submitted", "cache_hit")):
            raise ValueError("WORKFLOW_SNAPSHOT_EXECUTION_FLAGS_INVALID")
        if execution.get("cache_hit") is True and execution.get("submitted") is not False:
            raise ValueError("WORKFLOW_CACHE_CANNOT_CLAIM_SUBMISSION")
        if snapshot.get("prompt_id") or any(key in execution for key in keys[2:]):
            if not all(execution.get(key) for key in keys[2:]) or not snapshot.get("prompt_id"):
                raise ValueError("WORKFLOW_ORIGIN_EVIDENCE_REQUIRED")
            history_path = Path(execution["origin_history_path"]).resolve()
            if not history_path.is_relative_to(root) or not history_path.is_file() or file_hash(history_path) != execution["origin_history_sha256"]:
                raise ValueError("WORKFLOW_ORIGIN_HISTORY_NOT_VERIFIED")
            origin = json.loads(history_path.read_text())
            history = origin.get("history", {})
            history_prompt = history.get("prompt", [])
            origin_graph = Path(origin.get("workflow_path", "")).resolve()
            if not origin_graph.is_relative_to(root):
                raise ValueError("WORKFLOW_ORIGIN_IDENTITY_OR_GRAPH_MISMATCH")
            if not origin_graph.is_file():
                origin_graph = history_path.parent / origin_graph.name
            if (origin.get("processing_run_id") != execution["origin_processing_run_id"] or origin.get("task_id") != execution["origin_task_id"]
                    or origin.get("prompt_id") != snapshot["prompt_id"] or origin.get("submitted_graph_sha256") != snapshot["sha256"]
                    or len(history_prompt) < 3 or history_prompt[1] != snapshot["prompt_id"] or history_prompt[2] != graph
                    or history.get("status", {}).get("completed") is not True or history["status"].get("status_str") == "error"
                    or not origin_graph.is_relative_to(root) or not origin_graph.is_file() or file_hash(origin_graph) != snapshot["sha256"]):
                raise ValueError("WORKFLOW_ORIGIN_IDENTITY_OR_GRAPH_MISMATCH")
            execution["origin_history_path"] = str(history_path)
            execution.update(origin_workflow_path=origin["workflow_path"], resolved_origin_workflow_path=str(origin_graph))
        elif execution.get("submitted") is True or execution.get("cache_hit") is True:
            raise ValueError("WORKFLOW_ORIGIN_EVIDENCE_REQUIRED")
        value = {"id": snapshot["workflow_snapshot_id"], "task_id": task_id,
            "version": snapshot["sha256"][:16], "workflow": graph, "created_at": now(),
            "processing_run_id": run_id, "prompt_id": snapshot.get("prompt_id"), "sha256": snapshot["sha256"], "execution": execution}
        existing = next((row for row in self.repository.workflows(task_id) if row["id"] == value["id"]), None)
        if existing:
            if any(existing.get(key) != value[key] for key in value if key != "created_at"):
                raise ValueError("WORKFLOW_SNAPSHOT_ID_CONFLICT")
            return existing
        self.repository.save_workflow(value)
        return value

    def _record_result(self, task_id, run_id, stage, result, process, started, prompt, context):
        # No Factory worker is allowed to register a new person video.  An
        # embedded Jianying export enters through its own receipt importer,
        # not this generic stage-result path.  This defensive guard matters
        # for a stale in-memory callback that survived an upgrade.
        if stage in {"cutout", "person"} or any(
                row.get("asset_type") == "PERSON_VIDEO"
                for row in (result.get("assets", []) if isinstance(result, dict) else [])):
            raise HistoryRetiredStopped("LEGACY_CUTOUT_OUTPUT_RETIRED")
        task = find(self.repository.state(), "tasks", task_id)
        self.save_snapshot(task_id, run_id, result.get("metadata", {}).get("workflow_snapshot"))
        for record in result.get("prompts", []):
            self._register_prompt(task, record, run_id)
        for evidence in result.get("assets", []):
            kind = {"BACKGROUND": "background", "BACKGROUND_IMAGE": "background", "PERSON_VIDEO": "person", "COMPOSITION_VIDEO": "compose"}.get(evidence["asset_type"])
            if kind is None:
                raise ValueError("UNSUPPORTED_ASSET_TYPE")
            evidence = {**evidence, "legacy_reference": {**evidence.get("legacy_reference", {}),
                "factory_fingerprint": self._fingerprint(task, kind, prompt["id"] if prompt else None,
                    (context or {}).get("person_asset"), (context or {}).get("background_asset"))}}
            asset = self.registry.register(task, evidence, kind, run_id, prompt_id=prompt["id"] if prompt else None,
                                           person=(context or {}).get("person_asset"), background=(context or {}).get("background_asset"))
            if kind == "person":
                self.repository.mutate(lambda state: find(state, "tasks", task_id)["context"]["production"].update(current_person_asset_id=asset["id"], review_approved=False))
        success = result["status"] in {"READY", "PASS"}
        waiting = result["status"] in {"WAITING_REVIEW", "WAITING_MANUAL", "UNKNOWN"}
        message = result.get("error_message") or result.get("message") or result.get("error_code") or result["status"]
        error_code, error_message = result.get("error_code"), result.get("error_message")
        execution = None
        if stage == "quality" and find(self.repository.state(), "runs", run_id)["provider"] == "OpenCVCutoutQualityAnalyzer":
            cached = result.get("cache_hit") is True
            execution = {"mode": "CACHE_REUSE" if cached else "PROCESS" if process.get("pid") else "PRECHECK_NO_EXECUTION",
                "cache_hit": cached, **{key: result.get(key) for key in ("asset_id", "input_sha256", "fingerprint", "report_path")}}
            if result.get("report_path") and result["status"] in {"PASS", "FAIL"}:
                report_path = Path(result["report_path"]).resolve()
                if not report_path.is_relative_to(self.settings.storage_root.resolve()) or not report_path.is_file():
                    raise ValueError("QUALITY_REPORT_NOT_VERIFIED")
                report = json.loads(report_path.read_text())
                if any(report.get(key) != result.get(key) for key in ("status", "fingerprint", "input_sha256")):
                    raise ValueError("QUALITY_REPORT_IDENTITY_MISMATCH")
                execution["report_sha256"] = file_hash(report_path)
            issues = sorted({item.get("issue", item.get("type", "UNKNOWN")) for item in result.get("issue_segments", [])})
            prefix = "缓存复用，未启动检测进程" if cached else "真实检测进程" if process.get("pid") else "质检前置检查，未启动检测进程"
            message = f"{prefix}：几何质检 {result['status']}；问题=" + (", ".join(issues) or "无/UNKNOWN")
            if result.get("error_code"):
                message += "；原因=" + result["error_code"]
            for key in ("asset_id", "input_sha256", "fingerprint", "report_sha256"):
                if execution.get(key):
                    message += f"；{key}={execution[key]}"
            if result["status"] == "FAIL":
                error_code, error_message = error_code or "QUALITY_GEOMETRY_FAIL", message
        def change(state):
            task, run = find(state, "tasks", task_id), find(state, "runs", run_id)
            self._finish_automatic_external_request(state, task_id, stage, run_id, prompt, context, result)
            run.update(status="success" if success else "waiting_review" if waiting else "failed", progress=100 if success or execution is not None and result["status"] == "FAIL" else run["progress"],
                       finished_at=now(), duration_ms=int((time.monotonic() - started) * 1000),
                       error_code=error_code, error_message=error_message)
            for key in ("pid", "exit_code", "stdout_log_path", "stderr_log_path", "command", "cwd"):
                if process.get(key) is not None:
                    run[key] = process[key] or None if key == "pid" else process[key]
            run.update(last_heartbeat=now(), termination_signal=process.get("termination_signal"),
                       timed_out=bool(process.get("timed_out")), resource_info=process.get("resource_info") or {})
            if execution is not None:
                run["resource_info"]["execution"] = execution
            run["logs"].append(message)
            task["context"]["production"].setdefault("results", {})[stage + (":" + prompt["id"] if prompt else "")] = {**result, "run_id": run_id}
            status = "success" if success else "not_connected" if result["status"] == "NOT_CONNECTED" else "waiting_review" if waiting else "failed"
            task_stage(state, task_id, stage).update(status=status, end_time=now(), duration=(time.monotonic() - started), error=None if success else message)
            if not success:
                task.update(status="WAITING_REVIEW" if status in {"not_connected", "waiting_review"} else "FAILED", updated_at=now())
                state["errors"].append({"id": new_id("error"), "task_id": task_id, "stage": stage, "code": error_code or "STAGE_FAILED",
                    "message": message, "created_at": now(), "provider": run["provider"], "details": {"run_id": run_id, "prompt_id": prompt["id"] if prompt else None,
                        **({"execution": execution} if execution is not None else {})},
                    "retryable": bool(result.get("retryable"))})
            audit(state, "production.stage_finished", run_id, f"{stage}: {result['status']}", task_id)
        self.repository.mutate(change)

    def _register_prompt(self, task, record, run_id):
        fingerprint = hashlib.sha256(json.dumps({key: record.get(key) for key in ("cache_identity", "id", "prompt", "negative_prompt")}, sort_keys=True).encode()).hexdigest()
        def change(state):
            live_task = find(state, "tasks", task["id"])
            live_prod = live_task.setdefault("context", {}).setdefault("production", {})
            round_no = int(live_prod.get("fission_round") or 1)
            fission_map = live_prod.get("fission_prompt_ids") or {}
            round_ids = set(fission_map.get(str(round_no)) or ()) if round_no > 1 else None
            existing = next((row for row in state["prompts"]
                             if row["task_id"] == task["id"] and row.get("fingerprint") == fingerprint
                             and (round_ids is None or row["id"] in round_ids)), None)
            if existing:
                return
            identifier = new_id("prompt")
            state["prompts"].append({"id": identifier, "task_id": task["id"], "prompt": record["prompt"],
                "negative_prompt": record["negative_prompt"], "provider": "chatgpt_rpa", "scene_type": record.get("scene", record.get("scene_type", "")),
                "style": "", "lighting": "", "color": "", "aspect_ratio": "9:16", "created_at": now(), "ordinal": int(record["id"][2:]),
                "status": record.get("status", "READY"), "processing_run_id": run_id, "fingerprint": fingerprint})
            if round_no > 1:
                live_prod.setdefault("fission_prompt_ids", {}).setdefault(str(round_no), []).append(identifier)
        self.repository.mutate(change)

    async def _quality(self, batch_id, task_id, person, composition=None):
        from app.integrations.quality_adapter import CutoutQualityAdapter
        adapter = CutoutQualityAdapter(self.settings, thresholds=self.policy()["quality_thresholds"])
        result = await self._stage(batch_id, task_id, "quality", "OpenCVCutoutQualityAnalyzer",
            lambda run_id, directory, callback: adapter.analyze(person, directory / run_id, callback, self.cancels[batch_id]))
        if result:
            assessment = None
            def change(state):
                nonlocal assessment
                latest_run = next(run for run in reversed(state["runs"]) if run["task_id"] == task_id and run["stage"] == "quality")
                assessment = {"id": new_id("quality"), "task_id": task_id, "asset_id": person["id"],
                    "processing_run_id": latest_run["id"], "status": result["status"], "quality_score": result.get("quality_score"),
                    "metrics": {**result.get("metrics", {}), **{key: result.get(key) for key in
                        ("geometry_status", "semantic_status", "report_path", "cache_hit", "input_sha256")}}, "issue_segments": result.get("issue_segments", []),
                    "fingerprint": result.get("fingerprint", ""), "created_at": now()}
                state["quality_assessments"].append(assessment)
                reviewed_asset = composition or person
                needs_review = composition is not None or result["status"] != "PASS" or self.policy()["person_review_required"]
                if needs_review and not any(review["asset_id"] == reviewed_asset["id"] for review in state["reviews"]):
                    state["reviews"].append({"id": new_id("review"), "task_id": task_id, "asset_id": reviewed_asset["id"],
                        "status": "pending", "issues": [item["issue"] for item in result.get("issue_segments", [])],
                        "note": "人物 Alpha 结构质检 " + result["status"] + "；成片仍需确认产品与背景"})
                if needs_review:
                    task_stage(state, task_id, "review").update(status="waiting_review")
            self.repository.mutate(change)
            return assessment

    def _media_implementation(self, stage):
        provider = self.providers[stage]
        if stage == "compose" and self.videofusion_composition:
            return provider.implementation_fingerprint()
        return provider.assets.implementation_fingerprint(stage)

    def _compose_faceswap_token(self, task, person, prompt_id, *, state=None):
        if self.faceswap is None or person is None or not prompt_id:
            return None
        current_state = self.repository.state() if state is None else state
        prompt = next((row for row in current_state.get("prompts", []) if row.get("id") == prompt_id), None)
        if prompt is None:
            return None
        return self.faceswap.compose_fingerprint_token(task, person, prompt, state=current_state)

    def _fingerprint(self, task, kind, prompt_id=None, person=None, background=None, *, implementation=None, state=None):
        config = self.settings.legacy_video_auto_root / "config.yaml"
        configuration = file_hash(config) if config.is_file() else "MISSING"
        # The retired Factory/Comfy cutout workflow is never part of an active
        # cache identity.  VideoFusion composition keeps its own provider
        # fingerprint below, and Jianying person assets are verified from their
        # immutable import receipt before reaching this legacy helper.
        workflow = None
        source = task.get("collector_result", {}).get("source_asset_metadata") or {}
        values = {"source": source.get("sha256"), "context": task["context"].get("task_context"), "config": configuration,
                  "workflow": workflow, "kind": kind, "prompt_id": prompt_id,
                  "person": person.get("sha256") if person else None, "background": background.get("sha256") if background else None}
        if kind == "compose":
            values["implementations"] = implementation if implementation is not None else self._media_implementation("compose")
        if person:
            values["person_asset_id"] = person.get("id")
            values["alpha_sha256"] = person.get("legacy_reference", {}).get("alpha_sha256")
        round_no = int(task["context"].get("production", {}).get("fission_round") or 1)
        if round_no > 1:
            values["fission_round"] = round_no
        if kind == "compose":
            values["generation"] = task["context"].get("production", {}).get("compose_generation", 1)
            fs_token = self._compose_faceswap_token(task, person, prompt_id, state=state)
            if fs_token is not None:
                values["faceswap"] = fs_token
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()

    def _asset(self, task_id, kind, prompt_id=None, *, person=None, background=None, state=None, implementation=None):
        state = self.repository.state() if state is None else state
        task = find(state, "tasks", task_id)
        if kind == "person":
            production = task["context"].get("production", {})
            manual = production.get("manual_person_review", {})
            selected = production.get("current_person_asset_id")
            # An embedded Jianying export has a separate immutable identity
            # chain.  It must be checked before asking the retired Factory
            # cutout adapter for a Comfy implementation fingerprint; doing the
            # latter would make the live path depend on a model it is expressly
            # forbidden to run.  This is not a generic bypass: the full
            # automatic packet, alpha gate, source and authorization receipt
            # are all revalidated by ``_automatic_videofusion_receipt_valid``.
            candidate = next((row for row in state["assets"] if row["id"] == selected
                              and row["task_id"] == task_id and row["type"] == "person"), None)
            policy = production.get("videofusion_policy", {})
            if candidate and policy.get("schema") == AUTOMATIC_POLICY_SCHEMA:
                try:
                    source = find(state, "assets", policy["source_asset_id"])
                    if self._automatic_videofusion_receipt_valid(state, task, candidate, source):
                        self.registry.content(candidate["id"])
                        return candidate
                except (HTTPException, KeyError, OSError, TypeError, ValueError):
                    return None
            if selected and manual.get("person_asset_id") == selected:
                try:
                    return self._manual_person_review_evidence(state, task_id, selected, require_approved=True)
                except (HTTPException, OSError, ValueError, KeyError, TypeError):
                    return None
            # Do not fall through to the former Factory fingerprint/Comfy
            # matcher.  It could make a preserved old person asset eligible
            # for background production merely because its files still exist.
            # The two receipt paths above are the only admissible persons.
            return None
        # ``kind == 'person'`` has already returned above.  Only background
        # and composition assets can be resolved through Factory fingerprints;
        # they are downstream of an immutable Jianying person receipt.
        if implementation is None and kind == "compose":
            implementation = self._media_implementation("compose")
        fingerprint = self._fingerprint(task, kind, prompt_id, person, background, implementation=implementation, state=state)
        return next((asset for asset in reversed(state["assets"]) if asset["task_id"] == task_id and asset["type"] == kind
                     and self.business_asset(asset) and asset["registry_status"] == "registered" and asset["status"] not in {"rejected", "failed"}
                     and (prompt_id is None or asset.get("legacy_reference", {}).get("prompt_id") == prompt_id)
                     and asset.get("legacy_reference", {}).get("factory_fingerprint") == fingerprint
                     and Path(asset["storage_path"]).is_file() and file_hash(asset["storage_path"]) == asset["sha256"]), None)

    def _alpha_available(self, asset):
        reference = asset.get("legacy_reference", {})
        if not reference.get("alpha_path") or not reference.get("alpha_sha256"):
            return False
        try:
            path = self.registry.allowed_path(reference["alpha_path"])
            return path.is_file() and file_hash(path) == reference["alpha_sha256"]
        except (OSError, ValueError):
            return False

    def _task_status(self, task_id, status, stage=None):
        def change(state):
            task = find(state, "tasks", task_id)
            if task["status"] == "QUARANTINED" and status != "QUARANTINED":
                return
            task.update(status=status, updated_at=now())
            if stage:
                task["current_stage"] = stage
        self.repository.mutate(change)

    def _task_failure(self, task_id, code, message):
        def change(state):
            task = find(state, "tasks", task_id)
            if task["status"] == "QUARANTINED":
                return
            task.update(status="FAILED", updated_at=now())
            state["errors"].append({"id": new_id("error"), "task_id": task_id, "stage": task["current_stage"],
                "code": code, "message": message, "created_at": now(), "provider": "FactoryProductionQueue", "retryable": False})
        self.repository.mutate(change)

    def _stage_status(self, task_id, stage, status):
        self.repository.mutate(lambda state: task_stage(state, task_id, stage).update(status=status, end_time=now()))

    def _batch_update(self, batch_id, **values):
        def change(state):
            batch = find(state, "batches", batch_id)
            if self._history_disabled(state, batch_id=batch_id):
                return
            if "summary" in values:
                values["summary"] = {**batch.get("summary", {}), **values["summary"]}
            batch.update(**values, updated_at=now())
            if "summary" not in values:
                batch["summary"] = {**batch.get("summary", {}), **self._summary(state, batch["task_ids"])}
        self.repository.mutate(change)

    def _item_update(self, batch_id, task_id, status, stage=None):
        def change(state):
            batch = find(state, "batches", batch_id)
            if self._history_disabled(state, batch_id=batch_id):
                return
            row = next(row for row in batch["items"] if row["task_id"] == task_id)
            task = find(state, "tasks", task_id)
            row["status"] = "QUARANTINED" if task["status"] == "QUARANTINED" else status
            if stage:
                row["stage"] = stage
            if batch.get("active_task_id") == task_id and row["status"] not in {"QUEUED", "RUNNING"}:
                batch["active_task_id"] = None
            batch["summary"] = {**batch.get("summary", {}), **self._summary(state, batch["task_ids"])}
            batch["updated_at"] = now()
        self.repository.mutate(change)

    def _claim_next(self, batch_id):
        def change(state):
            batch = find(state, "batches", batch_id)
            if self._history_disabled(state, batch_id=batch_id):
                return None
            if self.closing or self.cancels[batch_id].is_set() or batch["status"] not in {"QUEUED", "RUNNING"}:
                return None
            tasks = {task["id"]: task for task in state["tasks"]}
            for row in batch["items"]:
                if row["status"] == "QUEUED" and tasks[row["task_id"]]["status"] == "QUARANTINED":
                    row.update(status="QUARANTINED", stage=tasks[row["task_id"]]["current_stage"])
            item = next((row for row in batch["items"] if row["status"] == "QUEUED"), None)
            if item is None:
                return None
            batch.update(status="RUNNING", active_task_id=item["task_id"], updated_at=now())
            item["status"] = "RUNNING"
            return item["task_id"]
        return self.repository.mutate(change)

    def _completed_shutdown_boundary(self, state, batch, task):
        production = task["context"].get("production", {})
        if (batch["status"] != "PAUSED" or task["status"] != "CANCELLED" or task["execution_mode"] != "integration"
                or production.get("batch_id") != batch["id"] or not production.get("automatic")
                or not any(row["action"] == "production.pause" and row["entity_id"] == batch["id"] for row in state["audits"])
                or any(row["action"] == "production.cancel" and row["entity_id"] == batch["id"] for row in state["audits"])):
            return False
        runs = [row for row in state["runs"] if row["task_id"] == task["id"]]
        if not runs or any(row["status"] in {"queued", "running"} or row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST" for row in runs):
            return False
        last = runs[-1]
        if (last["stage"] != "compose" or last["provider"] != "VideoFusionComposeAdapter"
                or last["status"] != "success"
                or last.get("exit_code") != 0 or not last.get("finished_at") or not isinstance(last.get("pid"), int) or last["pid"] <= 0
                or not any(key.startswith("compose:") and value.get("run_id") == last["id"] and value.get("status") == "READY"
                           for key, value in production.get("results", {}).items())):
            return False
        asset = next((row for row in state["assets"] if row["task_id"] == task["id"] and row["type"] == "compose"
                      and row["legacy_reference"].get("processing_run_id") == last["id"]), None)
        if not asset or not self.business_asset(asset):
            return False
        reference = asset["legacy_reference"]
        background = next((row for row in state["assets"] if row["id"] == reference.get("background_asset_id")), None)
        try:
            person = self._asset(task["id"], "person")
            if (not person or not self._person_review_approved(task["id"], person) or not self._first_composition_release_allowed(task["id"], person)
                    or production.get("current_person_asset_id") != person["id"] or reference.get("person_asset_id") != person["id"] or not background
                    or self._asset(task["id"], "background", reference.get("prompt_id")) != background):
                return False
            return self._asset(task["id"], "compose", reference.get("prompt_id"), person=person, background=background) == asset
        except (OSError, ValueError, KeyError, HTTPException):
            return False

    def _cancelled_restore_plan(self, batch_id, state):
        current = next((row for row in reversed(state["batches"]) if row["status"] in ACTIVE_BATCHES),
                       state["batches"][-1] if state["batches"] else None)
        if current is None or current["id"] != batch_id:
            raise HTTPException(409, "BATCH_CHANGED：只能恢复当前已取消批次，请刷新队列")
        if current["status"] != "CANCELLED":
            raise HTTPException(409, "BATCH_NOT_CANCELLED：请使用原暂停/恢复操作")
        job = self.jobs.get(batch_id)
        if job is not None and not job.done() or current.get("active_task_id"):
            raise HTTPException(409, "BATCH_WORKER_ACTIVE：原批次尚未到安全结束边界")
        active = [row for row in state["runs"] if row["provider"] != "mock" and row["status"] in {"running", "queued"}]
        if active or self.collector.active:
            raise HTTPException(409, "COLLECTOR_ACTIVE：先等待活动 Run 与原 Worker 完成，不并行恢复")
        tasks = {row["id"]: row for row in state["tasks"]}
        started = {row["task_id"] for row in state["runs"]}
        outputs = {row["task_id"] for name in ("assets", "prompts", "reviews", "quality_assessments") for row in state[name]}
        rules_used = {row.get("last_task_id") for row in state["collector"] if row.get("last_run_id") or row.get("result")}
        eligible, excluded, evidence = [], [], []
        for item in current["items"]:
            task = tasks[item["task_id"]]
            production = task["context"].get("production", {})
            reason = None
            if item["status"] != "CANCELLED" or task["status"] != "CANCELLED":
                reason = "HISTORICAL_RESULT_PRESERVED"
            elif task["execution_mode"] != "integration" or item.get("stage") != "collector" or task["current_stage"] != "collector" or production.get("requested_stage") not in {None, "collector"}:
                reason = "NOT_UNSTARTED_COLLECTOR"
            elif task["id"] in started or task["id"] in rules_used:
                reason = "PRIOR_RUN_PRESERVED"
            elif task.get("collector_result") or task.get("source_video_id") or task["id"] in outputs or production.get("results"):
                reason = "PRIOR_OUTPUT_PRESERVED"
            elif production.get("batch_id") != batch_id or production.get("rejected_review"):
                reason = "CONTEXT_NOT_ELIGIBLE"
            elif any(row["task_id"] == task["id"] and (row.get("start_time") or row.get("end_time") or row["status"] not in {"pending", "not_connected"}) for row in state["stages"]):
                reason = "PRIOR_STAGE_PRESERVED"
            files = []
            if reason is None:
                paths = StoragePaths(self.settings.storage_root).task_paths(task["project_id"], task["id"])
                directory = Path(paths["metadata"]).parent
                try:
                    files = sorted(str(path.relative_to(directory)) for path in directory.rglob("*") if path.is_file())
                except OSError:
                    reason = "OUTPUT_STATE_UNVERIFIED"
                if files:
                    reason = "PRIOR_FILES_PRESERVED"
            evidence.append({"task_id": task["id"], "files": files, "reason": reason})
            if reason:
                excluded.append({"task_id": task["id"], "status": item["status"], "reason": reason})
            else:
                eligible.append(task["id"])
        fingerprint = hashlib.sha256(json.dumps({"batch": current, "tasks": [tasks[identifier] for identifier in current["task_ids"]],
            "runs": [row for row in state["runs"] if row["task_id"] in current["task_ids"]], "evidence": evidence},
            ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return {"batch_id": batch_id, "status": "CANCELLED", "fingerprint": fingerprint, "eligible_task_ids": eligible,
            "eligible_count": len(eligible), "excluded": excluded, "preserved_count": len(excluded),
            "status_counts": dict(Counter(item["status"] for item in current["items"])),
            "can_restore": bool(eligible), "message": "仅恢复从未执行、无输出的已取消采集项；已有拒绝、审核、Run、文件和外部请求不重放"}

    def detection_restore_plan(self, batch_id, state=None):
        self._history_guard(batch_id=batch_id)
        state = state or self.repository.state()
        batch = find(state, "batches", batch_id)
        if batch["status"] != "PAUSED":
            raise HTTPException(409, "DETECTION_RESTORE_REQUIRES_PAUSED_BATCH")
        if any(row["provider"] != "mock" and row["status"] in {"queued", "running"} for row in state["runs"]):
            raise HTTPException(409, "DETECTION_RESTORE_REQUIRES_SAFE_BOUNDARY：请等待真实Run结束")
        eligible, excluded = [], []
        tasks = {row["id"]: row for row in state["tasks"]}
        for item in batch["items"]:
            task = tasks[item["task_id"]]
            if task["status"] != "QUARANTINED" or item["status"] != "QUARANTINED":
                continue
            if (task["context"].get("production", {}).get("batch_id") != batch_id
                    or task["context"].get("production", {}).get("requested_stage") not in {"collector", "analysis"}):
                excluded.append({"task_id": task["id"], "reason": "NOT_ORIGINAL_COLLECTOR_ITEM"})
                continue
            try:
                evidence = self.collector.detection_resume_evidence(task["id"], state)
            except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
                excluded.append({"task_id": task["id"], "reason": str(exc)})
                continue
            eligible.append({"task_id": task["id"], "status": task["status"], "updated_at": task["updated_at"],
                "evidence": evidence, "result_sha256": hashlib.sha256(json.dumps(task["collector_result"], ensure_ascii=False, sort_keys=True).encode()).hexdigest()})
        identity = {"batch_id": batch_id, "status": batch["status"], "updated_at": batch["updated_at"], "eligible": eligible, "excluded": excluded}
        return {**identity, "fingerprint": hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest(),
            "eligible_task_ids": [row["task_id"] for row in eligible], "eligible_count": len(eligible),
            "can_restore": bool(eligible), "paid_requests_submitted": 0,
            "message": "仅续接原指标后被提前隔离的首次AI检测；保留原身份、规则、历史和已完成请求，原批次仍暂停"}

    async def restore_detection(self, batch_id, *, confirmed, fingerprint):
        self._history_guard(batch_id=batch_id)
        if not confirmed:
            raise HTTPException(422, "RESTORE_CONFIRMATION_REQUIRED")
        if self.settings.app_mode != "integration":
            raise HTTPException(409, "INTEGRATION_MODE_REQUIRED")
        async with self.start_lock:
            plan = await asyncio.to_thread(self.detection_restore_plan, batch_id)
            if plan["fingerprint"] != fingerprint:
                raise HTTPException(409, "DETECTION_RESTORE_PLAN_CHANGED")
            if not plan["can_restore"]:
                raise HTTPException(409, "NO_DETECTION_RESUMABLE_TASKS")
            restored_at, restoration_id = now(), new_id("restore")
            def restore(state):
                verified = self.detection_restore_plan(batch_id, state)
                if verified["fingerprint"] != fingerprint:
                    raise HTTPException(409, "DETECTION_RESTORE_PLAN_CHANGED：证据变化，未恢复")
                batch = find(state, "batches", batch_id)
                eligible = {row["task_id"]: row for row in verified["eligible"]}
                for item in batch["items"]:
                    if item["task_id"] not in eligible:
                        continue
                    task = find(state, "tasks", item["task_id"])
                    previous = {"restoration_id": restoration_id, "restored_at": restored_at, "previous_status": task["status"],
                        "previous_item": copy.deepcopy(item), "collector_result": copy.deepcopy(task["collector_result"]),
                        "collector_auto_triage": copy.deepcopy(task["context"].get("collector_auto_triage"))}
                    production = task["context"]["production"]
                    production.setdefault("detection_restore_history", []).append(previous)
                    production.update(previous_status="CREATED", retry=False,
                        detection_resume={"status": "QUEUED", "restoration_id": restoration_id, "evidence": eligible[task["id"]]["evidence"]})
                    task.update(status="QUEUED", updated_at=restored_at)
                    item.update(status="QUEUED", stage="collector")
                    audit(state, "collector.detection_restored", task["id"], "原指标快照续接首次AI检测；0搜索/0重复请求；保留隔离和Run历史", task["id"])
                batch["items"] = [item for item in batch["items"] if item["task_id"] in eligible] + [item for item in batch["items"] if item["task_id"] not in eligible]
                batch.update(active_task_id=None, updated_at=restored_at, summary={**batch.get("summary", {}), **self._summary(state, batch["task_ids"])})
                audit(state, "production.restore_detection", batch_id, json.dumps({"restoration_id": restoration_id,
                    "task_ids": verified["eligible_task_ids"], "fingerprint": fingerprint, "status": "PAUSED"}, ensure_ascii=False, sort_keys=True))
            await asyncio.to_thread(self.repository.mutate, restore)
            return {"accepted": True, "batch_id": batch_id, "restoration_id": restoration_id, "status": "PAUSED",
                "task_ids": plan["eligible_task_ids"], "restored_count": plan["eligible_count"], "paid_requests_submitted": 0,
                "message": "原任务已续排到原批次队首；请继续原批次，未新建任务或提交任何请求"}

    def cancelled_restore_plan(self, batch_id):
        self._history_guard(batch_id=batch_id)
        return self._cancelled_restore_plan(batch_id, self.repository.state())

    def _environment_restore_plan(self, batch_id, state):
        batch = find(state, "batches", batch_id)
        tasks = {row["id"]: row for row in state["tasks"]}
        started = {row["task_id"] for row in state["runs"]}
        outputs = {row["task_id"] for name in ("assets", "prompts", "reviews", "quality_assessments") for row in state[name]}
        errors = {row["task_id"]: row for row in state["errors"]}
        eligible, excluded, evidence = [], [], []
        for item in batch["items"]:
            task, error = tasks[item["task_id"]], errors.get(item["task_id"], {})
            production = task["context"].get("production", {})
            environment = task["context"].get("collector_environment", {})
            missing = [row for row in environment.get("checks", []) if row.get("required", True)
                and row.get("status", "READY" if row.get("ok") else "MISSING") != "READY"]
            try:
                checked_at = datetime.fromisoformat(environment.get("checked_at", ""))
                failed_at = datetime.fromisoformat(error.get("created_at", ""))
                elapsed = ((failed_at.replace(tzinfo=timezone.utc) if failed_at.tzinfo is None else failed_at)
                    - (checked_at.replace(tzinfo=timezone.utc) if checked_at.tzinfo is None else checked_at)).total_seconds()
                same_preflight = 0 <= elapsed <= 10
            except (TypeError, ValueError):
                same_preflight = False
            reason = None
            if item["status"] != "FAILED" or task["status"] != "FAILED" or item.get("stage") != "collector" or task["current_stage"] != "collector":
                reason = "HISTORICAL_RESULT_PRESERVED"
            elif task["execution_mode"] != "integration" or production.get("previous_status") not in {"CREATED", "QUEUED"}:
                reason = "NOT_UNSTARTED_COLLECTOR"
            elif task["id"] in started or task["id"] in outputs or task.get("collector_result") or task.get("source_video_id") or production.get("results") or production.get("active_run_id"):
                reason = "EXECUTION_OR_ASSET_PRESERVED"
            elif (error.get("code") != "PRODUCTION_ERROR" or error.get("message") != "生产阶段异常：HTTPException"
                    or error.get("stage") != "collector" or error.get("provider") != "FactoryProductionQueue" or not same_preflight):
                reason = "ERROR_NOT_ENVIRONMENT_REGRESSION"
            elif (environment.get("schema") != "collector-environment-v1" or environment.get("status") != "MISSING"
                    or environment.get("business_executed") is not False or environment.get("paid_requests") != 0
                    or len(missing) != 1 or missing[0].get("name") != "existing_cdp_get"
                    or missing[0].get("error_code") != "CHROME_CDP_UNAVAILABLE"):
                reason = "ENVIRONMENT_EVIDENCE_NOT_VERIFIED"
            if reason:
                excluded.append({"task_id": task["id"], "status": item["status"], "reason": reason})
            else:
                eligible.append(task["id"])
            evidence.append({"task_id": task["id"], "task_status": task["status"], "item_status": item["status"],
                "previous_status": production.get("previous_status"), "environment": environment, "error": error,
                "has_run": task["id"] in started, "has_output": task["id"] in outputs, "reason": reason})
        fingerprint = hashlib.sha256(json.dumps({"batch_id": batch_id, "status": batch["status"], "updated_at": batch.get("updated_at"),
            "active_task_id": batch.get("active_task_id"), "evidence": evidence}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return {"batch_id": batch_id, "fingerprint": fingerprint, "eligible_task_ids": eligible,
            "eligible_count": len(eligible), "excluded": excluded, "preserved_count": len(excluded),
            "can_restore": batch["status"] == "PAUSED" and bool(eligible),
            "message": "仅恢复未创建任何Run、无资产且明确因CDP预检失败的采集项；所有原错误、审核和执行历史保留"}

    def environment_restore_plan(self, batch_id):
        self._history_guard(batch_id=batch_id)
        return self._environment_restore_plan(batch_id, self.repository.state())

    async def restore_environment(self, batch_id, *, confirmed, fingerprint):
        self._history_guard(batch_id=batch_id)
        if not confirmed:
            raise HTTPException(422, "RESTORE_CONFIRMATION_REQUIRED")
        async with self.start_lock:
            state = await asyncio.to_thread(self.repository.state)
            plan = self._environment_restore_plan(batch_id, state)
            if plan["fingerprint"] != fingerprint or not plan["can_restore"]:
                raise HTTPException(409, "ENVIRONMENT_RESTORE_PLAN_CHANGED：重新检查原批次和失败凭据")
            if any(row["status"] in {"queued", "running"} for row in state["runs"]) or any(
                    item["status"] == "RUNNING" for row in state["batches"] for item in row["items"]):
                raise HTTPException(409, "ALREADY_RUNNING：等待当前真实执行到安全边界")
            checked = await self.readiness.check(refresh=True, stage="collector", task_id=plan["eligible_task_ids"][0])
            names = STAGE_REQUIREMENTS["collector"]
            required = [row for row in checked["checks"] if row.get("name") in names]
            if not names <= {row["name"] for row in required} or any(row["status"] != "READY" for row in required):
                raise HTTPException(409, {"code": "PRODUCTION_NOT_READY", "checks": required, "message": "先准备真实采集环境；原失败历史与暂停状态保留"})
            restoration_id, restored_at = new_id("restore"), now()
            def restore(current):
                verified = self._environment_restore_plan(batch_id, current)
                if verified["fingerprint"] != fingerprint or any(row["status"] in {"queued", "running"} for row in current["runs"]) or any(
                        item["status"] == "RUNNING" for row in current["batches"] for item in row["items"]):
                    raise HTTPException(409, "ENVIRONMENT_RESTORE_PLAN_CHANGED：预检期间状态变化，未恢复")
                batch = find(current, "batches", batch_id)
                tasks = {row["id"]: row for row in current["tasks"]}
                for item in batch["items"]:
                    if item["task_id"] not in verified["eligible_task_ids"]:
                        continue
                    task = tasks[item["task_id"]]
                    record = {"id": restoration_id, "previous_task_status": task["status"], "previous_item_status": item["status"],
                        "error_id": next(row["id"] for row in reversed(current["errors"]) if row["task_id"] == task["id"]),
                        "fingerprint": fingerprint, "restored_at": restored_at}
                    task["context"]["production"].setdefault("environment_restorations", []).append(record)
                    item.setdefault("environment_restorations", []).append(record)
                    task.update(status="QUEUED", updated_at=restored_at)
                    item["status"] = "QUEUED"
                batch.update(status="PAUSED", active_task_id=None, updated_at=restored_at, summary={**batch.get("summary", {}), **self._summary(current, batch["task_ids"])})
                audit(current, "production.restore_environment", batch_id,
                    f"正式恢复{len(verified['eligible_task_ids'])}个零Run环境预检失败项；旧错误记录保留，批次仍暂停，凭据{fingerprint}")
            await asyncio.to_thread(self.repository.mutate, restore)
            return {"accepted": True, "batch_id": batch_id, "status": "PAUSED", "restoration_id": restoration_id,
                "restored_count": plan["eligible_count"], "task_ids": plan["eligible_task_ids"], "preserved_count": plan["preserved_count"],
                "message": f"已恢复{plan['eligible_count']}个未执行环境失败项；所有历史保留，原队列仍暂停"}

    async def restore_cancelled(self, batch_id, *, confirmed, fingerprint):
        self._history_guard(batch_id=batch_id)
        if not confirmed:
            raise HTTPException(422, "RESTORE_CONFIRMATION_REQUIRED：恢复已取消任务必须明确确认")
        if self.settings.app_mode != "integration":
            raise HTTPException(409, "INTEGRATION_MODE_REQUIRED")
        async with self.start_lock:
            plan = self.cancelled_restore_plan(batch_id)
            if plan["fingerprint"] != fingerprint:
                raise HTTPException(409, "RESTORE_PLAN_CHANGED：取消状态或执行证据已变化，请重新检查")
            if not plan["can_restore"]:
                raise HTTPException(409, "NO_UNSTARTED_CANCELLED_TASKS：没有可安全恢复的未开始采集项")
            checked = await self.readiness.check(refresh=True, stage="collector", task_id=plan["eligible_task_ids"][0])
            names = STAGE_REQUIREMENTS["collector"]
            required = [row for row in checked["checks"] if row.get("name") in names]
            if not names <= {row["name"] for row in required} or any(row["status"] != "READY" for row in required):
                raise HTTPException(409, {"code": "PRODUCTION_NOT_READY", "message": "采集依赖未就绪，原取消状态保留", "checks": required})
            restored_at, restoration_id = now(), new_id("restore")
            def restore(state):
                verified = self._cancelled_restore_plan(batch_id, state)
                if verified["fingerprint"] != fingerprint:
                    raise HTTPException(409, "RESTORE_PLAN_CHANGED：就绪检查期间状态变化，未恢复任何任务")
                batch = find(state, "batches", batch_id)
                record = {"id": restoration_id, "action": "restore_cancelled", "previous_batch_status": "CANCELLED",
                    "cancelled_updated_at": batch["updated_at"], "restored_at": restored_at,
                    "task_ids": verified["eligible_task_ids"], "preserved": verified["excluded"], "fingerprint": fingerprint}
                for item in batch["items"]:
                    if item["task_id"] not in verified["eligible_task_ids"]:
                        continue
                    task = find(state, "tasks", item["task_id"])
                    history = {"restoration_id": restoration_id, "previous_task_status": task["status"],
                        "previous_item_status": item["status"], "cancelled_updated_at": task["updated_at"], "restored_at": restored_at}
                    item.setdefault("cancellation_restorations", []).append(history)
                    task["context"]["production"].setdefault("cancellation_restorations", []).append(history)
                    item["status"] = "QUEUED"
                    task.update(status="QUEUED", updated_at=restored_at)
                batch.update(status="QUEUED", active_task_id=None, updated_at=restored_at)
                audit(state, "production.restore_cancelled", batch_id, json.dumps(record, ensure_ascii=False, sort_keys=True))
            self.repository.mutate(restore)
            return {"accepted": True, "action": "restore_cancelled", "batch_id": batch_id, "status": "queued",
                "restoration_id": restoration_id, "restored_count": plan["eligible_count"], "task_ids": plan["eligible_task_ids"],
                "preserved_count": plan["preserved_count"], "message": f"已恢复原批次 {plan['eligible_count']} 个未开始采集项；保留 {plan['preserved_count']} 项历史结果"}

    async def _collector_resume_permission(self, task, stage, batch_id):
        production = task["context"].get("production", {})
        waiting = production.get("waiting") or {}
        if (stage not in {"collector", "analysis"} or waiting.get("stage") not in {"collector", "analysis"}
                or production.get("batch_id") != batch_id or task["status"] != "WAITING_MANUAL"
                or waiting.get("reason") not in EXTERNAL_AUTHORIZATION_ERRORS):
            return None
        permission = await asyncio.to_thread(self.collector.resume_authorization, task["id"])
        if not permission["ready"]:
            raise HTTPException(409, {"code": permission["error_code"], "message": permission["message"],
                "checks": [{"name": "Collector AI Authorization", **permission}]})
        return waiting

    async def control(self, action, task_id=None, *, batch_id=None):
        # Repository-backed history checks can touch disk.  Keep the request
        # handler responsive while it performs that read; this is especially
        # important when a whole paused batch is being resumed.
        await asyncio.to_thread(self._history_guard, task_ids=[task_id] if task_id else (), batch_id=batch_id)
        queue = await asyncio.to_thread(self.queue)
        state = await asyncio.to_thread(self.repository.state)
        if batch_id is not None and batch_id != queue.get("batch_id"):
            # Collection and background production have independent live lanes.
            # A newer batch in the other lane must not make this lane impossible
            # to pause/resume. Still reject stale IDs within the same lane.
            target = next((row for row in state["batches"] if row["id"] == batch_id), None)
            lane = self._batch_lane(state, target) if target else None
            peers = [row for row in state["batches"] if row["status"] in ACTIVE_BATCHES
                     and self._batch_lane(state, row) == lane]
            latest = max(peers, key=lambda row: row.get("created_at", ""), default=None)
            if (target is None or target["status"] not in ACTIVE_BATCHES or latest["id"] != batch_id
                    or lane == self._batch_lane(state, queue)):
                raise HTTPException(409, "BATCH_CHANGED：队列已更新，请刷新后再操作")
            queue = {**target, "batch_id": batch_id, "concurrency": 1}
        if task_id is not None and task_id not in queue.get("task_ids", []):
            raise HTTPException(409, "TASK_NOT_IN_CURRENT_BATCH：不会操作其它任务的队列")
        batch_id = queue.get("batch_id")
        def review_approved(identifier):
            task = find(state, "tasks", identifier)
            production = task["context"].get("production", {})
            if production.get("rejected_review") or task["status"] in {"REJECTED", "QUARANTINED"}:
                return False
            return bool(production.get("review_approved") or self.source_review.approval_record(identifier))
        resumable = action == "resume" and queue["status"] in {"COMPLETED_WITH_ERRORS", "COMPLETED"} and await asyncio.to_thread(lambda: any(
            find(state, "tasks", item["task_id"])["status"] != "QUARANTINED" and (
                self._download_resume(item["task_id"]) or review_approved(item["task_id"])
                or find(state, "tasks", item["task_id"])["status"] in {"WAITING_MANUAL", "WAITING_REVIEW", "FAILED"}
                and self._authorization_resume(item["task_id"])) for item in queue["items"]))
        if not batch_id or queue["status"] not in ACTIVE_BATCHES and not resumable:
            raise HTTPException(409, "NO_ACTIVE_BATCH")
        if action == "pause" and queue["status"] == "PAUSED":
            raise HTTPException(409, "QUEUE_ALREADY_PAUSED")
        if action == "resume" and queue["status"] == "RUNNING":
            raise HTTPException(409, "QUEUE_ALREADY_RUNNING")
        if action == "skip":
            def skip_pending(current):
                batch = find(current, "batches", batch_id)
                item = next((row for row in batch["items"] if row["task_id"] == task_id), None)
                if batch["status"] not in ACTIVE_BATCHES or not item or item["status"] != "QUEUED":
                    raise HTTPException(409, "只能跳过尚未执行的任务；当前任务可取消")
                if find(current, "tasks", task_id)["status"] == "QUARANTINED":
                    raise HTTPException(409, "COLLECTOR_QUARANTINED：已隔离，无需再次跳过")
                item["status"] = "SKIPPED"
                find(current, "tasks", task_id).update(status="SKIPPED", updated_at=now())
            await asyncio.to_thread(self.repository.mutate, skip_pending)
        elif action == "cancel":
            if batch_id in self.cancels:
                self.cancels[batch_id].set()
            if queue.get("active_task_id"):
                for run in (await asyncio.to_thread(self.repository.state))["runs"]:
                    if run["task_id"] == queue["active_task_id"] and run["id"] in self.collector.active:
                        self.collector.active[run["id"]].set()
            def cancel_pending(current):
                batch = find(current, "batches", batch_id)
                batch.update(status="CANCELLED", updated_at=now())
                for item in batch["items"]:
                    if item["status"] == "QUEUED":
                        if find(current, "tasks", item["task_id"])["status"] == "QUARANTINED":
                            item["status"] = "QUARANTINED"
                            continue
                        item["status"] = "CANCELLED"
                        find(current, "tasks", item["task_id"]).update(status="CANCELLED", updated_at=now())
            await asyncio.to_thread(self.repository.mutate, cancel_pending)
        elif action == "pause":
            await asyncio.to_thread(self._batch_update, batch_id, status="PAUSED")
        elif action == "resume":
            environment = await asyncio.to_thread(self._environment_restore_plan, batch_id, state)
            if environment["can_restore"]:
                await self.restore_environment(batch_id, confirmed=True, fingerprint=environment["fingerprint"])
                state, queue = await asyncio.to_thread(self.repository.state), await asyncio.to_thread(self.queue)
            ready_items = []
            authorization_holds = []
            resolved_collector_wait = None
            saved_tasks = {row["id"]: row for row in state["tasks"]}
            for item in queue["items"]:
                identifier = item["task_id"]
                task = saved_tasks[identifier]
                if task["status"] == "QUARANTINED" or item["status"] == "QUARANTINED":
                    continue
                selected = task["context"].get("production", {}).get("requested_stage")
                held = (await asyncio.to_thread(self._external_authorization_hold, task)
                        if selected not in {"cutout", "person", "quality", "compose", "saved_background_compose"}
                        else None)
                if held:
                    await asyncio.to_thread(
                        self._wait_external, identifier, held["stage"], held["result"], held.get("prompt_id")
                    )
                    await asyncio.to_thread(self._item_update, batch_id, identifier, "WAITING_MANUAL", held["stage"])
                    authorization_holds.append(held)
                    continue
                approved = await asyncio.to_thread(review_approved, identifier) if item["status"] in {"WAITING_REVIEW", "WAITING_MANUAL", "COLLECTED"} else False
                live_running = queue["status"] == "PAUSED" and item["status"] == "RUNNING" and batch_id in self.jobs
                pending = item["status"] == "QUEUED" or live_running
                recoverable = item["status"] in {"WAITING_REVIEW", "CANCELLED"} and await asyncio.to_thread(
                    lambda: self._download_resume(identifier))
                if task["status"] in {"WAITING_MANUAL", "WAITING_REVIEW", "FAILED"} and item["status"] in {"WAITING_MANUAL", "WAITING_REVIEW", "FAILED"}:
                    recoverable = recoverable or await asyncio.to_thread(self._authorization_resume, identifier)
                if item["status"] == "CANCELLED" and await asyncio.to_thread(self._completed_shutdown_boundary, state, queue, task):
                    recoverable = True
                if not (pending or recoverable or approved):
                    continue
                selected = task["context"].get("production", {}).get("requested_stage")
                if selected == "saved_background_compose" or self._manual_compose_execution_pending(task):
                    await asyncio.to_thread(self._retire_legacy_manual_execution, identifier,
                                            "MANUAL_COMPOSE_RESUME_RETIRED", batch_id=batch_id)
                    continue
                if approved:
                    selected = None
                if not self._allow_duplicate_billing() and selected != "compose" and any(run["task_id"] == identifier and run.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST" for run in state["runs"]):
                    raise HTTPException(409, "UNKNOWN_EXTERNAL_REQUEST：外部状态未确认，禁止重复提交")
                if not ready_items:
                    next_stage = selected or self.next_stage(task, state=state)
                    if queue["status"] == "PAUSED":
                        waiting = await self._collector_resume_permission(task, next_stage, batch_id)
                        if waiting is not None:
                            resolved_collector_wait = (identifier, waiting)
                    checked = await self.readiness.check(refresh=True, stage=next_stage, task_id=identifier)
                    names = stage_requirements(next_stage, videofusion=self.videofusion_composition,
                                                jianying=self.jianying_cutout_only)
                    required = [row for row in checked["checks"] if row.get("name") in names]
                    if not names <= {row["name"] for row in required} or any(row["status"] != "READY" for row in required):
                        raise HTTPException(409, {"code": "PRODUCTION_NOT_READY", "checks": required})
                ready_items.append((identifier, selected, pending))
            if not ready_items:
                if authorization_holds:
                    held = authorization_holds[0]
                    raise HTTPException(409, {"code": held["result"]["error_code"], "message": held["result"]["error_message"]})
                raise HTTPException(409, "NO_RESUMABLE_TASK：请先处理当前审核或缺失依赖")
            def resume(current):
                batch = find(current, "batches", batch_id)
                if batch["status"] != queue["status"]:
                    raise HTTPException(409, "BATCH_CHANGED：核验期间队列状态已变化，未恢复")
                items = {row["task_id"]: row for row in batch["items"]}
                previous_items = {row["task_id"]: row for row in queue["items"]}
                tasks = {row["id"]: row for row in current["tasks"]}
                for identifier, selected, pending in ready_items:
                    task = tasks[identifier]
                    if task["status"] != saved_tasks[identifier]["status"] or items[identifier]["status"] != previous_items[identifier]["status"]:
                        raise HTTPException(409, "TASK_CHANGED：核验期间任务状态已变化，未恢复")
                    if not pending:
                        items[identifier]["status"] = "QUEUED"
                        task["context"]["production"].update(requested_stage=selected, previous_status=task["status"], retry=False)
                        task.update(status="QUEUED", updated_at=now())
                if resolved_collector_wait is not None:
                    identifier, verified_wait = resolved_collector_wait
                    task = tasks[identifier]
                    production = task["context"]["production"]
                    if (production.get("batch_id") != batch_id or production.get("waiting") != verified_wait
                            or next((item["task_id"] for item in batch["items"] if item["status"] == "QUEUED"
                                     and tasks[item["task_id"]]["status"] != "QUARANTINED"), None) != identifier):
                        raise HTTPException(409, "TASK_CHANGED：采集等待的任务已变化，未恢复")
                    production.pop("waiting")
                    task.update(status="QUEUED", updated_at=now())
                batch.update(status="RUNNING", updated_at=now(), summary={**batch.get("summary", {}), **self._summary(current, batch["task_ids"])})
                audit(current, "production.resume", batch_id, "显式恢复原批次；复用已核实指标、下载或本地 journal，保留已完成和 UNKNOWN 请求；授权范围内只首次提交尚未发送的分析", task_id)
            await asyncio.to_thread(self.repository.mutate, resume)
            if batch_id not in self.jobs:
                await self.launch(batch_id)
        else:
            raise HTTPException(422, "UNKNOWN_QUEUE_ACTION")
        message = {"pause": "当前阶段结束后暂停整个队列", "resume": "继续原队列", "cancel": "已请求取消整个队列；历史和外部任务保留", "skip": "已跳过该任务"}[action]
        if action != "resume":
            await asyncio.to_thread(self.repository.mutate, lambda current: audit(current, "production." + action, batch_id, message, task_id))
        return {"message": message, "batch_id": batch_id, "scope": "TASK" if action == "skip" else "BATCH",
            "affected_task_ids": [task_id] if action == "skip" else queue["task_ids"]}

    def summary(self, task_ids):
        return self._summary(self.repository.state(), task_ids)

    def _summary(self, state, task_ids):
        task_id_set = set(task_ids)
        tasks = [row for row in state["tasks"] if row["id"] in task_id_set]
        assets = [row for row in state["assets"] if row["task_id"] in task_id_set and row["registry_status"] == "registered" and self.business_asset(row)]
        business_reviews = {asset["id"] for asset in assets}
        decisions = Counter(row["collector_result"].get("decision") for row in tasks)
        quality = [row for row in state["quality_assessments"] if row["task_id"] in task_id_set and row.get("asset_id") in business_reviews]
        return {"project_ids": sorted({task["project_id"] for task in tasks}), "task_count": len(tasks),
            "approved_source_count": sum(any(record.get("status") == "approved" and record.get("confirmed_full_video_watermark_free") is True
                and any(review["id"] == record["review_id"] and review["status"] == "approved" and review["issues"] == ["WATERMARK_UNVERIFIED"] for review in state["reviews"])
                for record in task["context"].get("source_watermark_reviews", [])) for task in tasks),
            "accepted_count": decisions["accepted"], "rejected_count": decisions["rejected"], "manual_review_count": sum(task["status"] == "WAITING_REVIEW" for task in tasks),
            "quarantined_count": sum(task["status"] == "QUARANTINED" for task in tasks),
            "downloaded_count": sum(asset["type"] == "source" for asset in assets), "person_asset_count": sum(asset["type"] == "person" for asset in assets),
            "background_count": sum(asset["type"] == "background" for asset in assets), "compose_count": sum(asset["type"] == "compose" for asset in assets),
            "quality_pass": sum(row["status"] == "PASS" for row in quality), "quality_fail": sum(row["status"] == "FAIL" for row in quality),
            "review_count": sum(row["task_id"] in task_id_set and row["asset_id"] in business_reviews for row in state["reviews"]),
            "failure_reasons": dict(Counter(row["code"] for row in state["errors"] if row["task_id"] in task_id_set))}

    async def recover(self, *, active_run_ids=None):
        snapshot = self.repository.state()
        self.recovered_batches = []
        self.recovered_run_ids = (set(active_run_ids) if active_run_ids is not None else
                                  {row["id"] for row in snapshot["runs"] if row["status"] in {"queued", "running"}})
        self.recovered_item_ids = {item["task_id"] for batch in snapshot["batches"]
                                  if batch["status"] in {"QUEUED", "RUNNING"} for item in batch["items"] if item["status"] == "RUNNING"}
        retired_tasks, retired_batches = blocked_ids(snapshot)
        for batch in snapshot["batches"]:
            if batch["id"] in retired_batches:
                continue
            if batch["status"] in ACTIVE_BATCHES:
                if batch["status"] != "PAUSED":
                    self.recovered_batches.append(batch["id"])
                for item in batch["items"]:
                    task = find(snapshot, "tasks", item["task_id"])
                    if self._legacy_cutout_requires_retirement(snapshot, task):
                        self._retire_legacy_cutout_execution(
                            item["task_id"],
                            "LEGACY_CUTOUT_RECOVERY_RETIRED",
                            batch_id=batch["id"],
                        )
                        continue
                    if task.get("context", {}).get("production", {}).get("composition_time_repair", {}).get("status") in {"AUTHORIZED", "PENDING", "RUNNING"}:
                        self._retire_legacy_composition_clock_intent(batch["id"], item["task_id"])
                        continue
                    if self._manual_background_context_present(task):
                        self._retire_manual_background_execution(
                            item["task_id"],
                            "MANUAL_BACKGROUND_RECOVERY_RETIRED",
                            batch_id=batch["id"],
                        )
                        continue
                    if task["status"] == "QUARANTINED" or item["status"] == "QUARANTINED":
                        if item["status"] != "QUARANTINED":
                            self._item_update(batch["id"], item["task_id"], "QUARANTINED", task["current_stage"])
                        continue
                    if item["status"] == "RUNNING":
                        production = task["context"].get("production", {})
                        if (item.get("stage") == "collector" and task["status"] in {"CREATED", "QUEUED", "RUNNING"}
                                and not task.get("collector_result") and not production.get("active_run_id")
                                and not any(run["task_id"] == task["id"] for run in snapshot["runs"])):
                            def release_unstarted(state):
                                current = find(state, "tasks", task["id"])
                                if (current["status"] not in {"CREATED", "QUEUED", "RUNNING"} or current.get("collector_result")
                                        or current["context"].get("production", {}).get("active_run_id") or any(
                                        run["task_id"] == current["id"] for run in state["runs"])):
                                    return
                                target = next(row for row in find(state, "batches", batch["id"])["items"] if row["task_id"] == current["id"])
                                target["status"] = "QUEUED"
                                current.update(status="QUEUED", updated_at=now())
                                audit(state, "production.unstarted_claim_recovered", batch["id"],
                                    "仅释放未创建任何 Run 的采集队列占位；批次保持暂停，不改变历史执行结果", current["id"])
                            self.repository.mutate(release_unstarted)
                            continue
                        self._item_update(batch["id"], item["task_id"], "WAITING_REVIEW")
                        self._task_status(item["task_id"], "WAITING_REVIEW")
                if batch["status"] != "PAUSED" or batch.get("active_task_id") is not None:
                    self._batch_update(batch["id"], status="PAUSED", active_task_id=None)
        def change(state):
            retired, _ = blocked_ids(state)
            for run in state["runs"]:
                if run["task_id"] in retired:
                    continue
                if run["provider"] not in {"mock", "LegacyCollectorAdapter"} and run["status"] in {"queued", "running"}:
                    paid = run["provider"] in {"LegacyPromptAdapter", "BackgroundRPAAdapter"}
                    run.update(status="failed", error_code="UNKNOWN_EXTERNAL_REQUEST" if paid else "LOCAL_EXECUTION_INTERRUPTED",
                               error_message="外部请求需确认，禁止重复计费" if paid else "本地阶段中断；保留运行记录与资产，通过当前恢复流程继续", finished_at=now())
        if any(run["provider"] not in {"mock", "LegacyCollectorAdapter"} and run["status"] in {"queued", "running"}
               for run in snapshot["runs"]):
            self.repository.mutate(change)

    async def resume_recovered(self):
        """Resume only requests that a user already started, never create new work at boot."""
        if self.settings.app_mode != "integration":
            return
        snapshot = await asyncio.to_thread(self.repository.state)
        policy = {**DEFAULT_POLICY, **snapshot.get("settings", {}).get("production_policy", {})}
        if not policy["auto_resume"]:
            return
        tasks = {task["id"]: task for task in snapshot["tasks"]}
        batches = {batch["id"]: batch for batch in snapshot["batches"]}
        runs_by_task = {}
        for run in snapshot["runs"]:
            runs_by_task.setdefault(run["task_id"], []).append(run)
        for batch_id in self.recovered_batches:
            batch = batches[batch_id]
            if self._history_disabled(snapshot, batch_id=batch_id):
                continue
            eligible = []
            for item in batch["items"]:
                task_id = item["task_id"]
                task = tasks[task_id]
                if self._legacy_cutout_requires_retirement(snapshot, task):
                    await asyncio.to_thread(
                        self._retire_legacy_cutout_execution,
                        task_id,
                        "LEGACY_CUTOUT_RESUME_RETIRED",
                        batch_id=batch_id,
                    )
                    continue
                if self._manual_background_context_present(task):
                    resumed = await asyncio.to_thread(
                        self._retire_manual_background_execution,
                        task_id,
                        "MANUAL_BACKGROUND_RESUME_RETIRED",
                        batch_id=batch_id,
                    )
                    if resumed:
                        await self.launch(batch_id)
                    continue
                try:
                    self._serial_guard(snapshot, [task_id])
                except HTTPException:
                    continue
                if task["status"] == "QUARANTINED" or item["status"] == "QUARANTINED":
                    continue
                held = self._external_authorization_hold(task)
                if held:
                    self._wait_external(task_id, held["stage"], held["result"], held.get("prompt_id"))
                    self._item_update(batch_id, task_id, "WAITING_MANUAL", held["stage"])
                    continue
                runs = runs_by_task.get(task_id, [])
                if any(row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST" and not _resolved_adoption_run(snapshot, row, self.settings.storage_root) for row in runs):
                    self._wait(task_id, "UNKNOWN_EXTERNAL_REQUEST", task["current_stage"],
                               "重启前外部请求状态未知；请核实已保存请求和回执，不会自动再次付费")
                    continue
                latest = runs[-1] if runs else {}
                live_worker_blocked = False
                for candidate_run in runs:
                    pid = candidate_run.get("pid") if candidate_run.get("id") in self.recovered_run_ids else None
                    if not pid:
                        continue
                    try:
                        probe_process(pid)
                    except ProcessLookupError:
                        continue
                    except PermissionError:
                        self._wait(task_id, "WORKER_STATUS_UNKNOWN", candidate_run.get("stage", "collector"), f"无法确认原进程 PID {pid}；不会并行重交")
                        live_worker_blocked = True
                        break
                    else:
                        self._wait(task_id, "WORKER_STILL_RUNNING", candidate_run.get("stage", "collector"), f"原进程 PID {pid} 仍存在；先核实执行结果，不重复启动")
                        live_worker_blocked = True
                        break
                if live_worker_blocked:
                    continue
                collector_safe = False
                code = latest.get("error_code")
                saved_mode = task["context"].get("production", {}).get("requested_stage") == "saved_background_compose"
                if saved_mode or self._manual_compose_execution_pending(task):
                    await asyncio.to_thread(self._retire_legacy_manual_execution, task_id,
                                            "MANUAL_COMPOSE_RECOVERY_RETIRED", batch_id=batch_id)
                    continue
                if (task_id in self.recovered_item_ids and latest.get("provider") == "LegacyCollectorAdapter"
                        and code in {"PROCESS_INTERRUPTED", "DOWNLOAD_PENDING"}):
                    try:
                        phase = self.collector.adapter.checkpoint(self.collector.context(task_id))["phase"]
                        collector_safe = (phase in {"NOT_SUBMITTED", "SEMANTIC_RETRY_READY"} if code == "PROCESS_INTERRUPTED"
                                          else phase in {"DOWNLOAD_PENDING", "RESULT_READY", "SOURCE_VERIFICATION_READY"}
                                          and self._download_resume(task_id))
                    except (OSError, ValueError, KeyError, HTTPException):
                        phase = "UNAVAILABLE"
                    if not collector_safe:
                        self._wait(task_id, "COLLECTOR_RECOVERY_BLOCKED", "collector",
                                   f"采集恢复凭据 {phase} 不允许自动重交；保留已有原片、VidBee 任务和外部请求记录")
                if item["status"] == "QUEUED" or task_id in self.recovered_item_ids and (collector_safe or code in {"LOCAL_EXECUTION_INTERRUPTED", "COLLECTOR_INTERRUPTED", "SEARCH_INTERRUPTED"}):
                    eligible.append(task_id)
            if eligible:
                first = tasks[eligible[0]]
                selected = first["context"].get("production", {}).get("requested_stage")
                if selected != "saved_background_compose":
                    next_stage = selected or self.next_stage(first, state=snapshot)
                    checked = await self.readiness.check(refresh=True, stage=next_stage, task_id=first["id"])
                    names = stage_requirements(next_stage, videofusion=self.videofusion_composition,
                                                jianying=self.jianying_cutout_only)
                    required = [row for row in checked["checks"] if row.get("name") in names]
                    if not names <= {row["name"] for row in required} or any(row["status"] != "READY" for row in required):
                        await asyncio.to_thread(self._pause_dependency, batch_id, first["id"], next_stage,
                            {"code": "PRODUCTION_NOT_READY", "checks": required,
                             "message": "恢复前检查发现当前阶段依赖未就绪；原批次暂停，未执行项不消耗"})
                        continue
                def requeue(state):
                    batch = find(state, "batches", batch_id)
                    current_policy = {**DEFAULT_POLICY, **state.get("settings", {}).get("production_policy", {})}
                    if batch["status"] == "CANCELLED" or batch_id not in self.recovered_batches or not current_policy["auto_resume"]:
                        return False
                    current_tasks = {task["id"]: task for task in state["tasks"]}
                    unknown = {run["task_id"] for run in state["runs"] if run.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST" and not _resolved_adoption_run(state, run, self.settings.storage_root)}
                    changed = False
                    for item in batch["items"]:
                        task = current_tasks[item["task_id"]]
                        if (item["task_id"] not in eligible or item["task_id"] in unknown
                                or item["status"] in {"CANCELLED", "REJECTED", "SKIPPED", "PAUSED", "QUARANTINED"}
                                or task["status"] in {"CANCELLED", "REJECTED", "SKIPPED", "PAUSED", "QUARANTINED"}):
                            continue
                        item["status"] = "QUEUED"
                        task.update(status="QUEUED", updated_at=now())
                        changed = True
                    if changed:
                        batch.update(status="QUEUED", updated_at=now(), summary={**batch.get("summary", {}), **self._summary(state, batch["task_ids"])})
                        audit(state, "production.restart_resume", batch_id,
                            "仅恢复重启前已授权批次；沿用源、资产与 journal，不重复外部未知请求")
                    return changed
                if await asyncio.to_thread(self.repository.mutate, requeue):
                    await self.launch(batch_id)
        snapshot = await asyncio.to_thread(self.repository.state)
        if not {**DEFAULT_POLICY, **snapshot.get("settings", {}).get("production_policy", {})}["auto_advance"]:
            return
        batches = {batch["id"]: batch for batch in snapshot["batches"]}
        # The just-recovered serial batch owns the next worker.  Scanning and
        # attempting unrelated deferred recoveries while it is already queued
        # cannot make them runnable, and used to add full repository reads on
        # every startup.  The watcher below will inspect them once the active
        # batch becomes idle.
        if any(batch.get("status") in ACTIVE_BATCHES for batch in batches.values()):
            self._ensure_external_recovery_watcher()
            return
        runs_by_task = {}
        for run in snapshot["runs"]:
            runs_by_task.setdefault(run["task_id"], []).append(run)
        for task in snapshot["tasks"]:
            if self._history_disabled(snapshot, task_id=task["id"]):
                continue
            if self._legacy_cutout_requires_retirement(snapshot, task):
                production = task.get("context", {}).get("production", {})
                origin = batches.get(production.get("batch_id"))
                await asyncio.to_thread(
                    self._retire_legacy_cutout_execution,
                    task["id"],
                    "LEGACY_CUTOUT_AUTO_RECOVERY_RETIRED",
                    batch_id=origin["id"] if origin else None,
                )
                continue
            if self._manual_background_context_present(task):
                production = task.get("context", {}).get("production", {})
                origin = batches.get(production.get("batch_id"))
                resumed = await asyncio.to_thread(
                    self._retire_manual_background_execution,
                    task["id"],
                    "MANUAL_BACKGROUND_AUTO_RECOVERY_RETIRED",
                    batch_id=origin["id"] if origin else None,
                )
                if resumed and origin:
                    await self.launch(origin["id"])
                continue
            production = task["context"].get("production", {})
            origin = batches.get(production.get("batch_id"))
            if origin and origin["status"] == "PAUSED" and origin["id"] not in self.recovered_batches:
                continue
            held = self._external_authorization_hold(task)
            if held:
                self._wait_external(task["id"], held["stage"], held["result"], held.get("prompt_id"))
                continue
            first = production.get("first_composition", {})
            pending = production.get("deferred_continue", {}).get("status") == "PENDING"
            if (production.get("requested_stage") == "saved_background_compose"
                    or self._manual_compose_execution_pending(task)):
                await asyncio.to_thread(self._retire_legacy_manual_execution, task["id"],
                                        "MANUAL_COMPOSE_AUTO_RECOVERY_RETIRED",
                                        batch_id=origin["id"] if origin else None)
                continue
            automatic_first = (first.get("human_review") == "NOT_REQUIRED"
                               and first.get("composition_review_mode") == "AUTOMATIC_POLICY")
            if automatic_first:
                group = self._serial_active(snapshot)
                if not group or group['items'][group['cursor']].get('task_id') != task['id']:
                    continue
            approved_first = (production.get("waiting", {}).get("reason") == "FIRST_COMPOSITION_REVIEW_REQUIRED"
                              and (first.get("human_review") == "APPROVED" or automatic_first))
            if (task["execution_mode"] != "integration" or not (pending or approved_first)
                    or task["status"] in {"CANCELLED", "REJECTED", "SKIPPED", "PAUSED", "QUARANTINED"}
                    or task["status"] == "COMPLETED"):
                continue
            origin = batches.get(production.get("batch_id"))
            if (not origin or task["id"] not in origin["task_ids"] or origin["status"] == "CANCELLED"
                    or origin["status"] == "PAUSED" and origin["id"] not in self.recovered_batches):
                continue
            runs = runs_by_task.get(task["id"], [])
            if any(row["status"] in {"queued", "running"} or row.get("error_code") == "UNKNOWN_EXTERNAL_REQUEST" and not _resolved_adoption_run(snapshot, row, self.settings.storage_root) for row in runs):
                continue
            if not pending:
                if not await asyncio.to_thread(self._first_composition_release_allowed, task["id"]):
                    continue
                saved = {"id": new_id("continue"), "status": "PENDING", "stage": None,
                    "person_asset_id": first["person_asset_id"], "rgb_sha256": first["rgb_sha256"], "alpha_sha256": first["alpha_sha256"],
                    "first_human_review": first["human_review"], "first_fingerprint": first.get("fingerprint"),
                    "first_composition_asset_id": first["composition_asset_id"], "repair_run_ids": [], "created_at": now()}
                def recovered_approval(state):
                    find(state, "tasks", task["id"])["context"]["production"]["deferred_continue"] = saved
                    audit(state, "production.approval_continue_recovered", saved["id"], "重启核实首条成片放行凭据及原始媒体 hash，恢复此前未交接的生产续跑", task["id"])
                self.repository.mutate(recovered_approval)
            blocked = False
            for run in runs:
                if run["id"] not in self.recovered_run_ids or not run.get("pid"):
                    continue
                try:
                    probe_process(run["pid"])
                except ProcessLookupError:
                    continue
                except PermissionError:
                    reason = "WORKER_STATUS_UNKNOWN"
                else:
                    reason = "WORKER_STILL_RUNNING"
                self._wait(task["id"], reason, run["stage"], f"原进程 PID {run['pid']} 未确认结束；保留审核批准与待续跑，不并行启动")
                blocked = True
                break
            if not blocked:
                recovered_batch_id = origin["id"] if origin["id"] in self.recovered_batches else None
                await self.consume_deferred_continue(task["id"], recovered_batch_id=recovered_batch_id)
        await self._resume_pending_external_recoveries()
        await self._resume_completed_system_backgrounds()
        self._ensure_external_recovery_watcher()

    def _ensure_external_recovery_watcher(self):
        """Keep deferred recovery observation single-shot and non-blocking."""
        watcher = getattr(self, "external_recovery_watcher", None)
        if watcher is None or watcher.done():
            self.external_recovery_watcher = asyncio.create_task(self._watch_pending_external_recoveries())

    async def shutdown(self):
        self.closing = True
        wake = getattr(self, 'person_serial_resume_task', None)
        if wake and not wake.done():
            wake.cancel()
            await asyncio.gather(wake, return_exceptions=True)
        watcher = getattr(self, "external_recovery_watcher", None)
        self.external_recovery_watcher = None
        if watcher:
            watcher.cancel()
            try:
                await asyncio.wait_for(watcher, timeout=2)
            except (asyncio.CancelledError, TimeoutError):
                pass
        for cancel in self.cancels.values():
            cancel.set()
        if self.jobs:
            try:
                await asyncio.wait_for(asyncio.gather(*list(self.jobs.values()), return_exceptions=True), timeout=8)
            except TimeoutError:
                pass

    async def retire_cancelled_background_ticket(self, task_id, run_id):
        """Record an audited background-skip receipt for a terminal failed ticket
        whose serial queue was cancelled, unblocking subsequent serial queues
        without re-sending prompts or mutating completed compositions.
        """
        self._history_guard(task_ids=[task_id])
        async with self.start_lock:
            def commit(state):
                task = find(state, "tasks", task_id)
                run = find(state, "runs", run_id)
                if run.get("task_id") != task_id or run.get("stage") != "background" or run.get("provider") != "BackgroundRPAAdapter":
                    raise HTTPException(409, "CANCELLED_TICKET_RUN_INVALID")
                if run.get("status") not in {"failed", "waiting_review", "cancelled"}:
                    raise HTTPException(409, "CANCELLED_TICKET_NOT_TERMINAL")
                if (any(b.get("status") in {"QUEUED", "RUNNING", "PAUSED"} and task_id in b.get("task_ids", []) for b in state.get("batches", []))
                        or any(r.get("task_id") == task_id and r.get("status") in {"queued", "running", "verifying", "submitted", "submitting"} for r in state.get("runs", []))):
                    raise HTTPException(409, "CANCELLED_TICKET_TASK_ACTIVE")
                active_group = self._serial_active(state)
                if active_group and any(item.get("task_id") == task_id for item in active_group.get("items", [])[active_group.get("cursor", 0):]):
                    raise HTTPException(409, "TASK_STILL_IN_ACTIVE_SERIAL_QUEUE")
                cancelled_groups = [
                    g for owner in state.get("tasks", [])
                    for g in owner.get("context", {}).get("person_serial_queues", [])
                    if g.get("status") == "CANCELLED" and any(item.get("task_id") == task_id for item in g.get("items", []))
                ]
                if not cancelled_groups:
                    raise HTTPException(409, "CANCELLED_SERIAL_QUEUE_REQUIRED")
                proof = bound_download_proof(self.settings, state, task, run, for_skip=True)
                if not proof or not proof.get("ticket"):
                    raise HTTPException(409, "CANCELLED_TICKET_PROOF_INVALID")
                prompt_id = proof["prompt_id"]
                ordinal = proof["ordinal"]
                prod = task.get("context", {}).setdefault("production", {})
                existing = recorded_background_skip(state, task, run)
                if existing:
                    return existing, (active_group["id"] if active_group else None), False
                group = cancelled_groups[-1]
                record = {
                    "schema": "factory.background-skip.v1",
                    "task_id": task_id,
                    "person_asset_id": prod.get("current_person_asset_id"),
                    "batch_id": prod.get("batch_id"),
                    "queue_id": group["id"],
                    "cursor": group.get("cursor"),
                    "ordinal": ordinal,
                    "prompt_id": prompt_id,
                    "stage": "background",
                    "run_id": run_id,
                    "error_code": run.get("error_code"),
                    "ticket": proof["ticket"],
                    "retired_cancelled_serial": True,
                }
                message = f"已核销已取消串行队列的 BG{ordinal:02d} 失败票据，保留原回执与历史成片，放行后续串行队列。"
                prod.setdefault("background_skips", {})[prompt_id] = {**record, "skipped_at": now()}
                audit(state, "production.background_ordinal_skipped", run_id, message, task_id)
                return record, (active_group["id"] if active_group else None), True

            record, active_queue_id, created = await asyncio.to_thread(self.repository.mutate, commit)
        if active_queue_id:
            self._schedule_person_serial_resume(active_queue_id)
        return {
            "accepted": True,
            "retired": True,
            "created": created,
            "task_id": task_id,
            "run_id": run_id,
            "ordinal": record["ordinal"],
            "execution_id": record["ticket"]["execution_id"],
            "active_serial_queue_id": active_queue_id,
        }
