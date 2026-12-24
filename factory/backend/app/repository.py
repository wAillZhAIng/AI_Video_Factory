import copy
import hashlib
import json
import os
import pickle
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Callable, Literal

from sqlalchemy import DateTime, String, create_engine, delete, event, func, inspect, literal_column, or_, select, text, type_coerce
from sqlalchemy.orm import Session

from app import models as m
from app.history_retirement import blocked_ids, ensure_unchanged, is_retired, batch_members
from app.schemas import (
    AccountView, AssetView, AuditView, CollectorView, CollectionIdentityView, ErrorView, FactoryState,
    LegacyBindingView, ProductView, ProjectView, PromptView, PublishingView, ReviewView, RunView, ProductionBatchView, QualityAssessmentView,
    SettingsView, StageView, TaskView, VideoMetadata, WorkflowView,
)

COLLECTIONS = {
    "projects": (m.Project, ProjectView), "tasks": (m.Task, TaskView),
    "stages": (m.TaskStage, StageView), "products": (m.Product, ProductView),
    "assets": (m.VideoAsset, AssetView), "collector": (m.CollectorRule, CollectorView),
    "accounts": (m.PublishingAccount, AccountView), "publishing": (m.PublishingTask, PublishingView),
    "prompts": (m.Prompt, PromptView), "reviews": (m.Review, ReviewView),
    "runs": (m.ProcessingRun, RunView), "errors": (m.ErrorLog, ErrorView),
    "audits": (m.AuditLog, AuditView),
    "legacy_bindings": (m.LegacyBinding, LegacyBindingView),
    "batches": (m.ProductionBatch, ProductionBatchView),
    "quality_assessments": (m.QualityAssessment, QualityAssessmentView),
    "collection_identities": (m.CollectionIdentity, CollectionIdentityView),
}


def context_id(prefix: str, value: str) -> str:
    return prefix + "-" + hashlib.sha256(value.encode()).hexdigest()[:20]


def iso(value):
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
    return value


def record(row) -> dict:
    return {column.name: iso(getattr(row, column.name)) for column in row.__table__.columns}


