"""SQLite state manager for accounts, tasks, actions, alerts, and daily_stats."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    handle TEXT NOT NULL,
    site TEXT NOT NULL DEFAULT 'pr.social',
    profile_dir TEXT NOT NULL,
    proxy TEXT,
    fingerprint_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'needs_login'
        CHECK(status IN ('active', 'paused', 'needs_login', 'challenge', 'disabled')),
    pause_reason TEXT,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_active_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    site TEXT NOT NULL,
    external_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'instagram',
    title TEXT,
    target_url TEXT,
    action_type TEXT,
    reward_usd REAL NOT NULL DEFAULT 0.0,
    verification_mode TEXT NOT NULL DEFAULT 'unknown'
        CHECK(verification_mode IN ('auto', 'screenshot', 'unknown')),
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued', 'running', 'completed', 'verified', 'failed', 'skipped', 'needs_manual')),
    attempts INTEGER NOT NULL DEFAULT 0,
    screenshot_path TEXT,
    screenshot_cleaned INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    raw_meta_json TEXT NOT NULL DEFAULT '{}',
    discovered_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE(site, external_id, account_id),
    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    task_id INTEGER,
    action_type TEXT NOT NULL,
    target_url TEXT,
    status TEXT NOT NULL CHECK(status IN ('ok', 'error', 'skipped', 'manual')),
    detail TEXT,
    duration_ms INTEGER,
    created_at TEXT NOT NULL,
    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE,
    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT,
    level TEXT NOT NULL CHECK(level IN ('info', 'warning', 'error', 'critical')),
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    screenshot_path TEXT,
    sent_telegram INTEGER NOT NULL DEFAULT 0,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS daily_stats (
    stat_date TEXT NOT NULL,
    account_id TEXT NOT NULL,
    tasks_discovered INTEGER NOT NULL DEFAULT 0,
    tasks_completed INTEGER NOT NULL DEFAULT 0,
    tasks_failed INTEGER NOT NULL DEFAULT 0,
    tasks_skipped INTEGER NOT NULL DEFAULT 0,
    earned_usd REAL NOT NULL DEFAULT 0.0,
    screenshots_taken INTEGER NOT NULL DEFAULT 0,
    screenshots_cleaned INTEGER NOT NULL DEFAULT 0,
    alerts_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(stat_date, account_id),
    FOREIGN KEY(account_id) REFERENCES accounts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_tasks_account_status ON tasks(account_id, status);
CREATE INDEX IF NOT EXISTS idx_tasks_reward ON tasks(reward_usd DESC);
CREATE INDEX IF NOT EXISTS idx_actions_account_created ON actions(account_id, created_at);
CREATE INDEX IF NOT EXISTS idx_alerts_ack ON alerts(acknowledged, created_at);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def today_iso(local_date: Optional[date] = None) -> str:
    return (local_date or date.today()).isoformat()


class Database:
    """Thread-safe SQLite manager for farm-agent state."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA busy_timeout = 5000;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)

    # ------------------------------------------------------------------
    # Accounts
    # ------------------------------------------------------------------
    def add_account(
        self,
        *,
        account_id: str,
        label: str,
        handle: str,
        site: str,
        profile_dir: str,
        proxy: Optional[str] = None,
        fingerprint: Optional[dict[str, Any]] = None,
        status: str = "needs_login",
    ) -> dict[str, Any]:
        now = utc_now_iso()
        fp_json = json.dumps(fingerprint or {}, ensure_ascii=False)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO accounts (
                    id, label, handle, site, profile_dir, proxy,
                    fingerprint_json, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    label,
                    handle,
                    site,
                    profile_dir,
                    proxy,
                    fp_json,
                    status,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return self._row_to_account(row)

    def get_account(self, account_id: str) -> Optional[dict[str, Any]]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return self._row_to_account(row) if row else None

    def list_accounts(
        self,
        *,
        site: Optional[str] = None,
        status: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if site:
            clauses.append("site = ?")
            params.append(site)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM accounts {where} ORDER BY created_at ASC, id ASC",
                params,
            ).fetchall()
        return [self._row_to_account(r) for r in rows]

    def update_account_status(
        self,
        account_id: str,
        status: str,
        *,
        pause_reason: Optional[str] = None,
        reset_failures: bool = False,
    ) -> bool:
        now = utc_now_iso()
        with self.connect() as conn:
            if reset_failures:
                cur = conn.execute(
                    """
                    UPDATE accounts
                    SET status = ?, pause_reason = ?, consecutive_failures = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, pause_reason, now, account_id),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE accounts
                    SET status = ?, pause_reason = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (status, pause_reason, now, account_id),
                )
        return cur.rowcount > 0

    def pause_all_active_accounts(self, reason: str = "Paused by operator") -> int:
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE accounts
                SET status = 'paused', pause_reason = ?, updated_at = ?
                WHERE status = 'active'
                """,
                (reason, now),
            )
        return cur.rowcount

    def resume_all_paused_accounts(self) -> int:
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE accounts
                SET status = 'active', pause_reason = NULL, consecutive_failures = 0, updated_at = ?
                WHERE status = 'paused'
                """,
                (now,),
            )
        return cur.rowcount

    def touch_account_active(self, account_id: str) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                "UPDATE accounts SET last_active_at = ?, updated_at = ? WHERE id = ?",
                (now, now, account_id),
            )

    def increment_account_failures(self, account_id: str) -> int:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE accounts
                SET consecutive_failures = consecutive_failures + 1, updated_at = ?
                WHERE id = ?
                """,
                (now, account_id),
            )
            row = conn.execute(
                "SELECT consecutive_failures FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
        return int(row["consecutive_failures"]) if row else 0

    def reset_account_failures(self, account_id: str) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                "UPDATE accounts SET consecutive_failures = 0, updated_at = ? WHERE id = ?",
                (now, account_id),
            )

    @staticmethod
    def _row_to_account(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["fingerprint"] = json.loads(d.get("fingerprint_json") or "{}")
        except json.JSONDecodeError:
            d["fingerprint"] = {}
        return d

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    def upsert_task(
        self,
        *,
        site: str,
        external_id: str,
        account_id: str,
        platform: str = "instagram",
        title: str = "",
        target_url: Optional[str] = None,
        action_type: Optional[str] = None,
        reward_usd: float = 0.0,
        verification_mode: str = "unknown",
        raw_meta: Optional[dict[str, Any]] = None,
    ) -> tuple[int, bool]:
        """Insert a task if new; returns (task_id, is_new)."""
        now = utc_now_iso()
        meta_json = json.dumps(raw_meta or {}, ensure_ascii=False)
        with self.connect() as conn:
            existing = conn.execute(
                """
                SELECT id FROM tasks
                WHERE site = ? AND external_id = ? AND account_id = ?
                """,
                (site, external_id, account_id),
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE tasks
                    SET title = COALESCE(NULLIF(?, ''), title),
                        reward_usd = CASE WHEN ? > reward_usd THEN ? ELSE reward_usd END,
                        target_url = COALESCE(?, target_url),
                        verification_mode = CASE
                            WHEN verification_mode = 'unknown' THEN ?
                            ELSE verification_mode
                        END
                    WHERE id = ?
                    """,
                    (
                        title,
                        reward_usd,
                        reward_usd,
                        target_url,
                        verification_mode,
                        existing["id"],
                    ),
                )
                return int(existing["id"]), False

            cur = conn.execute(
                """
                INSERT INTO tasks (
                    site, external_id, account_id, platform, title, target_url,
                    action_type, reward_usd, verification_mode, status,
                    raw_meta_json, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)
                """,
                (
                    site,
                    external_id,
                    account_id,
                    platform,
                    title,
                    target_url,
                    action_type,
                    float(reward_usd),
                    verification_mode,
                    meta_json,
                    now,
                ),
            )
            task_id = int(cur.lastrowid)

        self.bump_daily_stat(account_id, tasks_discovered=1)
        return task_id, True

    def get_queued_tasks(
        self,
        account_id: str,
        *,
        limit: int = 10,
        min_reward_usd: float = 0.0,
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                WHERE account_id = ? AND status = 'queued' AND reward_usd >= ?
                ORDER BY reward_usd DESC, discovered_at ASC
                LIMIT ?
                """,
                (account_id, min_reward_usd, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_task_running(self, task_id: int) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = 'running', attempts = attempts + 1, started_at = ?
                WHERE id = ?
                """,
                (now, task_id),
            )

    def mark_task_finished(
        self,
        task_id: int,
        status: str,
        *,
        verification_mode: Optional[str] = None,
        screenshot_path: Optional[str] = None,
        error_message: Optional[str] = None,
        earned_usd: Optional[float] = None,
    ) -> None:
        now = utc_now_iso()
        with self.connect() as conn:
            row = conn.execute("SELECT account_id, reward_usd FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if not row:
                return
            conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    verification_mode = COALESCE(?, verification_mode),
                    screenshot_path = COALESCE(?, screenshot_path),
                    error_message = ?,
                    finished_at = ?
                WHERE id = ?
                """,
                (status, verification_mode, screenshot_path, error_message, now, task_id),
            )
            account_id = row["account_id"]
            reward = float(earned_usd if earned_usd is not None else row["reward_usd"])

        if status in ("completed", "verified"):
            self.bump_daily_stat(
                account_id,
                tasks_completed=1,
                earned_usd=reward,
                screenshots_taken=1 if screenshot_path else 0,
            )
        elif status == "failed":
            self.bump_daily_stat(
                account_id,
                tasks_failed=1,
                screenshots_taken=1 if screenshot_path else 0,
            )
        elif status in ("skipped", "needs_manual"):
            self.bump_daily_stat(
                account_id,
                tasks_skipped=1,
                screenshots_taken=1 if screenshot_path else 0,
            )

    def requeue_task(self, task_id: int, error_message: Optional[str] = None) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE tasks SET status = 'queued', error_message = ? WHERE id = ?",
                (error_message, task_id),
            )

    def get_verified_uncleaned_screenshots(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, account_id, screenshot_path FROM tasks
                WHERE status IN ('verified', 'completed')
                  AND screenshot_path IS NOT NULL
                  AND screenshot_cleaned = 0
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_screenshot_cleaned(self, task_id: int, account_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE tasks SET screenshot_cleaned = 1 WHERE id = ?",
                (task_id,),
            )
        self.bump_daily_stat(account_id, screenshots_cleaned=1)

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------
    def log_action(
        self,
        *,
        account_id: str,
        action_type: str,
        status: str,
        task_id: Optional[int] = None,
        target_url: Optional[str] = None,
        detail: Optional[str] = None,
        duration_ms: Optional[int] = None,
    ) -> int:
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO actions (
                    account_id, task_id, action_type, target_url,
                    status, detail, duration_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (account_id, task_id, action_type, target_url, status, detail, duration_ms, now),
            )
            return int(cur.lastrowid)

    def count_actions_last_hour(self, account_id: str) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM actions
                WHERE account_id = ?
                  AND status = 'ok'
                  AND action_type IN ('execute_task', 'confirm', 'upload_proof')
                  AND created_at >= ?
                """,
                (account_id, cutoff),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def get_recent_actions(self, limit: int = 15, account_id: Optional[str] = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if account_id:
                rows = conn.execute(
                    "SELECT * FROM actions WHERE account_id = ? ORDER BY id DESC LIMIT ?",
                    (account_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM actions ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Alerts
    # ------------------------------------------------------------------
    def create_alert(
        self,
        *,
        level: str,
        category: str,
        message: str,
        account_id: Optional[str] = None,
        screenshot_path: Optional[str] = None,
        sent_telegram: bool = False,
    ) -> int:
        now = utc_now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO alerts (
                    account_id, level, category, message,
                    screenshot_path, sent_telegram, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    level,
                    category,
                    message,
                    screenshot_path,
                    1 if sent_telegram else 0,
                    now,
                ),
            )
            alert_id = int(cur.lastrowid)
        if account_id:
            self.bump_daily_stat(account_id, alerts_count=1)
        return alert_id

    def mark_alert_sent(self, alert_id: int) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE alerts SET sent_telegram = 1 WHERE id = ?", (alert_id,))

    def get_recent_alerts(
        self,
        limit: int = 10,
        *,
        only_unacknowledged: bool = False,
    ) -> list[dict[str, Any]]:
        where = "WHERE acknowledged = 0" if only_unacknowledged else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM alerts {where} ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Daily Stats
    # ------------------------------------------------------------------
    def bump_daily_stat(
        self,
        account_id: str,
        *,
        stat_date: Optional[str] = None,
        tasks_discovered: int = 0,
        tasks_completed: int = 0,
        tasks_failed: int = 0,
        tasks_skipped: int = 0,
        earned_usd: float = 0.0,
        screenshots_taken: int = 0,
        screenshots_cleaned: int = 0,
        alerts_count: int = 0,
    ) -> None:
        day = stat_date or today_iso()
        now = utc_now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_stats (
                    stat_date, account_id, tasks_discovered, tasks_completed,
                    tasks_failed, tasks_skipped, earned_usd, screenshots_taken,
                    screenshots_cleaned, alerts_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stat_date, account_id) DO UPDATE SET
                    tasks_discovered = tasks_discovered + excluded.tasks_discovered,
                    tasks_completed = tasks_completed + excluded.tasks_completed,
                    tasks_failed = tasks_failed + excluded.tasks_failed,
                    tasks_skipped = tasks_skipped + excluded.tasks_skipped,
                    earned_usd = ROUND(earned_usd + excluded.earned_usd, 6),
                    screenshots_taken = screenshots_taken + excluded.screenshots_taken,
                    screenshots_cleaned = screenshots_cleaned + excluded.screenshots_cleaned,
                    alerts_count = alerts_count + excluded.alerts_count,
                    updated_at = excluded.updated_at
                """,
                (
                    day,
                    account_id,
                    tasks_discovered,
                    tasks_completed,
                    tasks_failed,
                    tasks_skipped,
                    float(earned_usd),
                    screenshots_taken,
                    screenshots_cleaned,
                    alerts_count,
                    now,
                ),
            )

    def get_today_account_stats(self, account_id: str) -> dict[str, Any]:
        day = today_iso()
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM daily_stats WHERE stat_date = ? AND account_id = ?",
                (day, account_id),
            ).fetchone()
        if row:
            return dict(row)
        return {
            "stat_date": day,
            "account_id": account_id,
            "tasks_discovered": 0,
            "tasks_completed": 0,
            "tasks_failed": 0,
            "tasks_skipped": 0,
            "earned_usd": 0.0,
            "screenshots_taken": 0,
            "screenshots_cleaned": 0,
            "alerts_count": 0,
        }

    def get_daily_stats(
        self,
        *,
        days: int = 7,
        account_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        cutoff = (date.today() - timedelta(days=max(days - 1, 0))).isoformat()
        with self.connect() as conn:
            if account_id:
                rows = conn.execute(
                    """
                    SELECT * FROM daily_stats
                    WHERE stat_date >= ? AND account_id = ?
                    ORDER BY stat_date DESC, account_id ASC
                    """,
                    (cutoff, account_id),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM daily_stats
                    WHERE stat_date >= ?
                    ORDER BY stat_date DESC, account_id ASC
                    """,
                    (cutoff,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_today_summary(self) -> dict[str, Any]:
        day = today_iso()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(tasks_discovered), 0) AS tasks_discovered,
                    COALESCE(SUM(tasks_completed), 0) AS tasks_completed,
                    COALESCE(SUM(tasks_failed), 0) AS tasks_failed,
                    COALESCE(SUM(tasks_skipped), 0) AS tasks_skipped,
                    COALESCE(SUM(earned_usd), 0.0) AS earned_usd,
                    COALESCE(SUM(screenshots_taken), 0) AS screenshots_taken,
                    COALESCE(SUM(screenshots_cleaned), 0) AS screenshots_cleaned,
                    COALESCE(SUM(alerts_count), 0) AS alerts_count
                FROM daily_stats
                WHERE stat_date = ?
                """,
                (day,),
            ).fetchone()
            accounts = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM accounts GROUP BY status"
            ).fetchall()
        by_status = {r["status"]: int(r["cnt"]) for r in accounts}
        return {
            "stat_date": day,
            "tasks_discovered": int(row["tasks_discovered"]),
            "tasks_completed": int(row["tasks_completed"]),
            "tasks_failed": int(row["tasks_failed"]),
            "tasks_skipped": int(row["tasks_skipped"]),
            "earned_usd": round(float(row["earned_usd"]), 6),
            "screenshots_taken": int(row["screenshots_taken"]),
            "screenshots_cleaned": int(row["screenshots_cleaned"]),
            "alerts_count": int(row["alerts_count"]),
            "accounts_by_status": by_status,
        }
