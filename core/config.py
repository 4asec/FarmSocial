"""Configuration loader and environment validation for farm-agent."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.yaml"
DEFAULT_ENV_PATH = BASE_DIR / ".env"

_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class ProjectConfig(BaseModel):
    name: str = "farm-agent"
    profiles_dir: str = "profiles"
    screenshots_dir: str = "screenshots"
    db_path: str = "data/farm_agent.db"
    auto_cleanup_verified_screenshots: bool = True
    screenshot_retention_hours: int = Field(default=24, ge=1)


class ConcurrencyConfig(BaseModel):
    max_concurrent_workers: int = Field(default=2, ge=1, le=8)
    task_timeout_seconds: int = Field(default=180, ge=30)
    queue_poll_interval_seconds: int = Field(default=15, ge=2)
    max_retries_per_task: int = Field(default=2, ge=0, le=5)

    @model_validator(mode="after")
    def warn_high_concurrency(self) -> "ConcurrencyConfig":
        if self.max_concurrent_workers > 3:
            logger.warning(
                "max_concurrent_workers=%d melebihi rekomendasi aman (2) untuk laptop 16 GB RAM.",
                self.max_concurrent_workers,
            )
        return self


class LimitsConfig(BaseModel):
    max_tasks_per_account_per_day: int = Field(default=50, ge=1)
    max_actions_per_hour: int = Field(default=12, ge=1)
    max_consecutive_failures: int = Field(default=3, ge=1)


class CooldownsConfig(BaseModel):
    between_tasks_min_sec: int = Field(default=12, ge=0)
    between_tasks_max_sec: int = Field(default=28, ge=0)
    batch_min_tasks: int = Field(default=5, ge=1)
    batch_max_tasks: int = Field(default=8, ge=1)
    batch_rest_min_sec: int = Field(default=300, ge=0)
    batch_rest_max_sec: int = Field(default=480, ge=0)
    between_actions_min_sec: int = Field(default=4, ge=0)
    between_actions_max_sec: int = Field(default=12, ge=0)
    error_backoff_sec: int = Field(default=90, ge=0)

    @model_validator(mode="after")
    def validate_ranges(self) -> "CooldownsConfig":
        if self.between_tasks_min_sec > self.between_tasks_max_sec:
            raise ValueError("between_tasks_min_sec must be <= between_tasks_max_sec")
        if self.batch_min_tasks > self.batch_max_tasks:
            raise ValueError("batch_min_tasks must be <= batch_max_tasks")
        if self.batch_rest_min_sec > self.batch_rest_max_sec:
            raise ValueError("batch_rest_min_sec must be <= batch_rest_max_sec")
        if self.between_actions_min_sec > self.between_actions_max_sec:
            raise ValueError("between_actions_min_sec must be <= between_actions_max_sec")
        return self


class ScheduleConfig(BaseModel):
    enabled: bool = True
    timezone: str = "Asia/Jakarta"
    active_start: str = "08:00"
    active_end: str = "22:00"
    active_days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5, 6])

    @field_validator("active_start", "active_end")
    @classmethod
    def validate_time(cls, value: str) -> str:
        if not _TIME_RE.match(value):
            raise ValueError(f"Format waktu harus HH:MM (24 jam), dapat: {value!r}")
        return value

    @field_validator("active_days")
    @classmethod
    def validate_days(cls, value: list[int]) -> list[int]:
        if not value or any(d < 0 or d > 6 for d in value):
            raise ValueError("active_days harus berisi angka 0 (Senin) sampai 6 (Minggu).")
        return sorted(set(value))


class ViewportConfig(BaseModel):
    width: int = Field(default=1280, ge=800, le=3840)
    height: int = Field(default=800, ge=600, le=2160)


class BrowserConfig(BaseModel):
    headless: bool = False
    channel: Optional[str] = None
    default_viewport: ViewportConfig = Field(default_factory=ViewportConfig)
    default_locale: str = "id-ID"
    default_timezone: str = "Asia/Jakarta"
    slow_mo_ms: int = Field(default=0, ge=0)
    extra_args: list[str] = Field(default_factory=list)


class SiteConfig(BaseModel):
    enabled: bool = True
    base_url: str
    login_url: Optional[str] = None
    tasks_url: str
    default_network: str = "instagram"
    sort_order: str = "Bayaran tertinggi"
    allowed_networks: list[str] = Field(default_factory=lambda: ["instagram"])
    min_reward_usd: float = Field(default=0.0, ge=0.0)
    verification_timeout_sec: int = Field(default=120, ge=15)
    auto_verify_open_target_sec: int = Field(default=6, ge=1)
    extra: dict[str, Any] = Field(default_factory=dict)


class TelegramConfig(BaseModel):
    enabled: bool = True
    poll_interval_sec: float = Field(default=2.0, ge=0.5)
    daily_report_enabled: bool = True
    daily_report_time: str = "21:55"
    send_screenshot_on_alert: bool = True

    @field_validator("daily_report_time")
    @classmethod
    def validate_report_time(cls, value: str) -> str:
        if not _TIME_RE.match(value):
            raise ValueError(f"daily_report_time harus HH:MM, dapat: {value!r}")
        return value


class EnvSecrets(BaseModel):
    telegram_bot_token: Optional[str] = None
    telegram_admin_chat_id: Optional[int] = None

    @property
    def telegram_configured(self) -> bool:
        return bool(
            self.telegram_bot_token
            and not self.telegram_bot_token.startswith("your_")
            and self.telegram_admin_chat_id is not None
        )


class AppConfig(BaseModel):
    project: ProjectConfig = Field(default_factory=ProjectConfig)
    concurrency: ConcurrencyConfig = Field(default_factory=ConcurrencyConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    cooldowns: CooldownsConfig = Field(default_factory=CooldownsConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    sites: dict[str, SiteConfig] = Field(default_factory=dict)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)

    # Resolved runtime attributes (not required in YAML)
    base_dir: Path = Field(default=BASE_DIR, exclude=True)
    env: EnvSecrets = Field(default_factory=EnvSecrets, exclude=True)

    def resolve_path(self, rel_or_abs: str | Path) -> Path:
        p = Path(rel_or_abs)
        if p.is_absolute():
            return p
        return (self.base_dir / p).resolve()

    @property
    def profiles_path(self) -> Path:
        return self.resolve_path(self.project.profiles_dir)

    @property
    def screenshots_path(self) -> Path:
        return self.resolve_path(self.project.screenshots_dir)

    @property
    def db_file_path(self) -> Path:
        return self.resolve_path(self.project.db_path)

    def get_site_config(self, site_key: str) -> SiteConfig:
        normalized = normalize_site_key(site_key)
        if normalized not in self.sites:
            raise KeyError(f"Konfigurasi situs tidak ditemukan: {site_key!r} (key: {normalized!r})")
        return self.sites[normalized]

    def ensure_directories(self) -> None:
        self.profiles_path.mkdir(parents=True, exist_ok=True)
        self.screenshots_path.mkdir(parents=True, exist_ok=True)
        self.db_file_path.parent.mkdir(parents=True, exist_ok=True)


def normalize_site_key(site: str) -> str:
    """Normalize site identifiers like 'pr.social' -> 'pr_social'."""
    return site.strip().lower().replace(".", "_").replace("-", "_")


def load_env_secrets(env_path: Optional[Path] = None, override: bool = False) -> EnvSecrets:
    target = env_path or DEFAULT_ENV_PATH
    if target.exists():
        load_dotenv(dotenv_path=target, override=override)

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    token = token.strip() if token else None
    if token and token.startswith("your_"):
        token = None

    raw_chat_id = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()
    chat_id: Optional[int] = None
    if raw_chat_id:
        try:
            chat_id = int(raw_chat_id)
        except ValueError as exc:
            raise ValueError(
                f"TELEGRAM_ADMIN_CHAT_ID harus berupa integer, dapat: {raw_chat_id!r}"
            ) from exc

    return EnvSecrets(telegram_bot_token=token, telegram_admin_chat_id=chat_id)


def load_config(
    config_path: Optional[str | Path] = None,
    env_path: Optional[str | Path] = None,
    *,
    require_telegram_env: bool = False,
) -> AppConfig:
    """Load and validate config.yaml plus .env secrets."""
    resolved_env = Path(env_path).resolve() if env_path else DEFAULT_ENV_PATH
    env_secrets = load_env_secrets(resolved_env)

    env_cfg_override = os.getenv("FARM_AGENT_CONFIG")
    if config_path:
        cfg_file = Path(config_path).resolve()
    elif env_cfg_override:
        cfg_file = Path(env_cfg_override).resolve()
    else:
        cfg_file = DEFAULT_CONFIG_PATH

    if not cfg_file.exists():
        raise FileNotFoundError(f"File konfigurasi tidak ditemukan: {cfg_file}")

    with cfg_file.open("r", encoding="utf-8") as fh:
        raw_data = yaml.safe_load(fh) or {}

    if not isinstance(raw_data, dict):
        raise ValueError(f"Isi {cfg_file} harus berupa YAML mapping (dict).")

    cfg = AppConfig.model_validate(raw_data)
    cfg.base_dir = cfg_file.parent.resolve()
    cfg.env = env_secrets

    if require_telegram_env and cfg.telegram.enabled and not cfg.env.telegram_configured:
        raise ValueError(
            "Telegram aktif di config.yaml, tetapi TELEGRAM_BOT_TOKEN / "
            "TELEGRAM_ADMIN_CHAT_ID belum diset di .env."
        )

    cfg.ensure_directories()
    return cfg
