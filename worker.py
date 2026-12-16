import difflib
import json
import os
import queue
import random
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from dotenv import load_dotenv
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from generator import (
    buat_pdf_tugas,
    buat_pptx_dari_template,
    ekstrak_teks_pdf,
    ekstrak_teks_pptx,
    generate_dokumen_tugas,
    jawab_batch_soal_kuis,
    jawab_pertanyaan_natural,
    susun_materi_dokumen,
)
from main import (
    SESSION_FILE,
    TELEGRAM_HTTP,
    catat_message_id,
    kirim_notif_dengan_tombol,
    kirim_notif_telegram,
    muat_session_file,
    set_live_stream_toggle_handler,
    simpan_media_tertunda,
    simpan_session_context,
)

load_dotenv()

WIB = timezone(timedelta(hours=7))
HISTORY_FILE = "history.json"
_HISTORY_LOCK = threading.Lock()


# ==============================================================================
# KONFIGURASI ENVIRONMENT (.env) & RESILIENCE HELPERS
# ==============================================================================


def _parse_bool_env(nama: str, default: bool = False) -> bool:
    """Membaca boolean dari variabel environment secara aman."""
    nilai = os.getenv(nama)
    if nilai is None:
        return default
    return nilai.strip().lower() in ("1", "true", "yes", "on", "ya")


def is_reattempt_mode_enabled(explicit_flag: bool | None = None) -> bool:
    """Mengecek apakah mode re-attempt / edit submission diaktifkan secara eksplisit."""
    if explicit_flag is not None:
        return bool(explicit_flag)
    return _parse_bool_env("ALLOW_REATTEMPT", default=False)


def is_confirm_before_submit_enabled(explicit_flag: bool | None = None) -> bool:
    """Mengecek apakah mode persetujuan Telegram sebelum submit diaktifkan."""
    if explicit_flag is not None:
        return bool(explicit_flag)
    return _parse_bool_env("CONFIRM_BEFORE_SUBMIT", default=True)


def ambil_daftar_kursus_env(nama_env: str) -> list[str]:
    """Mengambil daftar kata kunci mata kuliah dari .env (dipisahkan tanda koma)."""
    mentah = os.getenv(nama_env, "").strip()
    if not mentah:
        return []
    return [item.strip().lower() for item in mentah.split(",") if item.strip()]


def cek_filter_kursus(nama_kursus: str) -> tuple[bool, str]:
    """
    Memvalidasi mata kuliah terhadap BLACKLIST_COURSES dan WHITELIST_COURSES.
    Mengembalikan (diizinkan, alasan_skip).
    """
    kursus_low = (nama_kursus or "").strip().lower()
    blacklist = ambil_daftar_kursus_env("BLACKLIST_COURSES")
    whitelist = ambil_daftar_kursus_env("WHITELIST_COURSES")

    if kursus_low:
        for kata_blk in blacklist:
            if kata_blk in kursus_low:
                return False, f"Masuk BLACKLIST_COURSES (`{kata_blk}`)"

        if whitelist and not any(kata_wl in kursus_low for kata_wl in whitelist):
            return False, "Tidak termasuk WHITELIST_COURSES"

    return True, "Lolos filter kursus"


def jeda_acak(
    min_detik: float = 0.3,
    max_detik: float = 0.8,
    control: "WorkerControl | None" = None,
) -> bool:
    """
    Menunggu jeda singkat yang optimal (0.3 - 0.8 detik) secara responsif terhadap stop event.
    Mengembalikan False jika worker diminta berhenti (/stop).
    """
    durasi = random.uniform(min_detik, max_detik)
    if control is None:
        time.sleep(durasi)
        return True
    selesai = time.time() + durasi
    while time.time() < selesai:
        if control.cek_berhenti():
            return False
        time.sleep(min(0.2, max(0.05, selesai - time.time())))
    return not control.cek_berhenti()


def tunggu_halaman_siap_cepat(page: Any, selector_utama: str = "#region-main, .que, table.quizsummaryofattempt, body", timeout_ms: int = 8000):
    """Smart wait Playwright: menunggu elemen inti DOM siap tanpa tertahan script eksternal networkidle."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
    except PlaywrightTimeoutError:
        pass
    try:
        page.locator(selector_utama).first.wait_for(state="attached", timeout=timeout_ms)
    except Exception:
        pass


def navigasi_dengan_retry(
    page: Any,
    url: str,
    timeout_ms: int = 25000,
    max_retries: int = 3,
    control: "WorkerControl | None" = None,
) -> bool:
    """Membuka URL dengan smart wait cepat & mekanisme retry saat terjadi TimeoutError."""
    jeda_backoff = [1.5, 3, 6]
    for percobaan in range(1, max_retries + 1):
        if control and control.cek_berhenti():
            return False
        try:
            page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            tunggu_halaman_siap_cepat(page, timeout_ms=min(8000, timeout_ms))
            return True
        except Exception as e:
            if percobaan >= max_retries:
                raise
            tunggu = jeda_backoff[min(percobaan - 1, len(jeda_backoff) - 1)]
            print(f"⚠️ Timeout/gagal memuat {url} (percobaan {percobaan}/{max_retries}): {e}. Ulang dalam {tunggu}d...")
            if control and control.cek_berhenti():
                return False
            time.sleep(tunggu)
    return False


def aksi_dengan_retry(aksi_fn: Callable[[], Any], deskripsi: str = "aksi", max_retries: int = 3) -> Any:
    """Menjalankan aksi Playwright dengan retry & backoff bertahap saat TimeoutError."""
    jeda_backoff = [2, 5, 10]
    for percobaan in range(1, max_retries + 1):
        try:
            return aksi_fn()
        except PlaywrightTimeoutError as e:
            if percobaan >= max_retries:
                raise
            tunggu = jeda_backoff[min(percobaan - 1, len(jeda_backoff) - 1)]
            print(f"⚠️ Timeout saat {deskripsi} ({percobaan}/{max_retries}): {e}. Mencoba ulang dalam {tunggu}d...")
            time.sleep(tunggu)
    return None


# ==============================================================================
# LOCAL HISTORY GUARD (history.json) & STRICT SKIP
# ==============================================================================


_STATE_MIGRATED = False


def _ensure_state_ready():
    """Menginisialisasi SQLite state dan melakukan migrasi satu kali dari history.json bila ada."""
    global _STATE_MIGRATED
    if _STATE_MIGRATED:
        return
    try:
        import state

        state.init_db()
        state.migrasi_dari_history_json(HISTORY_FILE)
        _STATE_MIGRATED = True
    except Exception as e:
        print(f"⚠️ Gagal inisialisasi state SQLite: {e}")


def ekstrak_kunci_aktivitas(url: str) -> str:
    """Mengubah URL aktivitas Moodle menjadi kunci kanonik (quiz/assign/forum/forum_discuss)."""
    try:
        import state

        return state.ekstrak_kunci_aktivitas(url)
    except Exception:
        if not url:
            return ""
        match = re.search(r"/mod/(quiz|assign|forum)/[^?]*\?[^#]*\bid=(\d+)", url, re.IGNORECASE)
        if match:
            return f"{match.group(1).lower()}:{match.group(2)}"
        return url.split("#")[0].rstrip("/")


def muat_history() -> dict[str, dict[str, Any]]:
    """Membaca catatan riwayat pengerjaan dari history.json secara aman."""
    with _HISTORY_LOCK:
        if not os.path.exists(HISTORY_FILE):
            return {}
        try:
            with open(HISTORY_FILE, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception as e:
            print(f"⚠️ Gagal membaca {HISTORY_FILE}: {e}")
            return {}


def simpan_history(data: dict[str, dict[str, Any]]):
    """Menyimpan riwayat pengerjaan secara atomik ke history.json."""
    with _HISTORY_LOCK:
        try:
            tmp_path = f"{HISTORY_FILE}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, HISTORY_FILE)
        except Exception as e:
            print(f"⚠️ Gagal menyimpan {HISTORY_FILE}: {e}")


def cek_sudah_di_history(url: str) -> dict[str, Any] | None:
    """Mengecek apakah aktivitas tercatat selesai di SQLite state (atau fallback history.json)."""
    _ensure_state_ready()
    try:
        import state

        entri_db = state.sudah_selesai(url)
        if entri_db:
            return entri_db
    except Exception:
        pass

    kunci = ekstrak_kunci_aktivitas(url)
    if not kunci:
        return None
    data = muat_history()
    entri = data.get(kunci)
    if isinstance(entri, dict) and entri.get("status") in {"completed", "submitted", "graded", "posted", "auto_submitted"}:
        return entri
    return None


def catat_aktivitas_selesai(
    url: str,
    title: str,
    jenis: str,
    status: str = "completed",
    alasan: str = "",
    course: str = "",
):
    """Mencatat aktivitas selesai ke SQLite state dan history.json agar tidak dikerjakan ulang."""
    _ensure_state_ready()
    try:
        import state

        state.catat_aktivitas(
            url=url,
            title=title,
            activity_type=jenis,
            status=status,
            reason=alasan,
            course=course,
        )
    except Exception as e:
        print(f"⚠️ Gagal mencatat ke SQLite state: {e}")

    kunci = ekstrak_kunci_aktivitas(url)
    if not kunci:
        return
    data = muat_history()
    data[kunci] = {
        "key": kunci,
        "url": url,
        "title": title,
        "course": course,
        "type": jenis,
        "status": status,
        "reason": alasan,
        "updated_at": datetime.now(WIB).isoformat(),
    }
    simpan_history(data)


# ==============================================================================
# WORKER CONTROL (/status, /pause, /resume, /stop) & LIVE PREVIEW MONITOR
# ==============================================================================


class WorkerControl:
    """Pengontrol eksekusi worker thread-safe untuk /status, /pause, /resume, /stop & rekap siklus."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pause_event = threading.Event()
        self._pause_event.set()  # Set = aktif (tidak dijeda)
        self._stop_event = threading.Event()
        self.reset()

    def reset(self):
        """Mengatur ulang state kontrol dan statistik siklus baru."""
        with self._lock:
            self._pause_event.set()
            self._stop_event.clear()
            self.state = "IDLE"
            self.current_activity = "-"
            self.current_course = "-"
            self.current_phase = "Menunggu perintah"
            self.current_index = 0
            self.total_items = 0
            self.started_at: datetime | None = None
            self.berhasil: list[str] = []
            self.skipped: list[str] = []
            self.manual: list[str] = []
            self.gagal: list[str] = []

    def mulai_siklus(self, total_items: int):
        """Menandai dimulainya satu siklus pengerjaan."""
        self.reset()
        with self._lock:
            self.state = "RUNNING"
            self.total_items = total_items
            self.started_at = datetime.now(WIB)
            self.current_phase = "Memulai pemrosesan daftar tugas"

    def selesai_siklus(self):
        """Menandai siklus telah selesai atau berhenti."""
        with self._lock:
            self.state = "IDLE"
            self.current_phase = "Selesai"

    def set_progress(self, aktivitas: str = "", kursus: str = "", fase: str = "", index: int | None = None):
        """Memperbarui posisi dan fase pekerjaan saat ini."""
        with self._lock:
            if aktivitas:
                self.current_activity = aktivitas
            if kursus:
                self.current_course = kursus
            if fase:
                self.current_phase = fase
            if index is not None:
                self.current_index = index

    def pause(self) -> bool:
        """Menjeda worker jika sedang berjalan."""
        with self._lock:
            if self.state != "RUNNING":
                return False
            self._pause_event.clear()
            self.state = "PAUSED"
            self.current_phase = "Dijeda oleh pengguna (/pause)"
            return True

    def resume(self) -> bool:
        """Melanjutkan worker yang sedang dijeda."""
        with self._lock:
            if self.state != "PAUSED":
                return False
            self._pause_event.set()
            self.state = "RUNNING"
            self.current_phase = "Dilanjutkan (/resume)"
            return True

    def request_stop(self) -> bool:
        """Meminta worker berhenti dengan aman."""
        with self._lock:
            if self.state == "IDLE":
                return False
            self._stop_event.set()
            self._pause_event.set()  # Buka blokir bila sedang pause
            self.state = "STOPPING"
            self.current_phase = "Menghentikan worker dengan aman (/stop)..."
            return True

    def cek_berhenti(self) -> bool:
        """Mengembalikan True jika perintah /stop sudah dikirim."""
        return self._stop_event.is_set()

    def cek_dijeda(self) -> bool:
        """Mengembalikan True jika worker sedang dijeda."""
        return not self._pause_event.is_set()

    def tunggu_jika_dijeda(self, monitor: "LivePreviewMonitor | None" = None) -> bool:
        """
        Jika worker dijeda, memblokir sampai /resume atau /stop dipanggil.
        Mengembalikan False bila /stop diminta.
        """
        if self._stop_event.is_set():
            return False
        if not self._pause_event.is_set():
            if monitor:
                monitor.log_status("⏸️ Worker dijeda (/pause). Menunggu `/resume` atau `/stop`...")
            while not self._pause_event.is_set():
                if self._stop_event.is_set():
                    return False
                time.sleep(0.5)
            if not self._stop_event.is_set() and monitor:
                monitor.log_status("▶️ Worker dilanjutkan (/resume)!")
        return not self._stop_event.is_set()

    def tambah_berhasil(self, label: str):
        with self._lock:
            self.berhasil.append(label)

    def tambah_skip(self, label: str):
        with self._lock:
            self.skipped.append(label)

    def tambah_manual(self, label: str):
        with self._lock:
            self.manual.append(label)

    def tambah_gagal(self, label: str):
        with self._lock:
            self.gagal.append(label)

    def ambil_snapshot(self) -> dict[str, Any]:
        """Mengembalikan salinan aman state & metrik saat ini."""
        with self._lock:
            return {
                "state": self.state,
                "activity": self.current_activity,
                "course": self.current_course,
                "phase": self.current_phase,
                "index": self.current_index,
                "total": self.total_items,
                "berhasil": list(self.berhasil),
                "skipped": list(self.skipped),
                "manual": list(self.manual),
                "gagal": list(self.gagal),
                "started_at": self.started_at,
            }

    def format_status_telegram(self) -> str:
        """Menyusun laporan status real-time untuk perintah /status."""
        snap = self.ambil_snapshot()
        now_wib = datetime.now(WIB).strftime("%H:%M:%S WIB")
        ikon_state = {
            "IDLE": "🟢 IDLE (Siaga)",
            "RUNNING": "🔵 RUNNING (Berjalan)",
            "PAUSED": "⏸️ PAUSED (Dijeda)",
            "STOPPING": "🛑 STOPPING (Berhenti aman)",
        }.get(snap["state"], snap["state"])

        progres = f"{snap['index']}/{snap['total']}" if snap["total"] > 0 else "0/0"
        sesi_ada = "Tersimpan" if muat_session_file() else "Belum tersimpan"
        konfirm_str = "ON" if is_confirm_before_submit_enabled() else "OFF"
        reattempt_str = "ON" if is_reattempt_mode_enabled() else "OFF"

        return (
            f"📊 *Status Bot & Worker V-Class:*\n\n"
            f"• Status Worker: `{ikon_state}`\n"
            f"• Progres Siklus: `{progres}`\n"
            f"• Aktivitas Saat Ini: _{snap['activity']}_\n"
            f"• Fase: `{snap['phase']}`\n"
            f"• Hasil Sementara: ✅ {len(snap['berhasil'])} | ⏭️ {len(snap['skipped'])} | ⚠️ Manual {len(snap['manual'])} | ❌ {len(snap['gagal'])}\n\n"
            f"• Jam Server: `{now_wib}`\n"
            f"• Sesi Login (`{SESSION_FILE}`): `{sesi_ada}`\n"
            f"• Approval Sebelum Submit: `{konfirm_str}`\n"
            f"• Mode Re-Attempt: `{reattempt_str}`\n"
            f"• Model AI: `gemini-3.8-flash` (Fallback multi-model aktif)"
        )

    def format_rekap_telegram(self, dihentikan_manual: bool = False) -> str:
        """Menyusun pesan rekap akhir siklus ke Telegram."""
        snap = self.ambil_snapshot()
        judul = "🛑 *REKAP SIKLUS (DIHENTIKAN VIA /stop)*" if dihentikan_manual else "📋 *REKAP AKHIR SIKLUS V-CLASS*"
        baris = [
            f"{judul}\n",
            f"• ✅ Berhasil Dikerjakan/Submit: *{len(snap['berhasil'])}*",
            f"• ⏭️ Di-skip (Selesai/Filter/Batal): *{len(snap['skipped'])}*",
            f"• ⚠️ Butuh Tindakan Manual: *{len(snap['manual'])}*",
            f"• ❌ Gagal/Error: *{len(snap['gagal'])}*",
        ]
        if snap["berhasil"]:
            baris.append("\n*✅ Berhasil:*\n" + "\n".join(f"  - {x}" for x in snap["berhasil"][:10]))
        if snap["skipped"]:
            baris.append("\n*⏭️ Di-skip:*\n" + "\n".join(f"  - {x}" for x in snap["skipped"][:10]))
        if snap["manual"]:
            baris.append("\n*⚠️ Butuh Tindakan Manual:*\n" + "\n".join(f"  - {x}" for x in snap["manual"][:10]))
        if snap["gagal"]:
            baris.append("\n*❌ Gagal:*\n" + "\n".join(f"  - {x}" for x in snap["gagal"][:10]))
        return "\n".join(baris)[:4000]


