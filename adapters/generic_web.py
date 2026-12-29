"""Generic web page inspection adapter supporting auto_verify, screenshot_proof, and dry_run."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin

from adapters.base import (
    DiscoveredTask,
    SiteAdapter,
    StatusCheckResult,
    TaskExecutionResult,
)
from core.config import SiteConfig

logger = logging.getLogger(__name__)

VALID_MODES = ("auto_verify", "screenshot_proof", "dry_run")


class GenericWebAdapter(SiteAdapter):
    """Template adapter for inspecting generic web pages safely."""

    site_key = "generic_web"

    def __init__(
        self,
        site_config: SiteConfig,
        screenshots_dir: Path,
        *,
        action_delay_range: tuple[float, float] = (1.5, 4.0),
    ) -> None:
        super().__init__(site_config, screenshots_dir, action_delay_range=action_delay_range)
        default_mode = str(site_config.extra.get("default_mode", "screenshot_proof")).strip().lower()
        self.default_mode = default_mode if default_mode in VALID_MODES else "screenshot_proof"

    def _resolve_mode(self, mode: Optional[str], *, dry_run: bool) -> str:
        if dry_run:
            return "dry_run"
        candidate = (mode or self.default_mode).strip().lower()
        if candidate in VALID_MODES:
            return candidate
        return "screenshot_proof"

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

    async def check_status(self, page: Any, account: dict[str, Any]) -> StatusCheckResult:
        target_url = self.site_config.tasks_url or self.site_config.base_url
        account_id = account["id"]
        timeout_ms = int(self.site_config.verification_timeout_sec * 1000)

        try:
            response = await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            await page.wait_for_timeout(800)
        except Exception as exc:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, "status_error", subdir="errors"),
            )
            return StatusCheckResult(
                status="error",
                message=f"Gagal memuat {target_url}: {exc}",
                url=getattr(page, "url", None),
                screenshot_path=shot,
            )

        http_status = response.status if response is not None else None
        current_url = getattr(page, "url", target_url)

        captcha_reason = await self.detect_captcha(page)
        if captcha_reason:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, "captcha", subdir="errors"),
            )
            return StatusCheckResult(
                status="captcha",
                message=captcha_reason,
                url=current_url,
                screenshot_path=shot,
            )

        extra_logout = self.site_config.extra.get("logout_url_patterns")
        logout_tokens = extra_logout if isinstance(extra_logout, list) else None
        logout_reason = await self.detect_logged_out(page, extra_url_tokens=logout_tokens)
        if logout_reason:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, "logged_out", subdir="errors"),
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
                self.build_screenshot_path(account_id, f"http_{http_status}", subdir="errors"),
            )
            return StatusCheckResult(
                status="error",
                message=f"HTTP status {http_status} saat memeriksa {target_url}",
                url=current_url,
                screenshot_path=shot,
            )

        title = ""
        try:
            title = (await page.title() or "").strip()
        except Exception:
            pass

        return StatusCheckResult(
            status="ready",
            message=f"Halaman siap ({title or current_url})",
            url=current_url,
        )

    async def fetch_tasks(
        self,
        page: Any,
        account: dict[str, Any],
        *,
        limit: int = 10,
    ) -> list[DiscoveredTask]:
        extra = self.site_config.extra or {}
        tasks: list[DiscoveredTask] = []
        db_mode = "auto" if self.default_mode == "auto_verify" else "screenshot"

        task_selector = extra.get("task_selectors")
        if isinstance(task_selector, str) and task_selector.strip():
            tasks_url = self.site_config.tasks_url or self.site_config.base_url
            if (getattr(page, "url", "") or "").rstrip("/") != tasks_url.rstrip("/"):
                timeout_ms = int(self.site_config.verification_timeout_sec * 1000)
                await page.goto(tasks_url, wait_until="domcontentloaded", timeout=timeout_ms)
                await page.wait_for_timeout(800)

            locator = page.locator(task_selector)
            count = min(await locator.count(), max(limit, 1))
            for idx in range(count):
                item = locator.nth(idx)
                try:
                    text = (await item.inner_text() or "").strip().splitlines()
                    title = text[0][:120] if text else f"Inspect item #{idx + 1}"
                    href = await item.get_attribute("href")
                    resolved_url = urljoin(tasks_url, href) if href else tasks_url
                    ext_key = hashlib.sha1(f"{resolved_url}|{title}".encode("utf-8")).hexdigest()[:12]
                    tasks.append(
                        DiscoveredTask(
                            external_id=f"web_{ext_key}",
                            title=title,
                            platform=self.site_config.default_network or "web",
                            target_url=resolved_url,
                            action_type="inspect",
                            reward_usd=float(self.site_config.min_reward_usd or 0.0),
                            verification_mode=db_mode,
                            raw_meta={
                                "mode": self.default_mode,
                                "source_selector": task_selector,
                                "index": idx,
                            },
                        )
                    )
                except Exception as exc:
                    logger.debug("Melewati item selector #%d: %s", idx, exc)

        if tasks:
            return tasks[:limit]

        seed_urls = extra.get("seed_urls")
        urls: list[str] = []
        if isinstance(seed_urls, list) and seed_urls:
            urls = [str(u).strip() for u in seed_urls if str(u).strip()]
        else:
            fallback_url = self.site_config.tasks_url or self.site_config.base_url
            if fallback_url:
                urls = [fallback_url]

        for url in urls[:limit]:
            ext_key = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
            tasks.append(
                DiscoveredTask(
                    external_id=f"inspect_{ext_key}",
                    title=f"Inspect {url}",
                    platform=self.site_config.default_network or "web",
                    target_url=url,
                    action_type="inspect",
                    reward_usd=float(self.site_config.min_reward_usd or 0.0),
                    verification_mode=db_mode,
                    raw_meta={
                        "mode": self.default_mode,
                        "seed": True,
                    },
                )
            )

        return tasks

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
        effective_mode = self._resolve_mode(mode or meta.get("mode"), dry_run=dry_run)
        target_url = task.get("target_url") or self.site_config.tasks_url or self.site_config.base_url
        timeout_ms = int(self.site_config.verification_timeout_sec * 1000)

        logger.info(
            "[%s] Menjalankan task=%s mode=%s url=%s",
            account_id,
            task_id,
            effective_mode,
            target_url,
        )

        try:
            response = await page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            wait_sec = max(1, int(self.site_config.auto_verify_open_target_sec))
            await page.wait_for_timeout(wait_sec * 1000)
        except Exception as exc:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_nav_error", subdir="errors"),
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return TaskExecutionResult(
                status="failed",
                verification_mode="auto" if effective_mode == "auto_verify" else "screenshot",
                screenshot_path=shot,
                error_message=f"Gagal membuka URL tugas {target_url}: {exc}",
                duration_ms=elapsed_ms,
            )

        http_status = response.status if response is not None else None
        current_url = getattr(page, "url", target_url)

        captcha_reason = await self.detect_captcha(page)
        if captcha_reason:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_captcha", subdir="errors"),
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return TaskExecutionResult(
                status="needs_manual",
                verification_mode="screenshot",
                screenshot_path=shot,
                error_message=captcha_reason,
                captcha_detected=True,
                duration_ms=elapsed_ms,
            )

        extra_logout = self.site_config.extra.get("logout_url_patterns")
        logout_tokens = extra_logout if isinstance(extra_logout, list) else None
        logout_reason = await self.detect_logged_out(page, extra_url_tokens=logout_tokens)
        if logout_reason:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_logout", subdir="errors"),
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return TaskExecutionResult(
                status="needs_manual",
                verification_mode="screenshot",
                screenshot_path=shot,
                error_message=logout_reason,
                logged_out=True,
                duration_ms=elapsed_ms,
            )

        if http_status is not None and http_status >= 400:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_http{http_status}", subdir="errors"),
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return TaskExecutionResult(
                status="failed",
                verification_mode="auto" if effective_mode == "auto_verify" else "screenshot",
                screenshot_path=shot,
                error_message=f"HTTP {http_status} pada {current_url}",
                duration_ms=elapsed_ms,
            )

        title = ""
        try:
            title = (await page.title() or "").strip()
        except Exception:
            pass

        verify_selector = meta.get("verify_selector") or self.site_config.extra.get("verify_selector")
        submit_selector = meta.get("submit_selector") or self.site_config.extra.get("submit_selector")

        if effective_mode == "dry_run":
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"dryrun_task{task_id}"),
            )
            verify_note = ""
            if isinstance(verify_selector, str) and verify_selector.strip():
                found = await page.locator(verify_selector).count()
                verify_note = f", verify_selector={verify_selector!r} count={found}"
            submit_note = ""
            if isinstance(submit_selector, str) and submit_selector.strip():
                submit_found = await page.locator(submit_selector).count()
                submit_note = f", submit_selector={submit_selector!r} count={submit_found} (tidak diklik)"
            elapsed_ms = int((time.monotonic() - started) * 1000)
            detail = f"[DRY-RUN] title={title!r} url={current_url} http={http_status}{verify_note}{submit_note}"
            logger.info("[%s] %s", account_id, detail)
            return TaskExecutionResult(
                status="skipped",
                verification_mode="screenshot",
                screenshot_path=shot,
                detail=detail,
                error_message="dry-run",
                duration_ms=elapsed_ms,
            )

        if effective_mode == "auto_verify":
            verified = True
            verify_detail = f"HTTP {http_status or 'OK'} title={title!r}"
            if isinstance(verify_selector, str) and verify_selector.strip():
                count = await page.locator(verify_selector).count()
                verified = count > 0
                verify_detail += f" selector={verify_selector!r} count={count}"

            if not verified:
                shot = await self.safe_screenshot(
                    page,
                    self.build_screenshot_path(account_id, f"task{task_id}_verify_fail", subdir="errors"),
                )
                elapsed_ms = int((time.monotonic() - started) * 1000)
                return TaskExecutionResult(
                    status="failed",
                    verification_mode="auto",
                    screenshot_path=shot,
                    error_message=f"Auto-verify gagal: {verify_detail}",
                    detail=verify_detail,
                    duration_ms=elapsed_ms,
                )

            if isinstance(submit_selector, str) and submit_selector.strip():
                btn = page.locator(submit_selector).first
                if await btn.count() > 0 and await btn.is_visible():
                    await self.human_delay()
                    await btn.click()
                    await page.wait_for_timeout(1000)
                    verify_detail += f" clicked={submit_selector!r}"

            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"auto_task{task_id}"),
            )
            elapsed_ms = int((time.monotonic() - started) * 1000)
            return TaskExecutionResult(
                status="verified",
                verification_mode="auto",
                screenshot_path=shot,
                detail=f"[AUTO_VERIFY] {verify_detail}",
                duration_ms=elapsed_ms,
            )

        # Default: screenshot_proof mode
        shot = await self.safe_screenshot(
            page,
            self.build_screenshot_path(account_id, f"proof_task{task_id}"),
        )
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if not shot:
            return TaskExecutionResult(
                status="failed",
                verification_mode="screenshot",
                error_message="Gagal mengambil screenshot bukti",
                duration_ms=elapsed_ms,
            )

        return TaskExecutionResult(
            status="completed",
            verification_mode="screenshot",
            screenshot_path=shot,
            detail=f"[SCREENSHOT_PROOF] title={title!r} url={current_url} http={http_status}",
            duration_ms=elapsed_ms,
        )
