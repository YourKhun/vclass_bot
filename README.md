# V-Class Bot (Gunadarma)

Otomasi asisten belajar dan pengerjaan aktivitas V-Class Universitas Gunadarma berbasis **Playwright**, **Google Gemini AI**, dan **Telegram Bot**.

> **[⬇️ Download Langsung (ZIP)](https://github.com/YourKhun/vclass_bot/archive/refs/heads/main.zip)** — Klik untuk langsung mengunduh seluruh source code tanpa perlu `git clone`.

## Fitur Utama
- **Auto Re-Login & Session Persistence:** Menyimpan sesi login Playwright (`session.json`) dan mendukung auto re-login SSO Microsoft Gunadarma tanpa menyimpan password di `.env`.
- **Pengerjaan Kuis Cepat & Aman:**
  - *Batching* multi-soal dalam satu halaman untuk mengurangi latensi API.
  - Verifikasi pengisian jawaban (`is_checked()` / input value) sebelum berpindah halaman.
  - Pemeriksaan tabel ringkasan (`mod/quiz/summary.php`) sebelum menekan tombol *"Kirim semua dan selesai"* agar tidak ada soal berstatus *"Belum dijawab"*.
  - Blokir *re-attempt* otomatis jika kuis sudah berstatus *"Selesai mengerjakan"*.
- **Kontrol Penuh via Telegram:** Perintah `/kerjakan`, `/status`, `/pause`, `/resume`, `/stop`, `/cek`, `/radar`, `/draft <url>`, `/clear`, `/preview`, serta tombol inline approval sebelum submit.
- **Generator Dokumen Tugas:** Menyusun draf tugas PDF dan PPTX berbasis template (`templates/`) menggunakan konteks materi pertemuan.
- **Background Watchdog:** Dapat dijalankan 24/7 di Windows menggunakan `jalankan_bot.vbs`.

## Struktur Folder
```text
vclass_bot/
├── main.py              # Konfigurasi sesi, utilitas Telegram, dan manajemen media
├── bot_telegram.py      # Listener Telegram 24/7, scheduler radar, dan kontrol worker
├── worker.py            # Inti otomasi Playwright V-Class (kuis, summary, tugas)
├── autopilot.py         # Mode autopilot pemindaian kalender & eksekusi berurutan
├── generator.py         # Integrasi Gemini AI & generator dokumen PDF/PPTX
├── jalankan_bot.vbs     # Script watchdog background Windows
├── test_simulasi.py     # Simulasi pengujian status kuis lokal
├── dummy_vclass.html    # Halaman simulasi DOM V-Class untuk testing
├── templates/           # Template PPTX untuk tugas presentasi
└── .env.example         # Contoh konfigurasi environment
```

---

## Panduan Instalasi Lengkap (Dari Awal Sampai Akhir)

### 1. Persiapan Prasyarat
Pastikan di PC/Laptop sudah terpasang:
- **Python 3.10+** (centang *Add Python to PATH* saat instalasi).
- **Git** dan **Browser Brave** (atau Chromium).

### 2. Membuat Bot Telegram & Mendapatkan Chat ID
1. Buka Telegram, cari **`@BotFather`**, lalu kirim perintah `/newbot`.
2. Ikuti instruksi untuk memberi **Nama Bot** dan **Username Bot** (harus diakhiri `bot`, contoh: `vclass_rafi_bot`).
3. Setelah selesai, `@BotFather` akan memberikan **HTTP API Token** (contoh: `123456789:ABCdef...`). Simpan token ini untuk `TELEGRAM_BOT_TOKEN`.
4. Cari **`@userinfobot`** di Telegram, lalu tekan **Start** untuk mendapatkan **Id** angka Anda (contoh: `5316462616`). Simpan angka ini untuk `TELEGRAM_CHAT_ID`.
5. **Penting:** Buka bot yang baru Anda buat di Telegram dan tekan tombol **Start** agar bot bisa mengirim pesan ke Anda.

### 3. Mendapatkan Gemini API Key
1. Buka [Google AI Studio](https://aistudio.google.com/).
2. Login dengan akun Google Anda, lalu klik **Get API key** -> **Create API key**.
3. Salin API Key tersebut untuk `GEMINI_API_KEY`.

### 4. Download / Clone Repository & Instalasi Dependensi
**Opsi A — Download Langsung (Tanpa Git):**
1. Klik **[Download ZIP](https://github.com/YourKhun/vclass_bot/archive/refs/heads/main.zip)**.
2. Ekstrak file ZIP tersebut, lalu buka folder hasil ekstraknya di PowerShell/Terminal.

**Opsi B — Clone via Git:**
```powershell
git clone https://github.com/YourKhun/vclass_bot.git
cd vclass_bot
```

Setelah masuk ke folder proyek, jalankan:
```powershell
# Buat dan aktifkan virtual environment
python -m venv venv
.\venv\Scripts\activate

# Install seluruh library yang dibutuhkan
pip install playwright google-genai fpdf2 pypdf python-pptx requests python-dotenv pillow

# Install browser Chromium untuk Playwright
playwright install chromium
```

### 5. Konfigurasi File `.env`
Salin file `.env.example` menjadi `.env`:
```powershell
copy .env.example .env
```
Buka `.env` dan isi nilai-nilainya:
```env
GEMINI_API_KEY="isi_api_key_gemini_anda"
TELEGRAM_BOT_TOKEN="isi_token_dari_botfather"
TELEGRAM_CHAT_ID="isi_chat_id_telegram_anda"

CONFIRM_BEFORE_SUBMIT="true"
ALLOW_REATTEMPT="false"
WHITELIST_COURSES=""
BLACKLIST_COURSES=""

NAMA_MAHASISWA="Nama Lengkap Anda"
NPM="NPM Anda"
KELAS="Kelas Anda"
ABSEN="Nomor Absen"
```
- `CONFIRM_BEFORE_SUBMIT="true"`: Bot akan meminta konfirmasi tombol `[✅ Submit]` / `[❌ Batal]` di Telegram sebelum mengirim kuis. Ubah ke `"false"` jika ingin langsung submit otomatis.

### 6. Login Awal V-Class (Menyimpan Sesi SSO Microsoft)
Jalankan perintah berikut **satu kali** untuk login ke V-Class Gunadarma:
```powershell
python main.py
```
- Browser akan terbuka; silakan login menggunakan tombol **Login Mahasiswa Gunadarma dengan Microsoft**.
- Setelah berhasil masuk ke dashboard V-Class, sesi otomatis tersimpan ke `session.json` sehingga untuk pemakaian berikutnya bot dapat melakukan *auto re-login* tanpa perlu memasukkan password lagi.

### 7. Menjalankan Bot
- **Cara A — Lewat Terminal (Manual):**
  ```powershell
  python bot_telegram.py
  ```
- **Cara B — Berjalan 24/7 di Background Windows (Tanpa Membuka Terminal/VS Code):**
  Klik ganda file `jalankan_bot.vbs` di folder proyek. (Opsional: salin shortcut `jalankan_bot.vbs` ke folder Startup Windows `Win + R` -> `shell:startup` agar otomatis menyala saat laptop dinyalakan).

### 8. Perintah Utama di Telegram
- `/aktif` / `/nonaktif` — Mengaktifkan atau menjeda status siaga bot.
- `/cek` — Memeriksa daftar tugas & kuis di kalender V-Class.
- `/kerjakan` — Mulai memindai dan mengerjakan kuis yang belum selesai.
- `/status`, `/pause`, `/resume`, `/stop` — Memantau progres, menjeda, melanjutkan, atau menghentikan worker.
- `/draft <url>` — Membuatkan draf tugas PDF/PPTX untuk tugas upload tertentu.
- `/clear` — Membersihkan riwayat pesan di kolom chat Telegram.