class LivePreviewMonitor:
    """
    Pengelola Live Preview & Real-time Monitoring secara non-blocking (asynchronous).
    Menggunakan background thread & queue sehingga pembaruan status teks (editMessageText)
    dan screenshot berkala (editMessageMedia) di Telegram tidak pernah memblokir loop Playwright.
    """

    def __init__(
        self,
        judul: str = "Live Monitoring Bot V-Class",
        control: WorkerControl | None = None,
        enable_media_stream: bool = False,
    ):
        self.token = os.getenv("TELEGRAM_BOT_TOKEN")
        self.chat_id = os.getenv("TELEGRAM_CHAT_ID")
        self.judul = judul
        self.control = control
        self.enable_media_stream = enable_media_stream
        self.status_msg_id: int | None = None
        self.media_msg_id: int | None = None
        self._logs: list[str] = []
        self._queue: queue.Queue = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_screen_ts: float = 0.0
        self._last_img_bytes: bytes | None = None
        self._last_caption: str = ""

    def _markup_izin_layar(self) -> str:
        if self.enable_media_stream:
            baris = [
                {"text": "🛑 Sembunyikan Live Stream", "callback_data": "ACTION_DISABLE_LIVE_STREAM"},
                {"text": "🖼️ Foto Sekali", "callback_data": "ACTION_SHOW_IMAGE"},
            ]
        else:
            baris = [
                {"text": "📺 Tampilkan Live Stream Layar", "callback_data": "ACTION_ENABLE_LIVE_STREAM"},
                {"text": "🖼️ Foto Sekali", "callback_data": "ACTION_SHOW_IMAGE"},
                {"text": "🙈 Tanpa Media", "callback_data": "ACTION_DISABLE_LIVE_STREAM"},
            ]
        return json.dumps({"inline_keyboard": [baris]})

    def set_live_stream(self, aktif: bool) -> bool:
        """Mengaktifkan atau menonaktifkan tampilan Live Stream Layar atas izin pengguna di Telegram."""
        self.enable_media_stream = bool(aktif)
        if aktif:
            if self._last_img_bytes:
                self._queue.put(("screen", (self._last_img_bytes, self._last_caption or f"📺 *Live Stream:* {self.judul}")))
            self.log_status("📺 Live Stream Layar diaktifkan (otomatis ter-update saat bot mengerjakan).")
            return True

        # Jika dimatikan dan ada frame gambar live di chat, hapus pesan gambar tersebut agar chat bersih
        if self.media_msg_id and self.token and self.chat_id:
            mid_hapus = self.media_msg_id
            self.media_msg_id = None
            try:
                TELEGRAM_HTTP.post(
                    f"https://api.telegram.org/bot{self.token}/deleteMessage",
                    data={"chat_id": self.chat_id, "message_id": mid_hapus},
                    timeout=6,
                )
            except Exception:
                pass
        self.log_status("🙈 Live Stream Layar disembunyikan (hanya teks status).")
        return True

    def start(self, initial_text: str | None = None):
        """Memulai thread pengirim live preview dan mengirim pesan status awal."""
        if not self.token or not self.chat_id:
            return
        set_live_stream_toggle_handler(self.set_live_stream)
        if self._thread and self._thread.is_alive():
            return

        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._thread.start()

        teks_awal = initial_text or f"🎬 *{self.judul}*\n_Memulai pemantauan real-time..._"
        try:
            res = TELEGRAM_HTTP.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                data={
                    "chat_id": self.chat_id,
                    "text": teks_awal,
                    "parse_mode": "Markdown",
                    "reply_markup": self._markup_izin_layar(),
                },
                timeout=10,
            ).json()
            self.status_msg_id = res.get("result", {}).get("message_id")
            catat_message_id(self.status_msg_id)
        except Exception as e:
            print(f"⚠️ Gagal inisialisasi pesan live status: {e}")

    def _buat_header_progres(self) -> str:
        """Membentuk baris ringkas status kontrol & progres saat ini."""
        if not self.control:
            return ""
        snap = self.control.ambil_snapshot()
        progres = f"{snap['index']}/{snap['total']}" if snap["total"] > 0 else "-"
        return f"📌 Status: `{snap['state']}` | Progres: `{progres}`\n🎯 Aktivitas: _{snap['activity'][:70]}_\n\n"

    def log_status(self, langkah: str):
        """Menambahkan baris log langkah terbaru dan menjadwalkan editMessageText secara async."""
        jam = datetime.now(WIB).strftime("%H:%M:%S")
        baris = f"• `[{jam}]` {langkah}"
        print(f"[LIVE {jam}] {langkah}")
        self._logs.append(baris)
        if len(self._logs) > 10:
            self._logs = self._logs[-10:]

        if self.control:
            self.control.set_progress(fase=langkah[:90])

        if not self.token or not self.chat_id or not self.status_msg_id:
            return

        teks_gabung = f"🎬 *{self.judul}*\n{self._buat_header_progres()}" + "\n".join(self._logs)
        self._queue.put(("status", teks_gabung[:4000]))

    def update_screen_from_page(
        self,
        page: Any,
        caption: str,
        save_path: str | None = "output/live_stream.png",
        min_interval_sec: float = 0.0,
    ):
        """
        Mengambil screenshot di thread Playwright dan menyimpannya ke antrean izin preview.
        Tidak langsung mengirim gambar ke chat kecuali pengguna menekan tombol 'Tampilkan Layar'
        atau enable_media_stream=True.
        """
        if not self.token or not self.chat_id:
            return
        now = time.time()
        batas_interval = min_interval_sec if self.enable_media_stream else max(min_interval_sec, 2.5)
        if batas_interval > 0 and self._last_img_bytes is not None and (now - self._last_screen_ts) < batas_interval:
            return
        self._last_screen_ts = now

        try:
            img_bytes = page.screenshot()
            self._last_img_bytes = img_bytes
            self._last_caption = caption[:1000]
            path_simpan = save_path or "output/live_stream.png"
            os.makedirs(os.path.dirname(path_simpan) or ".", exist_ok=True)
            with open(path_simpan, "wb") as f:
                f.write(img_bytes)
            simpan_media_tertunda(path_simpan, caption=caption[:1000])
            if self.enable_media_stream:
                self._queue.put(("screen", (img_bytes, caption[:1000])))
        except Exception as e:
            print(f"⚠️ Gagal mengambil screenshot live preview: {e}")

    def stop(self, flush_timeout: float = 5.0):
        """Menghentikan background thread dengan memberi kesempatan mengirim item terakhir."""
        if not self._thread:
            return
        self._stop_event.set()
        self._queue.put(("stop", None))
        self._thread.join(timeout=flush_timeout)
        self._thread = None

    def _worker_loop(self):
        """Loop background non-blocking untuk mengirim pembaruan status dan frame screenshot."""
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop_event.is_set():
                    break
                continue

            kind, payload = item
            if kind == "stop":
                break

            latest_status = payload if kind == "status" else None
            latest_screen = payload if kind == "screen" else None
            should_stop = False

            while not self._queue.empty():
                try:
                    n_kind, n_payload = self._queue.get_nowait()
                    if n_kind == "status":
                        latest_status = n_payload
                    elif n_kind == "screen":
                        latest_screen = n_payload
                    elif n_kind == "stop":
                        should_stop = True
                except queue.Empty:
                    break

            if latest_screen is not None:
                img_bytes, caption = latest_screen
                self._kirim_atau_update_layar(img_bytes, caption)

            if latest_status is not None and self.status_msg_id:
                self._update_kartu_status(latest_status)

            if should_stop:
                break

    def _update_kartu_status(self, latest_status: str):
        """Memperbarui teks kartu status live dengan fallback anti-Markdown error & retry 429."""
        if not self.status_msg_id or not self.token or not self.chat_id:
            return
        url_edit = f"https://api.telegram.org/bot{self.token}/editMessageText"
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "message_id": self.status_msg_id,
            "text": latest_status,
            "parse_mode": "Markdown",
            "reply_markup": self._markup_izin_layar(),
        }
        try:
            res = TELEGRAM_HTTP.post(url_edit, data=payload, timeout=10).json()
            if not res.get("ok") and res.get("error_code") == 429:
                tunggu = int(res.get("parameters", {}).get("retry_after", 2))
                time.sleep(min(tunggu, 10))
                res = TELEGRAM_HTTP.post(url_edit, data=payload, timeout=10).json()
            if not res.get("ok") and "parse entities" in str(res.get("description", "")).lower():
                payload.pop("parse_mode", None)
                TELEGRAM_HTTP.post(url_edit, data=payload, timeout=10)
        except Exception:
            pass

    def _kirim_atau_update_layar(self, img_bytes: bytes, caption: str):
        """Mengirim atau meng-update 1 frame foto live streaming in-place (editMessageMedia) dengan retry 429 & fallback Markdown."""
        if not self.token or not self.chat_id:
            return
        try:
            if self.media_msg_id:
                url_edit_media = f"https://api.telegram.org/bot{self.token}/editMessageMedia"
                for mode in ("Markdown", None):
                    media_payload: dict[str, Any] = {
                        "type": "photo",
                        "media": "attach://live_frame",
                        "caption": caption[:1024],
                    }
                    if mode:
                        media_payload["parse_mode"] = mode
                    res = TELEGRAM_HTTP.post(
                        url_edit_media,
                        data={
                            "chat_id": self.chat_id,
                            "message_id": self.media_msg_id,
                            "media": json.dumps(media_payload),
                        },
                        files={"live_frame": ("live.png", img_bytes, "image/png")},
                        timeout=15,
                    ).json()
                    if res.get("ok") or "not modified" in str(res.get("description", "")).lower():
                        return
                    if res.get("error_code") == 429:
                        tunggu = int(res.get("parameters", {}).get("retry_after", 2))
                        time.sleep(min(tunggu, 10))
                        continue
                    desc = str(res.get("description", "")).lower()
                    if "parse entities" in desc and mode is not None:
                        continue
                    if "message to edit not found" in desc or "message can't be edited" in desc:
                        self.media_msg_id = None
                        break
                    return

            # Kirim frame awal via sendPhoto bila media_msg_id belum ada
            url_photo = f"https://api.telegram.org/bot{self.token}/sendPhoto"
            for mode in ("Markdown", None):
                data_p: dict[str, Any] = {"chat_id": self.chat_id, "caption": caption[:1024]}
                if mode:
                    data_p["parse_mode"] = mode
                res = TELEGRAM_HTTP.post(
                    url_photo,
                    data=data_p,
                    files={"photo": ("live.png", img_bytes, "image/png")},
                    timeout=15,
                ).json()
                if res.get("ok"):
                    self.media_msg_id = res.get("result", {}).get("message_id")
                    catat_message_id(self.media_msg_id)
                    return
                if res.get("error_code") == 429:
                    tunggu = int(res.get("parameters", {}).get("retry_after", 2))
                    time.sleep(min(tunggu, 10))
                    continue
                if "parse entities" in str(res.get("description", "")).lower() and mode is not None:
                    continue
                break
        except Exception as e:
            print(f"⚠️ Gagal kirim live frame async: {e}")


