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
from datetime import datetime, timezone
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
    # 3-column layout verified from live DOM:
    #   left: aside.card.s-nets | center: section.card.s-feed (div.rows > button.trow[data-row]) | right: aside.card.s-task
    "header_today": (
        "header a.today",
        "a[data-coach='today']",
        "a.today",
    ),
    "platform_filter_links": (
        "aside.card.s-nets a[href*='net='], aside a[href*='net='], nav a[href*='net=']",
        "button[data-network], a[data-network]",
    ),
    "sort_controls": (
        "section.s-feed button.dd:has-text('Urutkan')",
        "section.s-feed button.dd:has-text('Bayaran')",
        "section.s-feed button.dd:has-text('Sort')",
        "select:has(option:has-text('Bayaran'))",
        "button:has-text('Bayaran tertinggi')",
        "button:has-text('Highest payout')",
        "[role='combobox']",
    ),
    "task_cards": (
        "section.s-feed div.rows button.trow[data-row]",
        "div.rows button.trow[data-row]",
        "button.trow[data-row]",
        "button.trow",
        "[data-testid*='task-card'], [data-task-id]",
    ),
    "detail_panel": (
        "aside.card.s-task",
        "aside.s-task",
        "div.tk",
        "[data-testid*='task-detail'], [class*='task-detail'], [class*='detail-panel']",
    ),
    "start_buttons": (
        "aside.s-task button[data-go='start']",
        "div.tk-f button.btn-p",
        "button[data-go='start']",
        "button:has-text('Mulai')",
        "a:has-text('Mulai')",
        "button:has-text('Start')",
        "a:has-text('Start')",
    ),
    "next_task_buttons": (
        "aside.s-task button:has-text('Tugas berikutnya')",
        "aside.s-task a:has-text('Tugas berikutnya')",
        "aside.s-task button:has-text('Next task')",
        "aside.s-task a:has-text('Next task')",
    ),
    "show_another_task_buttons": (
        "aside.s-task button:has-text('Tampilkan tugas lain')",
        "aside.s-task a:has-text('Tampilkan tugas lain')",
        "aside.s-task button:has-text('Show another task')",
        "aside.s-task a:has-text('Show another task')",
    ),
    "open_active_task_buttons": (
        "aside.s-task button:has-text('Buka tugas tersebut')",
        "aside.s-task a:has-text('Buka tugas tersebut')",
        "aside.s-task button:has-text('Open that task')",
        "aside.s-task button:has-text('Open active task')",
    ),
    "open_profile_buttons": (
        "aside.s-task a[href*='instagram.com']",
        "aside.s-task button:has-text('Buka profil dan ikuti')",
        "aside.s-task a:has-text('Buka profil dan ikuti')",
        "aside.s-task button:has-text('Open profile and follow')",
        "aside.s-task a:has-text('Open profile and follow')",
        "aside.s-task a[target='_blank'][href^='http']:not([href*='pr.social'])",
    ),
    "target_links": (
        "aside.s-task a[href*='instagram.com']",
        "aside.s-task a[target='_blank'][href^='http']:not([href*='pr.social'])",
        "aside.s-task a[href^='http']:not([href*='pr.social'])",
    ),
    "confirm_buttons": (
        "aside.s-task button:has-text('Periksa follow saya')",
        "aside.s-task button:has-text('Periksa like saya')",
        "aside.s-task button:has-text('Periksa komentar saya')",
        "aside.s-task button:has-text('Konfirmasi')",
        "aside.s-task button:has-text('Confirm')",
        "button:has-text('Periksa follow saya')",
        "button:has-text('Periksa like saya')",
        "button:has-text('Periksa komentar saya')",
        "button:has-text('Konfirmasi')",
        "button:has-text('Confirm')",
        "button:has-text('Periksa')",
        "button:has-text('Check my follow')",
        "button:has-text('Verify')",
    ),
    "upload_inputs": (
        "aside.s-task input[type='file']",
        "input[type='file']",
    ),
    "submit_proof_buttons": (
        "aside.s-task button:has-text('Kirim bukti')",
        "aside.s-task button:has-text('Kirim')",
        "aside.s-task button:has-text('Konfirmasi')",
        "aside.s-task button:has-text('Confirm')",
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
        "a[href*='/login']:has-text('Sign in')",
        "button:has-text('Masuk')",
    ),
    # Target Instagram action selectors (strictly forward-only; never unfollow/unlike)
    "ig_header_action_candidates": (
        "header button",
        "header [role='button']",
    ),
    "ig_follow_buttons": (
        "header button:text-is('Ikuti')",
        "header button:text-is('Follow')",
        "header button:text-is('Ikuti Balik')",
        "header button:text-is('Follow Back')",
        "header [role='button']:text-is('Ikuti')",
        "header [role='button']:text-is('Follow')",
        "header [role='button']:text-is('Ikuti Balik')",
        "header [role='button']:text-is('Follow Back')",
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
    "pure_follow_markers": (
        "ikuti di instagram",
        "follow on instagram",
    ),
    "unsupported_requirement_markers": (
        "komentar",
        "komen",
        "comment",
        "balas",
        "reply",
        "repost",
        "bagikan",
        "share",
        "story",
        "cerita",
        "simpan",
        "save",
        "unggah",
        "upload",
        "bukti",
    ),
    "screenshot_keyword_markers": (
        "screenshot",
        "tangkapan layar",
    ),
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
    "in_progress_markers": (
        "sedang dikerjakan",
        "in progress",
        "batalkan tugas",
        "cancel task",
    ),
    "other_active_task_markers": (
        "anda masih memiliki tugas lain yang sedang dikerjakan",
        "buka tugas tersebut",
        "you still have another task in progress",
        "open that task",
    ),
    "pending_verification_markers": (
        "follow anda sedang diperiksa",
        "mohon tunggu beberapa menit",
        "being checked",
        "verifying your follow",
        "tampilkan tugas lain",
        "show another task",
    ),
    "challenge_url_tokens": (
        "recaptcha",
        "auth_platform/afad",
        "challenge",
        "checkpoint",
    ),
    "challenge_text_markers": (
        "saya bukan robot",
        "i'm not a robot",
        "verify you're human",
        "verify you are human",
        "coba lagi nanti",
        "try again later",
    ),
    "slot_exhausted_markers": (
        "semua slot sudah terisi",
        "slot terakhir baru saja diambil",
        "all slots are filled",
        "last slot was just taken",
        "tugas berikutnya",
        "next task",
    ),
    "slot_zero_re": re.compile(
        r"sisa(?:\s+slot)?\s*[:\-]?\s*0\b|\b0\s*(?:tersisa|slot|remaining|left)\b",
        re.IGNORECASE,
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
        "diikuti",
        "requested",
        "diminta",
        "unfollow",
        "berhenti mengikuti",
    ),
    "ig_follow_action_re": re.compile(
        r"^(?:ikuti|follow|ikuti balik|follow back)$",
        re.IGNORECASE,
    ),
    "ig_already_following_re": re.compile(
        r"^(?:mengikuti|diikuti|following|diminta|requested)$",
        re.IGNORECASE,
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
    "start_reward_re": re.compile(
        r"(?:mulai|start)\s*[·•\-]?\s*\$\s*(\d+(?:[.,]\d+)?)",
        re.IGNORECASE,
    ),
    "username_re": re.compile(r"(@[A-Za-z0-9_.]+)"),
    "countdown_re": re.compile(
        r"(?:periksa dalam|check in|verify in|tunggu)\s+(\d+)\s*(?:dtk|detik|s|sec)",
        re.IGNORECASE,
    ),
    "live_today_re": re.compile(
        r"(?:hari ini|today)\s*\$?\s*(\d+(?:[.,]\d+)?)\s*[·•\-]?\s*([\d,.]+)\s*(?:tugas|tasks?)",
        re.IGNORECASE | re.DOTALL,
    ),
    "live_pending_re": re.compile(
        r"(?:sedang ditinjau|under review|pending review)\s*[:\-]?\s*([\d,.]+)",
        re.IGNORECASE,
    ),
    "wallet_available_re": re.compile(
        r"(?:saldo|balance)\b.{0,120}?\$\s*(\d+(?:[.,]\d+)?)",
        re.IGNORECASE | re.DOTALL,
    ),
    "wallet_pending_re": re.compile(
        r"(?:dalam pencairan|pending withdrawal|in withdrawal|processing)\s*\$\s*(\d+(?:[.,]\d+)?)",
        re.IGNORECASE,
    ),
    "wallet_withdrawn_re": re.compile(
        r"(?:dicairkan|withdrawn|paid out)\s*\$\s*(\d+(?:[.,]\d+)?)",
        re.IGNORECASE,
    ),
    "wallet_lifetime_re": re.compile(
        r"(?:penghasilan|earnings?|earned)\s*\$\s*(\d+(?:[.,]\d+)?)",
        re.IGNORECASE,
    ),
    "live_balance_re": re.compile(
        r"(?:saldo|balance|dompet)\s*[:\-]?\s*\$\s*(\d+(?:[.,]\d+)?)",
        re.IGNORECASE,
    ),
    "slots_ratio_re": re.compile(r"(\d+)\s*/\s*(\d+)"),
    "slots_left_re": re.compile(
        r"(?:sisa(?:\s+slot)?|remaining|left)\s*[:\-]?\s*([\d,.]+)|([\d,.]+)\s*(?:slot|tersisa|left|remaining)",
        re.IGNORECASE,
    ),
}

# Explicit action keyword mapping (Indonesian + English)
_ACTION_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("comment", ("komentar", "comment", "komen", "balas")),
    ("like", ("suka", "like", "menyukai")),
    ("follow", ("ikuti di instagram", "follow on instagram", "ikuti", "follow", "pengikut")),
)


