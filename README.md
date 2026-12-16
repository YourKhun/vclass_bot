# V-Class Bot (Gunadarma)

Otomasi asisten belajar dan pengerjaan aktivitas V-Class Universitas Gunadarma berbasis **Playwright**, **Google Gemini AI**, **SQLite**, dan **Telegram Bot** — bisa dijalankan **lokal di Windows** maupun **24/7 di Cloud/VPS** (Altare, Docker, Caddy Webhook).

> **[⬇️ Download Langsung (ZIP)](https://github.com/YourKhun/vclass_bot/archive/refs/heads/main.zip)** — Klik untuk langsung mengunduh seluruh source code tanpa perlu `git clone`.

## Fitur Utama
- **Cross-Platform (Windows Lokal & Linux/Docker 24/7):**
  - Otomatis memakai Brave GUI di Windows (`headless=False`) dan Chromium bawaan Playwright (`headless=True`) di Linux/Docker.
  - Mendukung mode **Telegram Polling** maupun **Telegram Webhook** (`TELEGRAM_WEBHOOK_URL`) di balik reverse proxy **Caddy** (`bot.apantad.cv`).
- **Auto Re-Login SSO Microsoft & Remote Session Hot-Swap:**
  - Menyimpan sesi login di `session.json` tanpa menyimpan password V-Class di `.env`.
  - *Keep-alive* sesi otomatis tiap 8 jam + peringatan jika sesi mati.
  - **Upload `session.json` langsung ke chat Telegram** untuk memperbarui sesi server dari jarak jauh tanpa membuka panel/SFTP.
- **Scanner Mata Kuliah, Forum, & Absensi (`scanner.py` + `forum.py`):**
  - `/kursus`, `/scanforum`, `/absen`: memindai mata kuliah aktif di `/my/` untuk menemukan forum yang belum dibalas dan sesi absensi (*Attendance*) yang sedang terbuka—meskipun tidak muncul di kalender.
  - `/forum <url>`: membaca topik dosen + balasan teman, membuat draf natural dengan Gemini, dan mendukung **revisi percakapan bebas** sebelum posting.
- **Generator Dokumen Lengkap (`generator.py`):**
  - Mendukung **PDF**, **Word (`DOCX`)**, **Excel (`XLSX` dengan rumus sungguhan)**, dan **PowerPoint (`PPTX`)** berbasis template + router **`AUTO`**, lengkap dengan revisi draf interaktif lewat balasan teks Telegram.
- **Keandalan & Radar Deadline (`state.py`):**
  - Pelacak status berbasis **SQLite (`data/vclass_state.db`)** + sinkronisasi `history.json` (anti-submit ganda & audit log).
  - Radar otomatis pukul **08:00 & 19:00 WIB**, plus **Radar Urgensi Deadline** (`H-24`, `H-6`, `H-2` jam sebelum tenggat) dengan *cooldown guard*.
  - Pemeriksaan diagnostik sistem lengkap lewat `/doctor`.

## Struktur Folder
```text
vclass_bot/
├── main.py              # Konfigurasi sesi, utilitas Telegram, remote session hot-swap
├── bot_telegram.py      # Listener Telegram (Polling & Webhook), radar urgensi, kontrol worker
├── worker.py            # Inti otomasi Playwright lintas platform (Windows & Linux/Docker)
├── scanner.py           # Scanner mata kuliah, forum, absensi, dan parser urgensi deadline
├── forum.py             # Ekstraksi thread forum, draft AI, revisi, dan posting terverifikasi
├── state.py             # Database SQLite (activities, action_logs, alert_history)
├── generator.py         # Integrasi Gemini AI & router dokumen PDF / DOCX / XLSX / PPTX
├── autopilot.py         # Mode autopilot pemindaian kalender & eksekusi berurutan
├── jalankan_bot.vbs     # Script watchdog background Windows (pemakaian lokal)
├── Dockerfile           # Image Docker Python 3.12 + Chromium Playwright
├── docker-compose.yml   # Orkestrasi vclass-bot + Caddy HTTPS
├── Caddyfile            # Reverse proxy HTTPS untuk bot.apantad.cv
├── requirements.txt     # Daftar dependensi Python
├── test_modules.py      # Unit & simulasi offline (SQLite, DOCX/XLSX/PDF, forum, scanner)
├── templates/           # Template PPTX untuk tugas presentasi
└── .env.example         # Contoh konfigurasi environment
```

---

## Panduan Instalasi Lokal (Windows / Tanpa VPS)

### 1. Persiapan Prasyarat
- **Python 3.10+** (centang *Add Python to PATH* saat instalasi).
- **Git** dan **Browser Brave** (atau Chromium Playwright).

### 2. Membuat Bot Telegram, Chat ID, & Gemini API Key
1. Buat bot lewat **`@BotFather`** (`/newbot`) untuk mendapatkan `TELEGRAM_BOT_TOKEN`.
2. Cek **`@userinfobot`** untuk mendapatkan `TELEGRAM_CHAT_ID`, lalu tekan **Start** di bot yang baru Anda buat.
3. Buat API Key di [Google AI Studio](https://aistudio.google.com/) untuk `GEMINI_API_KEY`.

### 3. Clone & Instalasi Dependensi
```powershell
git clone https://github.com/YourKhun/vclass_bot.git
cd vclass_bot

python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

### 4. Konfigurasi `.env` & Login Awal
```powershell
copy .env.example .env
```
Isi `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, dan identitas mahasiswa di `.env`, lalu jalankan login awal **satu kali**:
```powershell
python main.py
```
Login menggunakan **Login Mahasiswa Gunadarma dengan Microsoft** hingga masuk dashboard V-Class (`session.json` otomatis tersimpan).

### 5. Menjalankan Secara Lokal
- **Terminal:** `python bot_telegram.py`
- **Background Windows 24/7:** klik ganda `jalankan_bot.vbs` (opsional salin shortcut ke `Win + R` -> `shell:startup`).

---

## Panduan Deploy 24/7 di Cloud / VPS

### Opsi A — Full VPS dengan Docker & Caddy (`bot.apantad.cv`)
1. Arahkan DNS **A Record** `bot.apantad.cv` ke IP VPS.
2. Upload project, `.env` (`HEADLESS="true"`, `TELEGRAM_WEBHOOK_URL="https://bot.apantad.cv/webhook"`, `TELEGRAM_WEBHOOK_SECRET="..."`), dan `session.json` ke VPS.
3. Jalankan:
   ```bash
   mkdir -p data output
   docker compose up -d --build
   ```

### Opsi B — Altare Apps (`Generic - Python`) dengan Auto `git pull`
Jika menjalankan di container Python seperti Altare Apps dalam subfolder `vclass_bot/`:
- Pastikan `vclass_bot/.env` memakai `HEADLESS="true"` dan `TELEGRAM_WEBHOOK_URL=""`.
- Gunakan pola startup berikut agar setiap `/restart` otomatis menarik pembaruan dari GitHub tanpa mengganggu aplikasi utama:
  ```bash
  if [ ! -d vclass_bot/.git ]; then rm -rf /tmp/vc && git clone https://github.com/YourKhun/vclass_bot.git /tmp/vc && cp -rn /tmp/vc/* vclass_bot/ && cp -r /tmp/vc/.git vclass_bot/.git; else (cd vclass_bot && git pull --ff-only); fi && pip install --no-cache-dir -r vclass_bot/requirements.txt && PLAYWRIGHT_BROWSERS_PATH=/home/container/.pw-browsers python -m playwright install chromium && (cd vclass_bot && PLAYWRIGHT_BROWSERS_PATH=/home/container/.pw-browsers python bot_telegram.py &)
  ```

---

## Perintah Utama di Telegram
| Perintah | Fungsi |
| :--- | :--- |
| `/aktif` / `/nonaktif` | Mengaktifkan atau menjeda status siaga bot |
| `/cek` / `/radar` | Memeriksa daftar tugas & kuis di kalender V-Class |
| `/kerjakan` | Memindai kalender dan memproses kuis/forum dengan persetujuan |
| `/kursus` | Menampilkan daftar mata kuliah aktif di `/my/` |
| `/scanforum` | Memindai forum diskusi belum dibalas di seluruh mata kuliah |
| `/absen` | Memeriksa & mengisi sesi absensi yang sedang terbuka |
| `/forum <url>` | Membuat draf balasan forum + revisi teks bebas & posting |
| `/draft <url>` | Membuat draf **PDF / DOCX / XLSX / PPTX / AUTO** + revisi teks bebas |
| `/status` / `/doctor` | Progres worker, ringkasan SQLite, & diagnostik kesehatan sistem |
| `/pause` / `/resume` / `/stop` | Kontrol eksekusi worker di background |
| `/restart` / `/clear` / `/preview` | Restart layanan, bersihkan chat, atau tampilkan media tertunda |
| *Kirim file `session.json`* | Memperbarui sesi SSO server secara remote |

## Pengujian Lokal
```powershell
.\venv\Scripts\python.exe -m unittest test_modules.py -v
```