# ==============================================================================
# DETEKSI STATUS KUIS/TUGAS & METADATA V-CLASS
# ==============================================================================


def cek_ikon_centang_selesai(page: Any) -> bool:
    """Mendeteksi ikon centang / badge selesai aktivitas Moodle pada halaman."""
    try:
        indikator_centang = page.locator(
            ".activity-information .btn-success, "
            ".activity-information .badge-success, "
            "[data-completionstate='1'], "
            "img[src*='completion-auto-y'], "
            "img[src*='completion-manual-y'], "
            "img[alt*='Completed' i], "
            "img[title*='Completed' i], "
            "img[alt*='Selesai' i], "
            "img[title*='Selesai' i], "
            "button:has-text('Done'):not(:has-text('To do')), "
            "span.badge:has-text('Done')"
        )
        if indikator_centang.count() > 0:
            for el in indikator_centang.all():
                teks = (el.inner_text() or "").strip().lower()
                alt = (el.get_attribute("alt") or "").strip().lower()
                title = (el.get_attribute("title") or "").strip().lower()
                gabung = f"{teks} {alt} {title}"
                if "not completed" not in gabung and "belum selesai" not in gabung and "to do" not in gabung:
                    return True
    except Exception:
        pass
    return False


def cek_status_kuis_vclass(page: Any, konten_halaman: str = "") -> dict[str, Any]:
    """
    Validasi ketat status kuis Moodle (Blokir Re-Attempt):
    1. Cek table.quizreviewsummary & teks halaman terlebih dahulu:
       Jika sudah ditemukan 'Selesai mengerjakan' (mis. pada Pengerjaan 1) atau
       'Sudah tidak diizinkan mengerjakan lagi', WAJIB return 'completed' (skip & dilarang klik 'Mengerjakan kuis kembali').
    2. Hanya boleh lanjut ('in_progress') jika belum ada percobaan 'Selesai mengerjakan' dan
       status percobaan terakhir adalah 'Sedang dikerjakan' (In progress).
    """
    if not konten_halaman:
        try:
            konten_halaman = page.inner_text("body")
        except Exception:
            konten_halaman = ""
    konten_lower = konten_halaman.lower()

    # 1. Cek spesifik tabel DOM V-Class Gunadarma (table.quizreviewsummary) dan teks Selesai mengerjakan
    ada_percobaan_selesai_dom = False
    try:
        tabel_review = page.locator("table.quizreviewsummary, table.quizattemptsummary")
        if tabel_review.count() > 0:
            teks_tabel = " ".join(t.inner_text() for t in tabel_review.all()).lower()
            if (
                "selesai mengerjakan" in teks_tabel
                or "sudah tidak diizinkan mengerjakan lagi" in teks_tabel
                or "finished" in teks_tabel
            ):
                ada_percobaan_selesai_dom = True
    except Exception:
        pass

    has_reattempt_btn = page.locator(
        "button:has-text('Mengerjakan kuis kembali'), "
        "button:has-text('Re-attempt quiz'), "
        "button:has-text('Coba lagi'), "
        "a:has-text('Re-attempt quiz'), "
        "input[value*='Re-attempt' i], "
        "input[value*='Mengerjakan kuis kembali' i]"
    ).count() > 0

    ada_review = page.locator(
        "a:has-text('Review attempt'), a:has-text('Tinjauan percobaan'), "
        "a:has-text('Tinjau percobaan'), a:has-text('Review'), "
        ".quizreviewsummary, .reviewsummary, table.quizattemptsummary, "
        ".attemptssummary, .quizgradesummary"
    ).count() > 0

    tanda_selesai_teks = any(
        phrase in konten_lower
        for phrase in [
            "selesai mengerjakan",
            "sudah tidak diizinkan mengerjakan lagi",
            "sudah dikumpulkan",
            "submitted for grading",
            "finished",
            "submitted",
            "quiz complete",
            "percobaan selesai",
            "attempt complete",
            "your attempt has been submitted",
            "percobaan anda telah dikumpulkan",
            "your final grade is",
            "nilai akhir",
        ]
    )

    if not tanda_selesai_teks and re.search(r"\bgraded\b", konten_lower) and "not graded" not in konten_lower:
        tanda_selesai_teks = True

    centang_selesai = cek_ikon_centang_selesai(page)

    # PRIORITAS UTAMA (Aturan 4): Jika sudah ada 'Selesai mengerjakan' atau 'Sudah tidak diizinkan mengerjakan lagi',
    # wajib langsung dianggap completed (SKIP) dan dilarang klik 'Mengerjakan kuis kembali'
    if ada_percobaan_selesai_dom or "selesai mengerjakan" in konten_lower or "sudah tidak diizinkan mengerjakan lagi" in konten_lower:
        alasan = (
            "Terdapat percobaan berstatus 'Selesai mengerjakan' pada halaman kuis"
            if (ada_percobaan_selesai_dom or "selesai mengerjakan" in konten_lower)
            else "Terdeteksi status 'Sudah tidak diizinkan mengerjakan lagi'"
        )
        return {
            "status": "completed",
            "alasan": alasan,
            "has_reattempt_btn": False,
        }

    # 2. Hanya lanjut jika status percobaan adalah 'Sedang dikerjakan' (In progress)
    sedang_dikerjakan = (
        "sedang dikerjakan" in konten_lower
        or "in progress" in konten_lower
        or page.locator("#quiz-time-left").count() > 0
        or page.locator(
            "button:has-text('Lanjutkan pengerjaan'), "
            "button:has-text('Lanjutkan upaya'), "
            "button:has-text('Continue your attempt'), "
            "button:has-text('Continue the last attempt')"
        ).count() > 0
    )

    if sedang_dikerjakan:
        return {
            "status": "in_progress",
            "alasan": "Kuis sedang dalam pengerjaan (Sedang dikerjakan / In progress)",
            "has_reattempt_btn": False,
        }

    if has_reattempt_btn or ada_review or tanda_selesai_teks or centang_selesai:
        alasan = "Sudah selesai/terkumpul"
        if centang_selesai:
            alasan = "Terdapat ikon centang selesai (completion)"
        elif has_reattempt_btn:
            alasan = "Sudah pernah dikerjakan (terdeteksi tombol Mengerjakan kuis kembali)"
        elif ada_review:
            alasan = "Terdapat ringkasan/tinjauan percobaan selesai"
        return {
            "status": "completed",
            "alasan": alasan,
            "has_reattempt_btn": False,
        }

    tidak_tersedia = any(
        phrase in konten_lower
        for phrase in [
            "kuis ini tidak tersedia sekarang",
            "this quiz is not currently available",
            "kuis ini telah ditutup",
            "this quiz closed",
            "kuis belum tersedia",
        ]
    )
    if tidak_tersedia:
        return {
            "status": "not_available",
            "alasan": "Kuis belum dibuka / tidak tersedia saat ini",
            "has_reattempt_btn": False,
        }

    return {
        "status": "not_started",
        "alasan": "Belum dikerjakan",
        "has_reattempt_btn": False,
    }


def cek_status_tugas_selesai(page: Any, konten_halaman: str) -> tuple[bool, str]:
    """
    Validasi ketat status tugas upload (mod/assign) di V-Class Moodle.
    Mengembalikan (sudah_selesai, alasan).
    """
    konten_lower = konten_halaman.lower()

    if cek_ikon_centang_selesai(page):
        return True, "Terdapat ikon centang selesai (completion)"

    status_sel = page.locator(
        ".submissionstatustable .submissionstatussubmitted, "
        ".submissionstatustable td:has-text('Submitted for grading'), "
        ".submissionstatustable td:has-text('Dikumpulkan untuk dinilai'), "
        ".submissionstatustable td:has-text('Dikirimkan untuk dinilai'), "
        ".submissionstatustable td:has-text('Submitted'), "
        ".submissionstatustable td:has-text('Dikumpulkan')"
    )
    if status_sel.count() > 0:
        return True, "Status pengajuan sudah Submitted / Dikumpulkan"

    if any(
        phrase in konten_lower
        for phrase in [
            "submitted for grading",
            "sudah dikumpulkan",
            "dikumpulkan untuk dinilai",
            "dikirimkan untuk dinilai",
            "selesai mengerjakan",
            "sudah tidak diizinkan mengerjakan lagi",
        ]
    ):
        return True, "Terdeteksi status Sudah dikumpulkan / Submitted for grading"

    if re.search(r"\bgraded\b", konten_lower) and "not graded" not in konten_lower:
        return True, "Status sudah Graded"
    if re.search(r"\bdinilai\b", konten_lower) and "belum dinilai" not in konten_lower:
        return True, "Status sudah Dinilai"

    ada_edit = page.locator(
        "button:has-text('Edit submission'), button:has-text('Ubah pengajuan'), "
        "button:has-text('Remove submission'), button:has-text('Hapus pengajuan')"
    ).count() > 0
    ada_add = page.locator(
        "button:has-text('Add submission'), button:has-text('Tambahkan pengajuan')"
    ).count() > 0
    if ada_edit and not ada_add:
        return True, "Pengajuan sudah ada (tombol Edit submission terdeteksi)"

    return False, "Belum dikumpulkan"


