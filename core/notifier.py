"""Two-way Telegram bot notifier for farm-agent (gracefully degrades to local mode)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from core.config import AppConfig
from core.db import Database

logger = logging.getLogger(__name__)


def find_latest_screenshot(
    db: Database,
    screenshots_dir: Path,
    account_id: str,
) -> Optional[Path]:
    """Locate the newest existing screenshot file for an account."""
    candidates: list[Path] = []

    with db.connect() as conn:
        task_rows = conn.execute(
            """
            SELECT screenshot_path FROM tasks
            WHERE account_id = ? AND screenshot_path IS NOT NULL
            ORDER BY COALESCE(finished_at, started_at, discovered_at) DESC, id DESC
            LIMIT 10
            """,
            (account_id,),
        ).fetchall()
        alert_rows = conn.execute(
            """
            SELECT screenshot_path FROM alerts
            WHERE account_id = ? AND screenshot_path IS NOT NULL
            ORDER BY id DESC
            LIMIT 10
            """,
            (account_id,),
        ).fetchall()

    for row in (*task_rows, *alert_rows):
        raw = row["screenshot_path"]
        if raw:
            p = Path(raw)
            if p.is_file():
                candidates.append(p)

    # Also scan account folder and errors folder on disk
    acct_dir = screenshots_dir / account_id
    if acct_dir.is_dir():
        candidates.extend(p for p in acct_dir.glob("*.png") if p.is_file())

    err_dir = screenshots_dir / "errors"
    if err_dir.is_dir():
        candidates.extend(p for p in err_dir.glob(f"{account_id}_*.png") if p.is_file())

    if screenshots_dir.is_dir():
        candidates.extend(p for p in screenshots_dir.glob(f"{account_id}_*.png") if p.is_file())

    if not candidates:
        return None

    unique = {p.resolve(): p for p in candidates}
    return max(unique.values(), key=lambda p: p.stat().st_mtime)


def _format_live_stats_lines(
    live_stats: Optional[dict[str, Any]],
    summary: dict[str, Any],
) -> list[str]:
    if not live_stats:
        return ["Live pr.social: tidak terbaca (pakai DB lokal)"]

    lines = ["Live pr.social:"]
    earned = live_stats.get("today_earned_usd")
    tasks_cnt = live_stats.get("today_tasks_count")
    if earned is not None and tasks_cnt is not None:
        lines.append(f"- Hari ini: ${earned:.4f} ({tasks_cnt} tugas)")
    elif earned is not None:
        lines.append(f"- Hari ini: ${earned:.4f}")
    elif tasks_cnt is not None:
        lines.append(f"- Hari ini: {tasks_cnt} tugas")

    balance = live_stats.get("balance_usd")
    if balance is not None:
        lines.append(f"- Saldo: ${balance:.4f}")

    pending = live_stats.get("pending_review_count")
    if pending is not None:
        lines.append(f"- Sedang ditinjau: {pending} tugas")

    # Informational delta between live pr.social and local SQLite DB
    delta_parts: list[str] = []
    if earned is not None:
        diff_usd = earned - float(summary.get("earned_usd") or 0.0)
        if abs(diff_usd) >= 0.0001:
            sign = "+" if diff_usd > 0 else ""
            delta_parts.append(f"{sign}${diff_usd:.4f}")
    if tasks_cnt is not None:
        diff_tasks = int(tasks_cnt) - int(summary.get("tasks_completed") or 0)
        if diff_tasks != 0:
            sign = "+" if diff_tasks > 0 else ""
            delta_parts.append(f"{sign}{diff_tasks} tugas")
    if delta_parts:
        lines.append(f"- Info selisih (live - lokal): {' / '.join(delta_parts)}")

    return lines


def _format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _format_hm(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    mins = rem // 60
    if hours > 0:
        return f"{hours}j {mins:02d}m"
    return f"{mins}m"


def _format_schedule_lines(
    runtime_info: dict[str, Any],
    cfg: AppConfig,
) -> list[str]:
    schedules = runtime_info.get("account_schedules") or []
    tz_label = runtime_info.get("timezone") or cfg.schedule.timezone
    if not schedules:
        return [f"Jadwal & Countdown ({tz_label}): tidak ada akun"]

    lines = [f"Jadwal & Countdown ({tz_label}):"]
    for item in schedules:
        acc_id = item.get("account_id", "-")
        state = item.get("state_label", "idle")
        rem = item.get("remaining_sec")
        daily_done = item.get("daily_done", 0)
        daily_cap = item.get("daily_cap", cfg.limits.max_tasks_per_account_per_day)
        batch_done = item.get("batch_done", 0)
        batch_target = item.get("batch_target", cfg.cooldowns.batch_min_tasks)

        if state == "jeda_batch":
            detail = f"gerak lagi dalam {_format_mmss(rem or 0)}"
        elif state == "istirahat_batch":
            detail = f"istirahat selesai dalam {_format_mmss(rem or 0)}"
        elif state == "rate_limit_jam":
            detail = f"gerak lagi dalam {_format_mmss(rem or 0)}"
        elif state == "daily_cap_tercapai":
            detail = f"BERHENTI (reset dalam {_format_hm(rem or 0)})"
        elif state == "running":
            detail = "sedang mengeksekusi task"
        elif state in ("paused", "challenge"):
            detail = f"menunggu manual /resume {acc_id}"
        elif state == "needs_login":
            detail = "perlu login manual"
        elif state == "disabled":
            detail = "dinonaktifkan"
        else:
            detail = "siap"

        lines.append(
            f"- {acc_id} [{state}]: {detail} | harian={daily_done}/{daily_cap} | batch={batch_done}/{batch_target}"
        )
    return lines


def log_telegram_error(exc: Optional[BaseException], *, source: str = "polling") -> bool:
    """Log transient Telegram network/timeout errors as a single WARNING line without traceback.

    Returns True if classified as transient network error, False otherwise.
    """
    if exc is None:
        return False

    exc_type = type(exc).__name__
    transient_names = {"TimedOut", "NetworkError", "RetryAfter", "Conflict"}
    is_transient = exc_type in transient_names
    if not is_transient:
        try:
            from telegram.error import NetworkError, RetryAfter, TimedOut

            is_transient = isinstance(exc, (TimedOut, NetworkError, RetryAfter))
        except ImportError:
            pass

    if is_transient:
        logger.warning("Telegram %s transient error: %s: %s", source, exc_type, exc)
        return True

    logger.error("Telegram %s error: %s: %s", source, exc_type, exc, exc_info=exc)
    return False


def _format_wallet_lines(wallet_summary: Optional[dict[str, Any]]) -> list[str]:
    if not wallet_summary:
        return ["Keuangan (Live Dompet pr.social): belum terbaca"]

    accounts = wallet_summary.get("accounts") or []
    if not accounts:
        return ["Keuangan (Live Dompet pr.social): belum ada akun pr_social"]

    lines = ["Keuangan (Live Dompet pr.social):"]
    any_loaded = False
    for item in accounts:
        acc_id = item.get("account_id", "-")
        if not item.get("loaded"):
            lines.append(f"- {acc_id}: belum terbaca (CDP sibuk/offline)")
            continue
        any_loaded = True
        avail = float(item.get("available_usd") or 0.0)
        pend = float(item.get("pending_wd_usd") or 0.0)
        wd = float(item.get("withdrawn_usd") or 0.0)
        lines.append(
            f"- {acc_id}: Belum WD ${avail:.4f} | Dalam WD ${pend:.4f} | Sudah WD ${wd:.4f}"
        )

    if any_loaded:
        total_avail = float(wallet_summary.get("total_available_usd") or 0.0)
        total_pend = float(wallet_summary.get("total_pending_wd_usd") or 0.0)
        total_wd = float(wallet_summary.get("total_withdrawn_usd") or 0.0)
        grand = float(wallet_summary.get("grand_total_usd") or (total_avail + total_pend + total_wd))
        lines.append(f"- Total Belum WD: ${total_avail:.4f}")
        lines.append(f"- Total Dalam WD: ${total_pend:.4f}")
        lines.append(f"- Total Sudah WD: ${total_wd:.4f}")
        lines.append(f"- Total Gabungan: ${grand:.4f}")
    return lines


def _format_status_text(
    db: Database,
    cfg: AppConfig,
    runtime_info: Optional[dict[str, Any]] = None,
    live_stats: Optional[dict[str, Any]] = None,
) -> str:
    summary = db.get_today_summary()
    by_status = summary.get("accounts_by_status", {})
    rt = runtime_info or {}

    mode_str = "DRY-RUN" if rt.get("dry_run") else "LIVE"
    running_str = "RUNNING" if rt.get("running") else "IDLE"
    active_hours_str = rt.get("active_hours_label", "-")
    workers_str = f"{rt.get('busy_workers', 0)}/{cfg.concurrency.max_concurrent_workers}"

    lines = [
        f"Status Farm Agent ({cfg.project.name})",
        f"- State: {running_str} | Mode: {mode_str}",
        f"- Workers: {workers_str}",
        f"- Jam aktif: {active_hours_str}",
        "",
        "Akun:",
        f"- active (READY): {by_status.get('active', 0)}",
        f"- paused: {by_status.get('paused', 0)}",
        f"- challenge: {by_status.get('challenge', 0)}",
        f"- needs_login: {by_status.get('needs_login', 0)}",
        f"- disabled: {by_status.get('disabled', 0)}",
        "",
        *_format_schedule_lines(rt, cfg),
        "",
        *_format_wallet_lines(rt.get("wallet_summary")),
        "",
        *_format_live_stats_lines(live_stats, summary),
        "",
        f"Bot DB (lokal, {summary['stat_date']}):",
        f"- Discovered: {summary['tasks_discovered']}",
        f"- Completed: {summary['tasks_completed']}",
        f"- Failed: {summary['tasks_failed']}",
        f"- Skipped: {summary['tasks_skipped']}",
        f"- Earned: ${summary['earned_usd']:.4f}",
        f"- Alerts: {summary['alerts_count']}",
    ]
    return "\n".join(lines)


def _format_accounts_text(db: Database, cfg: AppConfig) -> str:
    accounts = db.list_accounts()
    if not accounts:
        return "Belum ada akun terdaftar."

    lines = [f"Daftar Akun ({len(accounts)}):"]
    for acc in accounts:
        stats = db.get_today_account_stats(acc["id"])
        fp = acc.get("fingerprint") or {}
        cap = fp.get("daily_cap", cfg.limits.max_tasks_per_account_per_day)
        reason = f" | alasan: {acc['pause_reason']}" if acc.get("pause_reason") else ""
        lines.append(
            f"- {acc['id']} [{acc['status'].upper()}] site={acc['site']} "
            f"done={stats['tasks_completed']}/{cap} fail={acc['consecutive_failures']}{reason}"
        )
    return "\n".join(lines)


def _format_stats_text(db: Database) -> str:
    rows = db.get_daily_stats(days=7)
    if not rows:
        return "Belum ada data statistik 7 hari terakhir."

    by_day: dict[str, dict[str, Any]] = {}
    for row in rows:
        d = row["stat_date"]
        agg = by_day.setdefault(
            d,
            {"done": 0, "fail": 0, "skip": 0, "earned": 0.0, "alerts": 0},
        )
        agg["done"] += int(row["tasks_completed"])
        agg["fail"] += int(row["tasks_failed"])
        agg["skip"] += int(row["tasks_skipped"])
        agg["earned"] += float(row["earned_usd"])
        agg["alerts"] += int(row["alerts_count"])

    lines = ["Statistik 7 Hari Terakhir:"]
    for day in sorted(by_day.keys(), reverse=True):
        agg = by_day[day]
        lines.append(
            f"- {day}: done={agg['done']} fail={agg['fail']} "
            f"skip={agg['skip']} earned=${agg['earned']:.4f} alerts={agg['alerts']}"
        )
    return "\n".join(lines)


class TelegramNotifier:
    """Async two-way Telegram bot controller restricted to TELEGRAM_ADMIN_CHAT_ID."""

    def __init__(
        self,
        config: AppConfig,
        db: Database,
        *,
        status_provider: Optional[Callable[[], dict[str, Any]]] = None,
        live_stats_provider: Optional[Callable[[], Awaitable[Optional[dict[str, Any]]]]] = None,
        wallet_stats_provider: Optional[Callable[..., Awaitable[Optional[dict[str, Any]]]]] = None,
    ) -> None:
        self.config = config
        self.db = db
        self.status_provider = status_provider
        self.live_stats_provider = live_stats_provider
        self.wallet_stats_provider = wallet_stats_provider
        self._token = config.env.telegram_bot_token
        self._admin_chat_id = config.env.telegram_admin_chat_id
        self._app: Any = None
        self._started = False

        if not config.telegram.enabled:
            self.enabled = False
            logger.info("Telegram dinonaktifkan di config.yaml; berjalan dalam mode lokal.")
        elif not config.env.telegram_configured:
            self.enabled = False
            logger.warning(
                "TELEGRAM_BOT_TOKEN atau TELEGRAM_ADMIN_CHAT_ID belum diset di .env. "
                "Bot Telegram dinonaktifkan; melanjutkan dalam mode lokal."
            )
        else:
            self.enabled = True

    def _is_authorized(self, update: Any) -> bool:
        chat = getattr(update, "effective_chat", None)
        chat_id = getattr(chat, "id", None)
        if chat_id is None or chat_id != self._admin_chat_id:
            logger.warning("Mengabaikan pesan Telegram dari chat_id tidak sah: %s", chat_id)
            return False
        return True

    async def start(self) -> bool:
        """Start Telegram polling in the background of the current event loop."""
        if not self.enabled:
            return False
        if self._started:
            return True

        try:
            from telegram.ext import Application, CommandHandler
        except ImportError:
            logger.warning(
                "python-telegram-bot belum terpasang. Melanjutkan dalam mode lokal tanpa Telegram."
            )
            self.enabled = False
            return False

        try:
            self._app = Application.builder().token(self._token).build()
            self._app.add_handler(CommandHandler("status", self._cmd_status))
            self._app.add_handler(CommandHandler("saldo", self._cmd_saldo))
            self._app.add_handler(CommandHandler("accounts", self._cmd_accounts))
            self._app.add_handler(CommandHandler("stats", self._cmd_stats))
            self._app.add_handler(CommandHandler("pause", self._cmd_pause))
            self._app.add_handler(CommandHandler("resume", self._cmd_resume))
            self._app.add_handler(CommandHandler("lastshot", self._cmd_lastshot))
            self._app.add_error_handler(self._on_error)

            await self._app.initialize()
            await self._app.start()
            if self._app.updater is not None:
                await self._app.updater.start_polling(
                    poll_interval=self.config.telegram.poll_interval_sec,
                    drop_pending_updates=True,
                    error_callback=self._on_polling_error,
                )
            self._started = True
            logger.info("Telegram bot aktif (admin_chat_id=%s).", self._admin_chat_id)
            return True
        except Exception as exc:
            logger.warning(
                "Gagal memulai bot Telegram (%s). Melanjutkan dalam mode lokal.",
                exc,
            )
            self.enabled = False
            self._app = None
            return False

    async def stop(self) -> None:
        """Gracefully stop Telegram polling and shutdown the application."""
        if not self._app:
            return
        try:
            if self._app.updater is not None and self._app.updater.running:
                await self._app.updater.stop()
            if self._app.running:
                await self._app.stop()
            await self._app.shutdown()
        except Exception as exc:
            logger.debug("Gagal menghentikan Telegram bot dengan mulus: %s", exc)
        finally:
            self._app = None
            self._started = False

    async def send_alert(
        self,
        text: str,
        photo_path: Optional[str | Path] = None,
        *,
        level: str = "info",
        category: str = "system",
        account_id: Optional[str] = None,
        record_in_db: bool = True,
    ) -> bool:
        """Send an alert message (and optional photo) to the admin Telegram chat.

        Always logs locally and optionally records the alert in SQLite.
        Never raises when Telegram is disabled or unreachable.
        """
        photo_str = str(photo_path) if photo_path else None
        alert_id: Optional[int] = None
        if record_in_db:
            safe_level = level if level in ("info", "warning", "error", "critical") else "info"
            try:
                alert_id = self.db.create_alert(
                    level=safe_level,
                    category=category,
                    message=text,
                    account_id=account_id,
                    screenshot_path=photo_str,
                    sent_telegram=False,
                )
            except Exception as exc:
                logger.warning("Gagal mencatat alert ke SQLite: %s", exc)

        log_fn = logger.warning if level in ("warning", "error", "critical") else logger.info
        log_fn("[ALERT][%s][%s] %s", level.upper(), category, text)

        if not self.enabled:
            return False

        sent = False
        try:
            if self._app is not None:
                bot = self._app.bot
                await self._deliver_via_bot(bot, text, photo_str)
                sent = True
            else:
                from telegram import Bot

                async with Bot(token=self._token) as bot:
                    await self._deliver_via_bot(bot, text, photo_str)
                sent = True
        except Exception as exc:
            logger.warning("Gagal mengirim alert Telegram: %s", exc)
            return False

        if sent and alert_id is not None:
            try:
                self.db.mark_alert_sent(alert_id)
            except Exception:
                pass
        return sent

    async def _deliver_via_bot(self, bot: Any, text: str, photo_str: Optional[str]) -> None:
        if (
            photo_str
            and self.config.telegram.send_screenshot_on_alert
            and Path(photo_str).is_file()
        ):
            caption = text[:1024]
            with Path(photo_str).open("rb") as fh:
                await bot.send_photo(
                    chat_id=self._admin_chat_id,
                    photo=fh,
                    caption=caption,
                )
            if len(text) > 1024:
                await bot.send_message(chat_id=self._admin_chat_id, text=text[1024:4096])
        else:
            await bot.send_message(chat_id=self._admin_chat_id, text=text[:4096])

    # ------------------------------------------------------------------
    # Error handlers (suppress noisy tracebacks on transient polling errors)
    # ------------------------------------------------------------------
    async def _on_error(self, update: Any, context: Any) -> None:
        err = getattr(context, "error", None)
        log_telegram_error(err, source="handler")

    @staticmethod
    def _on_polling_error(exc: BaseException) -> None:
        log_telegram_error(exc, source="polling")

    # ------------------------------------------------------------------
    # Command handlers
    # ------------------------------------------------------------------
    async def _cmd_status(self, update: Any, context: Any) -> None:
        if not self._is_authorized(update):
            return
        rt = self.status_provider() if self.status_provider else None
        live_stats: Optional[dict[str, Any]] = None
        if self.live_stats_provider is not None:
            try:
                live_stats = await asyncio.wait_for(self.live_stats_provider(), timeout=6.0)
            except Exception as exc:
                logger.debug("live_stats_provider gagal/timeout: %s", exc)
        text = _format_status_text(self.db, self.config, runtime_info=rt, live_stats=live_stats)
        await update.message.reply_text(text)

    async def _cmd_saldo(self, update: Any, context: Any) -> None:
        if not self._is_authorized(update):
            return
        wallet_summary: Optional[dict[str, Any]] = None
        if self.wallet_stats_provider is not None:
            try:
                wallet_summary = await asyncio.wait_for(self.wallet_stats_provider(force=True), timeout=18.0)
            except Exception as exc:
                logger.debug("wallet_stats_provider gagal/timeout: %s", exc)
        if wallet_summary is None and self.status_provider is not None:
            rt = self.status_provider() or {}
            wallet_summary = rt.get("wallet_summary")
        text = "\n".join(_format_wallet_lines(wallet_summary))
        await update.message.reply_text(text)

    async def _cmd_accounts(self, update: Any, context: Any) -> None:
        if not self._is_authorized(update):
            return
        text = _format_accounts_text(self.db, self.config)
        await update.message.reply_text(text)

    async def _cmd_stats(self, update: Any, context: Any) -> None:
        if not self._is_authorized(update):
            return
        text = _format_stats_text(self.db)
        await update.message.reply_text(text)

    async def _cmd_pause(self, update: Any, context: Any) -> None:
        if not self._is_authorized(update):
            return
        args = getattr(context, "args", []) or []
        if not args:
            await update.message.reply_text("Format: /pause <account_id|all>")
            return

        target = args[0].strip()
        if target.lower() == "all":
            count = self.db.pause_all_active_accounts(reason="Paused via Telegram /pause all")
            await update.message.reply_text(f"{count} akun aktif telah di-pause.")
            return

        acc = self.db.get_account(target)
        if not acc:
            await update.message.reply_text(f"Akun tidak ditemukan: {target}")
            return

        self.db.update_account_status(
            target,
            "paused",
            pause_reason="Paused via Telegram",
        )
        await update.message.reply_text(f"Akun {target} di-pause.")

    async def _cmd_resume(self, update: Any, context: Any) -> None:
        if not self._is_authorized(update):
            return
        args = getattr(context, "args", []) or []
        if not args:
            await update.message.reply_text("Format: /resume <account_id|all>")
            return

        target = args[0].strip()
        if target.lower() == "all":
            count = self.db.resume_all_paused_accounts()
            await update.message.reply_text(f"{count} akun paused telah dilanjutkan (active).")
            return

        acc = self.db.get_account(target)
        if not acc:
            await update.message.reply_text(f"Akun tidak ditemukan: {target}")
            return

        self.db.update_account_status(
            target,
            "active",
            pause_reason=None,
            reset_failures=True,
        )
        await update.message.reply_text(f"Akun {target} dilanjutkan (active).")

    async def _cmd_lastshot(self, update: Any, context: Any) -> None:
        if not self._is_authorized(update):
            return
        args = getattr(context, "args", []) or []
        if not args:
            await update.message.reply_text("Format: /lastshot <account_id>")
            return

        account_id = args[0].strip()
        shot = find_latest_screenshot(self.db, self.config.screenshots_path, account_id)
        if not shot:
            await update.message.reply_text(f"Tidak ada screenshot ditemukan untuk akun {account_id}.")
            return

        with shot.open("rb") as fh:
            await update.message.reply_photo(
                photo=fh,
                caption=f"Screenshot terakhir {account_id}: {shot.name}",
            )


async def send_alert(
    text: str,
    photo_path: Optional[str | Path] = None,
    *,
    config: Optional[AppConfig] = None,
    db: Optional[Database] = None,
    level: str = "info",
    category: str = "system",
    account_id: Optional[str] = None,
) -> bool:
    """Module-level async helper to send a Telegram alert using config/.env."""
    from core.config import load_config

    cfg = config or load_config()
    database = db or Database(cfg.db_file_path)
    notifier = TelegramNotifier(cfg, database)
    return await notifier.send_alert(
        text,
        photo_path=photo_path,
        level=level,
        category=category,
        account_id=account_id,
    )
