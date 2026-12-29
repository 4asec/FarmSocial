"""Playwright persistent context wrapper with strict profile isolation."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Optional
from urllib.parse import urlparse

from core.config import BrowserConfig
from core.db import Database

logger = logging.getLogger(__name__)

# Standard desktop viewport presets for consistent per-account sessions
VIEWPORT_PRESETS: tuple[tuple[int, int], ...] = (
    (1280, 800),
    (1366, 768),
    (1440, 900),
    (1280, 720),
)

PROFILE_META_FILENAME = ".profile_meta.json"


class ProfileIsolationError(RuntimeError):
    """Raised when a requested profile path violates isolation rules."""


class ProfileLockError(RuntimeError):
    """Raised when a persistent Chrome/Chromium profile is already locked."""


def _known_default_chrome_dirs() -> list[Path]:
    """Return OS default Chrome user data dirs that must NEVER be opened directly."""
    candidates: list[Path] = []
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Google" / "Chrome" / "User Data")
        candidates.append(Path(local_app_data) / "Chromium" / "User Data")
        candidates.append(Path(local_app_data) / "Microsoft" / "Edge" / "User Data")
    home = Path.home()
    candidates.extend(
        [
            home / ".config" / "google-chrome",
            home / ".config" / "chromium",
            home / "Library" / "Application Support" / "Google" / "Chrome",
        ]
    )
    return [p.resolve() for p in candidates if p]


def validate_isolated_profile_dir(profile_dir: str | Path, allowed_root: Optional[Path] = None) -> Path:
    """Ensure the profile directory is isolated and NOT the user's default Chrome dir."""
    resolved = Path(profile_dir).resolve()
    for default_dir in _known_default_chrome_dirs():
        try:
            if resolved == default_dir or default_dir in resolved.parents:
                raise ProfileIsolationError(
                    f"Ditolak demi keamanan SingletonLock: tidak boleh memakai folder Chrome default user ({resolved}). "
                    "Gunakan folder terisolasi seperti profiles/acc_01/."
                )
        except OSError:
            continue

    if allowed_root is not None:
        root_resolved = allowed_root.resolve()
        if resolved != root_resolved and root_resolved not in resolved.parents:
            raise ProfileIsolationError(
                f"Folder profil harus berada di dalam {root_resolved}, dapat: {resolved}"
            )
    return resolved