def ekstrak_metadata_aktivitas(
    page: Any,
    url: str,
    default_course: str = "",
    default_deadline: str = "",
) -> dict[str, str]:
    """Mengekstrak nama mata kuliah, judul aktivitas, dan tenggat waktu dari halaman V-Class."""
    judul = ""
    try:
        h1 = page.locator("#page-header h1, h1").first
        if h1.count() > 0:
            judul = h1.inner_text().strip()
    except Exception:
        pass
    if not judul:
        try:
            judul = page.title().split("|")[0].strip()
        except Exception:
            judul = "Aktivitas V-Class"

    kursus = default_course.strip()
    try:
        course_links = page.locator(
            ".breadcrumb a[href*='/course/view.php'], nav[aria-label*='Breadcrumb'] a[href*='/course/view.php']"
        ).all()
        if course_links:
            teks_k = course_links[0].inner_text().strip()
            if teks_k:
                kursus = teks_k
    except Exception:
        pass

    deadline = default_deadline.strip()
    try:
        dates_el = page.locator(".activity-dates, .submissionstatustable").first
        teks_dates = dates_el.inner_text() if dates_el.count() > 0 else page.inner_text("body")
        match_due = re.search(
            r"(?:Tutup|Due\s*date|Due|Jatuh\s*tempo|Batas\s*waktu|Closes)\s*:\s*([^\n]+)",
            teks_dates,
            re.IGNORECASE,
        )
        if match_due:
            deadline = match_due.group(1).strip()
    except Exception:
        pass

    return {
        "title": judul or "Aktivitas V-Class",
        "course": kursus or "Mata Kuliah Tidak Diketahui",
        "deadline": deadline or "Cek kalender V-Class",
        "url": url,
    }


def cek_kuis_butuh_intervensi_manual(page: Any) -> tuple[bool, str]:
    """Mendeteksi soal pada kuis yang mengharuskan unggah file manual (.filemanager / input file)."""
    try:
        ada_upload = page.locator(
            ".que .filemanager, .que input[type='file'], .que .fp-btn-add"
        ).count() > 0
        if ada_upload:
            return True, "Terdapat soal unggah file / esai berlampiran yang butuh intervensi manual"
    except Exception:
        pass
    return False, ""


def klik_halaman_kuis_berikutnya(
    page: Any,
    halaman_ke: int,
    visited_signatures: set[str],
    context: Any = None,
) -> bool:
    """
    Menavigasi ke halaman soal kuis berikutnya dengan aman dan jeda acak manusiawi.
    Mencegah klik tombol Finish/Selesai secara tidak sengaja dan mencegah infinite loop.
    """
    if halaman_ke >= 50:
        print("⚠️ Batas maksimal 50 halaman kuis tercapai, menghentikan navigasi.")
        return False

    url_sebelum = page.url
    try:
        q_pertama = (
            page.locator(".que .qtext").first.inner_text().strip()[:80]
            if page.locator(".que .qtext").count() > 0
            else ""
        )
    except Exception:
        q_pertama = ""
    visited_signatures.add(f"{url_sebelum}|{q_pertama}")

    tombol_next = page.locator(
        "input[name='next'], "
        "input[value*='selanjutnya' i], "
        "input[value*='Next' i], "
        "button:has-text('Halaman selanjutnya'), "
        "button:has-text('Next page')"
    )
    if tombol_next.count() == 0:
        return False

    btn = tombol_next.first
    try:
        if not btn.is_visible() or not btn.is_enabled():
            return False
        val_btn = ((btn.get_attribute("value") or "") + " " + (btn.inner_text() or "")).lower()
    except Exception:
        return False

    kata_berhenti = ("selesai", "finish", "kumpulkan", "submit", "summary", "ringkasan")
    if any(k in val_btn for k in kata_berhenti):
        return False

    jeda_acak(0.3, 0.7)
    aksi_dengan_retry(lambda: btn.click(), deskripsi="klik halaman berikutnya")
    tunggu_halaman_siap_cepat(page, timeout_ms=10000)

    # Cek sesi bila di tengah kuis ter-logout
    if context is not None:
        pastikan_login_vclass(page, context, url_tujuan=page.url)

    time.sleep(0.25)
    url_sesudah = page.url
    try:
        q_sesudah = (
            page.locator(".que .qtext").first.inner_text().strip()[:80]
            if page.locator(".que .qtext").count() > 0
            else ""
        )
    except Exception:
        q_sesudah = ""
    sig_sesudah = f"{url_sesudah}|{q_sesudah}"

    if sig_sesudah in visited_signatures or "summary.php" in url_sesudah.lower():
        return False

    return True


# ==============================================================================
# AUTO RE-LOGIN & KONTEKS MATERI PERTEMUAN
# ==============================================================================


def get_brave_path() -> str | None:
    """Mendapatkan path executable Brave Browser di Windows, atau None jika di Linux/Docker."""
    if os.name != "nt":
        return None
    brave_path = r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"
    if os.path.exists(brave_path):
        return brave_path
    local_brave = os.path.expandvars(r"%LOCALAPPDATA%\BraveSoftware\Brave-Browser\Application\brave.exe")
    if local_brave and os.path.exists(local_brave):
        return local_brave
    return None


def is_headless_mode(default_headless: bool = False) -> bool:
    """Menentukan apakah Playwright dijalankan headless (otomatis True di Linux/Docker)."""
    env_val = os.getenv("HEADLESS")
    if env_val is not None and env_val.strip() != "":
        return env_val.strip().lower() in ("1", "true", "yes", "on", "ya")
    if os.name != "nt" or os.path.exists("/.dockerenv"):
        return True
    return default_headless


def launch_chromium_browser(playwright_instance: Any, headless: bool | None = None, slow_mo: int = 50) -> Any:
    """Meluncurkan Chromium/Brave secara lintas platform (Windows GUI maupun VPS Linux/Docker)."""
    in_linux_or_docker = os.name != "nt" or os.path.exists("/.dockerenv")
    if in_linux_or_docker and not os.getenv("DISPLAY"):
        use_headless = True
    elif headless is not None:
        use_headless = bool(headless)
    else:
        use_headless = is_headless_mode(False)

    kwargs: dict[str, Any] = {
        "headless": use_headless,
        "slow_mo": slow_mo,
    }

    custom_exec = (os.getenv("BROWSER_EXECUTABLE_PATH") or "").strip()
    if custom_exec and os.path.exists(custom_exec):
        kwargs["executable_path"] = custom_exec
    elif os.name == "nt":
        brave_exec = get_brave_path()
        if brave_exec and os.path.exists(brave_exec):
            kwargs["executable_path"] = brave_exec

    if os.name != "nt":
        kwargs["args"] = ["--no-sandbox", "--disable-dev-shm-usage"]

    return playwright_instance.chromium.launch(**kwargs)


def pastikan_login_vclass(page: Any, context: Any, url_tujuan: str | None = None) -> bool:
    """
    Mengecek apakah sesi V-Class kedaluwarsa/logout (/login/ atau ada form #username).
    Jika ya, otomatis klik tombol SSO 'Login Mahasiswa Gunadarma dengan Microsoft' menggunakan
    cookie persistent Microsoft di session.json (tanpa perlu username/password), simpan ulang
    session.json, lalu kembali ke url_tujuan untuk melanjutkan proses terakhir.
    """
    current_url = (page.url or "").lower()
    has_login_form = False
    try:
        has_login_form = page.locator("#username, input[name='username']").count() > 0
    except Exception:
        pass

    if "/login" in current_url or "login" in current_url or has_login_form:
        print("⚠️ Sesi V-Class kedaluwarsa / berada di halaman login. Mencoba Auto Re-Login via SSO Microsoft...")

        # 1. Metode Utama: One-Click Auto Re-Login via SSO Microsoft Mahasiswa Gunadarma
        try:
            sso_ms_btn = page.locator(
                "a[href*='auth/oauth2/login.php']:has-text('Microsoft'), "
                "a[href*='auth/oauth2/login.php']:has-text('Mahasiswa'), "
                "a.login-identityprovider-btn:has-text('Microsoft'), "
                ".potentialidplist a:has-text('Microsoft'), "
                "a[href*='auth/oauth2/login.php?id=2']"
            )
            if sso_ms_btn.count() > 0:
                print("🔑 Mengklik tombol 'Login Mahasiswa Gunadarma dengan Microsoft'...")
                aksi_dengan_retry(lambda: sso_ms_btn.first.click(), deskripsi="klik SSO Microsoft")
                try:
                    page.wait_for_load_state("networkidle", timeout=25000)
                except PlaywrightTimeoutError:
                    pass
                time.sleep(2.0)

                # Jika Microsoft menampilkan halaman pilih akun atau konfirmasi "Stay signed in?"
                if "login.microsoftonline.com" in (page.url or "").lower():
                    akun_tile = page.locator(
                        "div[data-test-id], .table[role='button']:not(#otherTile), div.tile:not(#otherTile)"
                    )
                    if akun_tile.count() > 0 and akun_tile.first.is_visible():
                        print("👤 Memilih akun Microsoft yang tersimpan di sesi...")
                        akun_tile.first.click()
                        try:
                            page.wait_for_load_state("networkidle", timeout=20000)
                        except PlaywrightTimeoutError:
                            pass
                        time.sleep(2.0)

                    kmsi_btn = page.locator("#idSIButton9, input[type='submit'][value='Yes'], input[type='submit'][value='Ya']")
                    if kmsi_btn.count() > 0 and kmsi_btn.first.is_visible():
                        kmsi_val = (kmsi_btn.first.get_attribute("value") or "").lower()
                        # Hanya klik jika bukan form input email/password kosong
                        if page.locator("input[type='email']:visible, input[type='password']:visible").count() == 0 or kmsi_val in ("yes", "ya"):
                            kmsi_btn.first.click()
                            try:
                                page.wait_for_load_state("networkidle", timeout=20000)
                            except PlaywrightTimeoutError:
                                pass
                            time.sleep(2.0)

                if (
                    "v-class.gunadarma.ac.id" in (page.url or "").lower()
                    and "/login" not in (page.url or "").lower()
                    and page.locator("#username").count() == 0
                ):
                    simpan_session_context(context)
                    print(f"✅ Auto Re-Login SSO Microsoft berhasil! Sesi baru disimpan ke {SESSION_FILE}.")
                    kirim_notif_telegram(f"🔑 *Auto Re-Login SSO Microsoft Berhasil:* Sesi V-Class diperbarui ke `{SESSION_FILE}`.")

                    if url_tujuan and page.url != url_tujuan:
                        print(f"🔄 Melanjutkan kembali ke halaman target: {url_tujuan}")
                        navigasi_dengan_retry(page, url_tujuan)
                    return True
        except Exception as e_sso:
            print(f"⚠️ Kendala saat mencoba Auto Re-Login SSO Microsoft: {e_sso}")

        # 2. Fallback opsional jika user mengatur VCLASS_USERNAME & VCLASS_PASSWORD di .env
        vclass_user = os.getenv("VCLASS_USERNAME", "").strip()
        vclass_pass = os.getenv("VCLASS_PASSWORD", "").strip()
        if vclass_user and vclass_pass and page.locator("#username, input[name='username']").count() > 0:
            try:
                print(f"🔑 Mencoba fallback form login untuk akun: {vclass_user}...")
                page.locator("#username, input[name='username']").first.fill(vclass_user)
                page.locator("#password, input[name='password']").first.fill(vclass_pass)
                time.sleep(0.5)
                login_btn = page.locator("#loginbtn, button[type='submit'], input[type='submit']").first
                aksi_dengan_retry(lambda: login_btn.click(), deskripsi="klik login V-Class")
                try:
                    page.wait_for_load_state("networkidle", timeout=25000)
                except PlaywrightTimeoutError:
                    pass
                time.sleep(1.5)

                if "/login" not in page.url.lower() and page.locator("#username").count() == 0:
                    simpan_session_context(context)
                    if url_tujuan and page.url != url_tujuan:
                        navigasi_dengan_retry(page, url_tujuan)
                    return True
            except Exception as e:
                print(f"❌ Error saat fallback login: {e}")

        pesan = (
            "⚠️ Sesi V-Class & cookie SSO Microsoft kedaluwarsa. "
            "Silakan jalankan `python main.py` sekali untuk login akun Microsoft Anda di browser Brave."
        )
        print(pesan)
        kirim_notif_telegram(pesan)
        return False

    return True


def cari_link_materi_breadcrumb(page: Any) -> str | None:
    """Mencari tautan breadcrumb yang mengarah ke mata kuliah atau section pertemuan."""
    try:
        links = page.locator(
            ".breadcrumb a, .breadcrumb-item a, nav[aria-label*='Breadcrumb'] a, "
            "nav[aria-label*='Navigation'] a, ol.breadcrumb li a"
        ).all()
        kandidat: list[str] = []
        for a in links:
            href = a.get_attribute("href") or ""
            if "/course/view.php" in href or "/course/section.php" in href:
                kandidat.append(href)
        if kandidat:
            return kandidat[-1]

        fallback = page.locator("a[href*='/course/view.php']").all()
        if fallback:
            return fallback[0].get_attribute("href")
    except Exception as e:
        print(f"⚠️ Gagal membaca breadcrumb: {e}")
    return None


