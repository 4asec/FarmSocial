"""Command-line interface for farm-agent Playwright task orchestrator."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

import click
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from adapters import list_adapters
from core.browser import (
    BrowserManager,
    ensure_profile_meta,
    generate_consistent_fingerprint,
    parse_proxy_string,
    validate_isolated_profile_dir,
)
from core.config import AppConfig, load_config, normalize_site_key
from core.db import Database
from core.scheduler import (
    FarmScheduler,
    get_account_daily_cap,
    is_within_active_hours,
    resolve_env_daily_cap,
)

console = Console()

_ACCOUNT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,48}$")


def _setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Silence overly chatty httpx/telegram polling logs unless debug mode
    if not verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)
        logging.getLogger("telegram").setLevel(logging.WARNING)


def _load_context(config_path: Optional[str]) -> tuple[AppConfig, Database]:
    cfg = load_config(config_path=config_path)
    db = Database(cfg.db_file_path)
    return cfg, db


def _status_badge(status: str) -> str:
    s = status.lower()
    if s == "active":
        return "[green]ACTIVE (READY)[/green]"
    if s == "paused":
        return "[yellow]PAUSED[/yellow]"
    if s == "challenge":
        return "[red]CHALLENGE[/red]"
    if s == "needs_login":
        return "[cyan]NEEDS_LOGIN[/cyan]"
    if s == "disabled":
        return "[dim]DISABLED[/dim]"
    return status


def _get_cdp_url() -> str:
    return os.getenv("CHROME_CDP_URL", "").strip()


def _probe_cdp_endpoint(cdp_url: str, timeout: float = 5.0) -> tuple[bool, str]:
    """Quick HTTP check against Chrome's /json/version endpoint."""
    endpoint = f"{cdp_url.rstrip('/')}/json/version"
    try:
        with urllib.request.urlopen(endpoint, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            browser_name = str(payload.get("Browser") or "Chrome")
            return True, browser_name
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        return False, str(exc)


async def _run_manual_login(cfg: AppConfig, db: Database, account: dict) -> None:
    cdp_url = _get_cdp_url()
    if cdp_url:
        console.print(f"\n[cyan]Mode CDP terdeteksi: [bold]{cdp_url}[/bold][/cyan]")
        console.print("Melewati peluncuran launch_persistent_context (memakai jendela Chrome murni Anda).")
        ok, info = _probe_cdp_endpoint(cdp_url)
        if not ok:
            console.print(
                f"[red]Gagal menghubungi Chrome CDP di {cdp_url}: {info}[/red]\n"
                "Pastikan Chrome sudah dijalankan dengan:\n"
                "  .\\scripts\\start_cdp.ps1"
            )
            sys.exit(1)

        console.print(f"[green]Koneksi CDP terkonfirmasi:[/green] {info}")
        console.print(
            "Silakan pastikan Anda sudah login ke pr.social dan Instagram pada jendela Chrome tersebut.\n"
            "(Jendela Chrome tidak akan ditutup oleh farm-agent.)"
        )
        if click.confirm(f"Set status akun '{account['id']}' menjadi active (READY)?", default=True):
            db.update_account_status(
                account["id"],
                "active",
                pause_reason=None,
                reset_failures=True,
            )
            console.print(f"[green]Akun '{account['id']}' sekarang berstatus active (READY).[/green]")
        else:
            console.print(f"[yellow]Status akun '{account['id']}' tetap '{account['status']}'.[/yellow]")
        return

    site_key = normalize_site_key(account["site"])
    try:
        site_cfg = cfg.get_site_config(site_key)
        login_url = site_cfg.login_url or site_cfg.base_url
    except KeyError:
        login_url = "about:blank"

    bm = BrowserManager(cfg.browser, cfg.profiles_path)
    console.print(
        f"\n[cyan]Membuka Chromium (headed) untuk akun [bold]{account['id']}[/bold]...[/cyan]\n"
        f"URL login: {login_url}\n"
        "Silakan login secara manual pada jendela browser yang terbuka."
    )

    async with bm.open_context(account, headless=False) as context:
        page = await bm.get_primary_page(context)
        if login_url != "about:blank":
            try:
                await page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
            except Exception as exc:
                console.print(f"[yellow]Peringatan gagal membuka {login_url}: {exc}[/yellow]")

        await asyncio.to_thread(
            input,
            "\nTekan ENTER di terminal ini setelah selesai login dan ingin menyimpan sesi...",
        )

    if click.confirm(f"Set status akun '{account['id']}' menjadi active (READY)?", default=True):
        db.update_account_status(
            account["id"],
            "active",
            pause_reason=None,
            reset_failures=True,
        )
        console.print(f"[green]Akun '{account['id']}' sekarang berstatus active (READY).[/green]")
    else:
        console.print(f"[yellow]Status akun '{account['id']}' tetap '{account['status']}'.[/yellow]")


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.option("--config", "config_path", type=str, default=None, help="Path ke config.yaml (opsional).")
@click.option("-v", "--verbose", is_flag=True, default=False, help="Aktifkan log level DEBUG.")
@click.pass_context
def cli(ctx: click.Context, config_path: Optional[str], verbose: bool) -> None:
    """Farm Agent - Playwright Task Orchestrator CLI."""
    _setup_logging(verbose=verbose)
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config_path


@cli.command("add-account")
@click.option("--account-id", type=str, default=None, help="ID unik akun (tanpa spasi).")
@click.option("--site", type=str, default=None, help="Key situs dari config.yaml (mis. generic_web).")
@click.option("--proxy", "proxy_url", type=str, default=None, help="URL proxy opsional (http://user:pass@host:port).")
@click.option("--daily-cap", type=int, default=None, help="Batas maksimum task selesai per hari.")
@click.option("--open-login/--no-open-login", default=None, help="Buka Chromium headed setelah akun dibuat.")
@click.pass_context
def add_account_cmd(
    ctx: click.Context,
    account_id: Optional[str],
    site: Optional[str],
    proxy_url: Optional[str],
    daily_cap: Optional[int],
    open_login: Optional[bool],
) -> None:
    """Wizard interaktif untuk menambahkan akun baru dan profil Chromium terisolasi."""
    cfg, db = _load_context(ctx.obj["config_path"])

    console.print(Panel.fit("[bold]Wizard Tambah Akun Farm Agent[/bold]", border_style="cyan"))

    while not account_id or not _ACCOUNT_ID_RE.match(account_id):
        if account_id:
            console.print("[red]ID hanya boleh huruf, angka, titik, garis bawah, atau strip (tanpa spasi).[/red]")
        account_id = click.prompt("Account ID (contoh: acc_01)").strip()

    if db.get_account(account_id):
        console.print(f"[red]Akun '{account_id}' sudah ada di database.[/red]")
        sys.exit(1)

    available_sites = sorted(cfg.sites.keys()) or ["generic_web"]
    default_site = "generic_web" if "generic_web" in available_sites else available_sites[0]
    if not site:
        site = click.prompt(
            f"Site ({'/'.join(available_sites)})",
            type=click.Choice(available_sites, case_sensitive=False),
            default=default_site,
        ).strip()
    site_key = normalize_site_key(site)
    if site_key not in cfg.sites:
        console.print(
            f"[red]Site '{site}' tidak ditemukan di config.yaml. "
            f"Pilihan tersedia: {', '.join(available_sites)}[/red]"
        )
        sys.exit(1)

    label = click.prompt("Label akun", default=account_id).strip() or account_id
    handle = click.prompt("Handle / username", default=account_id).strip() or account_id

    if proxy_url is None:
        raw_proxy = click.prompt("Proxy URL opsional (kosongkan jika tanpa proxy)", default="", show_default=False).strip()
        proxy_url = raw_proxy or None
    elif proxy_url.strip() == "":
        proxy_url = None

    if proxy_url:
        try:
            parse_proxy_string(proxy_url)
        except ValueError as exc:
            console.print(f"[red]{exc}[/red]")
            sys.exit(1)

    default_cap = cfg.limits.max_tasks_per_account_per_day
    if daily_cap is None:
        daily_cap = click.prompt("Daily cap (maks task/hari)", type=int, default=default_cap)
    if daily_cap < 1:
        console.print("[red]daily_cap harus >= 1.[/red]")
        sys.exit(1)

    profile_dir = validate_isolated_profile_dir(
        cfg.profiles_path / account_id,
        allowed_root=cfg.profiles_path,
    )
    fingerprint = generate_consistent_fingerprint(
        account_id,
        locale=cfg.browser.default_locale,
        timezone_id=cfg.browser.default_timezone,
        default_viewport=cfg.browser.default_viewport.model_dump(),
    )
    fingerprint["daily_cap"] = daily_cap
    ensure_profile_meta(profile_dir, account_id, fingerprint)

    account = db.add_account(
        account_id=account_id,
        label=label,
        handle=handle,
        site=site_key,
        profile_dir=str(profile_dir),
        proxy=proxy_url,
        fingerprint=fingerprint,
        status="needs_login",
    )

    console.print(
        f"\n[green]Akun berhasil dibuat![/green]\n"
        f"- ID: [bold]{account['id']}[/bold]\n"
        f"- Site: {account['site']}\n"
        f"- Daily cap: {daily_cap}\n"
        f"- Proxy: {'Ya' if proxy_url else 'Tidak'}\n"
        f"- Profile dir: {profile_dir}\n"
        f"- Status: {account['status']}"
    )

    should_open = open_login
    if should_open is None:
        should_open = click.confirm("Buka Chromium (headed) sekarang untuk login manual?", default=False)

    if should_open:
        try:
            asyncio.run(_run_manual_login(cfg, db, account))
        except Exception as exc:
            console.print(f"[red]Gagal membuka browser login: {exc}[/red]")
            sys.exit(1)
    else:
        console.print(
            f"\nTips: Jalankan [bold]python -m core.cli login {account_id}[/bold] untuk login manual, "
            f"atau [bold]python -m core.cli resume {account_id}[/bold] untuk langsung mengaktifkan (active/READY)."
        )


@cli.command("login")
@click.argument("account_id")
@click.pass_context
def login_cmd(ctx: click.Context, account_id: str) -> None:
    """Buka jendela Chromium headed untuk login manual pada profil akun."""
    cfg, db = _load_context(ctx.obj["config_path"])
    account = db.get_account(account_id)
    if not account:
        console.print(f"[red]Akun tidak ditemukan: {account_id}[/red]")
        sys.exit(1)

    try:
        asyncio.run(_run_manual_login(cfg, db, account))
    except KeyboardInterrupt:
        console.print("\n[yellow]Login manual dibatalkan.[/yellow]")
    except Exception as exc:
        console.print(f"[red]Gagal menjalankan login manual: {exc}[/red]")
        sys.exit(1)


def _render_accounts_table(cfg: AppConfig, db: Database) -> Table:
    accounts = db.list_accounts()
    table = Table(title="Daftar Akun", show_lines=False)
    table.add_column("ID", style="bold")
    table.add_column("Site")
    table.add_column("Status")
    table.add_column("Done / Cap", justify="right")
    table.add_column("Failures", justify="right")
    table.add_column("Proxy")
    table.add_column("Profile / Alasan")

    for acc in accounts:
        stats = db.get_today_account_stats(acc["id"])
        cap = get_account_daily_cap(acc, cfg.limits.max_tasks_per_account_per_day)
        note = acc.get("pause_reason") or Path(acc["profile_dir"]).name
        table.add_row(
            acc["id"],
            acc["site"],
            _status_badge(acc["status"]),
            f"{stats['tasks_completed']}/{cap}",
            str(acc["consecutive_failures"]),
            "Ya" if acc.get("proxy") else "-",
            str(note),
        )
    return table


@cli.command("list-accounts")
@click.pass_context
def list_accounts_cmd(ctx: click.Context) -> None:
    """Tampilkan semua akun yang terdaftar di SQLite."""
    cfg, db = _load_context(ctx.obj["config_path"])
    accounts = db.list_accounts()
    if not accounts:
        console.print("[yellow]Belum ada akun terdaftar. Gunakan 'python -m core.cli add-account'.[/yellow]")
        return
    console.print(_render_accounts_table(cfg, db))


@cli.command("status")
@click.pass_context
def status_cmd(ctx: click.Context) -> None:
    """Tampilkan ringkasan status orkestrator, akun, dan statistik hari ini."""
    cfg, db = _load_context(ctx.obj["config_path"])
    summary = db.get_today_summary()
    in_hours, hours_label = is_within_active_hours(cfg.schedule)
    adapters_list = ", ".join(list_adapters()) or "(kosong)"
    tg_state = (
        "[green]Aktif[/green]"
        if (cfg.telegram.enabled and cfg.env.telegram_configured)
        else "[yellow]Mode lokal (token/chat_id belum diset)[/yellow]"
    )

    cdp_url = _get_cdp_url()
    cdp_state = (
        f"[green]CDP ({cdp_url})[/green]"
        if cdp_url
        else "[dim]Persistent profile (default)[/dim]"
    )
    default_cap = resolve_env_daily_cap() or cfg.limits.max_tasks_per_account_per_day
    info_lines = [
        f"[bold]Project:[/bold] {cfg.project.name}",
        f"[bold]Database:[/bold] {cfg.db_file_path}",
        f"[bold]Adapters:[/bold] {adapters_list}",
        f"[bold]Browser:[/bold] {cdp_state}",
        f"[bold]Workers:[/bold] max {cfg.concurrency.max_concurrent_workers} | "
        f"daily_cap={default_cap} | "
        f"max_per_hour={cfg.limits.max_actions_per_hour} | "
        f"batch={cfg.cooldowns.batch_min_tasks}-{cfg.cooldowns.batch_max_tasks} "
        f"(jeda {cfg.cooldowns.between_tasks_min_sec}-{cfg.cooldowns.between_tasks_max_sec}s, "
        f"istirahat {cfg.cooldowns.batch_rest_min_sec}-{cfg.cooldowns.batch_rest_max_sec}s) | "
        f"max_fail={cfg.limits.max_consecutive_failures}",
        f"[bold]Jam aktif:[/bold] {'[green]YA[/green]' if in_hours else '[yellow]TIDAK[/yellow]'} ({hours_label})",
        f"[bold]Telegram:[/bold] {tg_state}",
        "",
        f"[bold]Ringkasan {summary['stat_date']}:[/bold] "
        f"discovered={summary['tasks_discovered']} | "
        f"completed={summary['tasks_completed']} | "
        f"failed={summary['tasks_failed']} | "
        f"skipped={summary['tasks_skipped']} | "
        f"earned=${summary['earned_usd']:.4f} | "
        f"alerts={summary['alerts_count']}",
    ]
    console.print(Panel("\n".join(info_lines), title="Farm Agent Status", border_style="blue"))

    if db.list_accounts():
        console.print(_render_accounts_table(cfg, db))
    else:
        console.print("[dim]Belum ada akun terdaftar. Jalankan 'python -m core.cli add-account' untuk memulai.[/dim]")


@cli.command("start")
@click.option("--dry-run", is_flag=True, default=False, help="Log & screenshot saja tanpa klik submit final.")
@click.option(
    "--ignore-active-hours",
    is_flag=True,
    default=False,
    help="Jalankan segera tanpa menunggu jendela active_hours.",
)
@click.option(
    "--daily-cap",
    type=int,
    default=None,
    help="Override batas task per hari (juga bisa via env FARM_AGENT_DAILY_CAP).",
)
@click.pass_context
def start_cmd(
    ctx: click.Context,
    dry_run: bool,
    ignore_active_hours: bool,
    daily_cap: Optional[int],
) -> None:
    """Jalankan async scheduler worker (dan Telegram bot jika terkonfigurasi)."""
    if daily_cap is not None and daily_cap < 1:
        console.print("[red]--daily-cap harus >= 1.[/red]")
        sys.exit(1)
    cfg, db = _load_context(ctx.obj["config_path"])
    scheduler = FarmScheduler(
        cfg,
        db=db,
        dry_run=dry_run,
        ignore_active_hours=ignore_active_hours,
        daily_cap_override=daily_cap,
    )

    mode = "[yellow]DRY-RUN[/yellow]" if dry_run else "[green]LIVE[/green]"
    cdp_url = _get_cdp_url()
    if cdp_url:
        browser_info = f" | Browser: [green]CDP ({cdp_url})[/green] — jendela Chrome tidak akan ditutup saat selesai/error"
    else:
        browser_info = " | Browser: persistent profile"
    console.print(
        f"Memulai Farm Agent Scheduler ({mode}){browser_info} — tekan Ctrl+C untuk berhenti dengan aman."
    )

    try:
        asyncio.run(scheduler.run())
    except KeyboardInterrupt:
        console.print("\n[yellow]Menerima Ctrl+C — scheduler dihentikan.[/yellow]")


@cli.command("pause")
@click.argument("target")
@click.option("--reason", type=str, default="Paused via CLI", help="Alasan pause.")
@click.pass_context
def pause_cmd(ctx: click.Context, target: str, reason: str) -> None:
    """Pause satu akun berdasarkan ID, atau 'all' untuk semua akun aktif."""
    _, db = _load_context(ctx.obj["config_path"])
    if target.lower() == "all":
        count = db.pause_all_active_accounts(reason=reason)
        console.print(f"[yellow]{count} akun aktif telah di-pause.[/yellow]")
        return

    acc = db.get_account(target)
    if not acc:
        console.print(f"[red]Akun tidak ditemukan: {target}[/red]")
        sys.exit(1)

    db.update_account_status(target, "paused", pause_reason=reason)
    console.print(f"[yellow]Akun '{target}' di-pause ({reason}).[/yellow]")


@cli.command("resume")
@click.argument("target")
@click.pass_context
def resume_cmd(ctx: click.Context, target: str) -> None:
    """Lanjutkan satu akun ('paused'/'needs_login'/'challenge' -> 'active'), atau 'all'."""
    _, db = _load_context(ctx.obj["config_path"])
    if target.lower() == "all":
        count = db.resume_all_paused_accounts()
        console.print(f"[green]{count} akun paused telah dilanjutkan (active).[/green]")
        return

    acc = db.get_account(target)
    if not acc:
        console.print(f"[red]Akun tidak ditemukan: {target}[/red]")
        sys.exit(1)

    db.update_account_status(
        target,
        "active",
        pause_reason=None,
        reset_failures=True,
    )
    console.print(f"[green]Akun '{target}' dilanjutkan (active / READY).[/green]")


def main() -> None:
    cli(obj={})


if __name__ == "__main__":
    main()
