# Farm Agent — Playwright Task Orchestrator

Orkestrator tugas berbasis Playwright Chromium dengan profil browser terisolasi per akun, state SQLite, penjadwal asinkron dengan fail-safe, dan kontrol Telegram dua arah (opsional).

## Struktur Proyek

```text
farm-agent/
├── adapters/
│   ├── __init__.py       # Registrasi adapter situs
│   ├── base.py           # Abstract base class SiteAdapter
│   └── generic_web.py    # Adapter generik (auto_verify, screenshot_proof, dry_run)
├── core/
│   ├── browser.py        # Wrapper persistent context Playwright terisolasi
│   ├── cli.py            # CLI Click + Rich
│   ├── config.py         # Loader config.yaml & .env (Pydantic)
│   ├── db.py             # SQLite state manager
│   ├── notifier.py       # Bot Telegram dua arah (fallback ke mode lokal)
│   └── scheduler.py      # Async queue worker + fail-safe
├── profiles/             # Profil Chromium terisolasi per akun (di-ignore Git)
├── screenshots/          # Screenshot bukti & errors/ (di-ignore Git)
├── config.yaml
├── .env.example
└── requirements.txt
```

## Instalasi

Pastikan Python 3.10+ sudah terpasang, lalu jalankan dari folder `farm-agent/`:

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

## Konfigurasi `.env` (Opsional untuk Telegram)

Salin `.env.example` menjadi `.env`:

```bash
copy .env.example .env
```

Isi token dan chat ID admin:

```env
TELEGRAM_BOT_TOKEN=123456:ABC...
TELEGRAM_ADMIN_CHAT_ID=123456789
```

> Jika `TELEGRAM_BOT_TOKEN` atau `TELEGRAM_ADMIN_CHAT_ID` kosong, orkestrator tetap berjalan dalam **mode lokal** (log peringatan saja, tidak crash).

## Penggunaan CLI

### 1. Tambah Akun & Profil Terisolasi

```bash
python -m core.cli add-account
```

Wizard interaktif akan meminta `account_id`, `site` (mis. `generic_web`), `proxy_url` opsional, dan `daily_cap`. Profil Chromium disimpan terisolasi di `profiles/<account_id>/`, dan Anda dapat langsung membuka Chromium headed untuk login manual.

### 2. Login Manual / Verifikasi Status

```bash
python -m core.cli login <account_id>
python -m core.cli list-accounts
python -m core.cli status
```

### 3. Jalankan Scheduler (Dry-Run & Live)

```bash
# Mode aman: log + screenshot tanpa klik submit final
python -m core.cli start --dry-run

# Jika ingin menguji di luar jam aktif (active_hours)
python -m core.cli start --dry-run --ignore-active-hours

# Mode live
python -m core.cli start
```

### 4. Pause / Resume Akun

```bash
python -m core.cli pause <account_id|all>
python -m core.cli resume <account_id|all>
```

## Perintah Bot Telegram

Bot hanya merespons `TELEGRAM_ADMIN_CHAT_ID`:

- `/status` — ringkasan state orkestrator, worker, jam aktif, dan statistik hari ini
- `/accounts` — daftar akun beserta status, progres `done/cap`, dan jumlah gagal
- `/stats` — rekap statistik 7 hari terakhir
- `/pause <id|all>` — pause akun atau semua akun aktif
- `/resume <id|all>` — lanjutkan akun atau semua akun paused
- `/lastshot <id>` — kirim screenshot terbaru untuk akun tersebut

## Mekanisme Fail-Safe

Scheduler otomatis mengubah status akun menjadi `paused`, menyimpan screenshot ke `screenshots/errors/`, dan mengirim alert lewat `core/notifier.py` ketika:

- Gagal berturut-turut mencapai `limits.max_consecutive_failures`
- Terdeteksi CAPTCHA / challenge anti-bot
- Sesi terdeteksi logout (redirect ke login / input password terlihat)
- Terjadi error isolasi atau lock profil browser

## Catatan Skema

- Status akun **READY** dipetakan ke nilai `'active'` sesuai constraint `CHECK` pada `core/db.py`.
- `daily_cap` per akun disimpan di `fingerprint_json` (`fingerprint["daily_cap"]`) sehingga skema SQLite `core/db.py` tidak perlu diubah.