def ambil_konteks_materi_pertemuan(page: Any, context: Any) -> str:
    """Membuka section pertemuan mata kuliah, mengekstrak ringkasan teks halaman,
    serta mengunduh & membaca isi file modul PDF/PPTX (maksimal 2 file terbaru) sebagai konteks AI."""
    link_section = cari_link_materi_breadcrumb(page)
    if not link_section:
        print("ℹ️ Tidak ditemukan link breadcrumb course/section pertemuan.")
        return ""

    print(f"📚 Mengambil konteks materi modul dosen dari: {link_section}")
    konten_ringkasan = ""
    teks_modul_list: list[str] = []

    sec_page = None
    try:
        sec_page = context.new_page()
        navigasi_dengan_retry(sec_page, link_section)
        pastikan_login_vclass(sec_page, context, url_tujuan=link_section)
        time.sleep(1.5)

        section_selector = ".course-content"
        if "#section-" in link_section:
            sec_id = link_section.split("#")[-1]
            if sec_page.locator(f"li#{sec_id}, #{sec_id}").count() > 0:
                section_selector = f"#{sec_id}"

        konten_el = sec_page.locator(
            f"{section_selector} .summary, {section_selector} .content, {section_selector}"
        ).first
        if konten_el.count() > 0:
            konten_ringkasan = konten_el.inner_text().strip()[:3500]

        file_elements = sec_page.locator(
            f"{section_selector} a[href*='/mod/resource/'], "
            f"{section_selector} a[href*='.pdf'], "
            f"{section_selector} a[href*='.pptx'], "
            f"{section_selector} a[href*='.ppt'], "
            f"{section_selector} .activity.resource a"
        ).all()

        file_links: list[dict[str, str]] = []
        for el in file_elements:
            href = el.get_attribute("href") or ""
            judul = el.inner_text().strip().replace("\n", " ")
            if href and href not in [f["url"] for f in file_links]:
                file_links.append({"url": href, "judul": judul})

        file_terpilih = file_links[:2]
        if file_terpilih:
            print(f"📄 Ditemukan {len(file_links)} tautan modul, memproses {len(file_terpilih)} file terbaru...")

        for item in file_terpilih:
            f_url = item["url"]
            f_judul = item["judul"] or "Modul Kuliah"
            try:
                print(f"📥 Mengunduh modul materi: {f_judul}...")
                res = context.request.get(f_url, timeout=15000)
                content_type = res.headers.get("content-type", "").lower()
                body_bytes = res.body()

                if "text/html" in content_type:
                    match_direct = re.search(r'href=["\'](https?://[^"\']+pluginfile\.php[^"\']+)["\']', res.text())
                    if match_direct:
                        res_direct = context.request.get(match_direct.group(1), timeout=15000)
                        body_bytes = res_direct.body()
                        content_type = res_direct.headers.get("content-type", "").lower()
                    else:
                        match_iframe = re.search(r'src=["\'](https?://[^"\']+pluginfile\.php[^"\']+)["\']', res.text())
                        if match_iframe:
                            res_iframe = context.request.get(match_iframe.group(1), timeout=15000)
                            body_bytes = res_iframe.body()
                            content_type = res_iframe.headers.get("content-type", "").lower()

                teks_ekstrak = ""
                if ".pdf" in f_url.lower() or "pdf" in content_type:
                    teks_ekstrak = ekstrak_teks_pdf(body_bytes)
                elif ".ppt" in f_url.lower() or "presentation" in content_type:
                    teks_ekstrak = ekstrak_teks_pptx(body_bytes)
                else:
                    teks_ekstrak = ekstrak_teks_pdf(body_bytes) or ekstrak_teks_pptx(body_bytes)

                if teks_ekstrak:
                    potongan = teks_ekstrak[:5000]
                    teks_modul_list.append(f"[DOKUMEN MODUL: {f_judul}]\n{potongan}")
                    print(f"✅ Berhasil mengekstrak {len(potongan)} karakter dari modul '{f_judul}'.")
            except Exception as err_unduh:
                print(f"⚠️ Gagal mengunduh/membaca file '{f_judul}': {err_unduh}")

    except Exception as e:
        print(f"⚠️ Error saat mengambil materi pertemuan: {e}")
    finally:
        if sec_page:
            try:
                sec_page.close()
            except Exception:
                pass

    bagian: list[str] = []
    if konten_ringkasan:
        bagian.append(f"RINGKASAN SESI PERTEMUAN:\n{konten_ringkasan}")
    if teks_modul_list:
        bagian.append("MATERI DARI MODUL DOSEN:\n" + "\n\n".join(teks_modul_list))

    hasil = "\n\n---\n\n".join(bagian)
    if hasil:
        print(f"💡 Total konteks materi tersusun: {len(hasil)} karakter.")
    return hasil


# ==============================================================================
# TIMER KUIS & EKSEKUSI PENGERJAAN / FINALISASI SUBMIT
# ==============================================================================


def cek_sisa_waktu_kuis(page: Any) -> int | None:
    """Memeriksa countdown timer V-Class (#quiz-time-left) dan mengembalikan sisa detik jika aktif."""
    try:
        timer_el = page.locator("#quiz-time-left")
        if timer_el.count() > 0 and timer_el.first.is_visible():
            teks = timer_el.first.inner_text().strip()
            parts = [int(p) for p in re.findall(r"\d+", teks)]
            if len(parts) == 1:
                return parts[0]
            if len(parts) == 2:
                return parts[0] * 60 + parts[1]
            if len(parts) == 3:
                return parts[0] * 3600 + parts[1] * 60 + parts[2]
    except Exception:
        pass
    return None


def _bersihkan_label_opsi(teks: str) -> str:
    """Membersihkan prefix huruf opsi seperti 'a. ', 'B) ', '(c) ' dari teks pilihan jawaban."""
    return re.sub(r"^\s*(?:pilihan\s+|opsi\s+)?[\(\[]?[a-eA-E][\.\)\]\-:\s]+\s*", "", (teks or "").strip(), flags=re.IGNORECASE).strip()


def _ekstrak_huruf_awal(teks: str) -> str | None:
    """Mengekstrak huruf opsi A-E jika teks jawaban diawali pola huruf opsi."""
    t = (teks or "").strip()
    m = re.match(r"^(?:pilihan\s+|opsi\s+|jawaban\s*:?\s*)?[\(\[]?([a-eA-E])(?:[\.\)\]\-:\s]|$)", t, flags=re.IGNORECASE)
    if m:
        return m.group(1).lower()
    return None


def _cocokkan_opsi_terbaik(jawaban_ai: str, daftar_opsi: list[str], tipe: str = "pilihan_ganda") -> int:
    """
    Mencari indeks opsi terbaik menggunakan multi-stage matching (Exact, Huruf A-E, Substring,
    Fuzzy SequenceMatcher, dan Fallback anti-kosong) agar tidak pernah gagal memilih jawaban.
    """
    if not daftar_opsi:
        return -1

    ai_raw = (jawaban_ai or "").strip()
    ai_low = ai_raw.lower()
    ai_clean = _bersihkan_label_opsi(ai_raw).lower()

    # 1. Khusus Benar / Salah
    if tipe == "benar_salah":
        ingin_benar = any(k in ai_low for k in ("benar", "true", "betul", "ya"))
        ingin_salah = any(k in ai_low for k in ("salah", "false", "keliru", "tidak"))
        for idx, teks_opsi in enumerate(daftar_opsi):
            o_low = teks_opsi.lower()
            if ingin_benar and not ingin_salah and ("benar" in o_low or "true" in o_low):
                return idx
            if ingin_salah and not ingin_benar and ("salah" in o_low or "false" in o_low):
                return idx

    # 2. Exact match teks bersih
    for idx, teks_opsi in enumerate(daftar_opsi):
        o_clean = _bersihkan_label_opsi(teks_opsi).lower()
        if o_clean and (ai_clean == o_clean or ai_low == teks_opsi.strip().lower()):
            return idx

    # 3. Pencocokan Huruf Indeks (A, B, C, D, E)
    huruf_ai = _ekstrak_huruf_awal(ai_raw)
    if huruf_ai:
        for idx, teks_opsi in enumerate(daftar_opsi):
            huruf_opsi = _ekstrak_huruf_awal(teks_opsi)
            if huruf_opsi and huruf_opsi == huruf_ai:
                return idx
        idx_urut = ord(huruf_ai) - ord("a")
        if 0 <= idx_urut < len(daftar_opsi):
            # Jika jawaban AI sangat pendek (hanya huruf seperti "B" atau "b.") langsung pakai indeks urutan
            if len(ai_clean) <= 2 or not ai_clean:
                return idx_urut

    # 4. Substring containment (mendukung kata pendek seperti 'Kas', '10%', angka, singkatan)
    kandidat_substring: list[tuple[int, int]] = []
    for idx, teks_opsi in enumerate(daftar_opsi):
        o_clean = _bersihkan_label_opsi(teks_opsi).lower()
        if not o_clean or not ai_clean:
            continue
        if o_clean in ai_clean or ai_clean in o_clean:
            kandidat_substring.append((len(o_clean), idx))
    if kandidat_substring:
        kandidat_substring.sort(reverse=True)
        return kandidat_substring[0][1]

    # 5. Fuzzy Similarity (SequenceMatcher + Token Overlap)
    skor_terbaik = -1.0
    idx_terbaik = 0
    token_ai = set(re.findall(r"\w+", ai_clean))
    for idx, teks_opsi in enumerate(daftar_opsi):
        o_clean = _bersihkan_label_opsi(teks_opsi).lower()
        rasio = difflib.SequenceMatcher(None, ai_clean, o_clean).ratio()
        token_opsi = set(re.findall(r"\w+", o_clean))
        overlap = (len(token_ai & token_opsi) / max(1, len(token_opsi))) if token_opsi else 0.0
        skor = (rasio * 0.6) + (overlap * 0.4)
        if skor > skor_terbaik:
            skor_terbaik = skor
            idx_terbaik = idx

    # Jika huruf_ai ada dan skor fuzzy sangat rendah, gunakan indeks huruf
    if huruf_ai and skor_terbaik < 0.25:
        idx_urut = ord(huruf_ai) - ord("a")
        if 0 <= idx_urut < len(daftar_opsi):
            return idx_urut

    return idx_terbaik


def _centang_dan_verifikasi_opsi(opsi_el: Any) -> bool:
    """
    Memilih radio button / checkbox pada elemen opsi dan WAJIB memverifikasi is_checked() == True.
    Dilengkapi fallback klik label dan dispatch event JS jika klik pertama belum menempel.
    """
    radio = opsi_el.locator("input[type='radio'], input[type='checkbox']").first
    if radio.count() == 0:
        return False

    try:
        radio.check(force=True, timeout=2000)
    except Exception:
        try:
            radio.click(force=True, timeout=2000)
        except Exception:
            pass

    try:
        if not radio.is_checked():
            label_el = opsi_el.locator("label").first
            if label_el.count() > 0:
                label_el.click(force=True, timeout=1500)
    except Exception:
        pass

    try:
        if not radio.is_checked():
            radio.evaluate(
                """el => {
                    el.checked = true;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                    el.click();
                }"""
            )
    except Exception:
        pass

    tercentang = False
    try:
        tercentang = bool(radio.is_checked())
    except Exception:
        pass

    try:
        opsi_el.evaluate("el => el.style.backgroundColor = '#dcfce7'")
    except Exception:
        pass
    return tercentang


def _isi_dan_verifikasi_teks(target_el: Any, jawaban_ai: str, is_contenteditable: bool = False) -> bool:
    """Mengisi input teks / textarea / contenteditable dan memverifikasi nilainya tidak kosong."""
    teks_isi = (jawaban_ai or "").strip() or "-"
    if is_contenteditable:
        try:
            target_el.evaluate(
                """(el, txt) => {
                    el.innerText = txt;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""",
                teks_isi,
            )
            return bool(target_el.inner_text().strip())
        except Exception:
            return False

    try:
        target_el.fill(teks_isi, timeout=2000)
    except Exception:
        pass

    terisi = False
    try:
        terisi = bool(target_el.input_value().strip())
    except Exception:
        pass

    if not terisi:
        try:
            target_el.evaluate(
                """(el, txt) => {
                    el.value = txt;
                    el.dispatchEvent(new Event('input', {bubbles: true}));
                    el.dispatchEvent(new Event('change', {bubbles: true}));
                }""",
                teks_isi,
            )
            terisi = bool(target_el.input_value().strip())
        except Exception:
            pass

    try:
        target_el.evaluate("el => el.style.backgroundColor = '#dcfce7'")
    except Exception:
        pass
    return terisi