def _parse_int_number(raw: str) -> Optional[int]:
    digits = raw.replace(",", "").replace(".", "").strip()
    if not digits.isdigit():
        return None
    return int(digits)


def _parse_reward(text: str) -> float:
    m = TEXT_PATTERNS["start_reward_re"].search(text) or TEXT_PATTERNS["reward_re"].search(text)
    if not m:
        return 0.0
    raw = m.group(1).replace(",", ".")
    try:
        return float(raw)
    except ValueError:
        return 0.0


def _parse_username(text: str) -> Optional[str]:
    m = TEXT_PATTERNS["username_re"].search(text)
    return m.group(1) if m else None


def _parse_slots_remaining(text: str) -> Optional[int]:
    """Return remaining slots if detectable (supports comma thousands like '15,927 tersisa')."""
    m_left = TEXT_PATTERNS["slots_left_re"].search(text)
    if m_left:
        raw = m_left.group(1) or m_left.group(2)
        if raw is not None:
            parsed = _parse_int_number(raw)
            if parsed is not None:
                return parsed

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


def _strip_auto_verify_negations(lower_text: str) -> str:
    """Remove phrases like 'tangkapan layar tidak diperlukan' so they don't falsely reject auto-verify."""
    cleaned = lower_text
    for phrase in TEXT_PATTERNS["auto_verify_markers"]:
        if phrase in cleaned:
            cleaned = cleaned.replace(phrase, " ")
    return cleaned


