"""Async queue worker and fail-safe scheduler for farm-agent."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone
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
    resolve_account_cdp_url,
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


def resolve_env_daily_cap() -> Optional[int]:
    """Read optional global daily_cap override from FARM_AGENT_DAILY_CAP env/.env."""
    raw = os.getenv("FARM_AGENT_DAILY_CAP", "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        if val >= 1:
            return val
    except ValueError:
        logger.warning("FARM_AGENT_DAILY_CAP tidak valid (%r); diabaikan.", raw)
    return None


def get_account_daily_cap(
    account: dict[str, Any],
    default_cap: int,
    *,
    cli_override: Optional[int] = None,
) -> int:
    """Resolve daily_cap: CLI override -> FARM_AGENT_DAILY_CAP env -> account DB -> config default."""
    if cli_override is not None and cli_override >= 1:
        return int(cli_override)

    env_cap = resolve_env_daily_cap()
    if env_cap is not None:
        return env_cap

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


def _rank_queued_tasks(queued: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order queued tasks by reward DESC, then slots_remaining DESC on equal rewards."""
    def _sort_key(row: dict[str, Any]) -> tuple[float, int]:
        reward = float(row.get("reward_usd") or 0.0)
        slots = -1
        raw_meta = row.get("raw_meta_json")
        if isinstance(raw_meta, str) and raw_meta.strip():
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict) and parsed.get("slots_remaining") is not None:
                    slots = int(parsed["slots_remaining"])
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
        return (-reward, -slots)

    return sorted(queued, key=_sort_key)


