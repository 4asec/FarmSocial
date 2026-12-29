"""pr.social site adapter following the SiteAdapter contract.

All UI selectors and text markers are centralized in PR_SOCIAL_SELECTORS and
TEXT_PATTERNS at the top of this module so selector updates stay in one place.

Safety invariants:
- No automatic unfollow or unlike logic is implemented.
- CAPTCHA / challenge / logout states trigger fail-safe PAUSED + error screenshot.
- Dry-run stops BEFORE clicking final submit / confirm / upload actions.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

from adapters.base import (
    DiscoveredTask,
    SiteAdapter,
    StatusCheckResult,
    TaskExecutionResult,
    sanitize_filename_part,
)
from core.browser import capture_viewport_screenshot
from core.config import SiteConfig

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Centralized UI Selectors & Text Patterns (update here if pr.social UI shifts)
# ---------------------------------------------------------------------------
PR_SOCIAL_SELECTORS: dict[str, tuple[str, ...]] = {
    # 3-column layout: left (platform filters), center (task list), right (detail panel)
    "platform_filter_links": (
        "aside a[href*='net='], nav a[href*='net='], [role='navigation'] a[href*='net=']",
        "button[data-network], a[data-network]",
    ),
    "sort_controls": (
        "select:has(option:has-text('Bayaran'))",
        "button:has-text('Bayaran tertinggi')",
        "button:has-text('Urutkan')",
        "[role='combobox']",
    ),
    "task_cards": (
        "[data-testid*='task-card'], [data-task-id]",
        "main article, main [role='button'], main li",
        "[class*='task-card'], [class*='task-item'], [class*='TaskCard']",
    ),
    "detail_panel": (
        "[data-testid*='task-detail'], [class*='task-detail'], [class*='detail-panel']",
        "aside:last-of-type, main section:last-of-type",
    ),
    "start_buttons": (
        "button:has-text('Mulai')",
        "a:has-text('Mulai')",
        "button:has-text('Start')",
        "a:has-text('Start')",
    ),
    "target_links": (
        "a[href*='instagram.com']",
        "a[target='_blank'][href^='http']:not([href*='pr.social'])",
        "a[href^='http']:not([href*='pr.social'])",
    ),
    "confirm_buttons": (
        "button:has-text('Periksa follow saya')",
        "button:has-text('Periksa like saya')",
        "button:has-text('Periksa komentar saya')",
        "button:has-text('Periksa')",
        "button:has-text('Check my follow')",
        "button:has-text('Verify')",
    ),
    "upload_inputs": (
        "input[type='file']",
    ),
    "submit_proof_buttons": (
        "button:has-text('Kirim bukti')",
        "button:has-text('Kirim')",
        "button:has-text('Unggah')",
        "button:has-text('Submit')",
        "button:has-text('Send')",
        "button[type='submit']",
    ),
    "login_indicators": (
        "input[type='password']",
        "form[action*='login']",
        "a[href*='/login']:has-text('Masuk')",
        "button:has-text('Masuk')",
    ),
    # Target Instagram action selectors (strictly forward-only; never unfollow/unlike)
    "ig_follow_buttons": (
        "header button:text-is('Follow')",
        "header button:text-is('Ikuti')",
        "button:text-is('Follow')",
        "button:text-is('Ikuti')",
    ),
    "ig_like_buttons": (
        "main svg[aria-label='Like'], article svg[aria-label='Like']",
        "main svg[aria-label='Suka'], article svg[aria-label='Suka']",
    ),
    "ig_comment_box": (
        "textarea[placeholder*='comment' i]",
        "textarea[placeholder*='komentar' i]",
        "form textarea",
    ),
    "ig_comment_post_buttons": (
        "div[role='button']:text-is('Post')",
        "button:text-is('Post')",
        "div[role='button']:text-is('Kirim')",
        "button:text-is('Kirim')",
    ),
}

TEXT_PATTERNS: dict[str, Any] = {
    "auto_verify_markers": (
        "kami memeriksanya sendiri",
        "tangkapan layar tidak diperlukan",
        "tidak perlu tangkapan layar",
        "we check it ourselves",
        "screenshot is not required",
        "no screenshot required",
    ),
    "screenshot_proof_markers": (
        "unggah tangkapan layar",
        "kirim tangkapan layar",
        "upload tangkapan layar",
        "bukti tangkapan layar",
        "upload screenshot",
        "attach screenshot",
    ),
    "premium_markers": (
        "premium",
        "diperiksa manual",
        "tinjauan manual",
        "manual review",
    ),
    "review_status_markers": (
        "sedang ditinjau",
        "menunggu tinjauan",
        "menunggu verifikasi",
        "under review",
        "pending review",
        "berhasil dikirim",
    ),
    "already_following_markers": (
        "following",
        "mengikuti",
        "requested",
        "diminta",
        "unfollow",
        "berhenti mengikuti",
    ),
    "logout_url_tokens": (
        "/login",
        "/signin",
        "/sign-in",
        "/auth",
        "/register",
        "/masuk",
    ),
    "reward_re": re.compile(r"\$\s*(\d+(?:[.,]\d+)?)"),
    "start_reward_re": re.compile(r"mulai\s*[·•\-]?\s*\$\s*(\d+(?:[.,]\d+)?)", re.IGNORECASE),
    "countdown_re": re.compile(
        r"(?:periksa dalam|check in|verify in|tunggu)\s+(\d+)\s*(?:dtk|detik|s|sec)",
        re.IGNORECASE,
    ),
    "slots_ratio_re": re.compile(r"(\d+)\s*/\s*(\d+)"),
    "slots_left_re": re.compile(
        r"(?:sisa|remaining|left)\s*[:\-]?\s*(\d+)|\b(\d+)\s*(?:slot|tersisa)",
        re.IGNORECASE,
    ),
}

# Explicit action keyword mapping
_ACTION_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("comment", ("komentar", "comment", "komen", "balas")),
    ("like", ("suka", "like", "menyukai")),
    ("follow", ("ikuti", "follow", "pengikut")),
)


def _parse_reward(text: str) -> float:
    m = TEXT_PATTERNS["start_reward_re"].search(text) or TEXT_PATTERNS["reward_re"].search(text)
    if not m:
        return 0.0
    raw = m.group(1).replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _parse_slots_remaining(text: str) -> Optional[int]:
    """Return remaining slots if detectable, else None (unknown = treat as available)."""
    m_left = TEXT_PATTERNS["slots_left_re"].search(text)
    if m_left:
        val = m_left.group(1) or m_left.group(2)
        if val is not None:
            return int(val)

    m_ratio = TEXT_PATTERNS["slots_ratio_re"].search(text)
    if m_ratio:
        first, second = int(m_ratio.group(1)), int(m_ratio.group(2))
        if second > 0 and first <= second:
            return max(0, second - first)
    return None


def _infer_action_type(text: str) -> str:
    lower = text.lower()
    for action, keywords in _ACTION_KEYWORDS:
        if any(kw in lower for kw in keywords):
            return action
    return "inspect"


def _is_premium_task(text: str) -> bool:
    lower = text.lower()
    return any(marker in lower for marker in TEXT_PATTERNS["premium_markers"])


def _infer_verification_mode(text: str, has_file_input: bool = False) -> str:
    """Return 'auto', 'screenshot', or 'unknown' compatible with core/db.py."""
    lower = text.lower()
    if any(marker in lower for marker in TEXT_PATTERNS["auto_verify_markers"]):
        return "auto"
    if has_file_input or any(marker in lower for marker in TEXT_PATTERNS["screenshot_proof_markers"]):
        return "screenshot"
    return "unknown"


class PrSocialAdapter(SiteAdapter):
    """Adapter for pr.social Instagram micro-tasks."""

    site_key = "pr_social"

    def __init__(
        self,
        site_config: SiteConfig,
        screenshots_dir: Path,
        *,
        action_delay_range: tuple[float, float] = (4.0, 12.0),
    ) -> None:
        super().__init__(site_config, screenshots_dir, action_delay_range=action_delay_range)
        extra = site_config.extra or {}
        self.skip_premium_manual_review = bool(extra.get("skip_premium_manual_review", True))
        self.default_platform = str(site_config.default_network or "instagram").strip().lower()
        self.sort_order = str(site_config.sort_order or "Bayaran tertinggi").strip()

    @staticmethod
    def _parse_raw_meta(task: dict[str, Any]) -> dict[str, Any]:
        raw = task.get("raw_meta")
        if isinstance(raw, dict):
            return raw
        raw_json = task.get("raw_meta_json")
        if isinstance(raw_json, str) and raw_json.strip():
            try:
                parsed = json.loads(raw_json)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        return {}

    def _proof_screenshot_path(self, account_id: str, task_id: Any) -> Path:
        """Proof screenshot location: screenshots/<account_id>/<task_id>.png."""
        safe_acc = sanitize_filename_part(account_id, "account")
        safe_task = sanitize_filename_part(str(task_id), "task")
        folder = self.screenshots_dir / safe_acc
        folder.mkdir(parents=True, exist_ok=True)
        return folder / f"{safe_task}.png"

    async def _detect_pr_social_logout(self, page: Any) -> Optional[str]:
        base_reason = await self.detect_logged_out(
            page,
            extra_url_tokens=list(TEXT_PATTERNS["logout_url_tokens"]),
        )
        if base_reason:
            return base_reason

        for selector in PR_SOCIAL_SELECTORS["login_indicators"]:
            try:
                loc = page.locator(selector)
                if await loc.count() > 0 and await loc.first.is_visible():
                    return f"Indikator belum login terdeteksi: {selector}"
            except Exception:
                continue
        return None

    async def _ensure_tasks_page(self, page: Any) -> Any:
        target_url = self.site_config.tasks_url or f"{self.site_config.base_url.rstrip('/')}/tasks?net={self.default_platform}"
        timeout_ms = int(self.site_config.verification_timeout_sec * 1000)
        response = await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
        await page.wait_for_timeout(1200)
        return response

    async def _apply_sort_order(self, page: Any) -> None:
        """Best-effort attempt to sort the middle task list by 'Bayaran tertinggi'."""
        if not self.sort_order:
            return
        for selector in PR_SOCIAL_SELECTORS["sort_controls"]:
            try:
                ctrl = page.locator(selector).first
                if await ctrl.count() == 0 or not await ctrl.is_visible():
                    continue
                tag = await ctrl.evaluate("el => el.tagName.toLowerCase()")
                if tag == "select":
                    await ctrl.select_option(label=self.sort_order)
                    await page.wait_for_timeout(800)
                    return
                await ctrl.click()
                await page.wait_for_timeout(400)
                opt = page.get_by_text(self.sort_order, exact=False).first
                if await opt.count() > 0 and await opt.is_visible():
                    await opt.click()
                    await page.wait_for_timeout(800)
                    return
            except Exception as exc:
                logger.debug("Sort control %s dilewati: %s", selector, exc)

    async def _find_task_card_locator(self, page: Any) -> Optional[Any]:
        for selector in PR_SOCIAL_SELECTORS["task_cards"]:
            try:
                loc = page.locator(selector)
                count = await loc.count()
                if count > 0:
                    # Prefer selector whose items actually contain a dollar reward
                    sample_text = (await loc.first.inner_text() or "").strip()
                    if "$" in sample_text or count >= 2:
                        return loc
            except Exception:
                continue
        return None

    async def _get_detail_panel_text(self, page: Any) -> tuple[str, bool]:
        has_file_input = False
        for upload_sel in PR_SOCIAL_SELECTORS["upload_inputs"]:
            try:
                if await page.locator(upload_sel).count() > 0:
                    has_file_input = True
                    break
            except Exception:
                pass

        for selector in PR_SOCIAL_SELECTORS["detail_panel"]:
            try:
                panel = page.locator(selector).last
                if await panel.count() > 0 and await panel.is_visible():
                    txt = (await panel.inner_text() or "").strip()
                    if txt:
                        return txt, has_file_input
            except Exception:
                continue

        try:
            body_text = (await page.inner_text("body") or "")[:6000]
            return body_text, has_file_input
        except Exception:
            return "", has_file_input

    async def _find_first_visible(self, page: Any, selectors: tuple[str, ...]) -> Optional[Any]:
        for selector in selectors:
            try:
                loc = page.locator(selector)
                count = await loc.count()
                for idx in range(min(count, 5)):
                    item = loc.nth(idx)
                    if await item.is_visible():
                        return item
            except Exception:
                continue
        return None

    async def _extract_target_url(self, page: Any, task: dict[str, Any]) -> Optional[str]:
        existing = task.get("target_url")
        if isinstance(existing, str) and existing.startswith("http") and "pr.social" not in existing:
            return existing

        for selector in PR_SOCIAL_SELECTORS["target_links"]:
            try:
                loc = page.locator(selector)
                count = await loc.count()
                for idx in range(min(count, 10)):
                    item = loc.nth(idx)
                    href = await item.get_attribute("href")
                    if href and "pr.social" not in href:
                        return urljoin(self.site_config.base_url, href)
            except Exception:
                continue
        return None

    async def _wait_for_countdown(self, page: Any, max_wait_sec: int) -> None:
        """Wait until any 'Periksa dalam ... dtk' countdown completes."""
        deadline = time.monotonic() + max(5, max_wait_sec)
        while time.monotonic() < deadline:
            panel_text, _ = await self._get_detail_panel_text(page)
            match = TEXT_PATTERNS["countdown_re"].search(panel_text)
            if not match:
                return
            remaining = int(match.group(1))
            sleep_for = min(max(remaining, 1) + 0.5, 5.0)
            logger.info("Menunggu countdown verifikasi pr.social: ~%ds tersisa", remaining)
            await asyncio.sleep(sleep_for)

    async def _perform_instagram_action(
        self,
        target_page: Any,
        action_type: str,
        *,
        comment_text: Optional[str] = None,
    ) -> tuple[bool, str]:
        """Execute forward-only social action on target tab (NO unfollow / NO unlike)."""
        await self.human_delay(1.5, 3.5)

        if action_type == "follow":
            btn = await self._find_first_visible(target_page, PR_SOCIAL_SELECTORS["ig_follow_buttons"])
            if not btn:
                # Check if already following (never unfollow!)
                body_sample = ""
                try:
                    body_sample = (await target_page.inner_text("header") or "").lower()
                except Exception:
                    pass
                if any(m in body_sample for m in TEXT_PATTERNS["already_following_markers"]):
                    return True, "Sudah berstatus Following/Mengikuti (tidak ada aksi unfollow)."
                return False, "Tombol Follow/Ikuti tidak ditemukan pada tab target."

            label = (await btn.inner_text() or "").strip().lower()
            if any(m in label for m in TEXT_PATTERNS["already_following_markers"]):
                return True, f"Sudah berstatus {label!r} (dilewati, tidak unfollow)."

            await btn.click()
            await self.human_delay(1.5, 3.0)
            return True, "Klik tombol Follow/Ikuti berhasil."

        if action_type == "like":
            # Only click SVG labeled Like/Suka; NEVER click Unlike/Batal suka
            icon = await self._find_first_visible(target_page, PR_SOCIAL_SELECTORS["ig_like_buttons"])
            if not icon:
                return False, "Tombol Like/Suka tidak ditemukan (mungkin sudah di-like; tidak unlike)."
            try:
                aria = (await icon.get_attribute("aria-label") or "").strip().lower()
                if aria not in ("like", "suka"):
                    return True, f"Status tombol {aria!r} (dilewati, tidak unlike)."
                parent_btn = icon.locator("xpath=ancestor::*[@role='button' or self::button][1]")
                if await parent_btn.count() > 0:
                    await parent_btn.first.click()
                else:
                    await icon.click()
                await self.human_delay(1.2, 2.5)
                return True, "Klik tombol Like/Suka berhasil."
            except Exception as exc:
                return False, f"Gagal klik tombol Like/Suka: {exc}"

        if action_type == "comment":
            if not comment_text:
                return False, "Tugas comment memerlukan teks komentar eksplisit (tidak mengarang komentar)."
            box = await self._find_first_visible(target_page, PR_SOCIAL_SELECTORS["ig_comment_box"])
            if not box:
                return False, "Kolom komentar tidak ditemukan pada tab target."
            await box.click()
            await self.human_delay(0.8, 1.8)
            await box.fill(comment_text)
            await self.human_delay(1.0, 2.0)
            post_btn = await self._find_first_visible(target_page, PR_SOCIAL_SELECTORS["ig_comment_post_buttons"])
            if not post_btn:
                return False, "Tombol Post komentar tidak ditemukan."
            await post_btn.click()
            await self.human_delay(1.5, 3.0)
            return True, "Komentar dikirim."

        return True, f"Inspeksi halaman target ({action_type}) selesai."

    async def _check_review_status(self, page: Any) -> bool:
        panel_text, _ = await self._get_detail_panel_text(page)
        lower = panel_text.lower()
        return any(marker in lower for marker in TEXT_PATTERNS["review_status_markers"])

    # ------------------------------------------------------------------
    # SiteAdapter interface
    # ------------------------------------------------------------------
    async def check_status(self, page: Any, account: dict[str, Any]) -> StatusCheckResult:
        account_id = account["id"]
        try:
            response = await self._ensure_tasks_page(page)
        except Exception as exc:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, "pr_social_load_error", subdir="errors"),
            )
            return StatusCheckResult(
                status="error",
                message=f"Gagal memuat pr.social: {exc}",
                url=getattr(page, "url", None),
                screenshot_path=shot,
            )

        current_url = getattr(page, "url", self.site_config.tasks_url)
        http_status = response.status if response is not None else None

        captcha_reason = await self.detect_captcha(page)
        if captcha_reason:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, "pr_social_captcha", subdir="errors"),
            )
            return StatusCheckResult(
                status="captcha",
                message=captcha_reason,
                url=current_url,
                screenshot_path=shot,
            )

        logout_reason = await self._detect_pr_social_logout(page)
        if logout_reason:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, "pr_social_logged_out", subdir="errors"),
            )
            return StatusCheckResult(
                status="logged_out",
                message=logout_reason,
                url=current_url,
                screenshot_path=shot,
            )

        if http_status is not None and http_status >= 400:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"pr_social_http_{http_status}", subdir="errors"),
            )
            return StatusCheckResult(
                status="error",
                message=f"HTTP {http_status} dari pr.social ({current_url})",
                url=current_url,
                screenshot_path=shot,
            )

        return StatusCheckResult(
            status="ready",
            message=f"Sesi pr.social aktif ({current_url})",
            url=current_url,
        )

    async def fetch_tasks(
        self,
        page: Any,
        account: dict[str, Any],
        *,
        limit: int = 10,
    ) -> list[DiscoveredTask]:
        account_id = account["id"]
        tasks_url = self.site_config.tasks_url
        if "pr.social/tasks" not in (getattr(page, "url", "") or "").lower():
            await self._ensure_tasks_page(page)

        await self._apply_sort_order(page)

        cards = await self._find_task_card_locator(page)
        if not cards:
            logger.info("[%s] Tidak menemukan kartu tugas di halaman pr.social.", account_id)
            return []

        total = min(await cards.count(), 40)
        discovered: list[DiscoveredTask] = []

        for idx in range(total):
            card = cards.nth(idx)
            try:
                if not await card.is_visible():
                    continue
                text = (await card.inner_text() or "").strip()
                if not text or len(text) < 4:
                    continue

                reward = _parse_reward(text)
                if reward < float(self.site_config.min_reward_usd or 0.0):
                    continue

                is_premium = _is_premium_task(text)
                if self.skip_premium_manual_review and is_premium:
                    logger.debug("[%s] Melewati tugas Premium (manual review): %s", account_id, text[:60])
                    continue

                slots_left = _parse_slots_remaining(text)
                if slots_left is not None and slots_left <= 0:
                    continue

                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                title = lines[0][:120] if lines else f"pr.social task #{idx + 1}"
                action_type = _infer_action_type(text)
                ver_mode = _infer_verification_mode(text)

                raw_id = await card.get_attribute("data-task-id") or await card.get_attribute("data-id")
                if raw_id:
                    ext_id = f"pr_{sanitize_filename_part(raw_id, 'task')}"
                else:
                    digest = hashlib.sha1(
                        f"pr_social|{action_type}|{title}|{reward:.4f}".encode("utf-8")
                    ).hexdigest()[:12]
                    ext_id = f"pr_{digest}"

                target_href = None
                try:
                    link = card.locator("a[href^='http']").first
                    if await link.count() > 0:
                        href = await link.get_attribute("href")
                        if href and "pr.social" not in href:
                            target_href = href
                except Exception:
                    pass

                discovered.append(
                    DiscoveredTask(
                        external_id=ext_id,
                        title=title,
                        platform=self.default_platform,
                        target_url=target_href or tasks_url,
                        action_type=action_type,
                        reward_usd=reward,
                        verification_mode=ver_mode,
                        raw_meta={
                            "card_index": idx,
                            "is_premium": is_premium,
                            "slots_remaining": slots_left,
                            "snippet": text[:300],
                        },
                    )
                )
            except Exception as exc:
                logger.debug("[%s] Gagal mem-parsing kartu tugas #%d: %s", account_id, idx, exc)

        # Prioritize regular tasks with slots > 0 and highest reward first
        discovered.sort(
            key=lambda t: (
                bool(t.raw_meta.get("is_premium", False)),
                -(1 if (t.raw_meta.get("slots_remaining") is None or t.raw_meta.get("slots_remaining", 0) > 0) else 0),
                -t.reward_usd,
            )
        )
        return discovered[:limit]

    async def execute_task(
        self,
        page: Any,
        account: dict[str, Any],
        task: dict[str, Any],
        *,
        dry_run: bool = False,
        mode: Optional[str] = None,
    ) -> TaskExecutionResult:
        started = time.monotonic()
        account_id = account["id"]
        task_id = task.get("id", task.get("external_id", "task"))
        meta = self._parse_raw_meta(task)
        action_type = str(task.get("action_type") or _infer_action_type(task.get("title", ""))).lower()

        logger.info(
            "[%s] pr_social execute task=%s action=%s reward=$%.4f dry_run=%s",
            account_id,
            task_id,
            action_type,
            float(task.get("reward_usd") or 0.0),
            dry_run,
        )

        # Ensure we are on tasks page and session is healthy
        if "pr.social/tasks" not in (getattr(page, "url", "") or "").lower():
            await self._ensure_tasks_page(page)

        captcha_reason = await self.detect_captcha(page)
        if captcha_reason:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_captcha", subdir="errors"),
            )
            return TaskExecutionResult(
                status="needs_manual",
                verification_mode="unknown",
                screenshot_path=shot,
                error_message=captcha_reason,
                captcha_detected=True,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        logout_reason = await self._detect_pr_social_logout(page)
        if logout_reason:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_logout", subdir="errors"),
            )
            return TaskExecutionResult(
                status="needs_manual",
                verification_mode="unknown",
                screenshot_path=shot,
                error_message=logout_reason,
                logged_out=True,
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # Select the matching task card in the center column
        title = str(task.get("title") or "").strip()
        selected_card = False
        if title:
            try:
                match_card = page.get_by_text(title[:40], exact=False).first
                if await match_card.count() > 0 and await match_card.is_visible():
                    await match_card.click()
                    await page.wait_for_timeout(800)
                    selected_card = True
            except Exception:
                pass
        if not selected_card:
            cards = await self._find_task_card_locator(page)
            card_idx = int(meta.get("card_index", 0))
            if cards and await cards.count() > card_idx:
                await cards.nth(card_idx).click()
                await page.wait_for_timeout(800)

        panel_text, has_file_input = await self._get_detail_panel_text(page)
        if self.skip_premium_manual_review and _is_premium_task(panel_text):
            return TaskExecutionResult(
                status="skipped",
                verification_mode="unknown",
                detail="Tugas Premium (tinjauan manual) dilewati sesuai skip_premium_manual_review.",
                error_message="premium_manual_review",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # Detect verification mode from detail panel
        detected_mode = _infer_verification_mode(panel_text, has_file_input=has_file_input)
        if mode in ("auto_verify", "screenshot_proof"):
            effective_mode = mode
        elif detected_mode == "auto":
            effective_mode = "auto_verify"
        elif detected_mode == "screenshot":
            effective_mode = "screenshot_proof"
        elif task.get("verification_mode") == "auto":
            effective_mode = "auto_verify"
        else:
            effective_mode = "screenshot_proof"

        db_ver_mode = "auto" if effective_mode == "auto_verify" else "screenshot"
        start_btn = await self._find_first_visible(page, PR_SOCIAL_SELECTORS["start_buttons"])
        target_url = await self._extract_target_url(page, task)

        # DRY-RUN: stop BEFORE clicking Mulai/submit/confirm/upload
        if dry_run:
            shot_path = self.build_screenshot_path(account_id, f"pr_dryrun_task{task_id}")
            shot = await self.safe_screenshot(page, shot_path)
            detail = (
                f"[DRY-RUN] mode={effective_mode} action={action_type} "
                f"start_btn={'found' if start_btn else 'missing'} "
                f"target_url={target_url or '-'} file_input={has_file_input} "
                f"(berhenti sebelum submit/konfirmasi/upload final)"
            )
            logger.info("[%s] %s", account_id, detail)
            return TaskExecutionResult(
                status="skipped",
                verification_mode=db_ver_mode,
                screenshot_path=shot,
                detail=detail,
                error_message="dry-run",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # Live mode: click 'Mulai' to open task panel / reveal target link & form
        if start_btn:
            await self.human_delay(1.0, 2.5)
            await start_btn.click()
            await page.wait_for_timeout(1200)
            panel_text, has_file_input = await self._get_detail_panel_text(page)
            target_url = await self._extract_target_url(page, task) or target_url
            detected_after = _infer_verification_mode(panel_text, has_file_input=has_file_input)
            if detected_after == "auto":
                effective_mode = "auto_verify"
                db_ver_mode = "auto"
            elif detected_after == "screenshot":
                effective_mode = "screenshot_proof"
                db_ver_mode = "screenshot"

        if not target_url or "pr.social" in target_url:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_no_target", subdir="errors"),
            )
            return TaskExecutionResult(
                status="failed",
                verification_mode=db_ver_mode,
                screenshot_path=shot,
                error_message="URL target eksternal tidak ditemukan setelah klik Mulai.",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # Open target URL in a new tab inside the SAME persistent context
        context = page.context
        target_page = await context.new_page()
        proof_path: Optional[Path] = None
        action_ok = False
        action_detail = ""
        try:
            timeout_ms = int(self.site_config.verification_timeout_sec * 1000)
            await target_page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            await target_page.wait_for_timeout(max(2, int(self.site_config.auto_verify_open_target_sec)) * 1000)

            target_captcha = await self.detect_captcha(target_page)
            if target_captcha:
                shot = await self.safe_screenshot(
                    target_page,
                    self.build_screenshot_path(account_id, f"task{task_id}_target_captcha", subdir="errors"),
                )
                return TaskExecutionResult(
                    status="needs_manual",
                    verification_mode=db_ver_mode,
                    screenshot_path=shot,
                    error_message=f"CAPTCHA di tab target: {target_captcha}",
                    captcha_detected=True,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

            target_logout = await self.detect_logged_out(target_page)
            if target_logout:
                shot = await self.safe_screenshot(
                    target_page,
                    self.build_screenshot_path(account_id, f"task{task_id}_target_logout", subdir="errors"),
                )
                return TaskExecutionResult(
                    status="needs_manual",
                    verification_mode=db_ver_mode,
                    screenshot_path=shot,
                    error_message=f"Sesi target logout: {target_logout}",
                    logged_out=True,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

            comment_text = meta.get("comment_text") or self.site_config.extra.get("default_comment")
            action_ok, action_detail = await self._perform_instagram_action(
                target_page,
                action_type,
                comment_text=str(comment_text) if comment_text else None,
            )
            if not action_ok:
                shot = await self.safe_screenshot(
                    target_page,
                    self.build_screenshot_path(account_id, f"task{task_id}_action_fail", subdir="errors"),
                )
                return TaskExecutionResult(
                    status="needs_manual" if action_type == "comment" else "failed",
                    verification_mode=db_ver_mode,
                    screenshot_path=shot,
                    error_message=action_detail,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

            if effective_mode == "screenshot_proof":
                proof_path = self._proof_screenshot_path(account_id, task_id)
                await capture_viewport_screenshot(target_page, proof_path)
                logger.info("[%s] Screenshot bukti disimpan: %s", account_id, proof_path)
        finally:
            try:
                await target_page.close()
            except Exception:
                pass
            try:
                await page.bring_to_front()
            except Exception:
                pass

        # Return to pr.social tab and finalize submission
        if effective_mode == "auto_verify":
            await self._wait_for_countdown(page, self.site_config.verification_timeout_sec)
            confirm_btn = await self._find_first_visible(page, PR_SOCIAL_SELECTORS["confirm_buttons"])
            if not confirm_btn:
                shot = await self.safe_screenshot(
                    page,
                    self.build_screenshot_path(account_id, f"task{task_id}_no_confirm", subdir="errors"),
                )
                return TaskExecutionResult(
                    status="failed",
                    verification_mode="auto",
                    screenshot_path=shot,
                    error_message="Tombol konfirmasi auto_verify tidak ditemukan setelah countdown.",
                    detail=action_detail,
                    duration_ms=int((time.monotonic() - started) * 1000),
                )

            await self.human_delay(1.0, 2.0)
            await confirm_btn.click()
            await page.wait_for_timeout(1500)
            in_review = await self._check_review_status(page)
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"pr_auto_task{task_id}"),
            )
            return TaskExecutionResult(
                status="verified" if in_review else "completed",
                verification_mode="auto",
                screenshot_path=shot,
                detail=f"[AUTO_VERIFY] {action_detail} | review_confirmed={in_review}",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # Mode B: screenshot_proof upload & submit
        if not proof_path or not proof_path.is_file():
            return TaskExecutionResult(
                status="failed",
                verification_mode="screenshot",
                error_message="File screenshot bukti tidak tersedia untuk diunggah.",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        upload_input = page.locator(PR_SOCIAL_SELECTORS["upload_inputs"][0]).first
        if await upload_input.count() == 0:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_no_upload", subdir="errors"),
            )
            return TaskExecutionResult(
                status="failed",
                verification_mode="screenshot",
                screenshot_path=shot,
                error_message="Input upload screenshot (input[type='file']) tidak ditemukan.",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        await upload_input.set_input_files(str(proof_path))
        await self.human_delay(1.0, 2.0)

        submit_btn = await self._find_first_visible(page, PR_SOCIAL_SELECTORS["submit_proof_buttons"])
        if not submit_btn:
            return TaskExecutionResult(
                status="failed",
                verification_mode="screenshot",
                screenshot_path=str(proof_path),
                error_message="Tombol kirim bukti screenshot tidak ditemukan.",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        await submit_btn.click()
        await page.wait_for_timeout(1500)
        in_review = await self._check_review_status(page)
        return TaskExecutionResult(
            status="verified" if in_review else "completed",
            verification_mode="screenshot",
            screenshot_path=str(proof_path),
            detail=f"[SCREENSHOT_PROOF] {action_detail} | upload={proof_path.name} | review_confirmed={in_review}",
            duration_ms=int((time.monotonic() - started) * 1000),
        )