def generate_consistent_fingerprint(
    account_id: str,
    *,
    locale: str = "id-ID",
    timezone_id: str = "Asia/Jakarta",
    default_viewport: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """Generate deterministic, consistent browser profile parameters per account_id."""
    digest = hashlib.sha256(account_id.encode("utf-8")).hexdigest()
    rng = random.Random(int(digest[:16], 16))
    width, height = rng.choice(VIEWPORT_PRESETS)
    if default_viewport and width == default_viewport.get("width") and height == default_viewport.get("height"):
        pass
    return {
        "profile_seed": digest[:12],
        "viewport": {"width": width, "height": height},
        "locale": locale,
        "timezone_id": timezone_id,
        "color_scheme": "light",
        "device_scale_factor": 1,
    }


def parse_proxy_string(proxy: Optional[str]) -> Optional[dict[str, str]]:
    """Parse proxy URI like http://user:pass@host:port into Playwright proxy dict."""
    if not proxy or not proxy.strip():
        return None
    raw = proxy.strip()
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    if not parsed.hostname or not parsed.port:
        raise ValueError(f"Format proxy tidak valid (butuh host:port): {proxy!r}")

    server = f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"
    result: dict[str, str] = {"server": server}
    if parsed.username:
        result["username"] = parsed.username
    if parsed.password:
        result["password"] = parsed.password
    return result


def check_profile_lock(profile_dir: Path) -> None:
    """Detect active Chromium SingletonLock files before launching."""
    for lock_name in ("SingletonLock", "lockfile"):
        lock_file = profile_dir / lock_name
        if lock_file.exists():
            # On Windows, Playwright/Chromium may leave a stale file only after crash;
            # on active runs it is locked or symlinked. Warn clearly.
            logger.warning(
                "File lock terdeteksi di %s. Pastikan tidak ada jendela Chromium lain yang memakai profil ini.",
                lock_file,
            )


def ensure_profile_meta(profile_dir: Path, account_id: str, fingerprint: dict[str, Any]) -> dict[str, Any]:
    """Persist consistent profile metadata inside the isolated profile directory."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    meta_path = profile_dir / PROFILE_META_FILENAME
    if meta_path.exists():
        try:
            stored = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(stored, dict) and stored.get("viewport"):
                return stored
        except (OSError, json.JSONDecodeError):
            pass

    meta = {
        "account_id": account_id,
        **fingerprint,
    }
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    return meta


async def capture_viewport_screenshot(page: Any, dest_path: Path) -> Path:
    """Capture visible viewport only (full_page=False) as required for proof uploads."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    await page.screenshot(path=str(dest_path), full_page=False, type="png")
    return dest_path


def cleanup_screenshots(
    *,
    db: Database,
    screenshots_dir: Path,
    auto_cleanup_verified: bool = True,
    retention_hours: int = 24,
) -> dict[str, int]:
    """Remove verified proof screenshots and stale temporary files."""
    removed_verified = 0
    removed_stale = 0

    if auto_cleanup_verified:
        for row in db.get_verified_uncleaned_screenshots():
            raw_path = row.get("screenshot_path")
            if not raw_path:
                continue
            file_path = Path(raw_path)
            try:
                if file_path.exists():
                    file_path.unlink()
                    removed_verified += 1
                db.mark_screenshot_cleaned(int(row["id"]), row["account_id"])
            except OSError as exc:
                logger.warning("Gagal menghapus screenshot %s: %s", file_path, exc)

    if screenshots_dir.exists() and retention_hours > 0:
        cutoff = time.time() - (retention_hours * 3600)
        for item in screenshots_dir.glob("*.png"):
            try:
                if item.stat().st_mtime < cutoff:
                    item.unlink()
                    removed_stale += 1
            except OSError as exc:
                logger.warning("Gagal menghapus screenshot lama %s: %s", item, exc)

    return {
        "removed_verified": removed_verified,
        "removed_stale": removed_stale,
    }


_CHROMIUM_DIR_RE = re.compile(r"^chromium-(\d+)$", re.IGNORECASE)


def find_existing_playwright_chromium() -> Optional[Path]:
    """Scan %LOCALAPPDATA%\\ms-playwright for an existing Chromium binary (newest revision first)."""
    roots: list[Path] = []
    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        roots.append(Path(local_app_data) / "ms-playwright")
    roots.append(Path.home() / "AppData" / "Local" / "ms-playwright")

    seen: set[Path] = set()
    candidates: list[tuple[int, Path]] = []

    for root in roots:
        try:
            root_resolved = root.resolve()
        except OSError:
            continue
        if root_resolved in seen or not root_resolved.is_dir():
            continue
        seen.add(root_resolved)

        for entry in root_resolved.iterdir():
            if not entry.is_dir():
                continue
            match = _CHROMIUM_DIR_RE.match(entry.name)
            if not match:
                continue
            rev = int(match.group(1))
            for rel in ("chrome-win64/chrome.exe", "chrome-win/chrome.exe"):
                exe = entry / rel
                if exe.is_file():
                    candidates.append((rev, exe))
                    break

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def find_system_chrome() -> Optional[Path]:
    """Detect regular Google Chrome installation on Windows/Linux/macOS."""
    candidates: list[Path] = []
    for env_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.getenv(env_var)
        if base:
            candidates.append(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe")

    candidates.extend(
        [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/usr/bin/google-chrome"),
            Path("/usr/bin/google-chrome-stable"),
        ]
    )

    for exe in candidates:
        try:
            if exe.is_file():
                return exe.resolve()
        except OSError:
            continue
    return None


def _ensure_automation_flags(launch_kwargs: dict[str, Any]) -> None:
    """Reduce basic automation banner/flags without altering unrelated args."""
    args = list(launch_kwargs.get("args") or [])
    flag = "--disable-blink-features=AutomationControlled"
    if not any(a.startswith("--disable-blink-features=") and "AutomationControlled" in a for a in args):
        args.append(flag)
    launch_kwargs["args"] = args

    ignore_args = list(launch_kwargs.get("ignore_default_args") or [])
    if "--enable-automation" not in ignore_args:
        ignore_args.append("--enable-automation")
    launch_kwargs["ignore_default_args"] = ignore_args


def _apply_viewport_mode(
    launch_kwargs: dict[str, Any],
    *,
    is_headless: bool,
    viewport: dict[str, Any],
    device_scale_factor: Any = 1,
) -> None:
    """Use native full window in headed mode and fixed viewport in headless mode."""
    args = list(launch_kwargs.get("args") or [])
    if not is_headless:
        launch_kwargs.pop("viewport", None)
        launch_kwargs.pop("device_scale_factor", None)
        launch_kwargs["no_viewport"] = True
        if "--start-maximized" not in args:
            args.append("--start-maximized")
        launch_kwargs["args"] = args
    else:
        launch_kwargs.pop("no_viewport", None)
        launch_kwargs["viewport"] = viewport
        launch_kwargs["device_scale_factor"] = device_scale_factor
        launch_kwargs["args"] = args


def apply_chromium_executable_fallback(pw: Any, launch_kwargs: dict[str, Any]) -> None:
    """Prioritize system Google Chrome, then fallback to existing Playwright Chromium."""
    if launch_kwargs.get("channel") or launch_kwargs.get("executable_path"):
        return

    system_chrome = find_system_chrome()
    if system_chrome is not None:
        launch_kwargs["channel"] = "chrome"
        logger.info("Memakai Google Chrome sistem (channel='chrome'): %s", system_chrome)
        return

    fallback_exe = find_existing_playwright_chromium()
    if fallback_exe is not None:
        launch_kwargs["executable_path"] = str(fallback_exe)
        logger.info(
            "Google Chrome sistem tidak ditemukan; fallback ke Chromium lokal: %s",
            fallback_exe,
        )
        return

    default_exe: Optional[Path] = None
    try:
        raw_exe = getattr(pw.chromium, "executable_path", None)
        if raw_exe:
            default_exe = Path(raw_exe)
    except Exception as exc:
        logger.debug("Tidak dapat membaca executable_path default Playwright: %s", exc)

    if default_exe and default_exe.is_file():
        logger.info("Memakai Chromium default Playwright: %s", default_exe)
        return

    launch_kwargs["channel"] = "chrome"
    logger.warning(
        "Google Chrome maupun Chromium lokal tidak ditemukan; tetap mencoba channel='chrome'."
    )


class BrowserManager:
    """Manages isolated Playwright Chromium persistent contexts."""

    def __init__(self, browser_config: BrowserConfig, profiles_root: Path) -> None:
        self.config = browser_config
        self.profiles_root = profiles_root.resolve()
        self.profiles_root.mkdir(parents=True, exist_ok=True)

    @asynccontextmanager
    async def open_context(
        self,
        account: dict[str, Any],
        *,
        headless: Optional[bool] = None,
    ) -> AsyncIterator[Any]:
        """Launch a persistent Chromium context isolated to one account profile."""
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise RuntimeError(
                "Playwright belum terpasang. Jalankan:\n"
                "  pip install playwright\n"
                "  python -m playwright install chromium"
            ) from exc

        account_id = account["id"]
        cdp_url = os.getenv("CHROME_CDP_URL", "").strip()
        if cdp_url:
            logger.info(
                "Menghubungkan ke jendela Chrome via CDP: account=%s url=%s",
                account_id,
                cdp_url,
            )
            async with async_playwright() as pw:
                browser = None
                created_context = False
                context = None
                try:
                    browser = await pw.chromium.connect_over_cdp(cdp_url)
                    if browser.contexts:
                        context = browser.contexts[0]
                    else:
                        context = await browser.new_context(
                            locale=self.config.default_locale,
                            timezone_id=self.config.default_timezone,
                        )
                        created_context = True
                    yield context
                finally:
                    if created_context and context is not None:
                        try:
                            await context.close()
                        except Exception as close_exc:
                            logger.debug("Gagal menutup CDP context baru %s: %s", account_id, close_exc)
                    if browser is not None:
                        try:
                            await browser.close()
                        except Exception as close_exc:
                            logger.debug("Gagal memutus koneksi CDP %s: %s", account_id, close_exc)
            return

        profile_dir = validate_isolated_profile_dir(
            account["profile_dir"],
            allowed_root=self.profiles_root,
        )
        profile_dir.mkdir(parents=True, exist_ok=True)
        check_profile_lock(profile_dir)

        fp = account.get("fingerprint") or generate_consistent_fingerprint(
            account_id,
            locale=self.config.default_locale,
            timezone_id=self.config.default_timezone,
            default_viewport=self.config.default_viewport.model_dump(),
        )
        meta = ensure_profile_meta(profile_dir, account_id, fp)

        is_headless = self.config.headless if headless is None else headless
        launch_kwargs: dict[str, Any] = {
            "user_data_dir": str(profile_dir),
            "headless": is_headless,
            "locale": meta.get("locale", self.config.default_locale),
            "timezone_id": meta.get("timezone_id", self.config.default_timezone),
            "color_scheme": meta.get("color_scheme", "light"),
            "accept_downloads": False,
            "args": list(self.config.extra_args),
            "slow_mo": self.config.slow_mo_ms,
        }
        _apply_viewport_mode(
            launch_kwargs,
            is_headless=is_headless,
            viewport=meta.get("viewport", self.config.default_viewport.model_dump()),
            device_scale_factor=meta.get("device_scale_factor", 1),
        )
        _ensure_automation_flags(launch_kwargs)

        if self.config.channel:
            launch_kwargs["channel"] = self.config.channel

        proxy_cfg = parse_proxy_string(account.get("proxy"))
        if proxy_cfg:
            launch_kwargs["proxy"] = proxy_cfg

        logger.info(
            "Membuka profil browser terisolasi: account=%s dir=%s headless=%s proxy=%s",
            account_id,
            profile_dir,
            launch_kwargs["headless"],
            bool(proxy_cfg),
        )

        async with async_playwright() as pw:
            context = None
            try:
                apply_chromium_executable_fallback(pw, launch_kwargs)
                context = await pw.chromium.launch_persistent_context(**launch_kwargs)
                yield context
            except Exception as exc:
                msg = str(exc)
                if "SingletonLock" in msg or "already in use" in msg.lower():
                    raise ProfileLockError(
                        f"Profil {profile_dir} sedang dipakai proses browser lain. "
                        "Tutup jendela tersebut lalu coba lagi."
                    ) from exc
                raise
            finally:
                if context is not None:
                    try:
                        await context.close()
                    except Exception as close_exc:
                        logger.debug("Gagal menutup context %s dengan mulus: %s", account_id, close_exc)

    @staticmethod
    async def get_primary_page(context: Any) -> Any:
        """Return the first existing page in a persistent context or create one."""
        pages = context.pages
        if pages:
            return pages[0]
        return await context.new_page()
