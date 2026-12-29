"""Abstract base class and shared contracts for farm-agent site adapters."""

from __future__ import annotations

import asyncio
import logging
import random
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from core.browser import capture_viewport_screenshot
from core.config import SiteConfig

logger = logging.getLogger(__name__)

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")

CAPTCHA_SELECTORS: tuple[str, ...] = (
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[src*='challenges.cloudflare.com']",
    ".g-recaptcha",
    ".h-captcha",
    ".cf-turnstile",
    "#cf-challenge-running",
    "[data-sitekey]",
)

CAPTCHA_TITLE_KEYWORDS: tuple[str, ...] = (
    "just a moment",
    "attention required",
    "captcha",
    "verify you are human",
    "security check",
)

CAPTCHA_BODY_KEYWORDS: tuple[str, ...] = (
    "verify you are human",
    "complete the security check",
    "checking your browser before accessing",
    "enable javascript and cookies to continue",
    "please solve the captcha",
)

LOGOUT_URL_TOKENS: tuple[str, ...] = (
    "/login",
    "/signin",
    "/sign-in",
    "/auth/login",
    "/account/login",
    "/session/new",
)


class AdapterError(RuntimeError):
    """Base error raised by site adapters."""


class CaptchaDetectedError(AdapterError):
    """Raised when a CAPTCHA or anti-bot challenge is detected."""


class SessionLoggedOutError(AdapterError):
    """Raised when the browser session appears logged out."""


@dataclass
class StatusCheckResult:
    """Outcome of checking an account's session health on a target site."""

    status: str  # "ready" | "logged_out" | "captcha" | "error"
    message: str = ""
    url: Optional[str] = None
    screenshot_path: Optional[str] = None

    @property
    def is_ready(self) -> bool:
        return self.status == "ready"

    @property
    def needs_pause(self) -> bool:
        return self.status in ("logged_out", "captcha")


@dataclass
class DiscoveredTask:
    """Normalized task discovered by an adapter before persisting to SQLite."""

    external_id: str
    title: str
    platform: str = "web"
    target_url: Optional[str] = None
    action_type: str = "inspect"
    reward_usd: float = 0.0
    verification_mode: str = "screenshot"  # "auto" | "screenshot" | "unknown"
    raw_meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class TaskExecutionResult:
    """Outcome of executing a single task."""

    status: str  # "completed" | "verified" | "failed" | "skipped" | "needs_manual"
    verification_mode: str = "screenshot"  # "auto" | "screenshot" | "unknown"
    screenshot_path: Optional[str] = None
    error_message: Optional[str] = None
    earned_usd: Optional[float] = None
    detail: str = ""
    captcha_detected: bool = False
    logged_out: bool = False
    duration_ms: Optional[int] = None


def sanitize_filename_part(value: str, fallback: str = "item") -> str:
    cleaned = _SAFE_NAME_RE.sub("_", value.strip()).strip("._-")
    return cleaned[:64] if cleaned else fallback


def utc_timestamp_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")


class SiteAdapter(ABC):
    """Abstract base class implemented by every target-site adapter."""

    site_key: str = ""

    def __init__(
        self,
        site_config: SiteConfig,
        screenshots_dir: Path,
        *,
        action_delay_range: tuple[float, float] = (1.5, 4.0),
    ) -> None:
        self.site_config = site_config
        self.screenshots_dir = Path(screenshots_dir).resolve()
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self.action_delay_range = action_delay_range

    @abstractmethod
    async def check_status(self, page: Any, account: dict[str, Any]) -> StatusCheckResult:
        """Verify session state (logged in, no CAPTCHA/challenge, site reachable)."""

    @abstractmethod
    async def fetch_tasks(
        self,
        page: Any,
        account: dict[str, Any],
        *,
        limit: int = 10,
    ) -> list[DiscoveredTask]:
        """Inspect the target site and return newly discovered tasks."""

    @abstractmethod
    async def execute_task(
        self,
        page: Any,
        account: dict[str, Any],
        task: dict[str, Any],
        *,
        dry_run: bool = False,
        mode: Optional[str] = None,
    ) -> TaskExecutionResult:
        """Execute a single queued task and return its result."""

    async def human_delay(
        self,
        min_sec: Optional[float] = None,
        max_sec: Optional[float] = None,
    ) -> None:
        low = self.action_delay_range[0] if min_sec is None else max(0.0, min_sec)
        high = self.action_delay_range[1] if max_sec is None else max(low, max_sec)
        if high > 0:
            await asyncio.sleep(random.uniform(low, high))

    def build_screenshot_path(
        self,
        account_id: str,
        prefix: str,
        *,
        subdir: Optional[str] = None,
    ) -> Path:
        safe_account = sanitize_filename_part(account_id, "account")
        safe_prefix = sanitize_filename_part(prefix, "shot")
        ts = utc_timestamp_compact()
        folder = self.screenshots_dir / subdir if subdir else self.screenshots_dir / safe_account
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{safe_account}_{safe_prefix}_{ts}.png"

    async def safe_screenshot(self, page: Any, dest_path: Path) -> Optional[str]:
        try:
            saved = await capture_viewport_screenshot(page, dest_path)
            return str(saved)
        except Exception as exc:
            logger.warning("Gagal mengambil screenshot %s: %s", dest_path, exc)
            return None

    async def detect_captcha(self, page: Any) -> Optional[str]:
        """Best-effort check for CAPTCHA widgets or anti-bot challenge pages."""
        try:
            for selector in CAPTCHA_SELECTORS:
                locator = page.locator(selector)
                if await locator.count() > 0:
                    try:
                        if await locator.first.is_visible():
                            return f"Elemen challenge terdeteksi: {selector}"
                    except Exception:
                        return f"Elemen challenge ditemukan: {selector}"
        except Exception as exc:
            logger.debug("Pengecekan selector CAPTCHA dilewati: %s", exc)

        try:
            title = (await page.title() or "").strip().lower()
            for kw in CAPTCHA_TITLE_KEYWORDS:
                if kw in title:
                    return f"Judul halaman mengindikasikan challenge ({kw!r})"
        except Exception:
            pass

        try:
            body_text = (await page.inner_text("body") or "")[:4000].lower()
            for kw in CAPTCHA_BODY_KEYWORDS:
                if kw in body_text:
                    return f"Teks halaman mengindikasikan challenge ({kw!r})"
        except Exception:
            pass

        return None

    async def detect_logged_out(
        self,
        page: Any,
        extra_url_tokens: Optional[list[str]] = None,
    ) -> Optional[str]:
        """Best-effort check for login redirects or visible password forms."""
        tokens = list(LOGOUT_URL_TOKENS)
        if extra_url_tokens:
            tokens.extend(t.lower() for t in extra_url_tokens if t)

        try:
            current_url = (page.url or "").lower()
            for token in tokens:
                if token in current_url:
                    return f"Halaman mengarah ke login ({current_url})"
        except Exception:
            pass

        try:
            pw_input = page.locator("input[type='password']")
            if await pw_input.count() > 0 and await pw_input.first.is_visible():
                return "Form login (input password) terlihat pada halaman"
        except Exception:
            pass

        return None
