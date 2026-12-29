"""Async queue worker and fail-safe scheduler for farm-agent."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from adapters import create_adapter, get_adapter_class
from adapters.base import sanitize_filename_part, utc_timestamp_compact
from core.browser import (
    BrowserManager,
    ProfileIsolationError,
    ProfileLockError,
    capture_viewport_screenshot,
    cleanup_screenshots,
)
from core.config import AppConfig, ScheduleConfig, normalize_site_key
from core.db import Database
from core.notifier import TelegramNotifier

logger = logging.getLogger(__name__)


def _parse_hhmm(value: str) -> tuple[int, int]:
    hour_s, minute_s = value.split(":", 1)
    return int(hour_s), int(minute_s)


def is_within_active_hours(
    schedule: ScheduleConfig,
    now: Optional[datetime] = None,
) -> tuple[bool, str]:
    """Check whether current local time falls inside configured active hours."""
    if not schedule.enabled:
        return True, "schedule nonaktif (24/7)"

    try:
        tz = ZoneInfo(schedule.timezone)
    except ZoneInfoNotFoundError:
        logger.warning(
            "Timezone %r tidak ditemukan; menggunakan waktu lokal sistem.",
            schedule.timezone,
        )
        tz = None

    current = now.astimezone(tz) if (now and tz) else (now or datetime.now(tz))
    weekday = current.weekday()
    start_h, start_m = _parse_hhmm(schedule.active_start)
    end_h, end_m = _parse_hhmm(schedule.active_end)
    cur_minutes = current.hour * 60 + current.minute
    start_minutes = start_h * 60 + start_m
    end_minutes = end_h * 60 + end_m

    label = f"{schedule.active_start}-{schedule.active_end} {schedule.timezone} (now {current.strftime('%H:%M')})"

    if weekday not in schedule.active_days:
        return False, f"di luar hari aktif | {label}"

    if start_minutes <= end_minutes:
        in_window = start_minutes <= cur_minutes <= end_minutes
    else:
        # Overnight window, e.g. 22:00 - 06:00
        in_window = cur_minutes >= start_minutes or cur_minutes <= end_minutes

    if in_window:
        return True, f"aktif | {label}"
    return False, f"di luar jam aktif | {label}"


def get_account_daily_cap(account: dict[str, Any], default_cap: int) -> int:
    """Resolve daily action/task cap for an account (per-account override or global default)."""
    fp = account.get("fingerprint") or {}
    raw_cap = fp.get("daily_cap")
    if raw_cap is not None:
        try:
            cap = int(raw_cap)
            if cap >= 1:
                return cap
        except (TypeError, ValueError):
            pass
    return default_cap


class FarmScheduler:
    """Coordinates isolated Playwright workers across READY ('active') accounts."""

    def __init__(
        self,
        config: AppConfig,
        db: Optional[Database] = None,
        notifier: Optional[TelegramNotifier] = None,
        *,
        dry_run: bool = False,
        max_cycles: Optional[int] = None,
        ignore_active_hours: bool = False,
    ) -> None:
        self.config = config
        self.db = db or Database(config.db_file_path)
        self.dry_run = dry_run
        self.max_cycles = max_cycles
        self.ignore_active_hours = ignore_active_hours

        self.browser_manager = BrowserManager(
            config.browser,
            config.profiles_path,
        )
        self.notifier = notifier or TelegramNotifier(
            config,
            self.db,
            status_provider=self.get_runtime_status,
        )
        if self.notifier.status_provider is None:
            self.notifier.status_provider = self.get_runtime_status

        self._semaphore = asyncio.Semaphore(config.concurrency.max_concurrent_workers)
        self._stop_event = asyncio.Event()
        self._busy_accounts: set[str] = set()
        self._in_flight: set[asyncio.Task[None]] = set()
        self._next_eligible_at: dict[str, float] = {}
        self._warned_sites: set[str] = set()
        self._running = False
        self._last_cleanup_ts = 0.0
        self._last_daily_report_date: Optional[str] = None
        self._errors_dir = config.screenshots_path / "errors"
        self._errors_dir.mkdir(parents=True, exist_ok=True)

    def get_runtime_status(self) -> dict[str, Any]:
        in_hours, label = is_within_active_hours(self.config.schedule)
        return {
            "running": self._running,
            "dry_run": self.dry_run,
            "busy_workers": len(self._busy_accounts),
            "busy_accounts": sorted(self._busy_accounts),
            "in_active_hours": in_hours or self.ignore_active_hours,
            "active_hours_label": (
                f"{label} (diabaikan)" if self.ignore_active_hours else label
            ),
        }

    def request_stop(self) -> None:
        """Signal the scheduler loop to exit cleanly."""
        self._stop_event.set()

    def _random_task_cooldown(self) -> float:
        low = self.config.cooldowns.between_tasks_min_sec
        high = self.config.cooldowns.between_tasks_max_sec
        return random.uniform(low, high)

    def _error_screenshot_path(self, account_id: str, tag: str) -> Path:
        safe_acc = sanitize_filename_part(account_id, "account")
        safe_tag = sanitize_filename_part(tag, "error")
        ts = utc_timestamp_compact()
        self._errors_dir.mkdir(parents=True, exist_ok=True)
        return self._errors_dir / f"{safe_acc}_{safe_tag}_{ts}.png"

    async def _pause_account_failsafe(
        self,
        account_id: str,
        reason: str,
        *,
        category: str,
        level: str = "error",
        screenshot_path: Optional[str] = None,
    ) -> None:
        """Pause an account and send an alert (with screenshot when available)."""
        self.db.update_account_status(
            account_id,
            "paused",
            pause_reason=reason,
        )
        text = (
            f"[FAIL-SAFE] Akun '{account_id}' di-PAUSE.\n"
            f"Kategori: {category}\n"
            f"Alasan: {reason}"
        )
        await self.notifier.send_alert(
            text,
            photo_path=screenshot_path,
            level=level,
            category=category,
            account_id=account_id,
        )

    def _is_account_capped(self, account: dict[str, Any]) -> tuple[bool, str]:
        account_id = account["id"]
        daily_cap = get_account_daily_cap(
            account,
            self.config.limits.max_tasks_per_account_per_day,
        )
        today_stats = self.db.get_today_account_stats(account_id)
        done_today = int(today_stats["tasks_completed"])
        if done_today >= daily_cap:
            return True, f"daily_cap tercapai ({done_today}/{daily_cap})"

        hourly_limit = self.config.limits.max_actions_per_hour
        hourly_count = self.db.count_actions_last_hour(account_id)
        if hourly_count >= hourly_limit:
            return True, f"max_actions_per_hour tercapai ({hourly_count}/{hourly_limit})"

        return False, ""

    def _build_adapter(self, account: dict[str, Any]) -> Optional[Any]:
        site_key = normalize_site_key(account["site"])
        try:
            site_cfg = self.config.get_site_config(site_key)
        except KeyError as exc:
            if site_key not in self._warned_sites:
                logger.warning("Konfigurasi situs tidak ada untuk akun %s: %s", account["id"], exc)
                self._warned_sites.add(site_key)
            return None

        if not site_cfg.enabled:
            if site_key not in self._warned_sites:
                logger.info("Situs %s nonaktif di config.yaml; melewati akun terkait.", site_key)
                self._warned_sites.add(site_key)
            return None

        try:
            get_adapter_class(site_key)
        except KeyError as exc:
            if site_key not in self._warned_sites:
                logger.warning("Akun %s melewati eksekusi: %s", account["id"], exc)
                self._warned_sites.add(site_key)
            return None

        return create_adapter(
            site_key,
            site_cfg,
            self.config.screenshots_path,
            action_delay_range=(
                float(self.config.cooldowns.between_actions_min_sec),
                float(self.config.cooldowns.between_actions_max_sec),
            ),
        )

    async def _run_account_worker(self, account: dict[str, Any]) -> None:
        account_id = account["id"]
        cooldown_sec = self._random_task_cooldown()

        try:
            async with self._semaphore:
                if self._stop_event.is_set():
                    return

                # Re-read account state in case it was paused via Telegram while waiting
                fresh = self.db.get_account(account_id)
                if not fresh or fresh["status"] != "active":
                    return

                capped, cap_reason = self._is_account_capped(fresh)
                if capped:
                    logger.info("[%s] Melewati giliran: %s", account_id, cap_reason)
                    cooldown_sec = max(60.0, float(self.config.concurrency.queue_poll_interval_seconds))
                    return

                adapter = self._build_adapter(fresh)
                if adapter is None:
                    cooldown_sec = max(120.0, float(self.config.concurrency.queue_poll_interval_seconds))
                    return

                site_key = normalize_site_key(fresh["site"])
                site_cfg = self.config.get_site_config(site_key)

                self.db.touch_account_active(account_id)
                cooldown_sec = await self._execute_account_cycle(fresh, adapter, site_cfg)
        except (ProfileIsolationError, ProfileLockError) as exc:
            logger.error("[%s] Kesalahan profil browser: %s", account_id, exc)
            await self._pause_account_failsafe(
                account_id,
                str(exc),
                category="browser_profile",
                level="critical",
            )
            cooldown_sec = float(self.config.cooldowns.error_backoff_sec)
        except Exception as exc:
            logger.exception("[%s] Worker mengalami error tak terduga: %s", account_id, exc)
            failures = self.db.increment_account_failures(account_id)
            if failures >= self.config.limits.max_consecutive_failures:
                await self._pause_account_failsafe(
                    account_id,
                    f"Gagal berturut-turut {failures}x: {exc}",
                    category="consecutive_failures",
                    level="error",
                )
            cooldown_sec = float(self.config.cooldowns.error_backoff_sec)
        finally:
            self._next_eligible_at[account_id] = time.monotonic() + max(0.0, cooldown_sec)
            self._busy_accounts.discard(account_id)

    async def _execute_account_cycle(
        self,
        account: dict[str, Any],
        adapter: Any,
        site_cfg: Any,
    ) -> float:
        """Open isolated browser context, check health, fetch/pick one task, execute it."""
        account_id = account["id"]
        timeout_sec = self.config.concurrency.task_timeout_seconds

        async with self.browser_manager.open_context(account) as context:
            page = await self.browser_manager.get_primary_page(context)

            # 1. Check session health (CAPTCHA / logout / reachability)
            try:
                status_res = await asyncio.wait_for(
                    adapter.check_status(page, account),
                    timeout=timeout_sec,
                )
            except asyncio.TimeoutError:
                shot = await self._try_capture_error(page, account_id, "status_timeout")
                return await self._handle_failure(
                    account_id,
                    f"Timeout saat check_status ({timeout_sec}s)",
                    screenshot_path=shot,
                    category="timeout",
                )

            if status_res.status == "captcha":
                shot = status_res.screenshot_path or await self._try_capture_error(
                    page, account_id, "captcha"
                )
                await self._pause_account_failsafe(
                    account_id,
                    status_res.message or "CAPTCHA / challenge terdeteksi",
                    category="captcha",
                    level="critical",
                    screenshot_path=shot,
                )
                return float(self.config.cooldowns.error_backoff_sec)

            if status_res.status == "logged_out":
                shot = status_res.screenshot_path or await self._try_capture_error(
                    page, account_id, "logged_out"
                )
                await self._pause_account_failsafe(
                    account_id,
                    status_res.message or "Sesi logout terdeteksi",
                    category="logged_out",
                    level="error",
                    screenshot_path=shot,
                )
                return float(self.config.cooldowns.error_backoff_sec)

            if not status_res.is_ready:
                shot = status_res.screenshot_path or await self._try_capture_error(
                    page, account_id, "status_error"
                )
                return await self._handle_failure(
                    account_id,
                    status_res.message or "Halaman tidak siap",
                    screenshot_path=shot,
                    category="status_error",
                )

            # 2. Fetch queued tasks or discover new tasks
            queued = self.db.get_queued_tasks(
                account_id,
                limit=5,
                min_reward_usd=site_cfg.min_reward_usd,
            )
            if not queued:
                try:
                    discovered = await asyncio.wait_for(
                        adapter.fetch_tasks(page, account, limit=10),
                        timeout=timeout_sec,
                    )
                except asyncio.TimeoutError:
                    shot = await self._try_capture_error(page, account_id, "fetch_timeout")
                    return await self._handle_failure(
                        account_id,
                        f"Timeout saat fetch_tasks ({timeout_sec}s)",
                        screenshot_path=shot,
                        category="timeout",
                    )

                for item in discovered:
                    self.db.upsert_task(
                        site=account["site"],
                        external_id=item.external_id,
                        account_id=account_id,
                        platform=item.platform,
                        title=item.title,
                        target_url=item.target_url,
                        action_type=item.action_type,
                        reward_usd=item.reward_usd,
                        verification_mode=item.verification_mode,
                        raw_meta=item.raw_meta,
                    )

                queued = self.db.get_queued_tasks(
                    account_id,
                    limit=5,
                    min_reward_usd=site_cfg.min_reward_usd,
                )

            if not queued:
                logger.info("[%s] Tidak ada tugas di antrean saat ini.", account_id)
                self.db.reset_account_failures(account_id)
                return self._random_task_cooldown()

            task = queued[0]
            task_id = int(task["id"])
            self.db.mark_task_running(task_id)

            # 3. Execute task (respects dry_run flag)
            try:
                result = await asyncio.wait_for(
                    adapter.execute_task(page, account, task, dry_run=self.dry_run),
                    timeout=timeout_sec,
                )
            except asyncio.TimeoutError:
                shot = await self._try_capture_error(page, account_id, f"task{task_id}_timeout")
                self.db.mark_task_finished(
                    task_id,
                    "failed",
                    screenshot_path=shot,
                    error_message=f"Timeout eksekusi tugas ({timeout_sec}s)",
                )
                self.db.log_action(
                    account_id=account_id,
                    task_id=task_id,
                    action_type="execute_task",
                    target_url=task.get("target_url"),
                    status="error",
                    detail=f"timeout {timeout_sec}s",
                )
                return await self._handle_failure(
                    account_id,
                    f"Task #{task_id} timeout ({timeout_sec}s)",
                    screenshot_path=shot,
                    category="task_timeout",
                )

            # 4. Handle CAPTCHA or logout detected during task execution
            if result.captcha_detected or result.logged_out:
                category = "captcha" if result.captcha_detected else "logged_out"
                shot = result.screenshot_path or await self._try_capture_error(
                    page, account_id, f"task{task_id}_{category}"
                )
                self.db.mark_task_finished(
                    task_id,
                    "needs_manual",
                    verification_mode=result.verification_mode,
                    screenshot_path=shot,
                    error_message=result.error_message,
                )
                self.db.log_action(
                    account_id=account_id,
                    task_id=task_id,
                    action_type="execute_task",
                    target_url=task.get("target_url"),
                    status="manual",
                    detail=result.error_message or category,
                    duration_ms=result.duration_ms,
                )
                await self._pause_account_failsafe(
                    account_id,
                    result.error_message or f"{category} terdeteksi saat eksekusi task #{task_id}",
                    category=category,
                    level="critical" if result.captcha_detected else "error",
                    screenshot_path=shot,
                )
                return float(self.config.cooldowns.error_backoff_sec)

            # 5. Persist result & update failure counters
            if result.status == "failed":
                attempts = int(task.get("attempts", 0)) + 1
                max_retries = self.config.concurrency.max_retries_per_task
                if attempts <= max_retries:
                    self.db.requeue_task(task_id, error_message=result.error_message)
                else:
                    self.db.mark_task_finished(
                        task_id,
                        "failed",
                        verification_mode=result.verification_mode,
                        screenshot_path=result.screenshot_path,
                        error_message=result.error_message,
                    )
                self.db.log_action(
                    account_id=account_id,
                    task_id=task_id,
                    action_type="execute_task",
                    target_url=task.get("target_url"),
                    status="error",
                    detail=result.error_message or result.detail,
                    duration_ms=result.duration_ms,
                )
                return await self._handle_failure(
                    account_id,
                    result.error_message or f"Task #{task_id} gagal",
                    screenshot_path=result.screenshot_path,
                    category="task_failed",
                )

            self.db.mark_task_finished(
                task_id,
                result.status,
                verification_mode=result.verification_mode,
                screenshot_path=result.screenshot_path,
                error_message=result.error_message,
                earned_usd=result.earned_usd,
            )
            action_status = "skipped" if result.status == "skipped" else "ok"
            self.db.log_action(
                account_id=account_id,
                task_id=task_id,
                action_type="dry_run" if self.dry_run else "execute_task",
                target_url=task.get("target_url"),
                status=action_status,
                detail=result.detail,
                duration_ms=result.duration_ms,
            )
            self.db.reset_account_failures(account_id)

            cooldown = self._random_task_cooldown()
            logger.info(
                "[%s] Task #%d selesai status=%s dry_run=%s cooldown=%.1fs",
                account_id,
                task_id,
                result.status,
                self.dry_run,
                cooldown,
            )
            return cooldown

    async def _try_capture_error(self, page: Any, account_id: str, tag: str) -> Optional[str]:
        dest = self._error_screenshot_path(account_id, tag)
        try:
            saved = await capture_viewport_screenshot(page, dest)
            return str(saved)
        except Exception as exc:
            logger.debug("Gagal mengambil error screenshot %s: %s", dest, exc)
            return None

    async def _handle_failure(
        self,
        account_id: str,
        reason: str,
        *,
        screenshot_path: Optional[str] = None,
        category: str = "task_failed",
    ) -> float:
        failures = self.db.increment_account_failures(account_id)
        max_fail = self.config.limits.max_consecutive_failures
        logger.warning(
            "[%s] Kegagalan (%d/%d): %s",
            account_id,
            failures,
            max_fail,
            reason,
        )
        if failures >= max_fail:
            await self._pause_account_failsafe(
                account_id,
                f"Mencapai batas gagal berturut-turut ({failures}/{max_fail}): {reason}",
                category=category,
                level="error",
                screenshot_path=screenshot_path,
            )
        return float(self.config.cooldowns.error_backoff_sec)

    def _maybe_cleanup_screenshots(self) -> None:
        if self.dry_run:
            return
        now = time.monotonic()
        if now - self._last_cleanup_ts < 1800:
            return
        self._last_cleanup_ts = now
        try:
            res = cleanup_screenshots(
                db=self.db,
                screenshots_dir=self.config.screenshots_path,
                auto_cleanup_verified=self.config.project.auto_cleanup_verified_screenshots,
                retention_hours=self.config.project.screenshot_retention_hours,
            )
            if res["removed_verified"] or res["removed_stale"]:
                logger.info("Cleanup screenshot: %s", res)
        except Exception as exc:
            logger.debug("Cleanup screenshot gagal: %s", exc)

    async def _maybe_send_daily_report(self) -> None:
        tg = self.config.telegram
        if not tg.daily_report_enabled or not self.notifier.enabled:
            return
        try:
            tz = ZoneInfo(self.config.schedule.timezone)
        except ZoneInfoNotFoundError:
            tz = None
        now = datetime.now(tz)
        date_str = now.date().isoformat()
        if self._last_daily_report_date == date_str:
            return
        if now.strftime("%H:%M") >= tg.daily_report_time:
            self._last_daily_report_date = date_str
            summary = self.db.get_today_summary()
            text = (
                f"Laporan Harian {self.config.project.name} ({summary['stat_date']})\n"
                f"- Completed: {summary['tasks_completed']}\n"
                f"- Failed: {summary['tasks_failed']}\n"
                f"- Skipped: {summary['tasks_skipped']}\n"
                f"- Earned: ${summary['earned_usd']:.4f}\n"
                f"- Alerts: {summary['alerts_count']}"
            )
            await self.notifier.send_alert(
                text,
                level="info",
                category="daily_report",
                record_in_db=False,
            )

    def _on_worker_done(self, task: asyncio.Task[None]) -> None:
        self._in_flight.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc:
                logger.error("Unhandled exception in worker task: %s", exc)

    async def run(self) -> None:
        """Start Telegram notifier and run the main async scheduling loop."""
        self._running = True
        self._stop_event.clear()
        poll_sec = float(self.config.concurrency.queue_poll_interval_seconds)

        await self.notifier.start()
        mode_label = "DRY-RUN" if self.dry_run else "LIVE"
        logger.info(
            "Scheduler dimulai (mode=%s, max_workers=%d, poll=%ss, daily_cap=%d, max_fail=%d).",
            mode_label,
            self.config.concurrency.max_concurrent_workers,
            poll_sec,
            self.config.limits.max_tasks_per_account_per_day,
            self.config.limits.max_consecutive_failures,
        )

        cycles = 0
        try:
            while not self._stop_event.is_set():
                cycles += 1
                self._maybe_cleanup_screenshots()
                await self._maybe_send_daily_report()

                in_hours, hours_label = is_within_active_hours(self.config.schedule)
                if not in_hours and not self.ignore_active_hours:
                    logger.info("Menunggu jam aktif (%s).", hours_label)
                else:
                    ready_accounts = self.db.list_accounts(status="active")
                    now_mono = time.monotonic()
                    dispatched = 0

                    for account in ready_accounts:
                        acc_id = account["id"]
                        if acc_id in self._busy_accounts:
                            continue
                        if now_mono < self._next_eligible_at.get(acc_id, 0.0):
                            continue
                        if len(self._busy_accounts) >= self.config.concurrency.max_concurrent_workers:
                            break

                        self._busy_accounts.add(acc_id)
                        worker_task = asyncio.create_task(
                            self._run_account_worker(account),
                            name=f"worker-{acc_id}",
                        )
                        self._in_flight.add(worker_task)
                        worker_task.add_done_callback(self._on_worker_done)
                        dispatched += 1

                    if not ready_accounts:
                        logger.debug("Tidak ada akun berstatus 'active' (READY).")
                    elif dispatched:
                        logger.info("Menjalankan %d worker baru (aktif=%d).", dispatched, len(self._busy_accounts))

                if self.max_cycles is not None and cycles >= self.max_cycles:
                    if self._in_flight:
                        await asyncio.gather(*list(self._in_flight), return_exceptions=True)
                    break

                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=poll_sec)
                except asyncio.TimeoutError:
                    pass
        finally:
            if self._in_flight:
                logger.info("Menunggu %d worker aktif selesai...", len(self._in_flight))
                await asyncio.gather(*list(self._in_flight), return_exceptions=True)
            await self.notifier.stop()
            self._running = False
            logger.info("Scheduler berhenti dengan aman.")
