# V-Class Bot (Gunadarma)

Otomasi asisten belajar dan pengerjaan aktivitas V-Class Universitas Gunadarma berbasis **Playwright**, **Google Gemini AI**, dan **Telegram Bot**.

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

## Instalasi & Penggunaan

1. **Clone repository & buat virtual environment:**
   ```bash
   git clone https://github.com/YourKhun/vclass_bot.git
   cd vclass_bot
   python -m venv venv
   .\venv\Scripts\activate
   ```

2. **Install dependensi:**
   ```bash
   pip install playwright google-genai fpdf2 pypdf python-pptx requests python-dotenv pillow
   playwright install chromium
   ```

3. **Konfigurasi `.env`:**
   Salin `.env.example` menjadi `.env`, lalu isi `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, dan identitas mahasiswa Anda.

4. **Jalankan bot:**
   - Login awal untuk menyimpan sesi:
     ```bash
     python main.py
     ```
   - Jalankan listener Telegram:
     ```bash
     python bot_telegram.py
     ```
   - Atau jalankan di background Windows: klik ganda `jalankan_bot.vbs`.