def _check_follow_only_auto_verify(
    title: str,
    text: str,
    *,
    has_file_input: bool = False,
    require_auto_marker: bool = False,
) -> Optional[str]:
    """Return rejection reason if task is NOT pure Follow + Auto-Verify, else None."""
    if has_file_input:
        return "Input upload file (input[type='file']) terdeteksi."

    title_lower = (title or "").strip().lower()
    if title_lower and not any(m in title_lower for m in TEXT_PATTERNS["pure_follow_markers"]):
        return f"Bukan tugas follow murni ({title!r})."

    raw_lower = (text or "").lower()
    has_auto_marker = any(m in raw_lower for m in TEXT_PATTERNS["auto_verify_markers"])

    # Check non-follow requirements first
    for marker in TEXT_PATTERNS["unsupported_requirement_markers"]:
        if marker in raw_lower:
            return f"Syarat non-follow terdeteksi ({marker!r})."

    # Strip auto-verify negation phrases before checking 'screenshot'/'tangkapan layar'
    cleaned = _strip_auto_verify_negations(raw_lower)
    for marker in TEXT_PATTERNS["screenshot_keyword_markers"]:
        if marker in cleaned:
            return f"Syarat screenshot terdeteksi ({marker!r})."

    if require_auto_marker and not has_auto_marker:
        return "Penanda verifikasi otomatis ('Kami memeriksanya sendiri') tidak ditemukan."

    return None


def _is_task_in_progress(panel_text: str) -> bool:
    """Detect when the right-hand panel is already in 'Sedang dikerjakan' state."""
    lower = (panel_text or "").lower()
    if any(m in lower for m in TEXT_PATTERNS["other_active_task_markers"]):
        return False
    return any(m in lower for m in TEXT_PATTERNS["in_progress_markers"])


def _has_other_active_task_notice(panel_text: str) -> bool:
    lower = (panel_text or "").lower()
    return any(m in lower for m in TEXT_PATTERNS["other_active_task_markers"])


def _is_pending_verification(panel_text: str, *, has_show_another_button: bool = False) -> Optional[str]:
    """Detect 'Follow Anda sedang diperiksa' / 'Tampilkan tugas lain' pending state."""
    if has_show_another_button:
        return "Tombol 'Tampilkan tugas lain' terdeteksi (verifikasi follow masih tertunda)."

    lower = (panel_text or "").lower()
    for marker in TEXT_PATTERNS["pending_verification_markers"]:
        if marker in lower:
            return f"Verifikasi follow tertunda ({marker!r})."

    return None


def _check_challenge_signals(url: str, body_text: str) -> Optional[str]:
    """Detect CAPTCHA/challenge/rate-limit signals in URL or page text (ID & EN)."""
    url_lower = (url or "").lower()
    for token in TEXT_PATTERNS["challenge_url_tokens"]:
        if token in url_lower:
            return f"URL challenge terdeteksi ({token!r}): {url}"

    text_lower = (body_text or "").lower()
    for marker in TEXT_PATTERNS["challenge_text_markers"]:
        if marker in text_lower:
            return f"Teks challenge/limit terdeteksi ({marker!r})"

    return None


def _is_slot_exhausted(panel_text: str, *, has_next_task_button: bool = False) -> Optional[str]:
    """Detect 'all slots filled' / 'SISA SLOT: 0' / 'Tugas berikutnya' state in aside.card.s-task."""
    if has_next_task_button:
        return "Tombol 'Tugas berikutnya' terdeteksi (slot tugas habis)."

    lower = (panel_text or "").lower()
    for marker in TEXT_PATTERNS["slot_exhausted_markers"]:
        if marker in lower:
            return f"Slot habis terdeteksi ({marker!r})."

    if TEXT_PATTERNS["slot_zero_re"].search(panel_text or ""):
        return "SISA SLOT: 0 terdeteksi."

    return None


def parse_live_stats_text(
    header_today_text: str,
    main_text: str = "",
    *,
    source_url: str = "",
) -> Optional[dict[str, Any]]:
    """Parse live pr.social stats from header ('Hari ini $X · N tugas') or /my-tasks KPI text."""
    today_earned: Optional[float] = None
    today_tasks: Optional[int] = None
    balance_usd: Optional[float] = None
    pending_review_count: Optional[int] = None

    for candidate in (header_today_text, main_text):
        if not candidate:
            continue
        m = TEXT_PATTERNS["live_today_re"].search(candidate)
        if m:
            try:
                today_earned = float(m.group(1).replace(",", "."))
            except ValueError:
                pass
            today_tasks = _parse_int_number(m.group(2))
            break

    combined = f"{header_today_text or ''}\n{main_text or ''}"
    m_pending = TEXT_PATTERNS["live_pending_re"].search(combined)
    if m_pending:
        pending_review_count = _parse_int_number(m_pending.group(1))

    m_bal = TEXT_PATTERNS["live_balance_re"].search(combined)
    if m_bal:
        try:
            balance_usd = float(m_bal.group(1).replace(",", "."))
        except ValueError:
            pass

    if (
        today_earned is None
        and today_tasks is None
        and balance_usd is None
        and pending_review_count is None
    ):
        return None

    return {
        "today_earned_usd": today_earned,
        "today_tasks_count": today_tasks,
        "balance_usd": balance_usd,
        "pending_review_count": pending_review_count,
        "source_url": source_url,
    }


