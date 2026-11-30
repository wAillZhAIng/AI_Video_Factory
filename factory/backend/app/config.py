import sys
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, field_validator, model_validator
from app.runtime_paths import venv_python

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent
STUDIO_ROOT = PROJECT_ROOT.parent
RUNTIME_ROOT = STUDIO_ROOT / ".runtime"


class Settings(BaseSettings):
    app_mode: Literal["mock", "integration"] = "integration"
    app_name: str = "VideoAutomationStudio"
    frontend_origin: str = "http://127.0.0.1:3100"
    database_url: str = "sqlite:///" + str(RUNTIME_ROOT / "factory.sqlite")
    storage_root: Path = RUNTIME_ROOT / "storage"
    readonly_asset_roots: list[Path] = Field(default_factory=list)
    manual_import_max_bytes: int = Field(default=2 * 1024 ** 3, gt=0)
    asset_video_archive_root: Path | None = None
    asset_video_archive_timezone: str = "America/Los_Angeles"
    integration_dry_run: bool = False
    collector_unattended_enabled: bool = False
    production_recovery_enabled: bool = False
    external_recovery_enabled: bool = False
    automatic_recovery_enabled: bool = False
    allow_duplicate_billing: bool = False
    legacy_tiktok_auto_root: Path = STUDIO_ROOT / "collector"
    legacy_tiktok_auto_python: Path | None = None
    legacy_collector_timeout_seconds: int = 900
    legacy_process_terminate_grace_seconds: int = 5
    legacy_video_auto_root: Path = STUDIO_ROOT / "background_engine"
    legacy_video_auto_python: Path | None = None
    legacy_video_timeout_seconds: int = 7200
    quality_python: Path = Field(default_factory=lambda: Path(sys.executable))

    @model_validator(mode="after")
    def resolve_legacy_python(self):
        if self.legacy_tiktok_auto_python is None:
            self.legacy_tiktok_auto_python = venv_python(self.legacy_tiktok_auto_root)
        if self.legacy_video_auto_python is None:
            self.legacy_video_auto_python = venv_python(self.legacy_video_auto_root)
        if self.legacy_collector_timeout_seconds <= 0 or self.legacy_process_terminate_grace_seconds <= 0:
            raise ValueError("旧采集程序的 timeout 与退出等待必须大于零")
        return self

    @field_validator("database_url")
    @classmethod
    def local_database_only(cls, value: str) -> str:
        if not value.startswith("sqlite:///"):
            raise ValueError("本地集成只允许 SQLite；PostgreSQL 模型与迁移保留，不连接真实数据库")
        return value

    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


def load_runtime_settings(**kwargs) -> Settings:
    # Server entrypoints are always real; explicit Settings remain available for isolated tests.
    loaded = Settings(**{**kwargs, "app_mode": "integration", "integration_dry_run": False,
                         "production_recovery_enabled": True, "automatic_recovery_enabled": False,
                         "external_recovery_enabled": False,
                         "allow_duplicate_billing": kwargs.get("allow_duplicate_billing", True)})
    if loaded.asset_video_archive_root is None:
        loaded.asset_video_archive_root = Path.home() / "video"
    return loaded


settings = load_runtime_settings()