def cek_apakah_soal_sudah_terisi(soal_el: Any) -> bool:
    """Memverifikasi apakah elemen soal `.que` sudah memiliki jawaban yang terpilih/terisi di DOM."""
    try:
        radios = soal_el.locator("input[type='radio'], input[type='checkbox']").all()
        if radios:
            return any(r.is_checked() for r in radios)

        inputs = soal_el.locator(".answer input[type='text'], input[type='text']").all()
        if inputs:
            return any(bool(i.input_value().strip()) for i in inputs)

        textareas = soal_el.locator(".answer textarea, textarea").all()
        if textareas:
            return any(bool(t.input_value().strip()) for t in textareas)

        editors = soal_el.locator("[contenteditable='true']").all()
        if editors:
            return any(bool(e.inner_text().strip()) for e in editors)
    except Exception:
        pass
    return False


def _identifikasi_metadata_soal_dom(soal_el: Any, no_urut: int) -> dict[str, Any] | None:
    """Mengekstrak tipe soal, teks pertanyaan bersih, dan daftar elemen/teks opsi dari satu blok `.que`."""
    qtext_el = soal_el.locator(".qtext")
    if qtext_el.count() == 0:
        return None

    teks_pertanyaan = qtext_el.inner_text().strip()
    class_str = (soal_el.get_attribute("class") or "").lower()

    if "truefalse" in class_str:
        opsi_els = soal_el.locator(".answer .r0, .answer .r1, .answer > div").all()
        daftar_opsi = [o.inner_text().strip().replace("\n", " ") for o in opsi_els]
        return {"no": no_urut, "tipe": "benar_salah", "pertanyaan": teks_pertanyaan, "opsi": daftar_opsi, "opsi_els": opsi_els}

    if "multichoice" in class_str or soal_el.locator("input[type='radio'], input[type='checkbox']").count() > 0:
        opsi_els = soal_el.locator(".answer .r0, .answer .r1").all()
        if not opsi_els:
            opsi_els = soal_el.locator(".answer > div").all()
        daftar_opsi = [o.inner_text().strip().replace("\n", " ") for o in opsi_els]
        return {"no": no_urut, "tipe": "pilihan_ganda", "pertanyaan": teks_pertanyaan, "opsi": daftar_opsi, "opsi_els": opsi_els}

    if soal_el.locator(".answer input[type='text'], input[type='text']").count() > 0:
        return {"no": no_urut, "tipe": "isian_singkat", "pertanyaan": teks_pertanyaan, "opsi": [], "opsi_els": []}

    if soal_el.locator(".answer textarea, textarea, [contenteditable='true']").count() > 0:
        return {"no": no_urut, "tipe": "esai", "pertanyaan": teks_pertanyaan, "opsi": [], "opsi_els": []}

    return None


def jawab_blok_soal_tunggal(
    soal_el: Any,
    halaman_ke: int,
    idx: int,
    konteks_materi: str = "",
    jawaban_prapilih: str | None = None,
) -> tuple[str, str]:
    """
    Menjawab satu elemen soal `.que` Moodle (Benar/Salah, PG, Isian Singkat, Esai)
    dan WAJIB memverifikasi jawaban benar-benar terpilih/terisi di DOM sebelum lanjut.
    """
    info = _identifikasi_metadata_soal_dom(soal_el, idx)
    if not info:
        return "Tidak ditemukan", f"*[Hal {halaman_ke} - No {idx}]* Format soal tidak dikenali\n"

    teks_pertanyaan = info["pertanyaan"]
    tipe = info["tipe"]
    daftar_opsi: list[str] = info["opsi"]
    opsi_els: list[Any] = info["opsi_els"]

    # 1. Soal Benar / Salah atau Pilihan Ganda
    if tipe in ("benar_salah", "pilihan_ganda"):
        if jawaban_prapilih:
            jawaban_ai = jawaban_prapilih
        else:
            prompt_soal = f"{teks_pertanyaan}\nPilihan:\n" + "\n".join(daftar_opsi)
            jawaban_ai = jawab_pertanyaan_natural(prompt_soal, tipe=tipe, konteks_materi=konteks_materi)

        idx_pilihan = _cocokkan_opsi_terbaik(jawaban_ai, daftar_opsi, tipe=tipe)
        terpilih = "Tidak ditemukan"
        if 0 <= idx_pilihan < len(opsi_els):
            opsi_target = opsi_els[idx_pilihan]
            berhasil_centang = _centang_dan_verifikasi_opsi(opsi_target)
            if not berhasil_centang and len(opsi_els) > 0:
                # Coba sekali lagi pada opsi target atau opsi pertama sebagai fallback
                _centang_dan_verifikasi_opsi(opsi_target)
            terpilih = daftar_opsi[idx_pilihan]

        label_tipe = "Benar/Salah" if tipe == "benar_salah" else "PG"
        return terpilih, f"*[Hal {halaman_ke} - No {idx} ({label_tipe})]* {teks_pertanyaan[:65]}...\n👉 *Dipilih:* {terpilih}\n"

    # 2. Soal Isian Singkat
    if tipe == "isian_singkat":
        jawaban_ai = jawaban_prapilih or jawab_pertanyaan_natural(teks_pertanyaan, tipe="isian_singkat", konteks_materi=konteks_materi)
        input_box = soal_el.locator(".answer input[type='text'], input[type='text']").first
        _isi_dan_verifikasi_teks(input_box, jawaban_ai, is_contenteditable=False)
        return jawaban_ai, f"*[Hal {halaman_ke} - No {idx} (Isian Singkat)]* {teks_pertanyaan[:65]}...\n👉 *Diisi:* {jawaban_ai}\n"

    # 3. Soal Esai
    if tipe == "esai":
        jawaban_ai = jawaban_prapilih or jawab_pertanyaan_natural(teks_pertanyaan, tipe="esai", konteks_materi=konteks_materi)
        ta = soal_el.locator(".answer textarea, textarea")
        if ta.count() > 0:
            _isi_dan_verifikasi_teks(ta.first, jawaban_ai, is_contenteditable=False)
        else:
            editor = soal_el.locator("[contenteditable='true']").first
            _isi_dan_verifikasi_teks(editor, jawaban_ai, is_contenteditable=True)
        terpilih = jawaban_ai[:60] + "..."
        return terpilih, f"*[Hal {halaman_ke} - No {idx} (Esai)]* {teks_pertanyaan[:65]}...\n👉 *Diisi:* {jawaban_ai[:75]}...\n"

    return "Tidak ditemukan", f"*[Hal {halaman_ke} - No {idx}]* Format soal tidak dikenali\n"


def proses_semua_soal_di_halaman(
    page: Any,
    halaman_ke: int,
    konteks_materi: str = "",
    monitor: LivePreviewMonitor | None = None,
    control: WorkerControl | None = None,
    hanya_yang_kosong: bool = False,
) -> tuple[str, list[str]]:
    """
    Memproses seluruh soal `.que` pada halaman saat ini secara cepat:
    - Jika terdapat > 1 soal yang perlu dijawab di halaman yang sama, otomatis menggunakan
      Batching API (1 request untuk semua soal di halaman tersebut).
    - Memverifikasi setiap soal wajib terisi (is_checked() / input_value()) sebelum selesai.
    Mengembalikan (status_eksekusi, log_baris_halaman) dengan status: 'ok', 'auto_submit_timer', 'stopped', 'empty'.
    """
    blok_soal = page.locator(".que").all()
    if not blok_soal:
        return "empty", []

    total_soal_hal = len(blok_soal)
    if monitor:
        monitor.log_status(f"📄 Halaman {halaman_ke}: memproses {total_soal_hal} soal...")

    # Kumpulkan soal yang perlu dijawab untuk Batching API bila > 1 soal
    daftar_meta_soal: list[tuple[int, Any, dict[str, Any]]] = []
    for idx, soal_el in enumerate(blok_soal, start=1):
        if hanya_yang_kosong and cek_apakah_soal_sudah_terisi(soal_el):
            continue
        meta_s = _identifikasi_metadata_soal_dom(soal_el, idx)
        if meta_s:
            daftar_meta_soal.append((idx, soal_el, meta_s))

    peta_jawaban_batch: dict[int, str] = {}
    if len(daftar_meta_soal) > 1:
        if monitor:
            monitor.log_status(f"⚡ Batching AI: menjawab {len(daftar_meta_soal)} soal sekaligus dalam 1 request...")
        payload_batch = [
            {"no": m["no"], "tipe": m["tipe"], "pertanyaan": m["pertanyaan"], "opsi": m["opsi"]}
            for _, _, m in daftar_meta_soal
        ]
        peta_jawaban_batch = jawab_batch_soal_kuis(payload_batch, konteks_materi=konteks_materi)

    log_halaman: list[str] = []
    for idx, soal_el, meta_s in daftar_meta_soal:
        if control and not control.tunggu_jika_dijeda(monitor):
            return "stopped", log_halaman

        sisa_waktu = cek_sisa_waktu_kuis(page)
        if sisa_waktu is not None and sisa_waktu < 60:
            return "auto_submit_timer", log_halaman

        teks_pertanyaan = meta_s["pertanyaan"]
        try:
            soal_el.scroll_into_view_if_needed(timeout=2000)
            soal_el.evaluate("el => el.style.outline = '3px solid #f59e0b'")
        except Exception:
            pass

        jawaban_pra = peta_jawaban_batch.get(idx)
        terpilih, baris_log = jawab_blok_soal_tunggal(
            soal_el,
            halaman_ke,
            idx,
            konteks_materi=konteks_materi,
            jawaban_prapilih=jawaban_pra,
        )

        # Verifikasi keras: jika masih belum terisi di DOM, paksa isi ulang sekali lagi
        if not cek_apakah_soal_sudah_terisi(soal_el):
            terpilih, baris_log = jawab_blok_soal_tunggal(
                soal_el,
                halaman_ke,
                idx,
                konteks_materi=konteks_materi,
                jawaban_prapilih=jawaban_pra or "Benar",
            )

        log_halaman.append(baris_log)

        if monitor:
            monitor.log_status(f"✅ Hal {halaman_ke} No {idx}/{total_soal_hal}: `{terpilih[:45]}`")
            monitor.update_screen_from_page(
                page,
                f"🎬 *Live Layar: Hal {halaman_ke} — Soal {idx}/{total_soal_hal}*\n"
                f"❓ _{teks_pertanyaan[:70]}..._\n"
                f"👉 *Jawaban:* `{terpilih[:80]}`",
                min_interval_sec=0.4,
            )

        try:
            soal_el.evaluate("el => el.style.outline = 'none'")
        except Exception:
            pass

        if not jeda_acak(0.25, 0.6, control=control):
            return "stopped", log_halaman

    return "ok", log_halaman


def menuju_halaman_ringkasan_kuis(page: Any, context: Any = None) -> bool:
    """Menavigasi dari halaman pengerjaan soal ke halaman ringkasan (`mod/quiz/summary.php`)."""
    if "summary.php" in (page.url or "").lower() or page.locator("table.quizsummaryofattempt").count() > 0:
        return True

    finish_btn = page.locator(
        "input[name='next'][value*='Selesai' i], "
        "input[name='next'][value*='Finish' i], "
        "input[value*='Selesaikan' i], "
        "input[value*='Finish attempt' i], "
        "button:has-text('Selesaikan kuis'), "
        "button:has-text('Finish attempt'), "
        "a.endtestlink, "
        "input#mod_quiz-next-nav, "
        "input[name='next']"
    )
    if finish_btn.count() > 0:
        aksi_dengan_retry(lambda: finish_btn.first.click(), deskripsi="menuju halaman ringkasan kuis")
        tunggu_halaman_siap_cepat(
            page,
            selector_utama=(
                "table.quizsummaryofattempt, "
                "button:has-text('Kirim semua dan selesai'), "
                "button:has-text('Kumpulkan semua dan selesai'), "
                "button:has-text('Submit all and finish')"
            ),
            timeout_ms=12000,
        )
        if context is not None:
            pastikan_login_vclass(page, context, url_tujuan=page.url)
        time.sleep(0.4)

    return "summary.php" in (page.url or "").lower() or page.locator("table.quizsummaryofattempt").count() > 0


def cari_soal_belum_dijawab_di_summary(page: Any) -> list[dict[str, str]]:
    """
    Memindai tabel `table.quizsummaryofattempt` di `mod/quiz/summary.php`.
    Mengembalikan daftar soal yang masih berstatus 'Belum dijawab' / 'Not yet answered'
    beserta URL link untuk melompat langsung ke nomor soal tersebut.
    """
    daftar_kosong: list[dict[str, str]] = []
    kata_kosong = (
        "belum dijawab",
        "not yet answered",
        "belum lengkap",
        "incomplete answer",
        "jawaban belum disimpan",
    )
    try:
        baris_tr = page.locator("table.quizsummaryofattempt tbody tr, table.quizsummaryofattempt tr").all()
        for tr in baris_tr:
            teks_baris = (tr.inner_text() or "").strip()
            teks_low = teks_baris.lower()
            if any(k in teks_low for k in kata_kosong):
                link_el = tr.locator("a[href*='attempt.php']").first
                href = (link_el.get_attribute("href") or "") if link_el.count() > 0 else ""
                nomor_teks = link_el.inner_text().strip() if link_el.count() > 0 else teks_baris.split()[0]
                daftar_kosong.append({"nomor": nomor_teks, "url": href, "status": teks_baris.replace("\n", " — ")})
    except Exception as e:
        print(f"⚠️ Gagal membaca tabel summary kuis: {e}")
    return daftar_kosong