def parse_wallet_stats_text(
    main_text: str,
    *,
    h_money_text: str = "",
    h_stats_text: str = "",
    source_url: str = "",
) -> Optional[dict[str, Any]]:
    """Parse live pr.social/wallet balances safely for both active and brand-new accounts."""
    def _parse_usd(raw: str) -> float:
        return float(raw.replace(",", ".").strip())

    available_usd: Optional[float] = None
    if h_money_text:
        m = TEXT_PATTERNS["wallet_available_re"].search(h_money_text) or TEXT_PATTERNS["reward_re"].search(h_money_text)
        if m:
            available_usd = _parse_usd(m.group(1))
    if available_usd is None and main_text:
        m = TEXT_PATTERNS["wallet_available_re"].search(main_text)
        if m:
            available_usd = _parse_usd(m.group(1))

    stats_blob = h_stats_text or main_text or ""
    pending_wd_usd: Optional[float] = None
    withdrawn_usd: Optional[float] = None
    lifetime_earned_usd: Optional[float] = None

    m_pend = TEXT_PATTERNS["wallet_pending_re"].search(stats_blob)
    if m_pend:
        pending_wd_usd = _parse_usd(m_pend.group(1))
    m_wd = TEXT_PATTERNS["wallet_withdrawn_re"].search(stats_blob)
    if m_wd:
        withdrawn_usd = _parse_usd(m_wd.group(1))
    m_life = TEXT_PATTERNS["wallet_lifetime_re"].search(stats_blob)
    if m_life:
        lifetime_earned_usd = _parse_usd(m_life.group(1))

    if (
        available_usd is None
        and pending_wd_usd is None
        and withdrawn_usd is None
        and lifetime_earned_usd is None
    ):
        return None

    avail = round(available_usd or 0.0, 6)
    pend = round(pending_wd_usd or 0.0, 6)
    wd = round(withdrawn_usd or 0.0, 6)
    life = round(lifetime_earned_usd if lifetime_earned_usd is not None else (avail + pend + wd), 6)

    return {
        "available_usd": avail,
        "pending_wd_usd": pend,
        "withdrawn_usd": wd,
        "lifetime_earned_usd": life,
        "source_url": source_url,
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _task_sort_key(task: DiscoveredTask) -> tuple[bool, int, float, int]:
    """Sort key: regular first, slots > 5, highest reward, largest remaining slots tie-breaker."""
    slots = task.raw_meta.get("slots_remaining")
    has_slots = 1 if (slots is None or int(slots) > 5) else 0
    slots_val = int(slots) if slots is not None else -1
    return (
        bool(task.raw_meta.get("is_premium", False)),
        -has_slots,
        -float(task.reward_usd),
        -slots_val,
    )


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

    def _resolve_pr_social_page(self, page: Any) -> Any:
        """Select the open tab whose URL contains 'pr.social' so we never operate on instagram.com."""
        if "pr.social" in (getattr(page, "url", "") or "").lower():
            return page
        ctx = getattr(page, "context", None)
        pages = getattr(ctx, "pages", None) or []
        # Prefer exact tasks tab if multiple pr.social tabs exist
        for p in pages:
            if "pr.social/tasks" in (getattr(p, "url", "") or "").lower():
                return p
        for p in pages:
            if "pr.social" in (getattr(p, "url", "") or "").lower():
                return p
        return page

    async def _ensure_tasks_page(self, page: Any, *, force_reload: bool = False) -> tuple[Any, Any]:
        target_page = self._resolve_pr_social_page(page)
        target_url = self.site_config.tasks_url or f"{self.site_config.base_url.rstrip('/')}/tasks?net={self.default_platform}"
        current_url = (getattr(target_page, "url", "") or "").lower()
        if not force_reload and "pr.social/tasks" in current_url and f"net={self.default_platform}" in current_url:
            return target_page, None
        timeout_ms = int(self.site_config.verification_timeout_sec * 1000)
        response = await target_page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
        await target_page.wait_for_timeout(1200)
        return target_page, response

    async def _apply_sort_order(self, page: Any) -> None:
        """Best-effort attempt to sort the middle task list by 'Bayaran tertinggi'."""
        if not self.sort_order:
            return
        for selector in PR_SOCIAL_SELECTORS["sort_controls"]:
            try:
                ctrl = page.locator(selector).first
                if await ctrl.count() == 0 or not await ctrl.is_visible():
                    continue
                current_text = (await ctrl.inner_text() or "").strip().lower()
                if self.sort_order.lower() in current_text:
                    # Already sorted by desired option (avoid toggling dropdown needlessly)
                    return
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

    async def detect_captcha(self, page: Any) -> Optional[str]:
        """Extend base CAPTCHA detection with pr.social / Instagram challenge URL & ID/EN text markers."""
        current_url = ""
        try:
            current_url = getattr(page, "url", "") or ""
        except Exception:
            pass

        body_text = ""
        try:
            body_text = (await page.inner_text("body") or "")[:5000]
        except Exception:
            pass

        signal = _check_challenge_signals(current_url, body_text)
        if signal:
            return signal

        return await super().detect_captcha(page)

    async def fetch_live_stats(
        self,
        page: Any,
        *,
        timeout_sec: float = 5.0,
    ) -> Optional[dict[str, Any]]:
        """Read-only extraction of today's earnings/tasks/pending stats from the open pr.social tab.

        Never navigates, clicks, refreshes, or closes tabs. Returns None on error/timeout.
        """
        async def _read() -> Optional[dict[str, Any]]:
            target = self._resolve_pr_social_page(page)
            url = getattr(target, "url", "") or ""
            if "pr.social" not in url.lower():
                return None

            header_text = ""
            for selector in PR_SOCIAL_SELECTORS["header_today"]:
                try:
                    loc = target.locator(selector).first
                    if await loc.count() > 0:
                        header_text = (await loc.inner_text() or "").strip()
                        if header_text:
                            break
                except Exception:
                    continue

            main_text = ""
            if not header_text or "/my-tasks" in url.lower() or "/wallet" in url.lower() or "/dashboard" in url.lower():
                try:
                    main_text = (await target.inner_text("main") or "")[:3000]
                except Exception:
                    try:
                        main_text = (await target.inner_text("body") or "")[:3000]
                    except Exception:
                        pass

            return parse_live_stats_text(header_text, main_text, source_url=url)

        try:
            return await asyncio.wait_for(_read(), timeout=timeout_sec)
        except Exception as exc:
            logger.debug("fetch_live_stats gagal/timeout: %s", exc)
            return None

    async def _check_pending_verification_panel(self, page: Any, panel_text: str) -> Optional[str]:
        other_btn = await self._find_first_visible(page, PR_SOCIAL_SELECTORS["show_another_task_buttons"])
        return _is_pending_verification(panel_text, has_show_another_button=other_btn is not None)

    async def _check_slot_exhausted_panel(self, page: Any, panel_text: str) -> Optional[str]:
        next_btn = await self._find_first_visible(page, PR_SOCIAL_SELECTORS["next_task_buttons"])
        return _is_slot_exhausted(panel_text, has_next_task_button=next_btn is not None)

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

        # target_links is strictly scoped inside aside.s-task, so legitimate targets
        # like https://www.instagram.com/prsocial.app/ are allowed!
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

    async def _extract_panel_username(self, page: Any) -> Optional[str]:
        """Read @username currently displayed in aside.s-task header (useful after switching active task)."""
        try:
            el = page.locator("aside.s-task div.tk-h p bdi").first
            if await el.count() > 0:
                txt = (await el.inner_text() or "").strip()
                if txt.startswith("@"):
                    return txt
        except Exception:
            pass
        return None

    async def _open_profile_from_panel(
        self,
        page: Any,
        context: Any,
        task: dict[str, Any],
        *,
        username: Optional[str] = None,
    ) -> tuple[Optional[Any], Optional[str]]:
        """Fallback: locate 'Buka profil dan ikuti' link/button inside aside.s-task and open it."""
        # 1. Try direct href inside aside.s-task first (most reliable, never steals focus)
        url = await self._extract_target_url(page, task)
        if url and "pr.social" not in url and url.rstrip("/") != "https://www.instagram.com":
            return None, url

        # 2. Fallback: click visible 'Buka profil dan ikuti' control and watch for a new tab
        open_btn = await self._find_first_visible(page, PR_SOCIAL_SELECTORS["open_profile_buttons"])
        if open_btn is not None:
            href = None
            try:
                href = await open_btn.get_attribute("href")
            except Exception:
                pass
            if href and "pr.social" not in href and href.rstrip("/") != "https://www.instagram.com":
                return None, urljoin(self.site_config.base_url, href)

            before = list(context.pages)
            try:
                await open_btn.click()
                for _ in range(6):
                    await page.wait_for_timeout(500)
                    opened = self._find_opened_target_tab(context, before, username=username)
                    if opened is not None:
                        return opened, getattr(opened, "url", None)
            except Exception as exc:
                logger.debug("Gagal klik tombol 'Buka profil dan ikuti': %s", exc)

        return None, None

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

    async def inspect_ig_follow_state(self, target_page: Any) -> tuple[str, Optional[Any], str]:
        """Inspect Instagram profile <header> for follow/following action buttons.

        Strictly searches <header> first to avoid 'Saran untuk Anda' buttons and
        matches exact button text (never substring on stats like '4.468 diikuti').

        Returns:
            (state, locator_or_none, matched_label)
            where state in {'ready_to_follow', 'already_following', 'not_found'}.
        """
        follow_re = TEXT_PATTERNS["ig_follow_action_re"]
        already_re = TEXT_PATTERNS["ig_already_following_re"]

        for selector in PR_SOCIAL_SELECTORS["ig_header_action_candidates"]:
            try:
                loc = target_page.locator(selector)
                count = min(await loc.count(), 40)
                for idx in range(count):
                    item = loc.nth(idx)
                    try:
                        if not await item.is_visible():
                            continue
                        raw_text = await item.inner_text() or ""
                        label = re.sub(r"\s+", " ", raw_text).strip()
                        if not label:
                            continue
                        if already_re.match(label):
                            return "already_following", item, label
                        if follow_re.match(label):
                            return "ready_to_follow", item, label
                    except Exception:
                        continue
            except Exception as exc:
                logger.debug("Gagal memindai selector header %s: %s", selector, exc)

        return "not_found", None, ""

    async def _wait_for_ig_profile_ready(
        self,
        target_page: Any,
        *,
        timeout_sec: int = 30,
    ) -> tuple[str, Optional[Any], str]:
        """Poll Instagram SPA every 1s until <header> follow/following action button is visible.

        Runs silently in the background without stealing OS window focus.
        """
        deadline = time.monotonic() + max(5, timeout_sec)
        while time.monotonic() < deadline:
            state, btn, label = await self.inspect_ig_follow_state(target_page)
            if state in ("ready_to_follow", "already_following"):
                return state, btn, label

            # Stop early if challenge or login wall appeared
            if await self.detect_captcha(target_page) or await self.detect_logged_out(target_page):
                return "not_found", None, ""

            await asyncio.sleep(1.0)

        return "not_found", None, ""

    def _find_opened_target_tab(
        self,
        context: Any,
        before_pages: list[Any],
        *,
        username: Optional[str] = None,
    ) -> Optional[Any]:
        """Compare tab list before/after clicking Mulai to locate the target Instagram tab."""
        before_set = set(before_pages)
        new_pages = [p for p in context.pages if p not in before_set]
        clean_user = (username or "").lstrip("@").strip().lower()

        # Prefer newly opened tab matching the target username (never IG home)
        if clean_user:
            for p in new_pages:
                url = (getattr(p, "url", "") or "").lower()
                if clean_user in url and "pr.social" not in url:
                    return p

        for p in new_pages:
            url = (getattr(p, "url", "") or "").strip().lower().rstrip("/")
            if url and "pr.social" not in url and url != "https://www.instagram.com":
                return p

        # Fallback: already-open tab matching target username exactly
        if clean_user:
            for p in context.pages:
                url = (getattr(p, "url", "") or "").lower()
                if f"instagram.com/{clean_user}" in url:
                    return p

        return None

    async def _perform_instagram_action(
        self,
        target_page: Any,
        action_type: str,
        *,
        comment_text: Optional[str] = None,
    ) -> tuple[bool, str]:
        """Execute forward-only social action on target tab (NO unfollow / NO unlike)."""
        await self.human_delay(1.0, 2.5)

        if action_type == "follow":
            state, btn, label = await self._wait_for_ig_profile_ready(target_page, timeout_sec=30)
            if state == "already_following":
                return True, f"Sudah berstatus {label!r} (dilewati, tidak unfollow)."

            if state == "ready_to_follow" and btn is not None:
                await self.human_delay(0.8, 1.8)
                await btn.click()
                await self.human_delay(1.5, 3.0)
                return True, f"Klik tombol {label!r} berhasil."

            return False, "Tombol Follow/Ikuti tidak ditemukan pada <header> tab target setelah menunggu 30s."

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
            page, response = await self._ensure_tasks_page(page)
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
        page, _ = await self._ensure_tasks_page(page)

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

                # Structured extraction matching real pr.social row DOM
                action_label = ""
                handle = None
                reward_text = ""
                try:
                    b_el = card.locator("span.tr-m b").first
                    if await b_el.count() > 0:
                        action_label = (await b_el.inner_text() or "").strip()
                    bdi_el = card.locator("span.tr-m small.ml bdi").first
                    if await bdi_el.count() > 0:
                        handle = (await bdi_el.inner_text() or "").strip() or None
                    rw_el = card.locator("span.tr-r").first
                    if await rw_el.count() > 0:
                        reward_text = (await rw_el.inner_text() or "").strip()
                except Exception:
                    pass

                if not handle:
                    handle = _parse_username(text)

                reward = _parse_reward(reward_text or text)
                if reward < float(self.site_config.min_reward_usd or 0.0):
                    continue

                is_premium = _is_premium_task(text)
                if self.skip_premium_manual_review and is_premium:
                    logger.debug("[%s] Melewati tugas Premium (manual review): %s", account_id, text[:60])
                    continue

                slots_left = _parse_slots_remaining(text)
                if slots_left is not None and slots_left <= 5:
                    logger.debug(
                        "[%s] Melewati tugas dengan sisa slot tipis (%s <= 5): %s",
                        account_id,
                        slots_left,
                        text[:60],
                    )
                    continue

                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                if not action_label:
                    action_label = lines[0][:100] if lines else f"pr.social task #{idx + 1}"

                # Mandatory filter: pure Follow on Instagram only (skip comment/share/screenshot/etc.)
                reject_reason = _check_follow_only_auto_verify(
                    action_label,
                    text,
                    has_file_input=False,
                    require_auto_marker=False,
                )
                if reject_reason:
                    logger.debug("[%s] Melewati tugas non-follow/unsupported: %s | %s", account_id, reject_reason, text[:60])
                    continue

                title = f"{action_label} {handle}".strip() if (handle and handle not in action_label) else action_label
                title = title[:140]

                action_type = _infer_action_type(text)
                ver_mode = _infer_verification_mode(text)

                raw_id = (
                    await card.get_attribute("data-row")
                    or await card.get_attribute("data-task-id")
                    or await card.get_attribute("data-id")
                )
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
                            "data_row": raw_id,
                            "username": handle,
                            "action_label": action_label,
                            "is_premium": is_premium,
                            "slots_remaining": slots_left,
                            "snippet": text[:300],
                        },
                    )
                )
            except Exception as exc:
                logger.debug("[%s] Gagal mem-parsing kartu tugas #%d: %s", account_id, idx, exc)

        # Prioritize regular tasks, highest reward, and largest remaining slots on ties
        discovered.sort(key=_task_sort_key)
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

        # Always select the pr.social tab (never instagram.com)
        page, _ = await self._ensure_tasks_page(page)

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

        # Select the matching task card in the center column (in dry_run, avoid clicking if already selected)
        data_row = meta.get("data_row")
        username = meta.get("username") or _parse_username(str(task.get("title") or ""))
        selected_card = False

        if dry_run:
            # Read-only in dry-run: do not click rows unnecessarily if detail panel is already showing this task
            current_detail, _ = await self._get_detail_panel_text(page)
            if username and username.lower() in current_detail.lower():
                selected_card = True

        if not selected_card and not dry_run and data_row:
            try:
                exact_row = page.locator(f"button.trow[data-row='{data_row}']").first
                if await exact_row.count() > 0 and await exact_row.is_visible():
                    await exact_row.click()
                    await page.wait_for_timeout(800)
                    selected_card = True
            except Exception:
                pass

        if not selected_card and not dry_run and username:
            try:
                match_card = page.locator("button.trow", has_text=username).first
                if await match_card.count() > 0 and await match_card.is_visible():
                    await match_card.click()
                    await page.wait_for_timeout(800)
                    selected_card = True
            except Exception:
                pass

        if not selected_card and not dry_run:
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

        # Pre-check pending_verification BEFORE clicking 'Mulai' (do NOT click anything)
        pending_reason = await self._check_pending_verification_panel(page, panel_text)
        if pending_reason:
            logger.info(
                "[%s] Task=%s dilewati (pending_verification sebelum Mulai): %s",
                account_id,
                task_id,
                pending_reason,
            )
            return TaskExecutionResult(
                status="skipped",
                verification_mode="unknown",
                detail=f"pending_verification: {pending_reason}",
                error_message="pending_verification",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # Pre-check slot exhausted BEFORE clicking 'Mulai'
        exhausted_reason = await self._check_slot_exhausted_panel(page, panel_text)
        if exhausted_reason:
            logger.info("[%s] Task=%s dilewati (slot_exhausted sebelum Mulai): %s", account_id, task_id, exhausted_reason)
            return TaskExecutionResult(
                status="skipped",
                verification_mode="unknown",
                detail=f"slot_exhausted: {exhausted_reason}",
                error_message="slot_exhausted",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        # Mandatory pre-check: Follow Only + Auto-Verify (BEFORE clicking 'Mulai')
        # Skip only when switching to an already active task ('Buka tugas tersebut') or already 'Sedang dikerjakan'
        if not _has_other_active_task_notice(panel_text) and not _is_task_in_progress(panel_text):
            unsupported_reason = _check_follow_only_auto_verify(
                str(meta.get("action_label") or task.get("title") or ""),
                panel_text,
                has_file_input=has_file_input,
                require_auto_marker=True,
            )
            if unsupported_reason:
                logger.info(
                    "[%s] Task=%s dilewati (unsupported_requirement sebelum Mulai): %s",
                    account_id,
                    task_id,
                    unsupported_reason,
                )
                return TaskExecutionResult(
                    status="skipped",
                    verification_mode="unknown",
                    detail=f"unsupported_requirement: {unsupported_reason}",
                    error_message="unsupported_requirement",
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

        # Live mode: handle already in-progress task, other active task banner, or click 'Mulai'
        context = page.context
        before_pages = list(context.pages)
        popup_target_page: Optional[Any] = None

        # Case 1: 'Anda masih memiliki tugas lain yang sedang dikerjakan' -> click 'Buka tugas tersebut'
        if _has_other_active_task_notice(panel_text):
            open_active_btn = await self._find_first_visible(page, PR_SOCIAL_SELECTORS["open_active_task_buttons"])
            if open_active_btn is not None:
                logger.info("[%s] Terdeteksi tugas aktif lain — mengklik 'Buka tugas tersebut'.", account_id)
                await self.human_delay(0.6, 1.2)
                await open_active_btn.click()
                await page.wait_for_timeout(1200)
                panel_text, has_file_input = await self._get_detail_panel_text(page)
                active_user = await self._extract_panel_username(page)
                if active_user:
                    username = active_user
                target_url = await self._extract_target_url(page, task) or target_url
                start_btn = None

        already_in_progress = _is_task_in_progress(panel_text)
        if already_in_progress:
            logger.info("[%s] Task=%s sudah berstatus 'Sedang dikerjakan' — lewati tombol Mulai.", account_id, task_id)
            active_user = await self._extract_panel_username(page)
            if active_user:
                username = active_user
            popup_target_page = self._find_opened_target_tab(context, [], username=username)
            target_url = await self._extract_target_url(page, task) or target_url
        elif start_btn:
            await self.human_delay(1.0, 2.5)
            await start_btn.click()
            await page.wait_for_timeout(1500)
            popup_target_page = self._find_opened_target_tab(
                context,
                before_pages,
                username=username,
            )
            panel_text, has_file_input = await self._get_detail_panel_text(page)

            # Check if clicking Mulai surfaced 'Anda masih memiliki tugas lain yang sedang dikerjakan'
            if _has_other_active_task_notice(panel_text):
                open_active_btn = await self._find_first_visible(page, PR_SOCIAL_SELECTORS["open_active_task_buttons"])
                if open_active_btn is not None:
                    logger.info("[%s] Tugas aktif lain terdeteksi sesudah Mulai — mengklik 'Buka tugas tersebut'.", account_id)
                    await open_active_btn.click()
                    await page.wait_for_timeout(1200)
                    panel_text, has_file_input = await self._get_detail_panel_text(page)
                    active_user = await self._extract_panel_username(page)
                    if active_user:
                        username = active_user

            # Post-check pending_verification AFTER clicking 'Mulai' (do NOT click anything)
            pending_after = await self._check_pending_verification_panel(page, panel_text)
            if pending_after and popup_target_page is None:
                logger.info(
                    "[%s] Task=%s dilewati (pending_verification sesudah Mulai): %s",
                    account_id,
                    task_id,
                    pending_after,
                )
                return TaskExecutionResult(
                    status="skipped",
                    verification_mode=db_ver_mode,
                    detail=f"pending_verification: {pending_after}",
                    error_message="pending_verification",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            # Post-check slot exhausted AFTER clicking 'Mulai' (last slot grabbed just now)
            exhausted_after = await self._check_slot_exhausted_panel(page, panel_text)
            if exhausted_after and popup_target_page is None:
                logger.info(
                    "[%s] Task=%s dilewati (slot_exhausted sesudah Mulai): %s",
                    account_id,
                    task_id,
                    exhausted_after,
                )
                return TaskExecutionResult(
                    status="skipped",
                    verification_mode=db_ver_mode,
                    detail=f"slot_exhausted: {exhausted_after}",
                    error_message="slot_exhausted",
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
            target_url = await self._extract_target_url(page, task) or target_url
            detected_after = _infer_verification_mode(panel_text, has_file_input=has_file_input)
            if detected_after == "auto":
                effective_mode = "auto_verify"
                db_ver_mode = "auto"
            elif detected_after == "screenshot":
                effective_mode = "screenshot_proof"
                db_ver_mode = "screenshot"

        # Fallback: wait briefly & inspect 'Buka profil dan ikuti' link/button inside aside.s-task
        if popup_target_page is None and (not target_url or "pr.social" in target_url):
            for _ in range(4):
                await page.wait_for_timeout(700)
                popup_target_page = self._find_opened_target_tab(
                    context,
                    before_pages,
                    username=username,
                )
                if popup_target_page is not None:
                    break
                fb_page, fb_url = await self._open_profile_from_panel(
                    page,
                    context,
                    task,
                    username=username,
                )
                if fb_page is not None:
                    popup_target_page = fb_page
                    break
                if fb_url:
                    target_url = fb_url
                    break

        if popup_target_page is not None:
            target_page = popup_target_page
            logger.info("[%s] Tab target terdeteksi: %s", account_id, getattr(target_page, "url", ""))
        elif target_url and "pr.social" not in target_url and target_url.rstrip("/") != "https://www.instagram.com":
            target_page = await context.new_page()
            timeout_ms = int(self.site_config.verification_timeout_sec * 1000)
            await target_page.goto(target_url, wait_until="domcontentloaded", timeout=timeout_ms)
            logger.info("[%s] Membuka URL target dari panel tugas: %s", account_id, target_url)
        else:
            shot = await self.safe_screenshot(
                page,
                self.build_screenshot_path(account_id, f"task{task_id}_no_target", subdir="errors"),
            )
            return TaskExecutionResult(
                status="failed",
                verification_mode=db_ver_mode,
                screenshot_path=shot,
                error_message="Tab/URL target eksternal tidak ditemukan setelah klik Mulai.",
                duration_ms=int((time.monotonic() - started) * 1000),
            )

        proof_path: Optional[Path] = None
        action_ok = False
        action_detail = ""
        keep_target_tab_open = False
        try:
            try:
                await target_page.wait_for_load_state("domcontentloaded", timeout=30000)
            except Exception:
                pass

            # Wait briefly for initial SPA paint (follow polls up to 30s inside _perform_instagram_action)
            await target_page.wait_for_timeout(1500)

            target_captcha = await self.detect_captcha(target_page)
            if target_captcha:
                keep_target_tab_open = True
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
                keep_target_tab_open = True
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
                # Re-check if failure happened because a CAPTCHA/challenge appeared mid-poll
                mid_captcha = await self.detect_captcha(target_page)
                if mid_captcha:
                    keep_target_tab_open = True
                    shot = await self.safe_screenshot(
                        target_page,
                        self.build_screenshot_path(account_id, f"task{task_id}_target_captcha", subdir="errors"),
                    )
                    return TaskExecutionResult(
                        status="needs_manual",
                        verification_mode=db_ver_mode,
                        screenshot_path=shot,
                        error_message=f"CAPTCHA di tab target: {mid_captcha}",
                        captcha_detected=True,
                        duration_ms=int((time.monotonic() - started) * 1000),
                    )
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
            if not keep_target_tab_open:
                try:
                    await target_page.close()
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


async def fetch_pr_social_live_stats_cdp(
    cdp_url: str,
    *,
    timeout_sec: float = 5.0,
) -> Optional[dict[str, Any]]:
    """Read-only helper to pull live stats from an already-open pr.social tab over CDP."""
    if not cdp_url:
        return None
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None

    async def _run() -> Optional[dict[str, Any]]:
        async with async_playwright() as pw:
            browser = None
            try:
                browser = await pw.chromium.connect_over_cdp(cdp_url)
                if not browser.contexts:
                    return None
                ctx = browser.contexts[0]
                pr_page = next(
                    (p for p in ctx.pages if "pr.social" in (getattr(p, "url", "") or "").lower()),
                    None,
                )
                if pr_page is None:
                    return None

                url = getattr(pr_page, "url", "") or ""
                header_text = ""
                for selector in PR_SOCIAL_SELECTORS["header_today"]:
                    try:
                        loc = pr_page.locator(selector).first
                        if await loc.count() > 0:
                            header_text = (await loc.inner_text() or "").strip()
                            if header_text:
                                break
                    except Exception:
                        continue

                main_text = ""
                if not header_text or "/my-tasks" in url.lower() or "/wallet" in url.lower() or "/dashboard" in url.lower():
                    try:
                        main_text = (await pr_page.inner_text("main") or "")[:3000]
                    except Exception:
                        try:
                            main_text = (await pr_page.inner_text("body") or "")[:3000]
                        except Exception:
                            pass

                return parse_live_stats_text(header_text, main_text, source_url=url)
            finally:
                if browser is not None:
                    try:
                        await browser.close()
                    except Exception:
                        pass

    try:
        return await asyncio.wait_for(_run(), timeout=timeout_sec)
    except Exception as exc:
        logger.debug("fetch_pr_social_live_stats_cdp gagal/timeout: %s", exc)
        return None


async def fetch_wallet_stats_cdp(
    cdp_url: str,
    *,
    timeout_sec: float = 6.0,
) -> Optional[dict[str, Any]]:
    """Read-only wallet fetch via a temporary tab over CDP (never touches /tasks tab or steals focus)."""
    if not cdp_url:
        return None
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return None

    async def _run() -> Optional[dict[str, Any]]:
        async with async_playwright() as pw:
            browser = None
            temp_page = None
            try:
                browser = await pw.chromium.connect_over_cdp(cdp_url)
                if not browser.contexts:
                    return None
                ctx = browser.contexts[0]
                temp_page = await ctx.new_page()
                await temp_page.goto("https://pr.social/wallet", wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
                await temp_page.wait_for_timeout(1200)
                if "/login" in (getattr(temp_page, "url", "") or "").lower():
                    return None
                payload = await temp_page.evaluate(
                    """() => {
                        const main = document.querySelector('main');
                        const hm = document.querySelector('.h-money');
                        const hs = document.querySelector('.h-stats');
                        return {
                            url: location.href,
                            mainText: main ? (main.innerText || '').slice(0, 2000) : (document.body.innerText || '').slice(0, 2000),
                            hMoney: hm ? (hm.innerText || '') : '',
                            hStats: hs ? (hs.innerText || '') : '',
                        };
                    }"""
                )
                return parse_wallet_stats_text(
                    payload.get("mainText", ""),
                    h_money_text=payload.get("hMoney", ""),
                    h_stats_text=payload.get("hStats", ""),
                    source_url=payload.get("url", "https://pr.social/wallet"),
                )
            finally:
                if temp_page is not None:
                    try:
                        await temp_page.close()
                    except Exception:
                        pass
                if browser is not None:
                    try:
                        await browser.close()
                    except Exception:
                        pass

    try:
        return await asyncio.wait_for(_run(), timeout=timeout_sec + 3.0)
    except Exception as exc:
        logger.debug("fetch_wallet_stats_cdp gagal/timeout (%s): %s", cdp_url, exc)
        return None
