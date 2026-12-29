"""Import Netscape HTTP Cookie File(s) into an already-running Chrome CDP session.

Security guarantees:
- Cookie values are NEVER printed to stdout or logs.
- Existing browser window/context is NEVER closed when finished.
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections import Counter
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ImportError:
    load_dotenv = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CDP_URL = "http://127.0.0.1:9222"


def _default_cookie_files() -> list[Path]:
    downloads = Path(os.getenv("USERPROFILE", str(Path.home()))) / "Downloads"
    return [
        downloads / "pr.social_cookies (1).txt",
        downloads / "www.instagram.com_cookies.txt",
    ]


def parse_netscape_cookies(file_path: Path) -> list[dict[str, Any]]:
    """Parse a Netscape tab-separated cookies.txt file into Playwright cookie dicts."""
    cookies: list[dict[str, Any]] = []
    text = file_path.read_text(encoding="utf-8", errors="replace")

    for raw_line in text.splitlines():
        line = raw_line.strip("\r\n")
        if not line:
            continue

        # Handle #HttpOnly_ prefix emitted by common Chrome cookie exporters
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue

        parts = line.split("\t", 6)
        if len(parts) < 7:
            continue

        domain, _include_subdomains, path, secure_str, expires_str, name, value = parts
        domain = domain.strip()
        path = path.strip() or "/"
        name = name.strip()
        if not domain or not name:
            continue

        cookie: dict[str, Any] = {
            "name": name,
            "value": value,
            "domain": domain,
            "path": path,
            "secure": secure_str.strip().upper() == "TRUE",
            "httpOnly": False,
        }

        try:
            expires_val = int(float(expires_str.strip()))
        except ValueError:
            expires_val = 0

        # Omit expires for session cookies (Playwright rejects 0)
        if expires_val > 0:
            cookie["expires"] = expires_val

        cookies.append(cookie)

    return cookies


def _resolve_cdp_url() -> str:
    env_file = PROJECT_ROOT / ".env"
    if load_dotenv is not None and env_file.is_file():
        load_dotenv(dotenv_path=env_file, override=False)
    url = os.getenv("CHROME_CDP_URL", "").strip()
    return url or DEFAULT_CDP_URL


async def import_cookies(files: list[Path]) -> int:
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("[ERROR] Playwright belum terpasang. Jalankan: pip install playwright")
        return 1

    all_cookies: list[dict[str, Any]] = []
    for path in files:
        if not path.is_file():
            print(f"[SKIP] File tidak ditemukan: {path}")
            continue
        parsed = parse_netscape_cookies(path)
        print(f"[READ] {path.name}: {len(parsed)} cookie terbaca")
        all_cookies.extend(parsed)

    if not all_cookies:
        print("[ERROR] Tidak ada cookie valid yang bisa diimpor.")
        return 1

    cdp_url = _resolve_cdp_url()
    print(f"[INFO] Menghubungkan ke Chrome CDP: {cdp_url}")

    imported_by_domain: Counter[str] = Counter()
    failed_by_domain: Counter[str] = Counter()

    async with async_playwright() as pw:
        browser = None
        try:
            browser = await pw.chromium.connect_over_cdp(cdp_url)
            if not browser.contexts:
                print("[ERROR] Tidak ada browser context aktif di Chrome CDP.")
                return 1

            context = browser.contexts[0]
            try:
                await context.add_cookies(all_cookies)
                for c in all_cookies:
                    imported_by_domain[c["domain"]] += 1
            except Exception as batch_exc:
                print(f"[WARN] Batch add_cookies gagal ({type(batch_exc).__name__}); mencoba per cookie...")
                for c in all_cookies:
                    try:
                        await context.add_cookies([c])
                        imported_by_domain[c["domain"]] += 1
                    except Exception:
                        failed_by_domain[c["domain"]] += 1
        finally:
            # Disconnect CDP client ONLY — do NOT close context or user's Chrome window
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass

    total_ok = sum(imported_by_domain.values())
    total_fail = sum(failed_by_domain.values())
    print(f"\n[DONE] Berhasil mengimpor {total_ok} cookie (gagal: {total_fail}):")
    for domain, count in sorted(imported_by_domain.items()):
        print(f"  - {domain}: {count} cookie")
    if failed_by_domain:
        print("[WARN] Gagal diimpor per domain:")
        for domain, count in sorted(failed_by_domain.items()):
            print(f"  - {domain}: {count} cookie")

    return 0 if total_ok > 0 else 1


def main() -> int:
    if len(sys.argv) > 1:
        files = [Path(arg).expanduser().resolve() for arg in sys.argv[1:]]
    else:
        files = _default_cookie_files()
    return asyncio.run(import_cookies(files))


if __name__ == "__main__":
    raise SystemExit(main())