def periksa_dan_lengkapi_summary_kuis(
    page: Any,
    context: Any = None,
    konteks_materi: str = "",
    monitor: LivePreviewMonitor | None = None,
    control: WorkerControl | None = None,
) -> tuple[bool, list[str], list[str]]:
    """
    Aturan 3: Sebelum menekan tombol finalisasi ('Kirim semua dan selesai' / 'Kumpulkan semua dan selesai'),
    wajib memindai `table.quizsummaryofattempt` di halaman ringkasan (`mod/quiz/summary.php`).
    Jika ditemukan nomor soal berstatus 'Belum dijawab', bot otomatis melompat ke soal tersebut
    dan mengisinya terlebih dahulu hingga semua berstatus 'Jawaban tersimpan' / 'Jawaban disimpan'.
    Mengembalikan (semua_terisi_lengkap, daftar_nomor_masih_kosong, log_tambahan).
    """
    log_tambahan: list[str] = []

    for putaran in range(1, 3):
        if control and control.cek_berhenti():
            return False, ["Dihentikan oleh /stop"], log_tambahan

        menuju_halaman_ringkasan_kuis(page, context=context)
        soal_kosong = cari_soal_belum_dijawab_di_summary(page)
        if not soal_kosong:
            if monitor:
                monitor.log_status("✅ Verifikasi Ringkasan: Seluruh soal sudah berstatus 'Jawaban tersimpan'.")
            return True, [], log_tambahan

        nomor_list = [s["nomor"] for s in soal_kosong]
        if monitor:
            monitor.log_status(
                f"⚠️ Ditemukan {len(soal_kosong)} soal 'Belum dijawab' (No: {', '.join(nomor_list)}). Melompat balik untuk mengisi (putaran {putaran}/2)..."
            )

        # Lompat ke setiap soal yang masih kosong dan isi jawabannya
        url_summary = page.url
        for item_k in soal_kosong:
            if control and not control.tunggu_jika_dijeda(monitor):
                return False, nomor_list, log_tambahan

            sisa_waktu = cek_sisa_waktu_kuis(page)
            if sisa_waktu is not None and sisa_waktu < 60:
                return True, [], log_tambahan

            target_href = item_k["url"]
            if target_href:
                navigasi_dengan_retry(page, target_href, control=control)
            else:
                btn_kembali = page.locator(
                    "button:has-text('Mengerjakan kembali'), "
                    "button:has-text('Kembali ke pengerjaan'), "
                    "button:has-text('Return to attempt'), "
                    "input[value*='Mengerjakan kembali' i], "
                    "input[value*='Kembali ke pengerjaan' i], "
                    "input[value*='Return to attempt' i]"
                )
                if btn_kembali.count() > 0:
                    btn_kembali.first.click()
                    tunggu_halaman_siap_cepat(page)

            if context is not None:
                pastikan_login_vclass(page, context, url_tujuan=page.url)

            _, log_hal = proses_semua_soal_di_halaman(
                page,
                halaman_ke=putaran,
                konteks_materi=konteks_materi,
                monitor=monitor,
                control=control,
                hanya_yang_kosong=True,
            )
            log_tambahan.extend(log_hal)

            # Klik tombol Next/Finish pada halaman soal agar Moodle menyimpan form jawaban ke server!
            tombol_simpan_hal = page.locator(
                "input[name='next'], button:has-text('Halaman selanjutnya'), "
                "button:has-text('Next page'), button:has-text('Selesaikan kuis'), button:has-text('Finish attempt')"
            )
            if tombol_simpan_hal.count() > 0:
                try:
                    tombol_simpan_hal.first.click()
                    tunggu_halaman_siap_cepat(page, timeout_ms=10000)
                except Exception:
                    pass

        # Kembali ke halaman summary untuk verifikasi ulang
        if "summary.php" not in (page.url or "").lower() and page.locator("table.quizsummaryofattempt").count() == 0:
            if "summary.php" in url_summary:
                navigasi_dengan_retry(page, url_summary, control=control)
            else:
                menuju_halaman_ringkasan_kuis(page, context=context)

    soal_masih_kosong = cari_soal_belum_dijawab_di_summary(page)
    if soal_masih_kosong:
        return False, [s["nomor"] for s in soal_masih_kosong], log_tambahan
    return True, [], log_tambahan


def submit_kuis_ke_vclass(
    page: Any,
    context: Any = None,
    konteks_materi: str = "",
    monitor: LivePreviewMonitor | None = None,
    control: WorkerControl | None = None,
    lewati_cek_summary: bool = False,
) -> bool:
    """
    Memastikan halaman ringkasan (`mod/quiz/summary.php`) bebas dari soal 'Belum dijawab',
    lalu menekan tombol 'Kirim semua dan selesai' / 'Kumpulkan semua dan selesai' -> Konfirmasi modal Moodle.
    Mengembalikan False jika submit dibatalkan atau tombol submit tidak ditemukan.
    """
    if not lewati_cek_summary:
        lengkap, nomor_kosong, _ = periksa_dan_lengkapi_summary_kuis(
            page,
            context=context,
            konteks_materi=konteks_materi,
            monitor=monitor,
            control=control,
        )
        if not lengkap:
            ss_kosong = "output/gagal_masih_kosong.png"
            try:
                page.screenshot(path=ss_kosong, full_page=True)
            except Exception:
                ss_kosong = None
            pesan_batal = (
                f"⚠️ *SUBMIT DIBATALKAN OTOMATIS:*\n"
                f"Masih terdapat soal berstatus *'Belum dijawab'* pada halaman ringkasan "
                f"(Nomor: `{', '.join(nomor_kosong)}`).\n"
                "Bot tidak menekan tombol kumpulkan agar nilai Anda tidak dirugikan. Silakan periksa di browser."
            )
            print(pesan_batal)
            kirim_notif_telegram(pesan_batal, ss_kosong)
            return False
    else:
        menuju_halaman_ringkasan_kuis(page, context=context)

    selector_submit_utama = (
        "button:has-text('Kirim semua dan selesai'), "
        "button:has-text('Kumpulkan semua dan selesai'), "
        "button:has-text('Submit all and finish'), "
        "input[value*='Kirim semua dan selesai' i], "
        "input[value*='Kumpulkan semua' i], "
        "input[value*='Submit all and finish' i], "
        "form[action*='processattempt.php'] button[type='submit'], "
        "form[action*='processattempt.php'] input[type='submit'], "
        "#frm-finishattempt button[type='submit'], "
        "#frm-finishattempt input[type='submit']"
    )
    submit_all = page.locator(selector_submit_utama)
    if submit_all.count() == 0:
        print("⚠️ Tombol 'Kirim semua dan selesai' tidak ditemukan di halaman ini.")
        if monitor:
            monitor.log_status("⚠️ Tombol 'Kirim semua dan selesai' tidak ditemukan.")
        return False

    if monitor:
        monitor.log_status("🚀 Menekan tombol 'Kirim semua dan selesai'...")
    print("🚀 Menekan tombol 'Kirim semua dan selesai'...")
    btn_utama = submit_all.first
    try:
        btn_utama.scroll_into_view_if_needed(timeout=3000)
    except Exception:
        pass
    aksi_dengan_retry(lambda: btn_utama.click(), deskripsi="klik Kirim semua dan selesai")

    # Tunggu modal konfirmasi Moodle muncul (Bootstrap .modal.show atau YUI .moodle-dialogue-wrap)
    try:
        page.wait_for_selector(
            ".modal.show, .modal-dialog, .moodle-dialogue-wrap, .confirmation-dialogue",
            timeout=3500,
        )
    except Exception:
        pass
    time.sleep(0.4)

    confirm_modal = page.locator(
        ".modal.show .modal-footer button.btn-primary, "
        ".modal.show button[data-action='save'], "
        ".modal.show button:has-text('Kirim semua dan selesai'), "
        ".modal.show button:has-text('Kumpulkan semua dan selesai'), "
        ".modal.show button:has-text('Submit all and finish'), "
        ".modal-dialog button:has-text('Kirim semua dan selesai'), "
        ".modal-dialog button:has-text('Kumpulkan semua dan selesai'), "
        ".modal-dialog button:has-text('Submit all and finish'), "
        ".modal-dialog .modal-footer button.btn-primary, "
        ".moodle-dialogue-wrap .confirmation-buttons input.btn-primary, "
        ".moodle-dialogue-wrap .confirmation-buttons button.btn-primary, "
        ".moodle-dialogue-wrap button:has-text('Kirim semua dan selesai'), "
        ".moodle-dialogue-wrap input[value*='Kirim semua' i], "
        ".moodle-dialogue-wrap input[value*='Kumpulkan semua' i], "
        ".moodle-dialogue-wrap input[value*='Submit all' i], "
        ".moodle-dialogue-wrap button.btn-primary, "
        ".moodle-dialogue-wrap input.btn-primary"
    )
    if confirm_modal.count() > 0:
        if monitor:
            monitor.log_status("✅ Mengonfirmasi popup 'Kirim semua dan selesai'...")
        print("✅ Mengonfirmasi dialog modal 'Kirim semua dan selesai'...")
        for idx_m in range(confirm_modal.count()):
            kandidat = confirm_modal.nth(idx_m)
            try:
                if kandidat.is_visible():
                    kandidat.click(timeout=4000)
                    break
            except Exception:
                continue
        tunggu_halaman_siap_cepat(
            page,
            selector_utama="table.quizreviewsummary, .quizreviewsummary, body",
            timeout_ms=15000,
        )
        time.sleep(0.5)

    # Fallback: jika masih tertahan di summary.php, submit form processattempt.php secara langsung
    if "summary.php" in (page.url or "").lower():
        try:
            masih_ada_form = page.locator("form[action*='processattempt.php']").count() > 0
            if masih_ada_form:
                print("⚡ Fallback: mengirim form processattempt.php langsung...")
                page.evaluate(
                    """() => {
                        const f = document.querySelector("form[action*='processattempt.php']");
                        if (f) f.submit();
                    }"""
                )
                tunggu_halaman_siap_cepat(
                    page,
                    selector_utama="table.quizreviewsummary, .quizreviewsummary, body",
                    timeout_ms=15000,
                )
                time.sleep(0.5)
        except Exception as e:
            print(f"⚠️ Fallback form submit gagal: {e}")

    berhasil_keluar_summary = "summary.php" not in (page.url or "").lower()
    if monitor and berhasil_keluar_summary:
        monitor.log_status("🎉 Kuis berhasil dikirim ('Kirim semua dan selesai')!")
    return berhasil_keluar_summary


def lakukan_auto_submit_darurat(
    page: Any,
    alasan: str = "Waktu kuis tersisa kurang dari 60 detik",
    context: Any = None,
    url_aktivitas: str = "",
    judul_aktivitas: str = "",
    kursus: str = "",
) -> bool:
    """Melakukan submit kuis darurat ketika sisa waktu hampir habis dan mencatat ke history.json."""
    print(f"\n🚨 AUTO-SUBMIT DARURAT: {alasan}!")
    kirim_notif_telegram(
        f"🚨 *PERINGATAN SISA WAKTU KUIS:*\n_{alasan}_\n"
        "Menghentikan pengerjaan dan melakukan submit darurat sekarang agar jawaban tersimpan..."
    )
    try:
        submit_kuis_ke_vclass(page, context=context, lewati_cek_summary=True)
        if url_aktivitas:
            catat_aktivitas_selesai(
                url_aktivitas,
                judul_aktivitas or page.title(),
                "quiz",
                status="auto_submitted",
                alasan=alasan,
                course=kursus,
            )
        print("🚀 Auto-submit darurat kuis berhasil dieksekusi!")
        kirim_notif_telegram("✅ *Auto-Submit Darurat Berhasil!* Seluruh jawaban kuis telah terkirim ke V-Class.")
        return True
    except Exception as e:
        print(f"❌ Gagal melakukan submit darurat: {e}")
        kirim_notif_telegram(f"❌ Gagal auto-submit darurat: `{str(e)}`")
        return False