class StateRepository:
    def __init__(self, database_url: str, seed_path: Path, *, app_mode: Literal["mock", "integration"] = "mock"):
        self.seed_path = seed_path
        self.app_mode = app_mode
        seed = self.seed()
        self.mock_product_ids = {row["id"] for row in seed["products"]}
        self.mock_account_ids = {row["id"] for row in seed["accounts"]}
        self.lock = RLock()
        self._cache_lock = RLock()
        self._ui_build_lock = RLock()
        self._write_seq = 0
        self._raw_state_cache: tuple[tuple, tuple[dict, dict[str, bytes], dict, dict]] | None = None
        self._ui_state_cache: tuple[tuple, dict[str, bytes]] | None = None
        self._sqlite_file: Path | None = None
        self.engine = create_engine(database_url, connect_args={"check_same_thread": False, "timeout": 30} if database_url.startswith("sqlite:") else {})
        if self.engine.dialect.name == "sqlite" and self.engine.url.database and self.engine.url.database != ":memory:":
            self._sqlite_file = Path(self.engine.url.database)

        @event.listens_for(self.engine, "connect")
        def enable_foreign_keys(connection, _):
            if self.engine.dialect.name == "sqlite":
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA busy_timeout=30000")
                if ":memory:" not in database_url:
                    connection.execute("PRAGMA journal_mode=WAL")
                    connection.execute("PRAGMA synchronous=NORMAL")

        @event.listens_for(self.engine, "commit")
        def invalidate_state_cache(_):
            with self._cache_lock:
                self._write_seq += 1
                self._raw_state_cache = None
                self._ui_state_cache = None

        inspector = inspect(self.engine)
        existing_tables = set(inspector.get_table_names()) - {"alembic_version"}
        if not existing_tables:
            m.Base.metadata.create_all(self.engine)
        else:
            missing = []
            for table in m.Base.metadata.tables.values():
                columns = {item["name"] for item in inspector.get_columns(table.name)} if table.name in existing_tables else set()
                missing.extend(table.name + "." + column.name for column in table.columns if column.name not in columns)
            if missing:
                self.engine.dispose()
                raise RuntimeError("Factory 数据库需显式迁移：运行 backend/.venv/bin/alembic upgrade head；缺少 " + ", ".join(missing[:6]))
        with self.lock, Session(self.engine) as session:
            if session.scalar(select(m.Project.id).limit(1)) is None:
                initial = seed if app_mode == "mock" else {
                    **{key: [] for key in COLLECTIONS},
                    "projects": [{"id": "proj-local", "name": "默认项目"}],
                    "settings": seed["settings"],
                }
                self._write(initial, session)
                session.commit()

    def seed(self) -> dict:
        return FactoryState.model_validate(json.loads(self.seed_path.read_text(encoding="utf-8"))).model_dump(mode="json")

    def _upsert(self, session: Session, model, values: dict):
        # mutate has already compared the complete protected before/after rows.
        # Do not rewrite them (including derived tables) during unrelated writes.
        protected = session.info.get("history_retired_tasks", set())
        if (values.get("task_id") in protected or values.get("canonical_task_id") in protected
                or values.get("last_task_id") in protected
                or model is m.Task and values["id"] in protected
                or model is m.ProductionBatch and values["id"] in session.info.get("history_retired_batches", set())):
            return session.get(model, values["id"])
        if model is m.VideoAsset:
            identity = session.get(m.AssetIdentity, values["id"])
            if identity is None:
                identity = m.AssetIdentity(id=values["id"], task_id=values["task_id"], deletion_snapshot={})
                session.add(identity)
                session.flush()
            elif identity.deleted_at is not None:
                raise ValueError("ASSET_ID_PREVIOUSLY_DELETED")
        row = session.get(model, values["id"])
        if model is m.SourceVideo and (values["id"] in session.info.get("history_retired_sources", set())
                or row is not None and row.task_id in protected):
            raise ValueError("HISTORY_RETIRED: immutable source video")
        if row is None:
            row = model()
            session.add(row)
        elif model is m.CollectionIdentity and row.canonical_task_id != values["canonical_task_id"]:
            raise ValueError("COLLECTION_CANONICAL_OWNER_IMMUTABLE")
        for key, value in values.items():
            if key not in model.__table__.columns:
                continue
            if isinstance(model.__table__.columns[key].type, DateTime) and isinstance(value, str):
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            setattr(row, key, value)
        return row

    def _read(self, session: Session) -> dict:
        state = {}
        for key, (model, schema) in COLLECTIONS.items():
            rows = []
            order = (model.created_at, model.id) if hasattr(model, "created_at") else (model.id,)
            for row in session.scalars(select(model).order_by(*order)):
                values = {field: iso(getattr(row, field)) for field in schema.model_fields if hasattr(model, field)}
                if key == "accounts":
                    values["product_ids"] = list(session.scalars(select(m.AccountProduct.product_id).where(m.AccountProduct.account_id == row.id)))
                if key in ("publishing", "collector"):
                    values["product_id"] = values.get("product_id") or ""
                if key == "publishing":
                    values["account_id"] = values.get("account_id") or ""
                rows.append(schema.model_validate(values).model_dump(mode="json"))
            state[key] = rows
        row = session.get(m.FactorySettings, "settings")
        state["settings"] = SettingsView.model_validate({field: getattr(row, field) for field in SettingsView.model_fields}).model_dump(mode="json")
        return state

    @staticmethod
    def _sort_collection_rows(key: str, rows: list[dict]) -> list[dict]:
        model = COLLECTIONS[key][0]
        if hasattr(model, "created_at"):
            return sorted(rows, key=lambda r: ((r.get("created_at") or "").replace("Z", "+00:00"), r.get("id") or ""))
        return sorted(rows, key=lambda r: r.get("id") or "")

    @classmethod
    def _normalize_state_order(cls, state: dict) -> dict:
        ordered = {key: cls._sort_collection_rows(key, state[key]) for key in COLLECTIONS}
        ordered["settings"] = state["settings"]
        return ordered

    @staticmethod
    def _pack_collection(key: str, value, task_fm: dict[str, list], qa_fm: dict[str, list]) -> bytes:
        detached: list[tuple[dict, list]] = []
        try:
            if key == "tasks":
                task_fm.clear()
                for task in value:
                    metrics = (
                        task.get("context", {})
                        .get("production", {})
                        .get("results", {})
                        .get("quality", {})
                        .get("metrics")
                    )
                    if isinstance(metrics, dict) and "frame_metrics" in metrics:
                        fm = metrics.pop("frame_metrics")
                        task_fm[task["id"]] = fm
                        detached.append((metrics, fm))
            elif key == "quality_assessments":
                qa_fm.clear()
                for qa in value:
                    metrics = qa.get("metrics")
                    if isinstance(metrics, dict) and "frame_metrics" in metrics:
                        fm = metrics.pop("frame_metrics")
                        qa_fm[qa["id"]] = fm
                        detached.append((metrics, fm))
            return pickle.dumps(value, protocol=pickle.HIGHEST_PROTOCOL)
        finally:
            for metrics, fm in detached:
                metrics["frame_metrics"] = fm

    @classmethod
    def _pack_state(cls, state: dict, *, prev_packed: tuple[dict, dict[str, bytes], dict, dict] | None = None,
                    dirty_keys: set[str] | None = None) -> tuple[dict, dict[str, bytes], dict, dict]:
        """Serialize each collection independently, reusing unchanged blobs from ``prev_packed``."""
        if prev_packed is not None and dirty_keys is not None:
            blobs = dict(prev_packed[1])
            task_fm = dict(prev_packed[2])
            qa_fm = dict(prev_packed[3])
            keys_to_pack = dirty_keys
        else:
            blobs = {}
            task_fm = {}
            qa_fm = {}
            keys_to_pack = set(state.keys())
        for key in keys_to_pack:
            blobs[key] = cls._pack_collection(key, state[key], task_fm, qa_fm)
        return (state, blobs, task_fm, qa_fm)

    @staticmethod
    def _unpack_state(packed: tuple[dict, dict[str, bytes], dict, dict]) -> dict:
        _, blobs, task_fm, qa_fm = packed
        cloned = {key: pickle.loads(raw) for key, raw in blobs.items()}
        if task_fm:
            for task in cloned.get("tasks", ()):
                fm = task_fm.get(task["id"])
                if fm is not None:
                    task["context"]["production"]["results"]["quality"]["metrics"]["frame_metrics"] = fm
        if qa_fm:
            for qa in cloned.get("quality_assessments", ()):
                fm = qa_fm.get(qa["id"])
                if fm is not None:
                    qa["metrics"]["frame_metrics"] = fm
        return cloned

    @staticmethod
    def _pack_ui_state(state: dict, *, prev_blobs: dict[str, bytes] | None = None,
                       dirty_keys: set[str] | None = None) -> dict[str, bytes]:
        if prev_blobs is not None and dirty_keys is not None:
            blobs = dict(prev_blobs)
            keys_to_pack = dirty_keys
        else:
            blobs = {}
            keys_to_pack = set(state.keys())
        for key in keys_to_pack:
            blobs[key] = pickle.dumps(state[key], protocol=pickle.HIGHEST_PROTOCOL)
        return blobs

    @staticmethod
    def _unpack_ui_state(blobs: dict[str, bytes]) -> dict:
        return {key: pickle.loads(raw) for key, raw in blobs.items()}

    @staticmethod
    def _validate_state_incremental(state: dict, before: dict) -> tuple[dict, set[str]]:
        """Validate only rows that changed relative to already-validated ``before``."""
        expected_keys = set(COLLECTIONS.keys()) | {"settings"}
        if not isinstance(state, dict) or set(state.keys()) != expected_keys:
            return FactoryState.model_validate(state).model_dump(mode="json"), expected_keys
        checked: dict = {}
        dirty_keys: set[str] = set()
        for key, (_, schema) in COLLECTIONS.items():
            rows = state[key]
            if not isinstance(rows, list):
                return FactoryState.model_validate(state).model_dump(mode="json"), expected_keys
            prev_rows = before.get(key, ())
            prev_map = {row["id"]: row for row in prev_rows}
            validated = []
            collection_dirty = len(rows) != len(prev_rows)
            for idx, row in enumerate(rows):
                if isinstance(row, dict):
                    rid = row.get("id")
                    prev_row = prev_map.get(rid)
                    if prev_row is not None and row == prev_row:
                        validated.append(prev_row)
                        if not collection_dirty and prev_rows[idx]["id"] != rid:
                            collection_dirty = True
                        continue
                collection_dirty = True
                validated.append(schema.model_validate(row).model_dump(mode="json"))
            checked[key] = validated
            if collection_dirty:
                dirty_keys.add(key)
        if isinstance(state["settings"], dict) and state["settings"] == before.get("settings"):
            checked["settings"] = before["settings"]
        else:
            checked["settings"] = SettingsView.model_validate(state["settings"]).model_dump(mode="json")
            dirty_keys.add("settings")
        return checked, dirty_keys

    def _sqlite_file_signature(self) -> tuple[int, int, int, int] | None:
        if self._sqlite_file is None:
            return None
        try:
            db_st = os.stat(self._sqlite_file)
            db_sig = (db_st.st_mtime_ns, db_st.st_size)
        except OSError:
            db_sig = (0, 0)
        try:
            wal_st = os.stat(str(self._sqlite_file) + "-wal")
            wal_sig = (wal_st.st_mtime_ns, wal_st.st_size)
        except OSError:
            wal_sig = (0, 0)
        return (*db_sig, *wal_sig)

    def _cache_token(self, session: Session) -> tuple | None:
        if self.engine.dialect.name != "sqlite":
            return None
        file_sig = self._sqlite_file_signature()
        if file_sig is not None:
            with self._cache_lock:
                return (file_sig, self._write_seq)
        row = session.connection().exec_driver_sql("PRAGMA data_version").fetchone()
        data_version = int(row[0]) if row else 0
        with self._cache_lock:
            return (data_version, self._write_seq)

    def state(self, *, scope: Literal["raw", "production", "history", "technical"] = "raw") -> dict:
        with Session(self.engine) as session:
            token = self._cache_token(session)
            if token is not None:
                with self._cache_lock:
                    packed = self._raw_state_cache[1] if (self._raw_state_cache is not None and self._raw_state_cache[0] == token) else None
                if packed is not None:
                    cached = self._unpack_state(packed)
                    return self._production_state(cached) if scope == "production" and self.app_mode == "integration" else cached
        with self.lock, Session(self.engine) as session:
            token = self._cache_token(session)
            if token is not None:
                with self._cache_lock:
                    packed = self._raw_state_cache[1] if (self._raw_state_cache is not None and self._raw_state_cache[0] == token) else None
                if packed is not None:
                    cached = self._unpack_state(packed)
                    return self._production_state(cached) if scope == "production" and self.app_mode == "integration" else cached
            state = self._read(session)
            if token is not None:
                packed = self._pack_state(state)
                with self._cache_lock:
                    if self._write_seq == token[1]:
                        self._raw_state_cache = (token, packed)
                state = self._unpack_state(packed)
        return self._production_state(state) if scope == "production" and self.app_mode == "integration" else state

    def read_production_ui_state(self) -> dict:
        """Read the same production entities without unused per-frame history.

        SQLite projects the four UI-unused evidence paths before its JSON reaches
        Python, Pydantic or HTTP serialization. Controller/raw/history reads keep
        all evidence. An independent read transaction returns one committed
        snapshot instead of waiting behind the whole-state mutation lock.
        """
        if self.app_mode != "integration" or self.engine.dialect.name != "sqlite":
            return self.state(scope="production")
        with Session(self.engine) as session:
            token = self._cache_token(session)
            if token is not None:
                with self._cache_lock:
                    blobs = self._ui_state_cache[1] if (self._ui_state_cache is not None and self._ui_state_cache[0] == token) else None
                if blobs is not None:
                    return self._unpack_ui_state(blobs)
        # Single-flight UI state build: concurrent frontend requests share one
        # SQLite scan instead of stampeding the GIL, while staying independent
        # of ``self.lock`` so writers never block UI reads.
        with self._ui_build_lock:
            with Session(self.engine) as session:
                token = self._cache_token(session)
                if token is not None:
                    with self._cache_lock:
                        blobs = self._ui_state_cache[1] if (self._ui_state_cache is not None and self._ui_state_cache[0] == token) else None
                    if blobs is not None:
                        return self._unpack_ui_state(blobs)
            # The production UI no longer projects or truncates retired Factory
            # cutout telemetry.  The only current foreground receipt belongs to
            # the embedded Jianying queue and is represented by normal person
            # asset/run records.  Keep this SQL projection strictly for the
            # potentially large quality-frame metrics that remain relevant.
            task_context = type_coerce(
                func.json_remove(m.Task.context, "$.production.results.quality.metrics.frame_metrics"),
                m.Task.context.type,
            ).label("context")
            projected = {
                ("tasks", "context"): task_context,
                ("quality_assessments", "metrics"): type_coerce(func.json_remove(
                    m.QualityAssessment.metrics, "$.frame_metrics"), m.QualityAssessment.metrics.type).label("metrics"),
            }
            state = {}
            with Session(self.engine) as session:
                # Explicit BEGIN gives all collections the same SQLite read snapshot,
                # including on Python versions using legacy sqlite transaction mode.
                session.connection().exec_driver_sql("BEGIN")
                token = self._cache_token(session)
                for key, (model, schema) in COLLECTIONS.items():
                    # Schema validators reconstruct the model's legacy/error aliases;
                    # Python @property descriptors are not selectable SQL columns.
                    fields = [name for name in schema.model_fields if name in model.__table__.columns]
                    columns = [projected.get((key, name), getattr(model, name)) for name in fields]
                    order = (model.created_at, model.id) if hasattr(model, "created_at") else (model.id,)
                    rows = []
                    for row in session.execute(select(*columns).order_by(*order)).mappings():
                        values = {name: iso(value) for name, value in row.items()}
                        if key == "accounts":
                            values["product_ids"] = list(session.scalars(select(m.AccountProduct.product_id).where(
                                m.AccountProduct.account_id == row["id"])))
                        if key in ("publishing", "collector"):
                            values["product_id"] = values.get("product_id") or ""
                        if key == "publishing":
                            values["account_id"] = values.get("account_id") or ""
                        rows.append(schema.model_validate(values).model_dump(mode="json"))
                    state[key] = rows
                row = session.get(m.FactorySettings, "settings")
                state["settings"] = SettingsView.model_validate({field: getattr(row, field)
                    for field in SettingsView.model_fields}).model_dump(mode="json")
            result = self._production_state(state)
            if token is not None:
                blobs = self._pack_ui_state(result)
                with self._cache_lock:
                    if self._write_seq == token[1]:
                        self._ui_state_cache = (token, blobs)
            return result

    @staticmethod
    def _read_rows(session, key, statement):
        model, schema = COLLECTIONS[key]
        return [schema.model_validate({field: iso(getattr(row, field)) for field in schema.model_fields
                if hasattr(model, field)}).model_dump(mode="json") for row in session.scalars(statement)]

    def read_settings(self) -> dict:
        with Session(self.engine) as session:
            row = session.get(m.FactorySettings, "settings")
            return SettingsView.model_validate({field: getattr(row, field)
                for field in SettingsView.model_fields}).model_dump(mode="json")

    def _history_ids(self, session):
        """Small SQL projections; never decode whole task evidence for a fence."""
        if self.engine.dialect.name == "sqlite":
            task_rows = session.execute(select(m.Task.id,
                func.json_type(m.Task.context, "$.history_retirement"),
                m.Task.context["production"]["batch_id"].as_string())).all()
            batch_rows = session.execute(select(m.ProductionBatch.id, m.ProductionBatch.task_ids,
                m.ProductionBatch.items, m.ProductionBatch.active_task_id,
                func.json_type(m.ProductionBatch.summary, "$.history_retirement"))).all()
            state = {"tasks": [{"id": tid, "context": {"production": {"batch_id": bid},
                **({"history_retirement": None} if present is not None else {})}} for tid, present, bid in task_rows],
                "batches": [{"id": bid, "task_ids": members, "items": items, "active_task_id": active,
                    "summary": {"history_retirement": None} if present is not None else {}}
                    for bid, members, items, active, present in batch_rows]}
        else:
            state = {"tasks": self._read_rows(session, "tasks", select(m.Task)),
                "batches": self._read_rows(session, "batches", select(m.ProductionBatch))}
        return blocked_ids(state)

    def execution_disabled(self, task_id=None, *, batch_id=None):
        with Session(self.engine) as session:
            tasks, batches = self._history_ids(session)
            return task_id in tasks or batch_id in batches

    def _require_history_execution(self, session, task_id=None, *, batch_id=None):
        tasks, batches = self._history_ids(session)
        if task_id in tasks or batch_id in batches:
            raise ValueError("HISTORY_RETIRED")

    def references_retired(self, identifiers):
        """Resolve API entity references without exposing or decoding evidence."""
        identifiers = {value for value in identifiers if isinstance(value, str)}
        if not identifiers:
            return False
        with Session(self.engine) as session:
            tasks, batches = self._history_ids(session)
            if identifiers & (tasks | batches):
                return True
            if not tasks:
                return False
            for table in m.Base.metadata.tables.values():
                if "id" not in table.c:
                    continue
                refs = [table.c[name].in_(tasks) for name in ("task_id", "canonical_task_id", "last_task_id") if name in table.c]
                if refs and session.scalar(select(table.c.id).where(table.c.id.in_(identifiers), or_(*refs)).limit(1)) is not None:
                    return True
        return False

    def read_batch_status(self, batch_id: str) -> str | None:
        with Session(self.engine) as session:
            return session.scalar(select(m.ProductionBatch.status).where(m.ProductionBatch.id == batch_id))

    def read_task(self, task_id: str) -> dict | None:
        with Session(self.engine) as session:
            rows = self._read_rows(session, "tasks", select(m.Task).where(m.Task.id == task_id))
            return rows[0] if rows else None

    def read_person_version_context(self, asset_id: str) -> dict | None:
        """Read an identity-bound local decision snapshot, never per-frame evidence.

        JSON paths are projected in SQLite before decoding. In particular this
        must not use read_task_context/state: one task can contain tens of MB of
        duplicated AI steps, run resource_info and quality reports. Read from
        one committed SQLite snapshot without the process-wide mutation lock.
        """
        if self.engine.dialect.name != "sqlite":
            raise ValueError("PERSON_VERSION_CONTEXT_REQUIRES_SQLITE")
        with Session(self.engine) as session:
            session.connection().exec_driver_sql("BEGIN")
            asset_columns = [column for column in m.VideoAsset.__table__.columns if column.name != "probe_metadata"]
            def assets(statement):
                return [AssetView.model_validate({**{key: iso(value) for key, value in row.items()},
                    "probe_metadata": {}}).model_dump(mode="json") for row in session.execute(statement).mappings()]
            selected = assets(select(*asset_columns).where(m.VideoAsset.id == asset_id, m.VideoAsset.type == "person"))
            if not selected:
                return None
            person = selected[0]
            task_id = person["task_id"]
            production = m.Task.context["production"]
            fields = ("current_person_asset_id", "requested_action")
            columns = [m.Task.id, m.Task.status, m.Task.execution_mode, m.Task.current_stage]
            columns += [production[key].label(key) for key in fields]
            columns += [production["manual_person_reviews"][asset_id].label("selected_review"),
                production["manual_person_review"].label("legacy_review")]
            columns += [production["waiting"][key].label("waiting_" + key) for key in ("reason", "status", "error_code")]
            owner = session.execute(select(*columns).where(m.Task.id == task_id)).mappings().first()
            if owner is None or owner["execution_mode"] != "integration":
                return None
            projected = {key: owner[key] for key in fields}
            projected["waiting"] = {key: owner["waiting_" + key] for key in ("reason", "status", "error_code")
                if owner["waiting_" + key] is not None}
            if owner["selected_review"] is not None:
                projected["manual_person_reviews"] = {asset_id: owner["selected_review"]}
            legacy = owner["legacy_review"]
            if isinstance(legacy, dict) and legacy.get("person_asset_id") == asset_id:
                projected["manual_person_review"] = legacy
            checks = session.execute(text("""SELECT DISTINCT json_extract(checks.value, '$.status')
                FROM tasks, json_each(tasks.context, '$.production.ai_composition_checks') AS checks
                WHERE tasks.id = :task_id AND json_extract(checks.value, '$.status') IN ('STARTED', 'UNKNOWN')"""),
                {"task_id": task_id}).scalars()
            projected["ai_composition_checks"] = [{"status": status} for status in checks]
            task = {key: owner[key] for key in ("id", "status", "execution_mode", "current_stage")}
            task["context"] = {"production": projected}
            source_hash = person["legacy_reference"].get("source_sha256")
            sources = assets(select(*asset_columns).where(m.VideoAsset.task_id == task_id,
                m.VideoAsset.type == "source", m.VideoAsset.registry_status == "registered",
                m.VideoAsset.sha256 == source_hash).order_by(m.VideoAsset.created_at, m.VideoAsset.id)) if source_hash else []
            reviews = self._read_rows(session, "reviews", select(m.Review).where(
                m.Review.task_id == task_id, m.Review.asset_id == asset_id).order_by(m.Review.id))
            run_columns = (m.ProcessingRun.id, m.ProcessingRun.task_id, m.ProcessingRun.status, m.ProcessingRun.error_code)
            runs = [dict(row) for row in session.execute(select(*run_columns).where(
                m.ProcessingRun.task_id == task_id).order_by(m.ProcessingRun.created_at, m.ProcessingRun.id)).mappings()]
            # Match all relevant active batches, not just the latest global one.
            relevant = text("""SELECT id, status, active_task_id FROM production_batches AS batches
                WHERE status IN ('QUEUED', 'RUNNING', 'PAUSED') AND
                (active_task_id = :task_id OR EXISTS (SELECT 1 FROM json_each(batches.task_ids) WHERE value = :task_id)
                 OR EXISTS (SELECT 1 FROM json_each(batches.items) WHERE json_extract(value, '$.task_id') = :task_id))
                ORDER BY created_at DESC, id DESC LIMIT 1""")
            batch = session.execute(relevant, {"task_id": task_id}).mappings().first()
            queue = {"status": "IDLE", "task_ids": [], "items": [], "active_task_id": None}
            blocked = ""
            if batch:
                queue.update(id=batch["id"], status=batch["status"], active_task_id=batch["active_task_id"],
                    task_ids=[task_id], items=[{"task_id": task_id, "status": batch["status"]}])
                blocked = "PERSON_REVIEW_TASK_BUSY：所属任务仍在运行或暂停的生产队列中"
            serial = session.execute(text("""SELECT 1 FROM tasks,
                json_each(tasks.context, '$.person_serial_queues') AS groups,
                json_each(groups.value, '$.items') AS items
                WHERE json_extract(groups.value, '$.status') = 'ACTIVE'
                AND CAST(items.key AS INTEGER) >= COALESCE(json_extract(groups.value, '$.cursor'), 0)
                AND json_extract(items.value, '$.task_id') = :task_id LIMIT 1"""), {"task_id": task_id}).first()
            if serial:
                blocked = "PERSON_REVIEW_TASK_BUSY：所属任务仍在人物串行队列中"
            cloud_unknown = session.execute(text("""SELECT 1 FROM tasks,
                json_each(tasks.context, '$.post_pixel_hand_reviews') AS reviews
                WHERE tasks.id = :task_id AND json_extract(reviews.value, '$.status') = 'OUTCOME_UNKNOWN'
                LIMIT 1"""), {"task_id": task_id}).first()
            if cloud_unknown:
                blocked = "UNKNOWN_EXTERNAL_RESULT：云端结果待核对，不能提交人物审核"
            if not blocked and (task["status"].upper() in {"QUEUED", "RUNNING", "COLLECTING", "VERIFYING"}
                    or any(run["status"].lower() in {"queued", "running", "verifying"} for run in runs)):
                blocked = "PERSON_REVIEW_TASK_BUSY：所属任务仍有执行中的运行，请等待结束"
            result = {"task": task, "assets": selected + sources, "reviews": reviews, "runs": runs, "queue": queue}
            if blocked:
                result["blocked_reason"] = blocked
            return result

    def read_asset(self, asset_id: str) -> dict | None:
        with Session(self.engine) as session:
            rows = self._read_rows(session, "assets", select(m.VideoAsset).where(m.VideoAsset.id == asset_id))
            return rows[0] if rows else None

    def read_active_task_run(self, task_id: str) -> dict | None:
        """Polling needs activity, not JSON evidence for every historical run.

        Independent single-statement read sessions see committed SQLite data;
        they need not wait for the repository's whole-state mutation lock.
        """
        fields = (m.ProcessingRun.id, m.ProcessingRun.task_id, m.ProcessingRun.stage,
                  m.ProcessingRun.status, m.ProcessingRun.created_at, m.ProcessingRun.finished_at)
        statement = select(*fields).where(m.ProcessingRun.task_id == task_id,
            m.ProcessingRun.status.in_(("queued", "running"))).order_by(
                func.coalesce(m.ProcessingRun.finished_at, m.ProcessingRun.created_at).desc(),
                m.ProcessingRun.id.desc()).limit(1)
        with Session(self.engine) as session:
            row = session.execute(statement).mappings().first()
            return {key: iso(value) for key, value in row.items()} if row else None

    def read_quality(self, *, task_id: str | None = None, scope="production") -> list[dict]:
        statement = select(m.QualityAssessment)
        if task_id is not None:
            statement = statement.where(m.QualityAssessment.task_id == task_id)
        if scope == "production" and self.app_mode == "integration":
            statement = statement.join(m.Task, m.Task.id == m.QualityAssessment.task_id).join(
                m.VideoAsset, m.VideoAsset.id == m.QualityAssessment.asset_id).where(
                    m.Task.execution_mode == "integration", m.VideoAsset.registry_status != "mock")
        statement = statement.order_by(m.QualityAssessment.created_at, m.QualityAssessment.id)
        with Session(self.engine) as session:
            if scope == "production" and self.app_mode == "integration":
                retired, _ = self._history_ids(session)
                statement = statement.where(m.QualityAssessment.task_id.not_in(retired))
            return self._read_rows(session, "quality_assessments", statement)

    def read_task_context(self, task_id: str, *, scope="production") -> dict:
        """Same task-detail view without decoding other tasks' evidence.

        Keep the existing lock across this multi-table view for coherence with
        mutations.  Retired cutout records are ordinary immutable history;
        they receive no special cross-task projection here.
        """
        state = {key: [] for key in COLLECTIONS}
        production = scope == "production" and self.app_mode == "integration"
        with self.lock, Session(self.engine) as session:
            state["tasks"] = self._read_rows(session, "tasks", select(m.Task).where(m.Task.id == task_id))
            if not state["tasks"]:
                return state
            assets = select(m.VideoAsset).where(m.VideoAsset.task_id == task_id)
            state["assets"] = self._read_rows(session, "assets", assets.order_by(m.VideoAsset.created_at, m.VideoAsset.id))
            for key in ("stages", "prompts", "runs", "errors", "audits", "reviews", "quality_assessments"):
                model = COLLECTIONS[key][0]
                condition = model.task_id == task_id
                order = (model.created_at, model.id) if hasattr(model, "created_at") else (model.id,)
                state[key] = self._read_rows(session, key, select(model).where(condition).order_by(*order))
            batches = select(m.ProductionBatch).where(
                m.ProductionBatch.task_ids.cast(String).contains(json.dumps(task_id))).order_by(
                    m.ProductionBatch.created_at, m.ProductionBatch.id)
            state["batches"] = [row for row in self._read_rows(session, "batches", batches) if task_id in row["task_ids"]]
            # Production batch visibility also depends on every member task's
            # mode. Query only these IDs; their large contexts are unnecessary.
            if production:
                retired_tasks, retired_batches = self._history_ids(session)
                ids = {value for row in state["batches"] for value in batch_members(row)}
                integration_ids = set(session.scalars(select(m.Task.id).where(
                    m.Task.id.in_(ids), m.Task.execution_mode == "integration", m.Task.id.not_in(retired_tasks)))) if ids else set()
                state["batches"] = [row for row in state["batches"] if row["id"] not in retired_batches and row["task_ids"] and batch_members(row) <= integration_ids]
                if task_id in retired_tasks:
                    return {key: [] for key in COLLECTIONS}
        if production:
            # _production_state normally sees all tasks. The batch modes were
            # checked above; preserve these exact eligible multi-task batches.
            batches = state["batches"]
            state = self._production_state(state)
            state["batches"] = batches if state["tasks"] else []
        return state

    def next_asset_version(self, task_id: str, kind: str) -> int:
        with self.lock, Session(self.engine) as session:
            versions = [reference.get("version", 0) for reference in session.scalars(
                select(m.VideoAsset.legacy_reference).where(m.VideoAsset.task_id == task_id, m.VideoAsset.type == kind))]
            for snapshot in session.scalars(select(m.AssetIdentity.deletion_snapshot).where(
                    m.AssetIdentity.task_id == task_id, m.AssetIdentity.deleted_at.is_not(None))):
                asset = snapshot.get("asset", {})
                if asset.get("type") == kind:
                    versions.append(asset.get("legacy_reference", {}).get("version", 0))
            return 1 + max(versions, default=0)

    def read_run(self, run_id: str) -> dict | None:
        with Session(self.engine) as session:
            rows = self._read_rows(session, "runs", select(m.ProcessingRun).where(m.ProcessingRun.id == run_id))
            return rows[0] if rows else None

    def read_reviews(self, task_id: str) -> list[dict]:
        with self.lock, Session(self.engine) as session:
            return self._read_rows(session, "reviews", select(m.Review).where(m.Review.task_id == task_id).order_by(m.Review.id))

    def read_assets(self, *, task_id: str | None = None, scope="raw", asset_types: tuple[str, ...] = ()) -> list[dict]:
        statement = select(m.VideoAsset).order_by(m.VideoAsset.created_at, m.VideoAsset.id)
        if task_id is not None:
            statement = statement.where(m.VideoAsset.task_id == task_id)
        if asset_types:
            statement = statement.where(m.VideoAsset.type.in_(asset_types))
        if scope == "production" and self.app_mode == "integration":
            statement = statement.join(m.Task, m.Task.id == m.VideoAsset.task_id).where(
                m.Task.execution_mode == "integration", m.VideoAsset.registry_status != "mock")
        # One SELECT already has a coherent committed snapshot. UI asset lists
        # must not queue behind a writer rebuilding unrelated historical state.
        with Session(self.engine) as session:
            if scope == "production" and self.app_mode == "integration":
                retired, _ = self._history_ids(session)
                statement = statement.where(m.VideoAsset.task_id.not_in(retired))
            return self._read_rows(session, "assets", statement)

    def read_asset_context(self, asset_id: str, *, scope="production") -> dict:
        state = {key: [] for key in COLLECTIONS}
        production = scope == "production" and self.app_mode == "integration"
        # UI detail reads use one committed database snapshot, independently of
        # unrelated mutations rebuilding large historical state in Python.
        # Explicit BEGIN is needed before the first SELECT with legacy SQLite.
        with Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN")
            asset = session.get(m.VideoAsset, asset_id)
            if asset is None:
                return state
            task_id = asset.task_id
            if production and task_id in self._history_ids(session)[0]:
                return state
            state["tasks"] = self._read_rows(session, "tasks", select(m.Task).where(m.Task.id == task_id))
            assets = select(m.VideoAsset).where(m.VideoAsset.task_id == task_id)
            state["assets"] = self._read_rows(session, "assets", assets.order_by(m.VideoAsset.created_at, m.VideoAsset.id))
            for key in ("runs", "reviews", "quality_assessments"):
                model = COLLECTIONS[key][0]
                condition = model.task_id == task_id
                order = (model.created_at, model.id) if hasattr(model, "created_at") else (model.id,)
                state[key] = self._read_rows(session, key, select(model).where(condition).order_by(*order))
        return self._production_state(state) if production else state

    def read_latest_batch(self, active_statuses) -> dict | None:
        statement = select(m.ProductionBatch).order_by(m.ProductionBatch.created_at.desc(), m.ProductionBatch.id.desc())
        with Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN")
            _, retired = self._history_ids(session)
            statement = statement.where(m.ProductionBatch.id.not_in(retired))
            rows = self._read_rows(session, "batches", statement.where(m.ProductionBatch.status.in_(active_statuses)).limit(1))
            if not rows:
                rows = self._read_rows(session, "batches", statement.limit(1))
            return rows[0] if rows else None

    def _production_state(self, state: dict) -> dict:
        retired_tasks, retired_batches = blocked_ids(state)
        state["tasks"] = [row for row in state["tasks"] if row["execution_mode"] == "integration" and row["id"] not in retired_tasks]
        task_ids = {row["id"] for row in state["tasks"]}
        state["assets"] = [row for row in state["assets"] if row["task_id"] in task_ids and row["registry_status"] != "mock"]
        asset_ids = {row["id"] for row in state["assets"]}
        for key in ("reviews", "quality_assessments"):
            state[key] = [row for row in state[key] if row["task_id"] in task_ids and row["asset_id"] in asset_ids]
        state["prompts"] = [row for row in state["prompts"] if row["task_id"] in task_ids and row["status"] != "MOCK"]
        state["runs"] = [row for row in state["runs"] if row["task_id"] in task_ids and row["provider"] != "mock"]
        for key in ("stages", "legacy_bindings", "errors"):
            state[key] = [row for row in state[key] if row["task_id"] in task_ids]
        product_ids = {row["product_id"] for row in state["tasks"]}
        state["products"] = [row for row in state["products"] if row["id"] in product_ids or row["id"] not in self.mock_product_ids and not row["image"].startswith("/mock/")]
        state["accounts"] = [row for row in state["accounts"] if row["id"] not in self.mock_account_ids]
        catalog_ids = {row["id"] for key in ("products", "accounts") for row in state[key]} | {"settings"}
        state["collector"] = [row for row in state["collector"] if row.get("last_task_id") in task_ids]
        state["audits"] = [row for row in state["audits"] if row["task_id"] in task_ids or row["task_id"] is None and row["entity_id"] in catalog_ids]
        state["batches"] = [row for row in state["batches"] if row["id"] not in retired_batches and row["task_ids"] and batch_members(row) <= task_ids]
        state["publishing"] = []
        return state

    def mutate(self, change: Callable[[dict], object], asset_links: dict | None = None):
        with self.lock, Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            else:
                session.execute(select(m.FactorySettings.id).where(m.FactorySettings.id == "settings").with_for_update())
            token = self._cache_token(session)
            packed = None
            if token is not None:
                with self._cache_lock:
                    if self._raw_state_cache is not None and self._raw_state_cache[0] == token:
                        packed = self._raw_state_cache[1]
            if packed is not None:
                before = packed[0]
                state = self._unpack_state(packed)
            else:
                before = self._read(session)
                packed = self._pack_state(before)
                state = self._unpack_state(packed)
            result = change(state)
            protected, batches = ensure_unchanged(before, state)
            checked, dirty_keys = self._validate_state_incremental(state, before)
            ensure_unchanged(before, checked)
            if asset_links and any(row["id"] in asset_links and row["task_id"] in protected for row in before["assets"]):
                raise ValueError("HISTORY_RETIRED: immutable asset links")
            session.info.update(history_retired_tasks=protected, history_retired_batches=batches)
            self._write(checked, session, asset_links, previous=before)
            session.commit()
            new_token = self._cache_token(session)
            if new_token is not None and not ("prompts" in dirty_keys and any(p.get("created_at") is None for p in checked["prompts"])):
                ordered = dict(checked)
                for key in dirty_keys:
                    if key in COLLECTIONS:
                        ordered[key] = self._sort_collection_rows(key, checked[key])
                new_packed = self._pack_state(ordered, prev_packed=packed, dirty_keys=dirty_keys)
                with self._cache_lock:
                    if self._write_seq == new_token[1]:
                        self._raw_state_cache = (new_token, new_packed)
            return result

    def update_processing_run_event(self, task_id: str, run_id: str, values: dict, *, log_message: str | None = None,
                                    task_progress: float | None = None, live_metrics: dict | None = None) -> None:
        allowed = {"last_heartbeat", "progress", "command", "cwd", "pid", "stdout_log_path", "stderr_log_path",
                   "termination_signal", "timed_out", "resource_info"}
        if values.keys() - allowed:
            raise ValueError("PROCESSING_RUN_EVENT_FIELD_INVALID")
        with self.lock, Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            pre_token = self._cache_token(session)
            prev_raw_packed = None
            prev_ui_bytes = None
            if pre_token is not None:
                with self._cache_lock:
                    if self._raw_state_cache is not None and self._raw_state_cache[0] == pre_token:
                        prev_raw_packed = self._raw_state_cache[1]
                    if self._ui_state_cache is not None and self._ui_state_cache[0] == pre_token:
                        prev_ui_bytes = self._ui_state_cache[1]
            self._require_history_execution(session, task_id)
            row = session.get(m.ProcessingRun, run_id)
            if row is None:
                raise ValueError("PROCESSING_RUN_NOT_FOUND")
            if row.task_id != task_id:
                raise ValueError("PROCESSING_RUN_TASK_MISMATCH")
            current = {**record(row), **values}
            if "resource_info" in values and isinstance(values["resource_info"], dict):
                current["resource_info"] = {**(row.resource_info or {}), **values["resource_info"]}
            if log_message is not None:
                current["logs"] = [*row.logs, log_message]
            checked = RunView.model_validate(current).model_dump(mode="json")
            fields = set(values) | ({"logs"} if log_message is not None else set())
            task_values = {}
            checked_task = None
            if task_progress is not None or live_metrics is not None:
                task = session.get(m.Task, task_id)
                if task is None:
                    raise ValueError("PROCESSING_RUN_TASK_NOT_FOUND")
                current_task = {key: value for key, value in record(task).items() if key in TaskView.model_fields}
                if task_progress is not None:
                    current_task["progress"] = task_progress
                    task_values["progress"] = task_progress
                if live_metrics is not None:
                    current_task["context"] = {**task.context, "live_metrics": live_metrics}
                    task_values["context"] = current_task["context"]
                checked_task = TaskView.model_validate(current_task).model_dump(mode="json")
                task_values = {key: checked_task[key] for key in task_values}
            self._upsert(session, m.ProcessingRun, {"id": run_id, **{key: checked[key] for key in fields}})
            if task_values:
                self._upsert(session, m.Task, {"id": task_id, **task_values})
            session.commit()
            post_token = self._cache_token(session)
            if post_token is not None:
                if prev_raw_packed is not None:
                    old_state = prev_raw_packed[0]
                    patched = dict(old_state)
                    dirty = {"runs"}
                    patched["runs"] = [checked if r["id"] == run_id else r for r in old_state["runs"]]
                    if checked_task is not None:
                        patched["tasks"] = [checked_task if t["id"] == task_id else t for t in old_state["tasks"]]
                        dirty.add("tasks")
                    new_packed = self._pack_state(patched, prev_packed=prev_raw_packed, dirty_keys=dirty)
                    with self._cache_lock:
                        if self._write_seq == post_token[1]:
                            self._raw_state_cache = (post_token, new_packed)
                if prev_ui_bytes is not None:
                    ui_dirty = {"runs"}
                    ui_runs = [checked if r["id"] == run_id else r for r in pickle.loads(prev_ui_bytes["runs"])]
                    ui_patch = {"runs": ui_runs}
                    if task_values:
                        ui_tasks = pickle.loads(prev_ui_bytes["tasks"])
                        for ui_task in ui_tasks:
                            if ui_task["id"] == task_id:
                                if task_progress is not None:
                                    ui_task["progress"] = checked_task["progress"]
                                if live_metrics is not None:
                                    ui_task["context"] = {**ui_task.get("context", {}), "live_metrics": checked_task["context"]["live_metrics"]}
                                break
                        ui_patch["tasks"] = ui_tasks
                        ui_dirty.add("tasks")
                    new_ui_blobs = self._pack_ui_state(ui_patch, prev_blobs=prev_ui_bytes, dirty_keys=ui_dirty)
                    with self._cache_lock:
                        if self._write_seq == post_token[1]:
                            self._ui_state_cache = (post_token, new_ui_blobs)

    def reset(self) -> None:
        with self.lock, Session(self.engine) as session:
            if any(self._history_ids(session)):
                raise ValueError("HISTORY_RETIRED: reset disabled")
            for task in session.scalars(select(m.Task)):
                task.source_video_id = None
            session.flush()
            # Task/source is the one intentional FK cycle. Unlink it before resetting the mock database.
            tables = list(m.Base.metadata.sorted_tables)
            for table in reversed(tables):
                session.execute(delete(table))
            session.expunge_all()
            self._write(self.seed(), session)
            session.commit()

    def _write(self, state: dict, session: Session, asset_links: dict | None = None,
               *, previous: dict | None = None) -> None:
        # Asset registration also invokes this full-state writer directly.
        if "history_retired_tasks" not in session.info and session.get(m.FactorySettings, "settings") is not None:
            protected, batches = ensure_unchanged(self._read(session), state)
            session.info.update(history_retired_tasks=protected, history_retired_batches=batches)
        protected = session.info.get("history_retired_tasks", set())
        protected_sources = set()
        if protected:
            # Resolve identities from persisted rows before task/source reconstruction.
            # Incoming ownership is not trustworthy: a new task can reuse an old ID.
            protected_sources.update(session.scalars(select(m.SourceVideo.id).where(m.SourceVideo.task_id.in_(protected))))
            protected_sources.update(session.scalars(select(m.Task.source_video_id).where(m.Task.id.in_(protected))))
            protected_sources.discard(None)
            if any(task["id"] not in protected and task.get("source_video_id") in protected_sources
                   for task in state["tasks"]):
                raise ValueError("HISTORY_RETIRED: retained source video reference")
        session.info["history_retired_sources"] = protected_sources
        prev_by_key: dict[str, dict[str, dict]] = {}
        if previous is not None:
            for col_key in ("projects", "products", "tasks", "stages", "assets", "prompts",
                            "reviews", "runs", "errors", "audits", "accounts", "publishing",
                            "collector", "legacy_bindings", "batches", "quality_assessments",
                            "collection_identities"):
                prev_by_key[col_key] = {row["id"]: row for row in previous.get(col_key, [])}

        def changed_rows(col_key: str) -> list[dict]:
            rows = state.get(col_key, [])
            if previous is None:
                return rows
            prev_map = prev_by_key[col_key]
            return [row for row in rows if prev_map.get(row["id"]) != row]

        if previous is None:
            self._upsert(session, m.User, {"id": "user-local", "name": "本地用户"})
        changed_tasks = changed_rows("tasks")
        changed_products = changed_rows("products")
        changed_accounts = changed_rows("accounts")
        changed_collector = changed_rows("collector")
        changed_assets = changed_rows("assets")
        prev_countries = (
            {item["country"] for key in ("tasks", "products", "accounts", "collector") for item in previous.get(key, [])}
            if previous is not None else set()
        )
        countries = {
            item["country"]
            for items in (changed_tasks, changed_products, changed_accounts, changed_collector)
            for item in items
            if item["country"] not in prev_countries
        }
        if previous is None:
            countries = {item["country"] for key in ("tasks", "products", "accounts", "collector") for item in state[key]}
        for country in countries:
            self._upsert(session, m.Country, {"id": context_id("country", country), "name": country})
        if countries:
            session.flush()
        changed_projects = changed_rows("projects")
        for project in changed_projects:
            self._upsert(session, m.Project, {**project, "user_id": "user-local"})
        for product in changed_products:
            self._upsert(session, m.Product, {**product, "country_id": context_id("country", product["country"])})
        if changed_projects or changed_products:
            session.flush()
        prev_keywords = (
            {(item["country"], item["keyword"], item["product_id"])
             for item in previous.get("tasks", []) + previous.get("collector", [])}
            if previous is not None else set()
        )
        keyword_items = []
        seen_kw = set()
        for item in changed_tasks + changed_collector:
            kw_key = (item["country"], item["keyword"], item["product_id"])
            if kw_key not in prev_keywords and kw_key not in seen_kw:
                seen_kw.add(kw_key)
                keyword_items.append(item)
        if previous is None:
            keyword_items = state["tasks"] + state["collector"]
        for item in keyword_items:
            self._upsert(session, m.Keyword, {
                "id": context_id("keyword", item["country"] + "|" + item["keyword"] + "|" + item["product_id"]),
                "country_id": context_id("country", item["country"]),
                "product_id": item["product_id"] or None, "text": item["keyword"],
            })
        if keyword_items:
            session.flush()
        for task in changed_tasks:
            self._upsert(session, m.Task, {
                **task, "source_video_id": None,
                "country_id": context_id("country", task["country"]),
                "keyword_id": context_id("keyword", task["country"] + "|" + task["keyword"] + "|" + task["product_id"]),
            })
        if changed_tasks:
            session.flush()
        # Pre-index latest source asset and collector rule per task in O(N).
        latest_source_by_task: dict[str, dict] = {}
        for asset in state["assets"]:
            if asset["type"] == "source":
                latest_source_by_task[asset["task_id"]] = asset
        rule_by_task: dict[str, dict] = {}
        for rule in state["collector"]:
            tid = rule.get("last_task_id")
            if tid and tid not in rule_by_task:
                rule_by_task[tid] = rule
        asset_link_tasks = {latest_source_by_task[tid]["task_id"] for tid in latest_source_by_task
                            if latest_source_by_task[tid]["id"] in (asset_links or {})}
        dirty_source_tasks = (
            {row["id"] for row in changed_tasks}
            | {row["task_id"] for row in changed_assets if row["type"] == "source"}
            | {row["last_task_id"] for row in changed_collector if row.get("last_task_id")}
            | asset_link_tasks
        )
        source_tasks = state["tasks"] if previous is None else [t for t in state["tasks"] if t["id"] in dirty_source_tasks]
        touched_source_videos = False
        for task in source_tasks:
            if task["id"] in session.info.get("history_retired_tasks", set()):
                continue
            source = latest_source_by_task.get(task["id"])
            if source and task["source_video_id"]:
                rule = rule_by_task.get(task["id"], {})
                link = (asset_links or {}).get(source["id"], {})
                previous_row = session.get(m.SourceVideo, task["source_video_id"])
                previous_values = record(previous_row) if previous_row else {}
                source_fields = ("external_path", "sha256", "size", "mime_type", "source_system", "legacy_video_id", "legacy_context_id", "legacy_reference", "probe_metadata", "source_url")
                registry = {key: source[key] for key in source_fields if source.get(key) is not None and (source.get(key) != {} or not previous_values.get(key))}
                self._upsert(session, m.SourceVideo, {
                    **previous_values,
                    "id": task["source_video_id"], "task_id": task["id"],
                    "original_filename": source["name"],
                    **{key: source[key] for key in ("fps", "width", "height", "duration", "codec")},
                    "views": previous_row.views if previous_row else link.get("views", rule.get("views", 0)),
                    "likes": previous_row.likes if previous_row else link.get("likes", rule.get("likes", 0)),
                    **registry, **link.get("source", {}),
                    **link.get("analysis", {}),
                })
                touched_source_videos = True
        if touched_source_videos:
            session.flush()
        for task in source_tasks:
            if task["id"] in session.info.get("history_retired_tasks", set()):
                continue
            if task["source_video_id"]:
                session.get(m.Task, task["id"]).source_video_id = task["source_video_id"]
        for key in ("stages", "assets", "prompts", "reviews", "runs", "errors", "audits"):
            model = COLLECTIONS[key][0]
            rows = changed_rows(key)
            for item in rows:
                values = item.copy()
                if key == "prompts" and values.get("created_at") is None:
                    values.pop("created_at", None)
                self._upsert(session, model, values)
            if rows:
                session.flush()
        for item in changed_accounts:
            self._upsert(session, m.PublishingAccount, {**item, "country_id": context_id("country", item["country"])})
        if changed_accounts:
            session.flush()
        if previous is None or changed_accounts or len(state["accounts"]) != len(previous.get("accounts", [])):
            session.execute(delete(m.AccountProduct))
            for account in state["accounts"]:
                for product_id in account["product_ids"]:
                    session.add(m.AccountProduct(account_id=account["id"], product_id=product_id))
        for item in changed_rows("publishing"):
            self._upsert(session, m.PublishingTask, {**item, "account_id": item["account_id"] or None})
        for item in changed_collector:
            self._upsert(session, m.CollectorRule, {
                **item, "product_id": item["product_id"] or None,
                "country_id": context_id("country", item["country"]),
                "keyword_id": context_id("keyword", item["country"] + "|" + item["keyword"] + "|" + item["product_id"]),
            })
        if changed_collector:
            session.flush()
        for item in changed_rows("legacy_bindings"):
            self._upsert(session, m.LegacyBinding, item)
        for key in ("batches", "quality_assessments", "collection_identities"):
            for item in changed_rows(key):
                self._upsert(session, COLLECTIONS[key][0], item)
        if previous is None:
            rule_ids = [item["id"] for item in state["collector"]]
            session.execute(delete(m.CollectorRule).where(m.CollectorRule.id.not_in(rule_ids)))
        else:
            cur_rule_ids = {item["id"] for item in state["collector"]}
            prev_rule_ids = set(prev_by_key["collector"].keys())
            if prev_rule_ids - cur_rule_ids:
                session.execute(delete(m.CollectorRule).where(m.CollectorRule.id.not_in(list(cur_rule_ids))))
        if previous is None or state["settings"] != previous.get("settings"):
            self._upsert(session, m.FactorySettings, {"id": "settings", **state["settings"]})
        session.flush()
        dirty_detail_tasks = None
        if previous is not None:
            dirty_detail_tasks = (
                {row["id"] for row in changed_tasks}
                | {row["task_id"] for row in changed_assets}
                | {row["task_id"] for row in changed_rows("prompts")}
                | {row["task_id"] for row in changed_rows("reviews")}
                | {a["task_id"] for a in state["assets"] if a["id"] in (asset_links or {})}
            )
        self._asset_details(state, session, asset_links or {}, only_task_ids=dirty_detail_tasks)

    def _asset_details(self, state: dict, session: Session, asset_links: dict,
                       *, only_task_ids: set[str] | None = None) -> None:
        for task in state["tasks"]:
            if only_task_ids is not None and task["id"] not in only_task_ids:
                continue
            if task["id"] in session.info.get("history_retired_tasks", set()):
                continue
            if task.get("execution_mode", "mock") != "mock":
                continue
            workflow_id = "workflow-" + task["id"]
            if session.get(m.WorkflowSnapshot, workflow_id) is None:
                self._upsert(session, m.WorkflowSnapshot, {
                    "id": workflow_id, "task_id": task["id"], "version": "mock-workflow-v1",
                    # Mock-only migration fixture.  Do not surface the name of
                    # any retired cutout implementation as an available
                    # workflow/provider in historical reads.
                    "workflow": {"app_mode": "mock", "task_id": task["id"], "nodes": [], "provider": "MockFixtureProvider"},
                })
            session.flush()
            prompt = next((p for p in reversed(state["prompts"]) if p["task_id"] == task["id"]), None)
            assets = [a for a in state["assets"] if a["task_id"] == task["id"]]
            for asset in assets:
                if asset["type"] == "person" and session.get(m.CutoutAsset, "cutout-" + asset["id"]) is None:
                    details = asset_links.get(asset["id"], {}).get("cutout", {})
                    issues = next((r["issues"] for r in state["reviews"] if r["task_id"] == task["id"]), [])
                    self._upsert(session, m.CutoutAsset, {
                        "id": "cutout-" + asset["id"], "task_id": task["id"], "asset_id": asset["id"],
                        "workflow_id": workflow_id, "model": details.get("model", "mock-retired-fixture"), "model_version": details.get("model_version", "mock-v1"),
                        "alpha_quality": details.get("alpha_quality", 0.97), "temporal_stability": details.get("temporal_stability", 0.93),
                        "missing_body_score": details.get("missing_body_score", 0.15 if "Missing Body" in issues else 0),
                        "flicker_score": details.get("flicker_score", 0.2 if "Mask Flicker" in issues else 0),
                        "intervals": details.get("intervals", [{"start": 13, "end": 16, "issue": "人物局部缺失（Mock）"}] if issues else []),
                    })
                if asset["type"] == "background" and session.get(m.BackgroundAsset, "background-" + asset["id"]) is None:
                    link = asset_links.get(asset["id"], {})
                    self._upsert(session, m.BackgroundAsset, {
                        "id": "background-" + asset["id"], "task_id": task["id"], "asset_id": asset["id"],
                        "prompt_id": link.get("prompt_id", prompt["id"] if prompt else None),
                        # This branch only materializes immutable mock fixtures.
                        # Never label an otherwise untyped background as a live
                        # manual provider, which could be mistaken for an
                        # available production route.
                        "provider": link.get("provider", prompt["provider"] if prompt else "mock"),
                    })
            session.flush()
            background = next((a for a in reversed(assets) if a["type"] == "background"), None)
            for asset in assets:
                if asset["type"] in ("compose", "final") and session.get(m.CompositionAsset, "composition-" + asset["id"]) is None:
                    link = asset_links.get(asset["id"], {})
                    person = next((a for a in reversed(assets) if a["type"] == "person"), None)
                    self._upsert(session, m.CompositionAsset, {
                        "id": "composition-" + asset["id"], "task_id": task["id"], "asset_id": asset["id"],
                        "source_video_id": task["source_video_id"], "background_id": link.get("background_id", "background-" + background["id"] if background else None),
                        "person_asset_id": link.get("person_asset_id", person["id"] if person else None),
                        "parameters": link.get("parameters", {"exposure": 0, "contrast": 1, "saturation": 1, "crop": "center", "width": asset["width"], "height": asset["height"], "fps": asset["fps"]}),
                    })
        session.flush()

    def workflow(self, task_id: str) -> dict | None:
        with self.lock, Session(self.engine) as session:
            row = session.scalar(select(m.WorkflowSnapshot).where(m.WorkflowSnapshot.task_id == task_id).order_by(m.WorkflowSnapshot.created_at.desc()))
            return WorkflowView.model_validate(record(row)).model_dump(mode="json") if row else None

    def save_workflow(self, value: dict) -> None:
        with self.lock, Session(self.engine) as session:
            self._require_history_execution(session, value["task_id"])
            if session.get(m.WorkflowSnapshot, value["id"]):
                raise ValueError("Workflow snapshot is immutable")
            self._upsert(session, m.WorkflowSnapshot, value)
            session.commit()

    def workflows(self, task_id: str) -> list[dict]:
        with self.lock, Session(self.engine) as session:
            return [WorkflowView.model_validate(record(row)).model_dump(mode="json") for row in session.scalars(
                select(m.WorkflowSnapshot).where(m.WorkflowSnapshot.task_id == task_id).order_by(m.WorkflowSnapshot.created_at))]

    def read_task_workflows(self, task_id: str, *, scope="production") -> list[dict] | None:
        """Filter workflow visibility using metadata, not historical task/run evidence."""
        with Session(self.engine) as session:
            if self.engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN")
            task = session.execute(select(m.Task.id, m.Task.execution_mode).where(m.Task.id == task_id)).first()
            if task is None:
                return None
            if scope == "production" and self.app_mode == "integration" and task_id in self._history_ids(session)[0]:
                return []
            snapshots = [WorkflowView.model_validate(record(row)).model_dump(mode="json") for row in session.scalars(
                select(m.WorkflowSnapshot).where(m.WorkflowSnapshot.task_id == task_id).order_by(m.WorkflowSnapshot.created_at))]
            if not snapshots or scope == "history" or self.app_mode == "mock":
                return snapshots
            run_ids = set()
            if task.execution_mode == "integration":
                run_ids = {row.id for row in session.execute(select(m.ProcessingRun.id, m.ProcessingRun.provider).where(
                    m.ProcessingRun.task_id == task_id))
                    if row.provider != "mock"}
            return [row for row in snapshots if (row.get("processing_run_id") in run_ids) == (scope == "production")]

    def register_real_asset_links(self, asset: dict, task: dict) -> None:
        with self.lock, Session(self.engine) as session:
            self._register_real_asset_links(session, asset, task)
            session.commit()

    def _register_real_asset_links(self, session, asset, task):
        self._require_history_execution(session, task["id"])
        reference = asset["legacy_reference"]
        if asset["type"] == "background":
            self._upsert(session, m.BackgroundAsset, {"id": "background-" + asset["id"], "task_id": task["id"],
                "asset_id": asset["id"], "prompt_id": reference.get("prompt_id"), "provider": asset["source_system"]})
        elif asset["type"] in {"compose", "final"}:
            self._upsert(session, m.CompositionAsset, {"id": "composition-" + asset["id"], "task_id": task["id"],
                "asset_id": asset["id"], "source_video_id": task["source_video_id"],
                "background_id": "background-" + reference["background_asset_id"] if reference.get("background_asset_id") else None,
                "person_asset_id": reference.get("person_asset_id"), "parameters": asset["probe_metadata"]})

    def register_real_asset(self, asset: dict, task: dict) -> dict:
        with self.lock, Session(self.engine) as session:
            self._require_history_execution(session, asset["task_id"])
            token = self._cache_token(session)
            packed = None
            if token is not None:
                with self._cache_lock:
                    if self._raw_state_cache is not None and self._raw_state_cache[0] == token:
                        packed = self._raw_state_cache[1]
            if packed is not None:
                before = packed[0]
                state = self._unpack_state(packed)
            else:
                before = self._read(session)
                packed = self._pack_state(before)
                state = self._unpack_state(packed)
            reference = asset["legacy_reference"]
            previous = next((item for item in state["assets"] if item["task_id"] == asset["task_id"] and item["type"] == asset["type"]
                and item.get("sha256") == asset["sha256"] and all(item.get("legacy_reference", {}).get(key) == reference.get(key)
                for key in ("alpha_sha256", "factory_fingerprint", "prompt_id", "person_asset_id", "background_asset_id", "manifest_sha256"))), None)
            if previous:
                return previous
            reference["version"] = self.next_asset_version(asset["task_id"], asset["type"])
            state["assets"].append(asset)
            checked, dirty_keys = self._validate_state_incremental(state, before)
            self._write(checked, session, previous=before)
            self._register_real_asset_links(session, asset, task)
            session.commit()
            new_token = self._cache_token(session)
            if new_token is not None:
                ordered = dict(checked)
                for key in dirty_keys:
                    if key in COLLECTIONS:
                        ordered[key] = self._sort_collection_rows(key, checked[key])
                new_packed = self._pack_state(ordered, prev_packed=packed, dirty_keys=dirty_keys)
                with self._cache_lock:
                    if self._write_seq == new_token[1]:
                        self._raw_state_cache = (new_token, new_packed)
            return asset

    def cutout_details(self, task_id: str) -> list[dict]:
        with self.lock, Session(self.engine) as session:
            return [record(row) for row in session.scalars(select(m.CutoutAsset).where(m.CutoutAsset.task_id == task_id).order_by(m.CutoutAsset.created_at.desc(), m.CutoutAsset.id.desc()))]

    def secret_reference(self, account_id: str) -> str | None:
        with self.lock, Session(self.engine) as session:
            row = session.get(m.PublishingAccount, account_id)
            return row.secret_ref if row else None

    def metadata(self, task_id: str, *, scope: Literal["production", "history"] = "production") -> dict | None:
        state = self.state(scope=scope)
        task = next((item for item in state["tasks"] if item["id"] == task_id), None)
        if task is None:
            return None
        assets = [item for item in state["assets"] if item["task_id"] == task_id]
        background = next((item for item in reversed(assets) if item["type"] == "background"), {})
        final = next((item for item in reversed(assets) if item["type"] == "final"), {})
        prompt = next((item for item in reversed(state["prompts"]) if item["task_id"] == task_id), {})
        publishing = next((item for item in reversed(state["publishing"]) if item["task_id"] == task_id), {})
        production = scope == "production" and task["execution_mode"] == "integration"
        if production:
            selected = task["context"].get("production", {}).get("current_person_asset_id")
            person = next((item for item in reversed(assets) if item["type"] == "person" and (not selected or item["id"] == selected)), {})
            run_ids = {item["id"] for item in state["runs"] if item["task_id"] == task_id}
            workflows = [item for item in self.workflows(task_id) if item.get("processing_run_id") in run_ids]
            workflow_ids = {item["id"] for item in workflows}
            cutout = next((item for item in self.cutout_details(task_id) if item["asset_id"] == person.get("id") and item["workflow_id"] in workflow_ids), {})
            workflow = next((item for item in reversed(workflows) if item["id"] == cutout.get("workflow_id")
                or not cutout and person and item.get("processing_run_id") == person["legacy_reference"].get("processing_run_id")), {})
        else:
            workflow = self.workflow(task_id) or {}
            cutout = next(iter(self.cutout_details(task_id)), {})
        with self.lock, Session(self.engine) as session:
            source = session.get(m.SourceVideo, task["source_video_id"]) if task["source_video_id"] else None
            source_values = record(source) if source else {}
            if production:
                registered_source = next((item for item in reversed(assets) if item["type"] == "source" and item["registry_status"] == "registered"), None)
                if not registered_source or source_values.get("sha256") != registered_source.get("sha256"):
                    source_values = {}
            background_row = session.get(m.BackgroundAsset, "background-" + background["id"]) if background else None
            if background_row:
                prompt_row = session.get(m.Prompt, background_row.prompt_id) if background_row.prompt_id else None
                prompt = record(prompt_row) if prompt_row else {}
                prompt["provider"] = background_row.provider
        return VideoMetadata.model_validate({
            "task_id": task_id, **{key: task[key] for key in ("country", "keyword", "product_id")},
            "source_video": {key: source_values.get(key, {} if key in ("legacy_reference", "probe_metadata") else None) for key in ("original_filename", "fps", "width", "height", "duration", "codec", "source_url", "external_path", "sha256", "size", "mime_type", "source_system", "legacy_video_id", "legacy_context_id", "download_task_id", "r_frame_rate", "avg_frame_rate", "legacy_reference", "probe_metadata")},
            "cutout": {"model": cutout.get("model"), "model_version": cutout.get("model_version"), "workflow_version": workflow.get("version"), "created_at": cutout.get("created_at")},
            "background": {"provider": prompt.get("provider"), "prompt": prompt.get("prompt"), "negative_prompt": prompt.get("negative_prompt"), "image_filename": background.get("name")},
            "composition": {key: final.get(key) for key in ("fps", "width", "height", "codec")},
            "quality": {**{key: source_values.get(key) for key in ("ai_match_score", "product_match_score", "overlay_detected", "watermark_detected")}, "mask_flicker_score": cutout.get("flicker_score"), "missing_body_score": cutout.get("missing_body_score")},
            "publishing": {key: publishing.get(key) for key in ("account_id", "caption", "product_binding", "status")},
        }).model_dump(mode="json")