def seconds_until_next_midnight(tz_name: str = "Asia/Jakarta", now: Optional[datetime] = None) -> float:
    """Seconds remaining until next 00:00 in the configured timezone."""
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        tz = None
    current = now.astimezone(tz) if (now and tz) else (now or datetime.now(tz))
    next_midnight = (current + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(0.0, (next_midnight - current).total_seconds())


def get_seconds_until_hourly_slot(
    db: Database,
    account_id: str,
    max_actions_per_hour: int,
    *,
    now_utc: Optional[datetime] = None,
) -> float:
    """Compute seconds until the rolling 1-hour window opens a slot again."""
    now = now_utc or datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=1)).isoformat(timespec="seconds")
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT created_at FROM actions
            WHERE account_id = ?
              AND status = 'ok'
              AND action_type IN ('execute_task', 'confirm', 'upload_proof')
              AND created_at >= ?
            ORDER BY created_at ASC
            """,
            (account_id, cutoff),
        ).fetchall()
    if len(rows) < max_actions_per_hour:
        return 0.0
    # Wait until enough oldest entries age out of the 1-hour window
    idx = max(0, len(rows) - max_actions_per_hour)
    oldest_raw = rows[idx]["created_at"]
    try:
        oldest_dt = datetime.fromisoformat(oldest_raw)
        if oldest_dt.tzinfo is None:
            oldest_dt = oldest_dt.replace(tzinfo=timezone.utc)
        unlock_at = oldest_dt + timedelta(hours=1)
        return max(0.0, (unlock_at - now).total_seconds())
    except ValueError:
        return 60.0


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
        daily_cap_override: Optional[int] = None,
    ) -> None:
        self.config = config
        self.db = db or Database(config.db_file_path)
        self.dry_run = dry_run
        self.max_cycles = max_cycles
        self.ignore_active_hours = ignore_active_hours
        self.daily_cap_override = daily_cap_override

        self.browser_manager = BrowserManager(
            config.browser,
            config.profiles_path,
        )
        self.notifier = notifier or TelegramNotifier(
            config,
            self.db,
            status_provider=self.get_runtime_status,
            live_stats_provider=self.fetch_live_stats,
            wallet_stats_provider=self.get_refreshed_wallet_summary,
        )
        if self.notifier.status_provider is None:
            self.notifier.status_provider = self.get_runtime_status
        if self.notifier.live_stats_provider is None:
            self.notifier.live_stats_provider = self.fetch_live_stats
        if self.notifier.wallet_stats_provider is None:
            self.notifier.wallet_stats_provider = self.get_refreshed_wallet_summary

        self._last_live_stats: Optional[dict[str, Any]] = None
        self._wallet_stats_cache: dict[str, dict[str, Any]] = {}
        self._wallet_stats_updated_at: dict[str, float] = {}
        self._wallet_refresh_interval_sec = 1200.0  # 20 min

        self._semaphore = asyncio.Semaphore(config.concurrency.max_concurrent_workers)
        self._stop_event = asyncio.Event()
        self._busy_accounts: set[str] = set()
        self._in_flight: set[asyncio.Task[None]] = set()
        self._next_eligible_at: dict[str, float] = {}
        self._batch_done: dict[str, int] = {}
        self._batch_target: dict[str, int] = {}
        self._account_states: dict[str, dict[str, Any]] = {}
        self._cap_log_guard: dict[str, tuple[str, str, float]] = {}
        self._warned_sites: set[str] = set()
        self._running = False
        self._last_cleanup_ts = 0.0
        self._last_daily_report_date: Optional[str] = None
        self._errors_dir = config.screenshots_path / "errors"
        self._errors_dir.mkdir(parents=True, exist_ok=True)

    async def refresh_wallet_stats(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        """Opportunistically refresh per-account pr.social/wallet stats over CDP (read-only)."""
        now_mono = time.monotonic()
        try:
            from adapters.pr_social import fetch_wallet_stats_cdp
        except ImportError:
            return dict(self._wallet_stats_cache)

        for acc in self.db.list_accounts():
            acc_id = acc["id"]
            if normalize_site_key(acc.get("site", "")) != "pr_social":
                continue
            if acc_id in self._busy_accounts:
                continue
            last_ts = self._wallet_stats_updated_at.get(acc_id, 0.0)
            if not force and last_ts > 0 and (now_mono - last_ts) < self._wallet_refresh_interval_sec:
                continue
            cdp_url = resolve_account_cdp_url(acc)
            if not cdp_url:
                continue
            try:
                stats = await fetch_wallet_stats_cdp(cdp_url, timeout_sec=6.0)
                if stats:
                    self._wallet_stats_cache[acc_id] = stats
                    self._wallet_stats_updated_at[acc_id] = now_mono
            except Exception as exc:
                logger.debug("[%s] Gagal refresh wallet stats: %s", acc_id, exc)
        return dict(self._wallet_stats_cache)

    def get_wallet_summary(self) -> dict[str, Any]:
        """Aggregate per-account wallet stats and combined totals across all accounts."""
        accounts_out: list[dict[str, Any]] = []
        total_avail = 0.0
        total_pend = 0.0
        total_wd = 0.0

        for acc in self.db.list_accounts():
            acc_id = acc["id"]
            if normalize_site_key(acc.get("site", "")) != "pr_social":
                continue
            cached = self._wallet_stats_cache.get(acc_id)
            if cached:
                avail = float(cached.get("available_usd") or 0.0)
                pend = float(cached.get("pending_wd_usd") or 0.0)
                wd = float(cached.get("withdrawn_usd") or 0.0)
                life = float(cached.get("lifetime_earned_usd") or (avail + pend + wd))
                total_avail += avail
                total_pend += pend
                total_wd += wd
                accounts_out.append(
                    {
                        "account_id": acc_id,
                        "available_usd": avail,
                        "pending_wd_usd": pend,
                        "withdrawn_usd": wd,
                        "lifetime_earned_usd": life,
                        "fetched_at": cached.get("fetched_at"),
                        "loaded": True,
                    }
                )
            else:
                accounts_out.append(
                    {
                        "account_id": acc_id,
                        "loaded": False,
                    }
                )

        total_avail = round(total_avail, 6)
        total_pend = round(total_pend, 6)
        total_wd = round(total_wd, 6)
        grand_total = round(total_avail + total_pend + total_wd, 6)

        return {
            "accounts": accounts_out,
            "total_available_usd": total_avail,
            "total_pending_wd_usd": total_pend,
            "total_withdrawn_usd": total_wd,
            "grand_total_usd": grand_total,
        }

    async def get_refreshed_wallet_summary(self, *, force: bool = True) -> dict[str, Any]:
        """Refresh idle account wallets (e.g. for Telegram /saldo) and return aggregated summary."""
        await self.refresh_wallet_stats(force=force)
        return self.get_wallet_summary()

    async def fetch_live_stats(self) -> Optional[dict[str, Any]]:
        """Return live pr.social stats over CDP (read-only), falling back to last cached snapshot."""
        cdp_url = os.getenv("CHROME_CDP_URL", "").strip()
        if not cdp_url:
            return self._last_live_stats
        if self._busy_accounts:
            # Avoid contending on CDP while a worker is actively running
            return self._last_live_stats
        try:
            from adapters.pr_social import fetch_pr_social_live_stats_cdp

            stats = await fetch_pr_social_live_stats_cdp(cdp_url, timeout_sec=5.0)
            if stats:
                self._last_live_stats = stats
                return stats
        except Exception as exc:
            logger.debug("Gagal mengambil live stats pr.social via CDP: %s", exc)
        return self._last_live_stats

    def _set_account_state(
        self,
        account_id: str,
        state_label: str,
        *,
        delay_sec: Optional[float] = None,
        next_run_at: Optional[float] = None,
        daily_done: Optional[int] = None,
        daily_cap: Optional[int] = None,
    ) -> None:
        if account_id not in self._batch_target:
            self._batch_target[account_id] = self._pick_batch_target()
        computed_next = next_run_at
        if computed_next is None and delay_sec is not None:
            computed_next = time.time() + max(0.0, delay_sec)
        self._account_states[account_id] = {
            "account_id": account_id,
            "state_label": state_label,
            "next_run_at": computed_next,
            "batch_done": self._batch_done.get(account_id, 0),
            "batch_target": self._batch_target[account_id],
            "daily_done": daily_done,
            "daily_cap": daily_cap,
        }

    def get_account_schedules(self) -> list[dict[str, Any]]:
        """Build real-time per-account schedule snapshots for Telegram /status."""
        now_epoch = time.time()
        tz_name = self.config.schedule.timezone
        schedules: list[dict[str, Any]] = []

        for acc in self.db.list_accounts():
            acc_id = acc["id"]
            db_status = acc["status"]
            today_stats = self.db.get_today_account_stats(acc_id)
            daily_done = int(today_stats["tasks_completed"])
            daily_cap = get_account_daily_cap(
                acc,
                self.config.limits.max_tasks_per_account_per_day,
                cli_override=self.daily_cap_override,
            )
            batch_done = self._batch_done.get(acc_id, 0)
            batch_target = self._batch_target.get(acc_id, self.config.cooldowns.batch_min_tasks)

            cached = self._account_states.get(acc_id) or {}
            next_run_at: Optional[float] = cached.get("next_run_at")

            if db_status in ("paused", "challenge", "needs_login", "disabled"):
                state_label = db_status
                next_run_at = None
            elif acc_id in self._busy_accounts:
                state_label = "running"
                next_run_at = None
            elif daily_done >= daily_cap:
                state_label = "daily_cap_tercapai"
                next_run_at = now_epoch + seconds_until_next_midnight(tz_name)
            else:
                hourly_limit = self.config.limits.max_actions_per_hour
                hourly_count = self.db.count_actions_last_hour(acc_id)
                if hourly_count >= hourly_limit:
                    state_label = "rate_limit_jam"
                    rem = get_seconds_until_hourly_slot(self.db, acc_id, hourly_limit)
                    next_run_at = now_epoch + rem
                elif cached.get("state_label") in ("jeda_batch", "istirahat_batch"):
                    state_label = cached["state_label"]
                else:
                    state_label = "idle"
                    next_run_at = None

            remaining_sec = max(0.0, next_run_at - now_epoch) if next_run_at is not None else None
            schedules.append(
                {
                    "account_id": acc_id,
                    "db_status": db_status,
                    "state_label": state_label,
                    "next_run_at": next_run_at,
                    "remaining_sec": remaining_sec,
                    "batch_done": batch_done,
                    "batch_target": batch_target,
                    "daily_done": daily_done,
                    "daily_cap": daily_cap,
                    "timezone": tz_name,
                }
            )
        return schedules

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
            "timezone": self.config.schedule.timezone,
            "account_schedules": self.get_account_schedules(),
            "wallet_summary": self.get_wallet_summary(),
        }

    def request_stop(self) -> None:
        """Signal the scheduler loop to exit cleanly."""
        self._stop_event.set()

    def _random_task_cooldown(self) -> float:
        low = self.config.cooldowns.between_tasks_min_sec
        high = self.config.cooldowns.between_tasks_max_sec
        return random.uniform(low, high)

    def _pick_batch_target(self) -> int:
        low = self.config.cooldowns.batch_min_tasks
        high = self.config.cooldowns.batch_max_tasks
        return random.randint(low, high)

    def _next_batch_cooldown(self, account_id: str, *, count_task: bool = True) -> tuple[float, str, str]:
        """Return (cooldown_seconds, log_summary, state_label) implementing 5-8 task batch pacing."""
        if account_id not in self._batch_target:
            self._batch_target[account_id] = self._pick_batch_target()
        done = self._batch_done.get(account_id, 0)
        target = self._batch_target[account_id]

        if not count_task:
            delay = self._random_task_cooldown()
            return delay, f"batch={done}/{target} jeda={delay:.1f}s", "jeda_batch"

        done += 1
        if done >= target:
            rest = random.uniform(
                self.config.cooldowns.batch_rest_min_sec,
                self.config.cooldowns.batch_rest_max_sec,
            )
            label = f"batch_selesai={done}/{target} istirahat={rest:.1f}s"
            self._batch_done[account_id] = 0
            self._batch_target[account_id] = self._pick_batch_target()
            return rest, label, "istirahat_batch"

        self._batch_done[account_id] = done
        delay = self._random_task_cooldown()
        return delay, f"batch={done}/{target} jeda={delay:.1f}s", "jeda_batch"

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
        db_status: str = "paused",
        pause_reason_prefix: Optional[str] = None,
    ) -> None:
        """Pause an account (or mark 'challenge' for CAPTCHA) and send a Telegram alert."""
        stored_reason = f"{pause_reason_prefix}: {reason}" if pause_reason_prefix else reason
        self.db.update_account_status(
            account_id,
            db_status,
            pause_reason=stored_reason,
        )
        if db_status == "challenge":
            text = (
                f"[PAUSED_CAPTCHA] Akun '{account_id}' dihentikan sementara (human-in-the-loop).\n"
                f"Alasan: {reason}\n"
                f"Tab & jendela Chrome dibiarkan terbuka.\n"
                f"Setelah selesai manual, kirim: /resume {account_id} atau jalankan python -m core.cli login {account_id}"
            )
        else:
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

    def _check_account_limit(self, account: dict[str, Any]) -> tuple[Optional[str], str, float]:
        """Return (limit_kind, reason, wait_seconds) where limit_kind is None | 'daily_cap_tercapai' | 'rate_limit_jam'."""
        account_id = account["id"]
        daily_cap = get_account_daily_cap(
            account,
            self.config.limits.max_tasks_per_account_per_day,
            cli_override=self.daily_cap_override,
        )
        today_stats = self.db.get_today_account_stats(account_id)
        done_today = int(today_stats["tasks_completed"])
        if done_today >= daily_cap:
            wait_sec = seconds_until_next_midnight(self.config.schedule.timezone)
            return "daily_cap_tercapai", f"daily_cap tercapai ({done_today}/{daily_cap})", wait_sec

        hourly_limit = self.config.limits.max_actions_per_hour
        hourly_count = self.db.count_actions_last_hour(account_id)
        if hourly_count >= hourly_limit:
            wait_sec = get_seconds_until_hourly_slot(self.db, account_id, hourly_limit)
            return "rate_limit_jam", f"max_actions_per_hour tercapai ({hourly_count}/{hourly_limit})", max(15.0, wait_sec)

        return None, "", 0.0

    def _is_account_capped(self, account: dict[str, Any]) -> tuple[bool, str]:
        kind, reason, _wait = self._check_account_limit(account)
        return kind is not None, reason

    def _should_log_limit(self, account_id: str, limit_kind: str) -> bool:
        """Log entering a cap/rate-limit once, then at most once per hour until next day."""
        try:
            tz = ZoneInfo(self.config.schedule.timezone)
        except ZoneInfoNotFoundError:
            tz = None
        today_key = datetime.now(tz).date().isoformat()
        now_mono = time.monotonic()
        prev = self._cap_log_guard.get(account_id)
        if prev is None or prev[0] != today_key or prev[1] != limit_kind or (now_mono - prev[2]) >= 3600.0:
            self._cap_log_guard[account_id] = (today_key, limit_kind, now_mono)
            return True
        return False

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

                limit_kind, cap_reason, wait_sec = self._check_account_limit(fresh)
                if limit_kind is not None:
                    self._set_account_state(account_id, limit_kind, delay_sec=wait_sec)
                    if self._should_log_limit(account_id, limit_kind):
                        logger.info("[%s] Melewati giliran: %s", account_id, cap_reason)
                    cooldown_sec = min(max(60.0, wait_sec), 3600.0)
                    return

                self._cap_log_guard.pop(account_id, None)
                self._set_account_state(account_id, "running")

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
                    category="paused_captcha",
                    level="critical",
                    screenshot_path=shot,
                    db_status="challenge",
                    pause_reason_prefix="paused_captcha",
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

            # Opportunistically cache live stats from the open tab (read-only, non-fatal)
            if hasattr(adapter, "fetch_live_stats"):
                try:
                    live = await adapter.fetch_live_stats(page, timeout_sec=5.0)
                    if live:
                        self._last_live_stats = live
                except Exception:
                    pass

            # 2. Fetch queued tasks or discover new tasks
            queued = _rank_queued_tasks(
                self.db.get_queued_tasks(
                    account_id,
                    limit=20,
                    min_reward_usd=site_cfg.min_reward_usd,
                )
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

                queued = _rank_queued_tasks(
                    self.db.get_queued_tasks(
                        account_id,
                        limit=20,
                        min_reward_usd=site_cfg.min_reward_usd,
                    )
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
                if result.captcha_detected:
                    await self._pause_account_failsafe(
                        account_id,
                        result.error_message or f"CAPTCHA / challenge terdeteksi pada task #{task_id}",
                        category="paused_captcha",
                        level="critical",
                        screenshot_path=shot,
                        db_status="challenge",
                        pause_reason_prefix="paused_captcha",
                    )
                else:
                    await self._pause_account_failsafe(
                        account_id,
                        result.error_message or f"{category} terdeteksi saat eksekusi task #{task_id}",
                        category=category,
                        level="error",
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
            if result.status == "skipped" and result.error_message in (
                "slot_exhausted",
                "unsupported_requirement",
                "pending_verification",
            ):
                # Do NOT touch consecutive_failures or _batch_done; move promptly to the next task
                done = self._batch_done.get(account_id, 0)
                target = self._batch_target.get(account_id, self.config.cooldowns.batch_min_tasks)
                short_delay = random.uniform(1.0, 2.5)
                self._set_account_state(account_id, "jeda_batch", delay_sec=short_delay)
                logger.info(
                    "[%s] Task #%d dilewati (%s) batch=%d/%d — lanjut tugas berikutnya",
                    account_id,
                    task_id,
                    result.error_message,
                    done,
                    target,
                )
                return short_delay

            self.db.reset_account_failures(account_id)

            count_in_batch = result.status in ("completed", "verified") and not self.dry_run
            cooldown, batch_label, state_label = self._next_batch_cooldown(account_id, count_task=count_in_batch)
            self._set_account_state(account_id, state_label, delay_sec=cooldown)
            logger.info(
                "[%s] Task #%d selesai status=%s dry_run=%s %s",
                account_id,
                task_id,
                result.status,
                self.dry_run,
                batch_label,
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
        active_default_cap = (
            self.daily_cap_override
            or resolve_env_daily_cap()
            or self.config.limits.max_tasks_per_account_per_day
        )
        logger.info(
            "Scheduler dimulai (mode=%s, max_workers=%d, poll=%ss, daily_cap=%d, batch=%d-%d task, jeda=%d-%ds, istirahat=%d-%ds, max_fail=%d).",
            mode_label,
            self.config.concurrency.max_concurrent_workers,
            poll_sec,
            active_default_cap,
            self.config.cooldowns.batch_min_tasks,
            self.config.cooldowns.batch_max_tasks,
            self.config.cooldowns.between_tasks_min_sec,
            self.config.cooldowns.between_tasks_max_sec,
            self.config.cooldowns.batch_rest_min_sec,
            self.config.cooldowns.batch_rest_max_sec,
            self.config.limits.max_consecutive_failures,
        )

        cycles = 0
        try:
            while not self._stop_event.is_set():
                cycles += 1
                self._maybe_cleanup_screenshots()
                await self._maybe_send_daily_report()
                await self.refresh_wallet_stats(force=False)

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

                        # Pre-check caps BEFORE dispatching a worker to prevent spam logs
                        limit_kind, cap_reason, wait_sec = self._check_account_limit(account)
                        if limit_kind is not None:
                            self._set_account_state(acc_id, limit_kind, delay_sec=wait_sec)
                            if self._should_log_limit(acc_id, limit_kind):
                                logger.info("[%s] %s — menunda cek berikutnya.", acc_id, cap_reason)
                            self._next_eligible_at[acc_id] = now_mono + min(max(60.0, wait_sec), 3600.0)
                            continue

                        self._cap_log_guard.pop(acc_id, None)
                        if len(self._busy_accounts) >= self.config.concurrency.max_concurrent_workers:
                            break

                        self._busy_accounts.add(acc_id)
                        self._set_account_state(acc_id, "running")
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