def kerjakan_kuis(
    page: Any,
    context: Any = None,
    konteks_materi: str = "",
    url_aktivitas: str = "",
    judul_aktivitas: str = "",
    kursus: str = "",
):
    """Membaca soal kuis Moodle secara cepat (batching + strict verification), memeriksa summary.php, dan submit."""
    print("\n🔍 Memindai soal kuis di halaman...")
    log_preview = ["📝 *PREVIEW JAWABAN KUIS (BELUM DI-SUBMIT):*\n"]
    halaman_ke = 1
    visited_signatures: set[str] = set()

    monitor = LivePreviewMonitor(judul="Live Preview Kuis (Worker)")
    monitor.start("🎬 *Live Preview Kuis Dimulai:* Memindai soal di halaman...")

    try:
        while True:
            tunggu_halaman_siap_cepat(page)
            if context is not None:
                pastikan_login_vclass(page, context, url_tujuan=page.url)

            if "summary.php" in (page.url or "").lower() or page.locator("table.quizsummaryofattempt").count() > 0:
                break

            sisa_waktu = cek_sisa_waktu_kuis(page)
            if sisa_waktu is not None and sisa_waktu < 60:
                monitor.log_status(f"🚨 Sisa waktu {sisa_waktu}d! Auto-submit darurat...")
                lakukan_auto_submit_darurat(
                    page,
                    f"Sisa waktu kuis tinggal {sisa_waktu} detik",
                    context=context,
                    url_aktivitas=url_aktivitas,
                    judul_aktivitas=judul_aktivitas,
                    kursus=kursus,
                )
                return

            butuh_manual, alasan_manual = cek_kuis_butuh_intervensi_manual(page)
            if butuh_manual:
                monitor.log_status(f"⚠️ {alasan_manual}")
                kirim_notif_telegram(f"⚠️ *Butuh Tindakan Manual pada Kuis:*\n_{judul_aktivitas or page.title()}_\n• {alasan_manual}")
                return

            status_hal, log_hal = proses_semua_soal_di_halaman(
                page,
                halaman_ke=halaman_ke,
                konteks_materi=konteks_materi,
                monitor=monitor,
            )
            log_preview.extend(log_hal)

            if status_hal == "auto_submit_timer":
                sisa_w = cek_sisa_waktu_kuis(page) or 30
                lakukan_auto_submit_darurat(
                    page,
                    f"Sisa waktu kuis tinggal {sisa_w} detik",
                    context=context,
                    url_aktivitas=url_aktivitas,
                    judul_aktivitas=judul_aktivitas,
                    kursus=kursus,
                )
                return
            if status_hal == "empty":
                print("ℹ️ Tidak ditemukan elemen soal di halaman ini.")
                monitor.log_status("ℹ️ Tidak ditemukan elemen soal di halaman ini.")
                break

            if klik_halaman_kuis_berikutnya(page, halaman_ke, visited_signatures, context=context):
                halaman_ke += 1
                continue
            break

        # Masuk ke halaman ringkasan (summary.php) & pastikan tidak ada soal 'Belum dijawab'
        monitor.log_status("🔎 Memeriksa halaman ringkasan (summary.php) untuk memastikan semua soal terjawab...")
        lengkap, nomor_kosong, log_tambahan = periksa_dan_lengkapi_summary_kuis(
            page,
            context=context,
            konteks_materi=konteks_materi,
            monitor=monitor,
        )
        log_preview.extend(log_tambahan)
        if not lengkap:
            ss_kosong = "output/gagal_masih_kosong.png"
            page.screenshot(path=ss_kosong, full_page=True)
            kirim_notif_telegram(
                f"⚠️ *Submit Dibatalkan:* Masih ada soal 'Belum dijawab' di halaman ringkasan (Nomor: `{', '.join(nomor_kosong)}`).",
                ss_kosong,
            )
            return

        monitor.log_status("✅ Seluruh soal berstatus 'Jawaban disimpan' (menunggu konfirmasi SUBMIT).")
    finally:
        monitor.stop()

    screenshot_kuis = "output/preview_kuis.png"
    page.screenshot(path=screenshot_kuis, full_page=True)

    pesan_preview = "\n".join(log_preview) + "\n✅ *Verifikasi Summary:* Seluruh nomor berstatus *Jawaban disimpan*, BELUM di-submit."
    print(pesan_preview)

    if is_confirm_before_submit_enabled():
        kirim_notif_dengan_tombol(
            pesan_preview[:3900],
            [[{"text": "✅ Submit", "callback_data": "ACTION_SUBMIT"}, {"text": "❌ Batal", "callback_data": "ACTION_BATAL"}]],
            file_path=screenshot_kuis,
        )
        konfirmasi = input("\n✅ Cek Telegram / browser kamu. Ketik 'SUBMIT' untuk menyelesaikan kuis, atau 'BATAL' untuk berhenti: ")
        setuju = konfirmasi.strip().upper() == "SUBMIT"
    else:
        kirim_notif_telegram(pesan_preview[:4000], screenshot_kuis)
        setuju = True

    if setuju:
        if submit_kuis_ke_vclass(page, context=context, konteks_materi=konteks_materi, lewati_cek_summary=True):
            if url_aktivitas:
                catat_aktivitas_selesai(
                    url_aktivitas,
                    judul_aktivitas or page.title(),
                    "quiz",
                    status="submitted",
                    alasan="Disubmit lewat worker CLI",
                    course=kursus,
                )
            print("🚀 Kuis berhasil di-submit!")
            kirim_notif_telegram("✅ Kuis telah berhasil di-submit ke V-Class.")
    else:
        print("⏸️ Proses dibatalkan. Jawaban tersimpan sebagai draf di V-Class.")


def kerjakan_pilihan_ganda(page: Any, context: Any = None, konteks_materi: str = ""):
    """Alias untuk kerjakan_kuis demi menjaga kompatibilitas backward."""
    kerjakan_kuis(page, context=context, konteks_materi=konteks_materi)


def kerjakan_tugas_upload(
    page: Any,
    context: Any,
    format_pilihan: str,
    konteks_materi: str = "",
    allow_reattempt: bool | None = None,
    url_aktivitas: str = "",
    judul_aktivitas: str = "",
    kursus: str = "",
):
    """Membaca instruksi tugas, membuat file PDF/DOCX/XLSX/PPTX berbasis modul materi dosen, dan mengunggahnya jika disetujui."""
    print(f"\n📄 Membaca instruksi tugas untuk dibuat menjadi {format_pilihan.upper()}...")
    instruksi_el = page.locator("#intro, .activity-description")
    instruksi = instruksi_el.inner_text().strip() if instruksi_el.count() > 0 else page.title()

    if not konteks_materi and context:
        konteks_materi = ambil_konteks_materi_pertemuan(page, context)

    try:
        file_hasil, fmt_aktual, _ = generate_dokumen_tugas(
            instruksi_tugas=instruksi,
            format_file=format_pilihan,
            konteks_materi=konteks_materi,
            judul=judul_aktivitas or page.title(),
        )
    except FileNotFoundError as err_tpl:
        print(f"❌ {err_tpl}")
        return

    kirim_notif_telegram(
        f"📎 *PREVIEW DRAF TUGAS ({fmt_aktual.upper()})*\n\n"
        f"Silakan periksa file terlampir sebelum bot mengunggah dan men-submit ke V-Class.",
        file_hasil,
    )
    print(f"\n✅ File preview '{file_hasil}' sudah dikirim ke Telegram kamu!")

    konfirmasi = input("Ketik 'SUBMIT' untuk otomatis upload & kumpulkan file ini ke V-Class (atau 'BATAL'): ")
    if konfirmasi.strip().upper() == "SUBMIT":
        if is_reattempt_mode_enabled(allow_reattempt):
            add_btn = page.locator(
                "button:has-text('Add submission'), button:has-text('Tambahkan pengajuan'), "
                "button:has-text('Edit submission'), button:has-text('Ubah pengajuan')"
            )
        else:
            add_btn = page.locator(
                "button:has-text('Add submission'), button:has-text('Tambahkan pengajuan')"
            )
        if add_btn.count() > 0:
            add_btn.first.click()
            page.wait_for_load_state("networkidle")
            time.sleep(2)

        page.locator(".fp-btn-add").first.click()
        time.sleep(1)
        page.locator("input[type='file'][name='repo_upload_file']").set_input_files(os.path.abspath(file_hasil))
        page.locator("button.fp-upload-btn").click()
        time.sleep(3)

        page.locator("input#id_submitbutton, button#id_submitbutton").click()
        page.wait_for_load_state("networkidle")
        if url_aktivitas:
            catat_aktivitas_selesai(
                url_aktivitas,
                judul_aktivitas or page.title(),
                "assign",
                status="submitted",
                alasan="Tugas upload disubmit lewat worker CLI",
                course=kursus,
            )
        print("🚀 Tugas berhasil diunggah dan dikumpulkan ke V-Class!")
        kirim_notif_telegram(f"✅ Tugas *{os.path.basename(file_hasil)}* berhasil di-submit ke V-Class!")
    else:
        print("⏸️ Upload dibatalkan. File tetap tersimpan di folder output/ jika ingin kamu edit manual.")


def jalankan_worker():
    """Menjalankan worker CLI secara mandiri dengan strict skip & history guard."""
    url_tugas = input("Tempelkan URL halaman Kuis atau Tugas V-Class yang ingin dikerjakan: ").strip()
    reattempt_aktif = is_reattempt_mode_enabled()

    if not reattempt_aktif:
        riwayat = cek_sudah_di_history(url_tugas)
        if riwayat:
            print(f"⏭️ Aktivitas sudah ada di {HISTORY_FILE} ({riwayat.get('status')}: {riwayat.get('title')}). Dilewati otomatis.")
            return

    with sync_playwright() as p:
        browser = launch_chromium_browser(p, slow_mo=50)
        session_path = muat_session_file()
        context = browser.new_context(storage_state=session_path) if session_path else browser.new_context()
        page = context.new_page()

        navigasi_dengan_retry(page, url_tugas)
        if not pastikan_login_vclass(page, context, url_tujuan=url_tugas):
            print("❌ Login gagal / sesi belum aktif.")
            browser.close()
            return

        konten_halaman = page.inner_text("body")
        meta = ekstrak_metadata_aktivitas(page, url_tugas)

        diizinkan, alasan_filter = cek_filter_kursus(meta["course"])
        if not diizinkan:
            print(f"⏭️ Aktivitas dilewati oleh filter kursus ({meta['course']}): {alasan_filter}")
            browser.close()
            return

        if "mod/quiz" in url_tugas:
            status_kuis = cek_status_kuis_vclass(page, konten_halaman)
            if status_kuis["status"] == "completed":
                catat_aktivitas_selesai(url_tugas, meta["title"], "quiz", status="completed", alasan=status_kuis["alasan"], course=meta["course"])
                print(f"⏭️ Kuis dilewati otomatis (Blokir Re-Attempt): {status_kuis['alasan']}.")
                input("\nTekan ENTER untuk menutup browser...")
                browser.close()
                return

            konteks_materi = ambil_konteks_materi_pertemuan(page, context)
            if status_kuis["status"] == "in_progress":
                tombol_mulai = page.locator(
                    "button:has-text('Continue your attempt'), button:has-text('Continue the last attempt'), "
                    "button:has-text('Lanjutkan upaya'), button:has-text('Lanjutkan pengerjaan')"
                )
            else:
                tombol_mulai = page.locator(
                    "button:has-text('Attempt quiz'), button:has-text('Kerjakan kuis'), button:has-text('Mencoba kuis')"
                )

            if tombol_mulai.count() > 0:
                tombol_mulai.first.click()
                jeda_acak(0.4, 0.8)
            kerjakan_kuis(
                page,
                context=context,
                konteks_materi=konteks_materi,
                url_aktivitas=url_tugas,
                judul_aktivitas=meta["title"],
                kursus=meta["course"],
            )
        elif "mod/assign" in url_tugas:
            sudah_selesai, alasan = cek_status_tugas_selesai(page, konten_halaman)
            if sudah_selesai and not reattempt_aktif:
                catat_aktivitas_selesai(url_tugas, meta["title"], "assign", status="submitted", alasan=alasan, course=meta["course"])
                print(f"⏭️ Tugas dilewati otomatis: {alasan} (Mode re-attempt tidak aktif).")
                input("\nTekan ENTER untuk menutup browser...")
                browser.close()
                return

            konteks_materi = ambil_konteks_materi_pertemuan(page, context)
            pilihan = input("Tugas ini mau dibuat format apa? Ketik 'pdf', 'docx', 'xlsx', 'pptx', atau 'auto': ").strip().lower()
            kerjakan_tugas_upload(
                page,
                context=context,
                format_pilihan=pilihan,
                konteks_materi=konteks_materi,
                allow_reattempt=reattempt_aktif,
                url_aktivitas=url_tugas,
                judul_aktivitas=meta["title"],
                kursus=meta["course"],
            )
        else:
            print("⚠️ URL tidak dikenali sebagai Kuis (mod/quiz) atau Tugas Upload (mod/assign).")

        input("\nTekan ENTER untuk menutup browser...")
        browser.close()


if __name__ == "__main__":
    jalankan_worker()
