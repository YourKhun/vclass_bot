import json
import os
import queue
import re
import shutil
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

import scanner
import state
from forum import eksekusi_forum_pada_page, proses_forum_url
from generator import (
    buat_pdf_tugas,
    buat_pptx_dari_template,
    generate_dokumen_tugas,
)
from main import (
    SESSION_FILE,
    TELEGRAM_HTTP,
    VCLASS_DASHBOARD,
    bersihkan_chat_telegram,
    ekstrak_aksi_dari_update,
    kirim_media_tertunda_sekarang,
    kirim_notif_dengan_tombol,
    kirim_notif_telegram,
    kirim_video_telegram,
    muat_session_file,
    unduh_dan_pasang_session_telegram,
)
from worker import (
    LivePreviewMonitor,
    WorkerControl,
    ambil_konteks_materi_pertemuan,
    catat_aktivitas_selesai,
    cek_filter_kursus,
    cek_kuis_butuh_intervensi_manual,
    cek_sisa_waktu_kuis,
    cek_status_kuis_vclass,
    cek_status_tugas_selesai,
    cek_sudah_di_history,
    ekstrak_metadata_aktivitas,
    get_brave_path,
    is_confirm_before_submit_enabled,
    is_headless_mode,
    is_reattempt_mode_enabled,
    jeda_acak,
    klik_halaman_kuis_berikutnya,
    lakukan_auto_submit_darurat,
    launch_chromium_browser,
    navigasi_dengan_retry,
    pastikan_login_vclass,
    periksa_dan_lengkapi_summary_kuis,
    proses_semua_soal_di_halaman,
    submit_kuis_ke_vclass,
    susun_materi_dokumen,
    tunggu_halaman_siap_cepat,
)

load_dotenv()

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = str(os.getenv("TELEGRAM_CHAT_ID"))
URL_UPDATES = f"https://api.telegram.org/bot{TOKEN}/getUpdates"
VCLASS_UPCOMING = "https://v-class.gunadarma.ac.id/calendar/view.php?view=upcoming"

# Zona waktu Indonesia Barat (WIB = UTC+7)
WIB = timezone(timedelta(hours=7))

LAST_UPDATE_ID = 0
REATTEMPT_MODE = is_reattempt_mode_enabled()

WORKER_CONTROL = WorkerControl()
USER_REPLY_QUEUE: queue.Queue[str] = queue.Queue()
LISTENER_ACTIVE = False
WORKER_THREAD: threading.Thread | None = None
BOT_STANDBY_ENABLED = True
BOT_STARTED_AT = datetime.now(WIB)
_INSTANCE_SOCKET: socket.socket | None = None
_ACTION_TOKENS = {
    "SUBMIT",
    "BATAL",
    "SKIP",
    "MULAI",
    "ULANG",
    "REGENERATE",
    "STOP",
    "PDF",
    "DOCX",
    "XLSX",
    "PPTX",
    "AUTO",
}


def _kunci_instance_tunggal(port: int = 47831) -> bool:
    """Memastikan hanya ada 1 instance bot_telegram.py yang berjalan di background Windows."""
    global _INSTANCE_SOCKET
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE"), 1)
        sock.bind(("127.0.0.1", port))
        sock.listen(1)
        _INSTANCE_SOCKET = sock
        return True
    except OSError:
        return False


def bersihkan_antrean_chat():
    """Mengambil update_id terbaru dan mengosongkan antrean balasan internal."""
    global LAST_UPDATE_ID
    while not USER_REPLY_QUEUE.empty():
        try:
            USER_REPLY_QUEUE.get_nowait()
        except queue.Empty:
            break
    if LISTENER_ACTIVE:
        return
    try:
        res = TELEGRAM_HTTP.get(URL_UPDATES, timeout=10).json()
        if res.get("result"):
            LAST_UPDATE_ID = res["result"][-1]["update_id"]
    except Exception:
        pass


def _normalisasi_balasan(nilai: str, preserve_raw: bool = False) -> str:
    teks = (nilai or "").strip()
    if not preserve_raw:
        return teks.upper()
    atas = teks.upper()
    return atas if atas in _ACTION_TOKENS else teks


def tunggu_balasan(
    timeout_detik: int = 3600,
    control: WorkerControl | None = None,
    bersihkan_dulu: bool = False,
    preserve_raw: bool = False,
) -> str:
    """
    Menunggu balasan teks atau klik inline button Telegram (SUBMIT, BATAL, SKIP, MULAI, ULANG, dsb.).
    Jika preserve_raw=True, teks bebas (catatan revisi) dikembalikan apa adanya tanpa diubah ke huruf kapital.
    """
    global LAST_UPDATE_ID
    if bersihkan_dulu:
        bersihkan_antrean_chat()
    waktu_mulai = time.time()
    ctrl = control or WORKER_CONTROL

    if LISTENER_ACTIVE:
        while time.time() - waktu_mulai < timeout_detik:
            if ctrl.cek_berhenti():
                return "STOP"
            try:
                balasan = USER_REPLY_QUEUE.get(timeout=0.5)
                if balasan:
                    return _normalisasi_balasan(balasan, preserve_raw=preserve_raw)
            except queue.Empty:
                continue
        return "SKIP"

    while time.time() - waktu_mulai < timeout_detik:
        if ctrl.cek_berhenti():
            return "STOP"
        try:
            res = TELEGRAM_HTTP.get(
                URL_UPDATES,
                params={"offset": LAST_UPDATE_ID + 1, "timeout": 15},
                timeout=20,
            ).json()
            for update in res.get("result", []):
                LAST_UPDATE_ID = update["update_id"]
                jenis, nilai = ekstrak_aksi_dari_update(update, CHAT_ID)
                if jenis in ("text", "callback") and nilai:
                    return _normalisasi_balasan(nilai, preserve_raw=preserve_raw)
        except Exception:
            time.sleep(2)
    return "SKIP"


def update_live_status(message_id: int, teks_baru: str):
    """Memperbarui teks pesan live status di Telegram secara non-blocking (async thread)."""
    if not message_id:
        return

    def _kirim():
        try:
            TELEGRAM_HTTP.post(
                f"https://api.telegram.org/bot{TOKEN}/editMessageText",
                data={
                    "chat_id": CHAT_ID,
                    "message_id": message_id,
                    "text": teks_baru,
                    "parse_mode": "Markdown",
                },
                timeout=10,
            )
        except Exception:
            pass

    threading.Thread(target=_kirim, daemon=True).start()


def update_live_screen(message_id: int, image_path: str, caption: str):
    """Memperbarui gambar layar secara langsung (Live Screencast) di Telegram secara non-blocking."""
    if not message_id or not os.path.exists(image_path):
        return
    try:
        with open(image_path, "rb") as f:
            img_bytes = f.read()
    except Exception:
        return

    def _kirim():
        try:
            url_edit_media = f"https://api.telegram.org/bot{TOKEN}/editMessageMedia"
            media_payload = {
                "type": "photo",
                "media": "attach://live_frame",
                "caption": caption,
                "parse_mode": "Markdown",
            }
            TELEGRAM_HTTP.post(
                url_edit_media,
                data={
                    "chat_id": CHAT_ID,
                    "message_id": message_id,
                    "media": json.dumps(media_payload),
                },
                files={"live_frame": ("live.png", img_bytes, "image/png")},
                timeout=15,
            )
        except Exception as e:
            print(f"⚠️ Gagal update live frame: {e}")

    threading.Thread(target=_kirim, daemon=True).start()


def ekstrak_info_kuis(konten_halaman: str) -> dict[str, Any]:
    """Mengekstrak informasi kuota attempt, batas waktu, dan nilai dari halaman kuis."""
    match_attempt = re.search(
        r"(?:Diizinkan mengerjakan kuis|Attempts allowed)\s*:\s*(\d+)",
        konten_halaman,
        re.IGNORECASE,
    )
    max_attempt = f"{match_attempt.group(1)} kali" if match_attempt else "Tidak dibatasi"

    match_waktu = re.search(
        r"(?:Waktu pengerjaan|Time limit)\s*:\s*([^\n]+)",
        konten_halaman,
        re.IGNORECASE,
    )
    batas_waktu = match_waktu.group(1).strip() if match_waktu else "Tidak ada batas waktu"

    match_nilai = re.search(
        r"(?:Nilai akhir Anda untuk kuis ini adalah|Nilai tertinggi Anda|Nilai akhir|Your final grade for this quiz is|Your final grade is)\s*:?\s*([^\n]+)",
        konten_halaman,
        re.IGNORECASE,
    )
    nilai_info = match_nilai.group(1).strip() if match_nilai else "Belum ditampilkan / Cek V-Class"

    jumlah_selesai = len(re.findall(r"(?:Selesai mengerjakan|Finished)", konten_halaman, re.IGNORECASE))

    return {
        "max_attempt": max_attempt,
        "batas_waktu": batas_waktu,
        "nilai": nilai_info,
        "jumlah_selesai": jumlah_selesai,
    }


def cek_status_kuis_selesai_final(page: Any, konten_halaman: str) -> bool:
    """Memeriksa apakah kuis sudah benar-benar selesai menggunakan strict check V-Class."""
    return cek_status_kuis_vclass(page, konten_halaman)["status"] == "completed"


def kerjakan_kuis_live(
    page: Any,
    context: Any = None,
    konteks_materi: str = "",
    monitor: LivePreviewMonitor | None = None,
    url_aktivitas: str = "",
    judul_aktivitas: str = "",
    kursus: str = "",
    deadline: str = "",
    control: WorkerControl | None = None,
) -> str:
    """
    Mengerjakan kuis dengan live preview non-blocking, jeda acak human-like, dukungan kontrol
    /pause-/resume-/stop, rekaman video lengkap, serta approval inline Telegram sebelum submit.
    Mengembalikan status: 'submitted', 'auto_submitted', 'draft_skipped', 'manual_needed', 'stopped', atau 'error'.
    """
    os.makedirs("output/videos", exist_ok=True)
    ctrl = control or WORKER_CONTROL

    owns_monitor = monitor is None
    if monitor is None:
        monitor = LivePreviewMonitor(judul="Live Screencast Pengerjaan Kuis", control=ctrl)
        monitor.start("🎬 *Live Screencast Pengerjaan Kuis Dimulai:* Memantau layar secara real-time...")

    ss_awal = "output/live_stream.png"
    monitor.update_screen_from_page(
        page,
        "🎬 *Live Screencast Pengerjaan Kuis Dimulai:* Layar akan ter-update secara langsung saat bot menjawab soal...",
        save_path=ss_awal,
    )

    log_preview = ["📝 *RINGKASAN JAWABAN KUIS (BELUM DI-SUBMIT):*\n"]
    halaman_ke = 1
    visited_signatures: set[str] = set()

    try:
        while True:
            if not ctrl.tunggu_jika_dijeda(monitor):
                return "stopped"

            tunggu_halaman_siap_cepat(page)
            if context is not None and not pastikan_login_vclass(page, context, url_tujuan=page.url):
                return "error"

            if "summary.php" in (page.url or "").lower() or page.locator("table.quizsummaryofattempt").count() > 0:
                monitor.log_status("📋 Berada di halaman ringkasan kuis (`summary.php`)...")
                break

            sisa_waktu = cek_sisa_waktu_kuis(page)
            if sisa_waktu is not None and sisa_waktu < 60:
                monitor.log_status(f"🚨 Sisa waktu {sisa_waktu}d (< 60d), auto-submit darurat!")
                lakukan_auto_submit_darurat(
                    page,
                    f"Sisa waktu kuis tinggal {sisa_waktu} detik (< 60 detik)",
                    context=context,
                    url_aktivitas=url_aktivitas,
                    judul_aktivitas=judul_aktivitas,
                    kursus=kursus,
                )
                return "auto_submitted"

            butuh_manual, alasan_manual = cek_kuis_butuh_intervensi_manual(page)
            if butuh_manual:
                monitor.log_status(f"⚠️ {alasan_manual}")
                kirim_notif_telegram(
                    f"⚠️ *BUTUH TINDAKAN MANUAL (SOAL KOMPLEKS / UPLOAD FILE):*\n\n"
                    f"• *Mata Kuliah:* {kursus or '-'}\n"
                    f"• *Judul:* _{judul_aktivitas or page.title()}_\n"
                    f"• *Tenggat:* {deadline or 'Cek V-Class'}\n"
                    f"• *Alasan:* {alasan_manual}\n"
                    f"• *Link:* {url_aktivitas or page.url}"
                )
                return "manual_needed"

            status_hal, log_hal = proses_semua_soal_di_halaman(
                page,
                halaman_ke=halaman_ke,
                konteks_materi=konteks_materi,
                monitor=monitor,
                control=ctrl,
            )
            if status_hal == "stopped":
                return "stopped"
            if status_hal == "empty":
                ss = "output/gagal_baca_soal.png"
                page.screenshot(path=ss, full_page=True)
                monitor.log_status("⚠️ Elemen soal tidak ditemukan di halaman.")
                kirim_notif_telegram("⚠️ Elemen soal tidak ditemukan di halaman ini. Cek tangkapan layar:", ss)
                return "error"

            log_preview.extend(log_hal)

            sisa_waktu = cek_sisa_waktu_kuis(page)
            if sisa_waktu is not None and sisa_waktu < 60:
                monitor.log_status(f"🚨 Sisa waktu {sisa_waktu}d (< 60d), auto-submit darurat!")
                lakukan_auto_submit_darurat(
                    page,
                    f"Sisa waktu kuis tinggal {sisa_waktu} detik (< 60 detik)",
                    context=context,
                    url_aktivitas=url_aktivitas,
                    judul_aktivitas=judul_aktivitas,
                    kursus=kursus,
                )
                return "auto_submitted"

            if klik_halaman_kuis_berikutnya(page, halaman_ke, visited_signatures, context=context):
                halaman_ke += 1
                continue
            break

        # Validasi halaman ringkasan (mod/quiz/summary.php): pastikan tidak ada "Belum dijawab"
        monitor.log_status("🔎 Memeriksa tabel ringkasan (`table.quizsummaryofattempt`)...")
        lengkap, nomor_kosong, log_tambahan = periksa_dan_lengkapi_summary_kuis(
            page,
            context=context,
            konteks_materi=konteks_materi,
            monitor=monitor,
            control=ctrl,
        )
        if log_tambahan:
            log_preview.extend(log_tambahan)

        if not lengkap:
            ss_kosong = "output/kuis_belum_lengkap.png"
            try:
                page.screenshot(path=ss_kosong, full_page=True)
            except Exception:
                ss_kosong = None
            daftar_kosong = ", ".join(nomor_kosong) if nomor_kosong else "tidak diketahui"
            monitor.log_status(f"⚠️ Submit dibatalkan: soal belum terjawab ({daftar_kosong})")
            kirim_notif_telegram(
                "⚠️ *SUBMIT OTOMATIS DIBATALKAN (MASIH ADA SOAL BELUM DIJAWAB):*\n\n"
                f"• *Mata Kuliah:* {kursus or '-'}\n"
                f"• *Judul Kuis:* _{judul_aktivitas or page.title()}_\n"
                f"• *Nomor Soal Kosong:* `{daftar_kosong}`\n\n"
                "Bot membatalkan klik *Kumpulkan semua dan selesai* sesuai aturan keamanan karena masih ada soal berstatus *Belum dijawab*.",
                ss_kosong,
            )
            return "error"

        monitor.log_status("🏁 Seluruh soal berstatus Jawaban disimpan! Memfinalisasi preview...")
    except Exception as e:
        err_ss = "output/error_kuis.png"
        try:
            page.screenshot(path=err_ss)
        except Exception:
            err_ss = None
        monitor.log_status(f"❌ Gangguan di Hal {halaman_ke}: `{str(e)[:80]}`")
        kirim_notif_telegram(f"❌ Terjadi gangguan di Halaman {halaman_ke}:\n`{str(e)}`", err_ss)
        return "error"
    finally:
        if owns_monitor:
            monitor.stop()

    if not ctrl.tunggu_jika_dijeda(monitor):
        return "stopped"

    # Ambil video rekaman pengerjaan yang sudah difinalisasi
    video_path_siap = None
    if page.video and context:
        try:
            raw_v = page.video.path()
            current_url = page.url
            page.close()
            time.sleep(0.8)
            if os.path.exists(raw_v) and os.path.getsize(raw_v) > 0:
                video_path_siap = f"output/preview_kuis_{int(time.time())}.webm"
                shutil.copy(raw_v, video_path_siap)

            page = context.new_page()
            navigasi_dengan_retry(page, current_url, control=ctrl)
            pastikan_login_vclass(page, context, url_tujuan=current_url)
            time.sleep(0.5)
        except Exception as err_v:
            print(f"⚠️ Gagal finalisasi video preview: {err_v}")

    if video_path_siap and os.path.exists(video_path_siap):
        print("📹 Mengirimkan video rekaman pengerjaan ke Telegram...")
        kirim_video_telegram(
            "🎬 *PREVIEW VIDEO PENGERJAAN KUIS LENGKAP:*\n"
            "Berikut rekaman video proses saat bot mengisi seluruh jawaban di layar V-Class.",
            video_path_siap,
        )

    screenshot_kuis = "output/preview_kuis.png"
    page.screenshot(path=screenshot_kuis, full_page=True)

    ringkasan_teks = "\n".join(log_preview)

    if is_confirm_before_submit_enabled():
        pesan_preview = (
            f"{ringkasan_teks[:3200]}\n"
            "✅ *Verifikasi Ringkasan:* Seluruh nomor soal berstatus *Jawaban disimpan* (BELUM di-submit).\n\n"
            "Klik tombol *[✅ Submit]* / *[❌ Batal]* di bawah atau balas *SUBMIT* / *SKIP*."
        )
        tombol = [
            [
                {"text": "✅ Submit", "callback_data": "ACTION_SUBMIT"},
                {"text": "❌ Batal", "callback_data": "ACTION_BATAL"},
            ]
        ]
        bersihkan_antrean_chat()
        kirim_notif_dengan_tombol(pesan_preview, tombol, file_path=screenshot_kuis)

        keputusan = tunggu_balasan(control=ctrl, bersihkan_dulu=False)
        if keputusan == "STOP":
            kirim_notif_telegram("🛑 Pekerjaan dihentikan sebelum submit; jawaban tersimpan sebagai draf.")
            return "stopped"
        setuju_submit = keputusan == "SUBMIT"
    else:
        kirim_notif_telegram(
            f"{ringkasan_teks[:3500]}\n⚡ *CONFIRM_BEFORE_SUBMIT=false:* Mengumpulkan kuis otomatis...",
            screenshot_kuis,
        )
        setuju_submit = True

    if setuju_submit:
        berhasil_submit = submit_kuis_ke_vclass(
            page,
            context=context,
            konteks_materi=konteks_materi,
            monitor=monitor,
            control=ctrl,
            lewati_cek_summary=True,
        )
        if not berhasil_submit:
            return "error"
        if url_aktivitas:
            catat_aktivitas_selesai(
                url_aktivitas,
                judul_aktivitas or page.title(),
                "quiz",
                status="submitted",
                alasan="Berhasil dikumpulkan melalui bot",
                course=kursus,
            )
        kirim_notif_telegram("🚀 *Kuis telah berhasil di-submit ke V-Class!*")
        return "submitted"

    kirim_notif_telegram("⏸️ *Submit dibatalkan/dilewati.* Seluruh jawaban tetap aman tersimpan sebagai draf di V-Class.")
    return "draft_skipped"


def eksekusi_upload_live(
    page: Any,
    context: Any = None,
    konteks_materi: str = "",
    allow_reattempt: bool = False,
    monitor: LivePreviewMonitor | None = None,
    url_aktivitas: str = "",
    kursus: str = "",
) -> str:
    """Menyusun dan mengunggah tugas PDF/DOCX/XLSX/PPTX berbasis konteks materi dengan persetujuan pengguna."""
    instruksi_el = page.locator("#intro, .activity-description")
    instruksi = instruksi_el.inner_text().strip() if instruksi_el.count() > 0 else page.title()

    if monitor:
        monitor.log_status(f"📄 Membaca instruksi tugas: _{page.title()[:50]}_")
        monitor.update_screen_from_page(page, f"📄 *Tugas Upload:* _{page.title()}_")

    bersihkan_antrean_chat()
    tombol_format = [
        [
            {"text": "📄 PDF", "callback_data": "ACTION_PDF"},
            {"text": "📝 DOCX", "callback_data": "ACTION_DOCX"},
            {"text": "📊 XLSX", "callback_data": "ACTION_XLSX"},
        ],
        [
            {"text": "📽️ PPTX", "callback_data": "ACTION_PPTX"},
            {"text": "🤖 AUTO", "callback_data": "ACTION_AUTO"},
            {"text": "⏭️ SKIP", "callback_data": "ACTION_SKIP"},
        ],
    ]
    kirim_notif_dengan_tombol(
        f"📄 *Ditemukan Tugas Upload File:*\n_{page.title()}_\n\n"
        "Pilih format dokumen (*PDF / DOCX / XLSX / PPTX / AUTO*) atau klik *SKIP* untuk melewati.",
        tombol_format,
    )
    pilihan = tunggu_balasan(bersihkan_dulu=False)
    if pilihan not in ["PDF", "DOCX", "XLSX", "PPTX", "AUTO"]:
        if monitor:
            monitor.log_status("⏭️ Tugas upload dilewati oleh pengguna.")
        kirim_notif_telegram("⏭️ Tugas dilewati.")
        return "draft_skipped"

    format_file = pilihan.lower()

    if not konteks_materi and context:
        if monitor:
            monitor.log_status("📚 Mengambil konteks materi modul dosen...")
        konteks_materi = ambil_konteks_materi_pertemuan(page, context)

    catatan_revisi = ""
    file_hasil = ""
    keputusan_akhir = "BATAL"

    while True:
        if monitor:
            monitor.log_status(f"✍️ Menyusun draf dokumen {pilihan}...")
        try:
            file_hasil, fmt_aktual, _ = generate_dokumen_tugas(
                instruksi_tugas=instruksi,
                format_file=format_file,
                konteks_materi=konteks_materi,
                judul=page.title(),
                catatan_revisi=catatan_revisi,
            )
        except FileNotFoundError as err_tpl:
            kirim_notif_telegram(f"❌ {err_tpl}")
            return "error"

        label_fmt = fmt_aktual.upper()
        if monitor:
            monitor.log_status(f"📎 Draf {label_fmt} siap, menunggu konfirmasi SUBMIT...")

        tombol = [
            [
                {"text": "✅ Submit", "callback_data": "ACTION_SUBMIT"},
                {"text": "🔄 Buat Ulang", "callback_data": "ACTION_REGENERATE"},
                {"text": "❌ Batal", "callback_data": "ACTION_BATAL"},
            ]
        ]
        bersihkan_antrean_chat()
        kirim_notif_dengan_tombol(
            f"📎 *PREVIEW DRAF ({label_fmt}) SUDAH JADI!*\n\n"
            "Periksa file terlampir. Klik *[✅ Submit]*, *[🔄 Buat Ulang]*, *[❌ Batal]*, "
            "atau balas langsung dengan catatan revisi (misal: _\"tambahkan kesimpulan & contoh tabel\"_).",
            tombol,
            file_path=file_hasil,
        )

        balasan = tunggu_balasan(bersihkan_dulu=False, preserve_raw=True)
        balasan_upper = balasan.upper()
        if balasan_upper == "REGENERATE":
            catatan_revisi = "Buat ulang variasi struktur dan pembahasan yang lebih tajam dan rapi."
            continue
        if balasan_upper not in {"SUBMIT", "BATAL", "SKIP", "STOP"} and balasan.strip():
            catatan_revisi = balasan.strip()
            if monitor:
                monitor.log_status(f"✏️ Merevisi dokumen sesuai catatan: {catatan_revisi[:45]}...")
            continue

        keputusan_akhir = balasan_upper
        break

    if keputusan_akhir == "SUBMIT":
        if monitor:
            monitor.log_status("🚀 Mengunggah file tugas ke V-Class...")
        if allow_reattempt:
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
                page.title(),
                "assign",
                status="submitted",
                alasan=f"Upload {os.path.basename(file_hasil)} disubmit",
                course=kursus,
            )
        if monitor:
            monitor.log_status(f"✅ Tugas *{os.path.basename(file_hasil)}* berhasil di-submit!")
            monitor.update_screen_from_page(page, f"✅ *Berhasil Submit:* `{os.path.basename(file_hasil)}`")
        kirim_notif_telegram(f"🚀 Tugas *{os.path.basename(file_hasil)}* berhasil di-submit ke V-Class!")
        return "submitted"

    if monitor:
        monitor.log_status("⏸️ Upload tugas dibatalkan.")
    kirim_notif_telegram("⏸️ Pengumpulan dibatalkan. File tersimpan di folder `output/`.")
    return "draft_skipped"


def pindai_kalender_lengkap() -> tuple[list[dict[str, str]], str]:
    """
    Memindai kalender V-Class dengan retry & session persistence.
    Mengembalikan (daftar_item_terfilter, path_screenshot), setiap item berupa dict:
    {url, title, course, deadline, type, history_status}.
    """
    os.makedirs("output", exist_ok=True)
    with sync_playwright() as p:
        browser = launch_chromium_browser(p, headless=True, slow_mo=0)
        session_path = muat_session_file()
        context = browser.new_context(storage_state=session_path) if session_path else browser.new_context()
        page = context.new_page()

        navigasi_dengan_retry(page, VCLASS_UPCOMING)
        if not pastikan_login_vclass(page, context, url_tujuan=VCLASS_UPCOMING):
            ss = "output/kalender_tugas.png"
            page.screenshot(path=ss, full_page=True)
            browser.close()
            raise RuntimeError(
                "Sesi login V-Class & cookie SSO Microsoft kedaluwarsa. "
                "Jalankan `python main.py` sekali untuk menyegarkan login akun Microsoft Anda."
            )

        time.sleep(1.5)
        kartu_event = page.locator(".eventlist .event").all()
        daftar_item: list[dict[str, str]] = []
        url_terlihat: set[str] = set()

        for event in kartu_event:
            judul_el = event.locator("h3.name, .name").first
            judul = judul_el.inner_text().strip() if judul_el.count() > 0 else "Aktivitas"
            waktu_el = event.locator(".date, .col-11").first
            waktu = waktu_el.inner_text().strip() if waktu_el.count() > 0 else "Cek kalender"
            kursus_el = event.locator("a[href*='/course/view.php']").first
            kursus = kursus_el.inner_text().strip() if kursus_el.count() > 0 else ""

            link_aktivitas = event.locator("a[href*='/mod/quiz/'], a[href*='/mod/assign/'], a[href*='/mod/forum/']").first
            if link_aktivitas.count() == 0:
                continue

            href = link_aktivitas.get_attribute("href")
            if not href or href in url_terlihat:
                continue

            lolos_filter, alasan_filter = cek_filter_kursus(kursus)
            if not lolos_filter:
                print(f"⏭️ Kalender skip ({kursus}): {alasan_filter}")
                continue

            url_terlihat.add(href)
            riwayat = cek_sudah_di_history(href)
            if "mod/quiz" in href:
                tipe_act = "quiz"
            elif "mod/forum" in href:
                tipe_act = "forum"
            else:
                tipe_act = "assign"
            daftar_item.append(
                {
                    "url": href,
                    "title": judul,
                    "course": kursus,
                    "deadline": waktu,
                    "type": tipe_act,
                    "history_status": str(riwayat.get("status", "")) if riwayat else "",
                }
            )

        ss = "output/kalender_tugas.png"
        page.screenshot(path=ss, full_page=True)
        browser.close()
        return daftar_item, ss


def pindai_kalender() -> tuple[list[str], list[str], str]:
    """Wrapper kompatibel backward: mengembalikan (daftar_url, daftar_info, screenshot_path)."""
    items, ss = pindai_kalender_lengkap()
    daftar_url = [it["url"] for it in items]
    daftar_info: list[str] = []
    for it in items:
        badge_hist = " ✅ `[history.json]`" if it["history_status"] else ""
        kursus_baris = f"\n   ├ Mata Kuliah: {it['course']}" if it["course"] else ""
        daftar_info.append(f"*{it['title']}*{badge_hist}{kursus_baris}\n   └ Tenggat: {it['deadline']}")
    return daftar_url, daftar_info, ss


def _siapkan_daftar_item(daftar_url_atau_item: list[Any]) -> list[dict[str, str]]:
    """Menormalisasi daftar input URL string atau dict metadata menjadi list dict standar."""
    hasil: list[dict[str, str]] = []
    for entri in daftar_url_atau_item:
        if isinstance(entri, dict):
            hasil.append(
                {
                    "url": str(entri.get("url", "")),
                    "title": str(entri.get("title", "")),
                    "course": str(entri.get("course", "")),
                    "deadline": str(entri.get("deadline", "")),
                    "type": str(entri.get("type", "")),
                    "history_status": str(entri.get("history_status", "")),
                }
            )
        else:
            u = str(entri)
            hasil.append(
                {
                    "url": u,
                    "title": "",
                    "course": "",
                    "deadline": "",
                    "type": "quiz" if "mod/quiz" in u else "assign",
                    "history_status": "",
                }
            )
    return hasil


def _kirim_alert_tugas_manual(meta: dict[str, str], jenis_label: str, catatan: str = ""):
    """Mengirim notifikasi peringatan ke Telegram untuk tugas upload/manual lalu melanjutkan siklus."""
    pesan = (
        f"⚠️ *BUTUH TINDAKAN MANUAL ({jenis_label}):*\n\n"
        f"• *Mata Kuliah:* {meta['course']}\n"
        f"• *Judul Tugas:* _{meta['title']}_\n"
        f"• *Tenggat Waktu (Deadline):* `{meta['deadline']}`\n"
        f"• *Link:* {meta['url']}\n"
    )
    if catatan:
        pesan += f"• *Catatan:* {catatan}\n"
    if "mod/assign" in meta["url"]:
        pesan += f"\n💡 Gunakan `/draft {meta['url']}` jika ingin bot membuatkan draf PDF/PPTX nanti."
    kirim_notif_telegram(pesan)


def proses_tugas(daftar_url_atau_item: list[Any], control: WorkerControl | None = None):
    """
    Memproses alur kuis/tugas V-Class dalam satu siklus:
    - Filter kursus (whitelist/blacklist) & Local History Guard (history.json)
    - Strict skip tanpa re-attempt tidak sah
    - Live preview non-blocking & kontrol /pause, /resume, /stop
    - Approval mode inline button untuk kuis & peringatan manual untuk tugas upload
    - Rekap akhir siklus ke Telegram
    """
    ctrl = control or WORKER_CONTROL
    items = _siapkan_daftar_item(daftar_url_atau_item)
    os.makedirs("output/videos", exist_ok=True)

    ctrl.mulai_siklus(len(items))
    monitor = LivePreviewMonitor(judul="Live Monitoring Pemrosesan V-Class", control=ctrl)
    monitor.start(f"🎬 *Live Monitoring Dimulai:* Memeriksa {len(items)} aktivitas V-Class...")

    browser = None
    try:
        with sync_playwright() as p:
            browser = launch_chromium_browser(p, slow_mo=50)
            session_path = muat_session_file()
            context = browser.new_context(
                storage_state=session_path,
                record_video_dir="output/videos",
                record_video_size={"width": 1280, "height": 720},
            ) if session_path else browser.new_context(
                record_video_dir="output/videos",
                record_video_size={"width": 1280, "height": 720},
            )
            page = context.new_page()

            for idx_url, item in enumerate(items, start=1):
                if not ctrl.tunggu_jika_dijeda(monitor):
                    break

                url = item["url"]
                label_awal = item["title"] or url
                ctrl.set_progress(aktivitas=label_awal, kursus=item["course"] or "-", index=idx_url)

                # Guard 1: History lokal sebelum membuka halaman (kecuali REATTEMPT_MODE aktif)
                if not REATTEMPT_MODE:
                    riwayat = cek_sudah_di_history(url)
                    if riwayat:
                        judul_h = riwayat.get("title") or label_awal
                        monitor.log_status(f"⏭️ Skip dari history.json: _{judul_h[:45]}_")
                        ctrl.tambah_skip(f"{judul_h} (history.json: {riwayat.get('status')})")
                        continue

                monitor.log_status(f"🌐 [{idx_url}/{len(items)}] Membuka aktivitas...")
                navigasi_dengan_retry(page, url, control=ctrl)
                if not pastikan_login_vclass(page, context, url_tujuan=url):
                    monitor.log_status("🔐 Sesi V-Class kedaluwarsa. Pemrosesan dihentikan.")
                    ctrl.tambah_gagal("Sesi V-Class kedaluwarsa saat membuka aktivitas")
                    break

                if not jeda_acak(0.3, 0.8, control=ctrl):
                    break

                konten_halaman = page.inner_text("body")
                meta = ekstrak_metadata_aktivitas(
                    page,
                    url,
                    default_course=item["course"],
                    default_deadline=item["deadline"],
                )
                judul_aktivitas = meta["title"]
                ctrl.set_progress(aktivitas=judul_aktivitas, kursus=meta["course"], index=idx_url)

                # Guard 2: Filter kursus WHITELIST/BLACKLIST berdasarkan nama mata kuliah dari halaman
                lolos_filter, alasan_filter = cek_filter_kursus(meta["course"])
                if not lolos_filter:
                    monitor.log_status(f"⏭️ Filter kursus: _{meta['course'][:40]}_ ({alasan_filter})")
                    ctrl.tambah_skip(f"{judul_aktivitas} ({alasan_filter})")
                    continue

                monitor.update_screen_from_page(
                    page,
                    f"🌐 *[{idx_url}/{len(items)}] Memeriksa:* _{judul_aktivitas[:80]}_",
                )

                if "mod/quiz" in url:
                    info = ekstrak_info_kuis(konten_halaman)
                    status_kuis = cek_status_kuis_vclass(page, konten_halaman)

                    tombol_lanjut = page.locator(
                        "button:has-text('Lanjutkan pengerjaan'), button:has-text('Lanjutkan upaya'), "
                        "button:has-text('Continue your attempt'), button:has-text('Continue the last attempt')"
                    )
                    tombol_mulai_baru = page.locator(
                        "button:has-text('Kerjakan kuis'), button:has-text('Attempt quiz'), "
                        "button:has-text('Mencoba kuis')"
                    )

                    # Strict Skip: Jika sudah ada riwayat Selesai mengerjakan / Sudah tidak diizinkan mengerjakan lagi,
                    # WAJIB langsung SKIP dan DILARANG KERAS mengeklik tombol "Mengerjakan kuis kembali".
                    if status_kuis["status"] == "completed":
                        catat_aktivitas_selesai(
                            url,
                            judul_aktivitas,
                            "quiz",
                            status="completed",
                            alasan=status_kuis["alasan"],
                            course=meta["course"],
                        )
                        monitor.log_status(f"⏭️ Skip (Sudah Selesai): {status_kuis['alasan']}")
                        ctrl.tambah_skip(f"{judul_aktivitas} ({status_kuis['alasan']})")
                        kirim_notif_telegram(
                            f"⏭️ *Dilewati (Kuis Sudah Selesai):*\n"
                            f"• *Mata Kuliah:* {meta['course']}\n"
                            f"• *Judul:* _{judul_aktivitas}_\n"
                            f"• *Alasan:* {status_kuis['alasan']}\n"
                            f"• *Status Nilai:* {info['nilai']}\n"
                            "• *Kebijakan:* `Blokir Re-Attempt (Selesai mengerjakan)`"
                        )
                        continue

                    elif status_kuis["status"] == "not_available":
                        monitor.log_status(f"⏳ Kuis belum dibuka: _{judul_aktivitas[:45]}_")
                        ctrl.tambah_skip(f"{judul_aktivitas} (belum dibuka / tidak tersedia saat ini)")
                        kirim_notif_telegram(
                            f"⏳ *Dilewati Sementara (Kuis Belum Dibuka):*\n"
                            f"• *Mata Kuliah:* {meta['course']}\n"
                            f"• *Judul:* _{judul_aktivitas}_\n"
                            f"• *Jadwal/Tenggat:* {meta['deadline']}\n"
                            f"• *Status:* {status_kuis['alasan']}"
                        )
                        continue

                    elif status_kuis["status"] == "in_progress":
                        if is_confirm_before_submit_enabled():
                            monitor.log_status(f"⏳ Kuis in-progress: menunggu izin lanjut...")
                            bersihkan_antrean_chat()
                            kirim_notif_dengan_tombol(
                                f"⏳ *Kuis Sedang Dikerjakan (Melanjutkan):*\n"
                                f"• *Mata Kuliah:* {meta['course']}\n"
                                f"• *Judul:* _{judul_aktivitas}_\n"
                                f"• *Batas Waktu:* {info['batas_waktu']}\n\n"
                                "Klik *[▶️ Mulai]* / balas *MULAI* untuk lanjut mengisi, atau *[⏭️ Skip]*.",
                                [[{"text": "▶️ Mulai", "callback_data": "ACTION_MULAI"}, {"text": "⏭️ Skip", "callback_data": "ACTION_SKIP"}]],
                            )
                            balasan = tunggu_balasan(control=ctrl, bersihkan_dulu=False)
                            if balasan == "STOP":
                                break
                            if balasan != "MULAI":
                                monitor.log_status("⏭️ Kuis in-progress dilewati.")
                                ctrl.tambah_skip(f"{judul_aktivitas} (dilewati user)")
                                continue

                        if tombol_lanjut.count() > 0:
                            tombol_lanjut.first.click()
                            jeda_acak(0.3, 0.8, control=ctrl)
                    else:
                        if is_confirm_before_submit_enabled():
                            monitor.log_status(f"📝 Kuis baru siap: menunggu izin mulai...")
                            bersihkan_antrean_chat()
                            kirim_notif_dengan_tombol(
                                f"📝 *Kuis Siap Dikerjakan:*\n"
                                f"• *Mata Kuliah:* {meta['course']}\n"
                                f"• *Judul:* _{judul_aktivitas}_\n"
                                f"• *Tenggat:* {meta['deadline']}\n"
                                f"• *Batas Waktu:* {info['batas_waktu']}\n\n"
                                "Klik *[▶️ Mulai]* / balas *MULAI* untuk mengerjakan, atau *[⏭️ Skip]*.",
                                [[{"text": "▶️ Mulai", "callback_data": "ACTION_MULAI"}, {"text": "⏭️ Skip", "callback_data": "ACTION_SKIP"}]],
                            )
                            balasan = tunggu_balasan(control=ctrl, bersihkan_dulu=False)
                            if balasan == "STOP":
                                break
                            if balasan != "MULAI":
                                monitor.log_status("⏭️ Kuis dilewati oleh pengguna.")
                                ctrl.tambah_skip(f"{judul_aktivitas} (dilewati user)")
                                continue

                        if tombol_mulai_baru.count() > 0:
                            tombol_mulai_baru.first.click()
                            jeda_acak(0.3, 0.8, control=ctrl)

                    popup_mulai = page.locator(
                        ".modal.show input#id_submitbutton, .modal.show button.btn-primary, "
                        ".moodle-dialogue-wrap input#id_submitbutton, .moodle-dialogue-wrap button.btn-primary"
                    )
                    if popup_mulai.count() > 0:
                        popup_mulai.first.click()
                        tunggu_halaman_siap_cepat(page)
                        jeda_acak(0.3, 0.7, control=ctrl)

                    monitor.log_status("📚 Mengambil konteks materi modul dosen...")
                    konteks_materi = ambil_konteks_materi_pertemuan(page, context)

                    hasil_kuis = kerjakan_kuis_live(
                        page,
                        context=context,
                        konteks_materi=konteks_materi,
                        monitor=monitor,
                        url_aktivitas=url,
                        judul_aktivitas=judul_aktivitas,
                        kursus=meta["course"],
                        deadline=meta["deadline"],
                        control=ctrl,
                    )
                    if hasil_kuis in ("submitted", "auto_submitted"):
                        ctrl.tambah_berhasil(f"{judul_aktivitas} ({hasil_kuis})")
                    elif hasil_kuis == "manual_needed":
                        ctrl.tambah_manual(f"{judul_aktivitas} ({meta['course']})")
                    elif hasil_kuis == "draft_skipped":
                        ctrl.tambah_skip(f"{judul_aktivitas} (disimpan draf / batal submit)")
                    elif hasil_kuis == "stopped":
                        break
                    else:
                        ctrl.tambah_gagal(f"{judul_aktivitas} (gagal memproses soal)")

                    page = context.new_page()

                elif "mod/assign" in url:
                    assign_sudah_selesai, alasan_assign = cek_status_tugas_selesai(page, konten_halaman)
                    if assign_sudah_selesai:
                        catat_aktivitas_selesai(
                            url,
                            judul_aktivitas,
                            "assign",
                            status="submitted",
                            alasan=alasan_assign,
                            course=meta["course"],
                        )
                        if not REATTEMPT_MODE:
                            monitor.log_status(f"⏭️ Tugas upload dilewati: {alasan_assign}")
                            ctrl.tambah_skip(f"{judul_aktivitas} ({alasan_assign})")
                            kirim_notif_telegram(
                                f"⏭️ *Dilewati (Tugas Sudah Dikumpulkan):*\n"
                                f"• *Mata Kuliah:* {meta['course']}\n"
                                f"• *Judul:* _{judul_aktivitas}_\n"
                                f"• *Alasan:* {alasan_assign}"
                            )
                            continue

                    # Fitur #4: Tugas bertipe file upload / esai kompleks -> kirim alert ke Telegram & lanjut!
                    monitor.log_status(f"⚠️ Tugas manual/upload terdeteksi: _{judul_aktivitas[:45]}_")
                    _kirim_alert_tugas_manual(meta, "Tugas File Upload / Esai", catatan="Melewati pengisian otomatis agar tidak mengunggah file tanpa review.")
                    ctrl.tambah_manual(f"{judul_aktivitas} — {meta['course']} (Deadline: {meta['deadline']})")
                    continue

                elif "mod/forum" in url:
                    hasil_forum = eksekusi_forum_pada_page(
                        page,
                        context=context,
                        url=url,
                        tunggu_balasan_fn=lambda: tunggu_balasan(control=ctrl, bersihkan_dulu=False, preserve_raw=True),
                        monitor=monitor,
                        control=ctrl,
                        allow_repost=REATTEMPT_MODE,
                    )
                    if hasil_forum == "posted":
                        ctrl.tambah_berhasil(f"{judul_aktivitas} (forum)")
                    elif hasil_forum == "skipped":
                        ctrl.tambah_skip(f"{judul_aktivitas} (forum)")
                    elif hasil_forum == "stopped":
                        break
                    else:
                        ctrl.tambah_gagal(f"{judul_aktivitas} (forum)")
                    continue

    except Exception as e:
        monitor.log_status(f"❌ Error siklus worker: {str(e)[:80]}")
        ctrl.tambah_gagal(f"Error worker: {str(e)[:80]}")
    finally:
        monitor.stop()
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        rekap_teks = ctrl.format_rekap_telegram(dihentikan_manual=ctrl.cek_berhenti())
        kirim_notif_telegram(rekap_teks)
        ctrl.selesai_siklus()


def proses_draft_tugas_url(url: str, control: WorkerControl | None = None):
    """Menjalankan pembuatan draf PDF/PPTX untuk satu URL tugas upload atas perintah eksplisit `/draft <url>`."""
    ctrl = control or WORKER_CONTROL
    ctrl.mulai_siklus(1)
    monitor = LivePreviewMonitor(judul="Live Pembuatan Draf Tugas", control=ctrl)
    monitor.start(f"📄 *Membuka Tugas Upload:* `{url}`")

    try:
        with sync_playwright() as p:
            browser = launch_chromium_browser(p, slow_mo=50)
            session_path = muat_session_file()
            context = browser.new_context(storage_state=session_path) if session_path else browser.new_context()
            page = context.new_page()

            navigasi_dengan_retry(page, url, control=ctrl)
            if not pastikan_login_vclass(page, context, url_tujuan=url):
                ctrl.tambah_gagal("Sesi V-Class kedaluwarsa saat membuka tugas draft")
                return

            konten_halaman = page.inner_text("body")
            meta = ekstrak_metadata_aktivitas(page, url)
            ctrl.set_progress(aktivitas=meta["title"], kursus=meta["course"], index=1)

            sudah_selesai, alasan = cek_status_tugas_selesai(page, konten_halaman)
            if sudah_selesai and not REATTEMPT_MODE:
                catat_aktivitas_selesai(url, meta["title"], "assign", status="submitted", alasan=alasan, course=meta["course"])
                ctrl.tambah_skip(f"{meta['title']} ({alasan})")
                kirim_notif_telegram(f"⏭️ *Dilewati (Sudah Dikumpulkan):* _{meta['title']}_\n• Alasan: {alasan}")
                browser.close()
                return

            konteks_materi = ambil_konteks_materi_pertemuan(page, context)
            hasil = eksekusi_upload_live(
                page,
                context=context,
                konteks_materi=konteks_materi,
                allow_reattempt=REATTEMPT_MODE,
                monitor=monitor,
                url_aktivitas=url,
                kursus=meta["course"],
            )
            if hasil == "submitted":
                ctrl.tambah_berhasil(meta["title"])
            elif hasil == "draft_skipped":
                ctrl.tambah_skip(meta["title"])
            else:
                ctrl.tambah_gagal(meta["title"])
            browser.close()
    finally:
        monitor.stop()
        kirim_notif_telegram(ctrl.format_rekap_telegram(dihentikan_manual=ctrl.cek_berhenti()))
        ctrl.selesai_siklus()


def _jalankan_keepalive_sesi():
    """Menyegarkan cookie V-Class & SSO secara berkala di background dan memberi alert jika sesi mati."""
    browser = None
    try:
        with sync_playwright() as p:
            browser = launch_chromium_browser(p, headless=True, slow_mo=0)
            session_path = muat_session_file()
            context = browser.new_context(storage_state=session_path) if session_path else browser.new_context()
            page = context.new_page()
            navigasi_dengan_retry(page, VCLASS_DASHBOARD)
            ok = pastikan_login_vclass(page, context, url_tujuan=VCLASS_DASHBOARD)
            if ok:
                print(f"🔄 [KEEPALIVE {datetime.now(WIB).strftime('%H:%M WIB')}] Sesi V-Class sehat.")
            elif not state.sudah_kirim_alert("session_expired", cooldown_hours=12.0):
                state.catat_alert("session_expired")
                kirim_notif_telegram(
                    "🔐 *Peringatan Sesi V-Class Kedaluwarsa!*\n\n"
                    "Auto re-login SSO gagal menyegarkan sesi. "
                    "Jalankan `python main.py` di laptop lalu kirim langsung file `session.json` ke chat Telegram ini untuk memperbarui sesi secara remote."
                )
    except Exception as err_ka:
        print(f"⚠️ Keep-alive sesi mengalami kendala: {err_ka}")
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass


def _cek_deadline_mendesak():
    """Memeriksa tenggat tugas/kuis yang tersisa < 24 jam (tier H-24, H-6, H-2) tanpa spam."""
    try:
        items, ss = pindai_kalender_lengkap()
        mendesak: list[str] = []
        for it in items:
            if it.get("history_status"):
                continue
            tier, sisa_jam = scanner.hitung_urgensi_deadline(it.get("deadline", ""))
            if not tier or sisa_jam is None:
                continue
            key_act = state.ekstrak_kunci_aktivitas(it["url"]) or it["url"]
            alert_key = f"urgent:{key_act}:{tier}"
            if state.sudah_kirim_alert(alert_key, cooldown_hours=24.0):
                continue
            state.catat_alert(alert_key)
            jam_txt = f"{sisa_jam:.1f} jam lagi" if sisa_jam >= 1.0 else f"{int(sisa_jam * 60)} menit lagi"
            mendesak.append(
                f"• *[{tier}] {it['title']}* ({it.get('course') or '-'})\n"
                f"  └ Sisa waktu: *{jam_txt}* | Tenggat: {it['deadline']}"
            )
        if mendesak:
            kirim_notif_telegram(
                "🚨 *PERINGATAN DEADLINE MENDEKAT!*\n\n"
                + "\n\n".join(mendesak)
                + "\n\nKetik `/kerjakan` atau `/draft <url>` untuk memprosesnya sekarang.",
                ss,
            )
    except Exception as err_u:
        print(f"⚠️ Gagal cek deadline mendesak: {err_u}")


def radar_pengingat_terjadwal():
    """Background thread scheduler: radar harian 08:00 & 19:00 WIB, cek urgensi deadline 30 menit, dan keep-alive sesi 8 jam."""
    last_trigger_slot: tuple[int, int, int, int] | None = None
    last_urgent_check_ts = 0.0
    last_keepalive_ts = time.time()
    print("⏰ Radar pengingat proaktif aktif (Jadwal: 08:00 & 19:00 WIB, Urgensi 30m, Keep-Alive 8j).")

    while True:
        try:
            now_wib = datetime.now(WIB)
            now_ts = time.time()
            current_slot = (now_wib.year, now_wib.month, now_wib.day, now_wib.hour)
            worker_sibuk = WORKER_THREAD is not None and WORKER_THREAD.is_alive()

            if (
                BOT_STANDBY_ENABLED
                and now_wib.hour in (8, 19)
                and now_wib.minute == 0
                and current_slot != last_trigger_slot
            ):
                last_trigger_slot = current_slot
                waktu_str = now_wib.strftime("%H:%M")
                print(f"⏰ [RADAR {waktu_str} WIB] Memulai pemindaian otomatis kalender V-Class...")

                try:
                    items, ss = pindai_kalender_lengkap()
                    belum_selesai = [it for it in items if not it["history_status"]]
                    if belum_selesai:
                        info_list = [
                            f"*{it['title']}*" + (f"\n   ├ {it['course']}" if it["course"] else "") + f"\n   └ Tenggat: {it['deadline']}"
                            for it in belum_selesai
                        ]
                        laporan = (
                            f"⏰ *[RADAR PENGINGAT V-CLASS — {waktu_str} WIB]*\n\n"
                            f"🔔 Ditemukan *{len(belum_selesai)} Tugas/Kuis Mendatang* yang belum selesai:\n\n"
                            + "\n\n".join(f"{i}. {info}" for i, info in enumerate(info_list, 1))
                            + "\n\nKetik `/kerjakan` untuk mulai memprosesnya."
                        )
                        kirim_notif_telegram(laporan, ss)
                    else:
                        print(f"✅ [RADAR {waktu_str} WIB] Tidak ada tenggat baru yang belum dikerjakan.")
                except Exception as err_pindai:
                    print(f"⚠️ Radar otomatis mendapati kesalahan saat memindai: {err_pindai}")

            # Cek urgensi deadline tiap 30 menit saat worker tidak sibuk
            if BOT_STANDBY_ENABLED and not worker_sibuk and (now_ts - last_urgent_check_ts) >= 1800:
                last_urgent_check_ts = now_ts
                _cek_deadline_mendesak()

            # Keep-alive sesi SSO setiap 8 jam saat worker tidak sibuk
            if not worker_sibuk and (now_ts - last_keepalive_ts) >= 8 * 3600:
                last_keepalive_ts = now_ts
                _jalankan_keepalive_sesi()

        except Exception as e:
            print(f"⚠️ Kesalahan pada loop radar terjadwal: {e}")

        time.sleep(30)


def _mulai_worker_background(target_fn: Any, *args: Any) -> bool:
    """Meluncurkan worker pada background thread jika belum ada worker yang aktif."""
    global WORKER_THREAD
    if WORKER_THREAD is not None and WORKER_THREAD.is_alive():
        return False
    WORKER_THREAD = threading.Thread(target=target_fn, args=args, daemon=True)
    WORKER_THREAD.start()
    return True


def _buat_laporan_doctor() -> str:
    """Menyusun laporan diagnostik kesehatan sistem bot (/doctor)."""
    import platform

    uptime_sec = max(0, int((datetime.now(WIB) - BOT_STARTED_AT).total_seconds()))
    jam, sisa = divmod(uptime_sec, 3600)
    menit, detik = divmod(sisa, 60)
    uptime_str = f"{jam}j {menit}m {detik}d"

    session_path = muat_session_file()
    if session_path and os.path.exists(session_path):
        try:
            with open(session_path, encoding="utf-8") as f:
                s_obj = json.load(f)
            jml_cookie = len(s_obj.get("cookies") or [])
            umur_jam = (time.time() - os.path.getmtime(session_path)) / 3600.0
            sesi_info = f"✅ Ada ({jml_cookie} cookies, umur {umur_jam:.1f} jam)"
        except Exception:
            sesi_info = "⚠️ File ada tetapi gagal dibaca"
    else:
        sesi_info = "❌ Belum ada"

    ringkasan = state.ambil_ringkasan_status()
    db_str = ", ".join(f"{k}:{v}" for k, v in sorted(ringkasan.items())) if ringkasan else "kosong"
    terbaru = state.ambil_aktivitas_terbaru(limit=3)
    recent_lines = "\n".join(
        f"  • [{r.get('activity_type')}/{r.get('status')}] {str(r.get('title') or r.get('activity_key'))[:40]}"
        for r in terbaru
    ) or "  • (Belum ada)"

    tpl_list = [f for f in os.listdir("templates") if f.lower().endswith(".pptx")] if os.path.isdir("templates") else []
    disk = shutil.disk_usage(".")
    free_gb = disk.free / (1024 ** 3)
    pw_path = os.getenv("PLAYWRIGHT_BROWSERS_PATH") or "(default)"
    mode_tg = "Webhook" if (os.getenv("TELEGRAM_WEBHOOK_URL") or "").strip() else "Polling"

    return (
        "🩺 *DIAGNOSTIK SISTEM BOT (`/doctor`)*\n\n"
        f"• *Uptime:* `{uptime_str}`\n"
        f"• *OS / Python:* `{platform.system()} / Python {platform.python_version()}`\n"
        f"• *Mode Telegram:* `{mode_tg}` | *Headless:* `{is_headless_mode()}`\n"
        f"• *Playwright Path:* `{pw_path}`\n"
        f"• *Sesi SSO (`session.json`):* {sesi_info}\n"
        f"• *Template PPTX:* `{len(tpl_list)}` file ({', '.join(tpl_list) or '-'})\n"
        f"• *Disk Kosong:* `{free_gb:.2f} GB`\n"
        f"• *SQLite State:* `{db_str}`\n\n"
        f"*Aktivitas Terakhir:*\n{recent_lines}"
    )


def _kirim_bantuan():
    """Mengirim daftar perintah kontrol bot V-Class ke Telegram."""
    status_reattempt = "ON" if REATTEMPT_MODE else "OFF"
    status_confirm = "ON" if is_confirm_before_submit_enabled() else "OFF"
    status_aktif = "AKTIF (ON)" if BOT_STANDBY_ENABLED else "NONAKTIF (OFF)"
    kirim_notif_telegram(
        "🤖 *Bot V-Class Aktif 24/7 di Background!*\n\n"
        f"• Status Bot: `{status_aktif}`\n"
        f"• Session File: `{SESSION_FILE}` | Guard: `SQLite + history.json`\n"
        f"• Approval Sebelum Submit: `{status_confirm}` | Re-Attempt: `{status_reattempt}`\n"
        "• Remote Session Update: Kirim file `session.json` langsung ke chat ini kapan saja.\n\n"
        "*Perintah Telegram:*\n"
        "• `/aktif` atau `/nonaktif` — Hidupkan/nonaktifkan siaga bot\n"
        "• `/kerjakan` — Pindai kalender & jalankan worker di background\n"
        "• `/cek` / `/radar` — Cek daftar tugas di kalender\n"
        "• `/kursus` — Daftar seluruh mata kuliah aktif di `/my/`\n"
        "• `/scanforum` — Pindai forum belum dibalas di seluruh mata kuliah\n"
        "• `/absen` — Pindai & isi sesi absensi yang sedang terbuka\n"
        "• `/forum <url>` — Buat draf balasan forum & posting atas izinmu\n"
        "• `/draft <url>` — Buat draf PDF/DOCX/XLSX/PPTX/AUTO + revisi teks bebas\n"
        "• `/status` / `/doctor` — Progres worker & diagnostik lengkap sistem\n"
        "• `/pause`, `/resume`, `/stop`, `/restart`, `/clear`, `/preview`\n"
        "• `/reattempt on` / `/reattempt off` — Atur izin ulang kuis/tugas selesai"
    )


def _proses_satu_update(update: dict[str, Any]):
    """Memproses satu payload update Telegram (dipakai bersama oleh mode Polling & Webhook)."""
    global LAST_UPDATE_ID, REATTEMPT_MODE, BOT_STANDBY_ENABLED
    uid = update.get("update_id")
    if isinstance(uid, int) and uid > LAST_UPDATE_ID:
        LAST_UPDATE_ID = uid

    jenis, nilai = ekstrak_aksi_dari_update(update, CHAT_ID)
    if not jenis or not nilai:
        return

    if jenis == "document_session":
        ok_ses, info_ses = unduh_dan_pasang_session_telegram(nilai)
        ikon = "✅" if ok_ses else "❌"
        kirim_notif_telegram(f"{ikon} *Remote Session Hot-Swap:*\n{info_ses}")
        return

    if jenis == "callback":
        USER_REPLY_QUEUE.put(nilai)
        return

    cmd_low = nilai.strip().lower()
    if cmd_low in ("/clear", "/bersih", "/cleanchat"):
        cur_mid = update.get("message", {}).get("message_id")
        jml_hapus = bersihkan_chat_telegram(upto_message_id=cur_mid)
        kirim_notif_telegram(
            f"🧹 *Kolom chat telah dibersihkan!* (`{jml_hapus}` pesan dihapus).\n"
            "Ketik `/help` untuk melihat menu perintah atau `/kerjakan` untuk mulai."
        )
    elif cmd_low == "/preview":
        if not kirim_media_tertunda_sekarang("latest"):
            kirim_notif_telegram("ℹ️ Tidak ada preview gambar/video/audio yang sedang menunggu ditampilkan.")
    elif cmd_low == "/doctor":
        kirim_notif_telegram(_buat_laporan_doctor())
    elif cmd_low in ("/start", "/help", "/aktif", "/on"):
        BOT_STANDBY_ENABLED = True
        _kirim_bantuan()
    elif cmd_low in ("/nonaktif", "/off"):
        BOT_STANDBY_ENABLED = False
        if WORKER_CONTROL.request_stop():
            USER_REPLY_QUEUE.put("STOP")
        kirim_notif_telegram(
            "🌙 *Bot V-Class Dinonaktifkan Sementara (`OFF`).*\n"
            "Daemon tetap siaga di background — ketik `/aktif` atau `/on` kapan saja di Telegram untuk mengaktifkan kembali."
        )
    elif cmd_low == "/restart":
        kirim_notif_telegram("🔄 *Me-restart layanan Bot V-Class...*")
        if WORKER_CONTROL.request_stop():
            USER_REPLY_QUEUE.put("STOP")
        os._exit(0)
    elif cmd_low == "/status":
        status_bot = "🟢 AKTIF (ON)" if BOT_STANDBY_ENABLED else "🌙 NONAKTIF (OFF)"
        ringkasan_db = state.ambil_ringkasan_status()
        db_str = ", ".join(f"{k}:{v}" for k, v in sorted(ringkasan_db.items())) if ringkasan_db else "kosong"
        kirim_notif_telegram(
            f"• Mode Siaga Telegram: `{status_bot}`\n"
            f"• State SQLite: `{db_str}`\n"
            + WORKER_CONTROL.format_status_telegram()
        )
    elif not BOT_STANDBY_ENABLED:
        kirim_notif_telegram("🌙 Bot sedang dalam mode *NONAKTIF*. Ketik `/aktif` atau `/on` di Telegram untuk mengaktifkannya terlebih dahulu.")
    elif cmd_low == "/pause":
        if WORKER_CONTROL.pause():
            kirim_notif_telegram("⏸️ *Worker dijeda.* Kirim `/resume` untuk melanjutkan atau `/stop` untuk berhenti.")
        else:
            kirim_notif_telegram("ℹ️ Tidak ada worker aktif dalam status `RUNNING` untuk dijeda.")
    elif cmd_low == "/resume":
        if WORKER_CONTROL.resume():
            kirim_notif_telegram("▶️ *Worker dilanjutkan!*")
        else:
            kirim_notif_telegram("ℹ️ Worker tidak sedang dijeda (`PAUSED`).")
    elif cmd_low == "/stop":
        if WORKER_CONTROL.request_stop():
            USER_REPLY_QUEUE.put("STOP")
            kirim_notif_telegram("🛑 Sinyal berhenti aman (`/stop`) dikirim ke worker. Menunggu penutupan & rekap akhir...")
        else:
            kirim_notif_telegram("ℹ️ Tidak ada worker yang sedang aktif.")
    elif cmd_low in ("/reattempt", "/reattempt on", "/reattempt off"):
        if cmd_low == "/reattempt on":
            REATTEMPT_MODE = True
            kirim_notif_telegram("🔄 *Mode Re-Attempt Diaktifkan (`ON`).*\nBot akan menanyakan izin `ULANG` / `SKIP` untuk kuis/tugas selesai.")
        elif cmd_low == "/reattempt off":
            REATTEMPT_MODE = False
            kirim_notif_telegram("🔒 *Mode Re-Attempt Dimatikan (`OFF`).*\nBot wajib skip semua kuis/tugas yang sudah selesai.")
        else:
            status_reattempt = "ON" if REATTEMPT_MODE else "OFF"
            kirim_notif_telegram(f"ℹ️ Mode Re-Attempt saat ini: `{status_reattempt}`.")
    elif cmd_low == "/cek":
        kirim_notif_telegram("🔍 Memindai kalender V-Class...")
        try:
            _, infos, ss = pindai_kalender()
            if not infos:
                kirim_notif_telegram("✅ Tidak ada tenggat tugas/kuis aktif yang lolos filter di kalender.", ss)
            else:
                laporan = (
                    f"🔔 *Ditemukan {len(infos)} Tugas/Kuis Mendatang:*\n\n"
                    + "\n\n".join(f"{i}. {info}" for i, info in enumerate(infos, 1))
                    + "\n\nKetik `/kerjakan` untuk mulai memprosesnya."
                )
                kirim_notif_telegram(laporan, ss)
        except Exception as err_cek:
            kirim_notif_telegram(f"⚠️ Gagal memindai kalender: `{err_cek}`", "output/kalender_tugas.png")
    elif cmd_low == "/radar":
        kirim_notif_telegram("📡 *Radar Manual:* Memindai kalender V-Class sekarang...")
        try:
            _, infos, ss = pindai_kalender()
            if not infos:
                kirim_notif_telegram("✅ Tidak ada tenggat tugas/kuis aktif yang lolos filter.", ss)
            else:
                laporan = (
                    f"🔔 *[HASIL RADAR PENGINGAT]*\n\n"
                    f"Ditemukan {len(infos)} Tugas/Kuis Mendatang:\n\n"
                    + "\n\n".join(f"{i}. {info}" for i, info in enumerate(infos, 1))
                    + "\n\nKetik `/kerjakan` untuk mulai memprosesnya."
                )
                kirim_notif_telegram(laporan, ss)
        except Exception as err_rad:
            kirim_notif_telegram(f"⚠️ Gagal radar manual: `{err_rad}`", "output/kalender_tugas.png")
    elif cmd_low == "/kerjakan":
        if WORKER_THREAD is not None and WORKER_THREAD.is_alive():
            kirim_notif_telegram("⚠️ Worker masih berjalan! Cek dengan `/status`, jeda dengan `/pause`, atau hentikan dengan `/stop`.")
            return
        kirim_notif_telegram("🚀 Memindai kalender V-Class dan menyiapkan worker background...")
        try:
            items, _ = pindai_kalender_lengkap()
            if not items:
                kirim_notif_telegram("✅ Tidak ada tugas/kuis yang perlu diproses.")
            else:
                _mulai_worker_background(proses_tugas, items, WORKER_CONTROL)
        except Exception as err_k:
            kirim_notif_telegram(f"⚠️ Gagal memulai worker: `{err_k}`")
    elif cmd_low.startswith("/draft "):
        url_target = nilai.strip()[7:].strip()
        if not url_target.startswith("http"):
            kirim_notif_telegram("⚠️ Format: `/draft https://v-class.gunadarma.ac.id/mod/assign/view.php?id=...`")
        elif WORKER_THREAD is not None and WORKER_THREAD.is_alive():
            kirim_notif_telegram("⚠️ Worker masih berjalan! Tunggu selesai atau hentikan dulu dengan `/stop`.")
        else:
            _mulai_worker_background(proses_draft_tugas_url, url_target, WORKER_CONTROL)
    elif cmd_low == "/kursus":
        if WORKER_THREAD is not None and WORKER_THREAD.is_alive():
            kirim_notif_telegram("⚠️ Worker masih berjalan! Tunggu selesai atau hentikan dulu dengan `/stop`.")
        else:
            _mulai_worker_background(scanner.jalankan_scan_kursus, "courses", None, WORKER_CONTROL)
    elif cmd_low == "/scanforum":
        if WORKER_THREAD is not None and WORKER_THREAD.is_alive():
            kirim_notif_telegram("⚠️ Worker masih berjalan! Tunggu selesai atau hentikan dulu dengan `/stop`.")
        else:
            _mulai_worker_background(scanner.jalankan_scan_kursus, "forum", None, WORKER_CONTROL)
    elif cmd_low == "/absen":
        if WORKER_THREAD is not None and WORKER_THREAD.is_alive():
            kirim_notif_telegram("⚠️ Worker masih berjalan! Tunggu selesai atau hentikan dulu dengan `/stop`.")
        else:
            _mulai_worker_background(
                scanner.jalankan_scan_kursus,
                "attendance",
                lambda: tunggu_balasan(control=WORKER_CONTROL, bersihkan_dulu=False),
                WORKER_CONTROL,
            )
    elif cmd_low.startswith("/forum "):
        url_forum = nilai.strip()[7:].strip()
        if not url_forum.startswith("http"):
            kirim_notif_telegram("⚠️ Format: `/forum https://v-class.gunadarma.ac.id/mod/forum/view.php?id=...`")
        elif WORKER_THREAD is not None and WORKER_THREAD.is_alive():
            kirim_notif_telegram("⚠️ Worker masih berjalan! Tunggu selesai atau hentikan dulu dengan `/stop`.")
        else:
            _mulai_worker_background(
                proses_forum_url,
                url_forum,
                lambda: tunggu_balasan(control=WORKER_CONTROL, bersihkan_dulu=False, preserve_raw=True),
                WORKER_CONTROL,
                REATTEMPT_MODE,
            )
    else:
        # Teruskan balasan teks non-perintah apa adanya (mendukung instruksi revisi teks bebas & tombol aksi)
        USER_REPLY_QUEUE.put(nilai.strip())


def _jalankan_webhook_server(webhook_url: str, port: int, secret_token: str = ""):
    """Menjalankan HTTP webhook server Telegram (untuk reverse proxy Caddy di bot.apantad.cv)."""
    payload_set: dict[str, Any] = {
        "url": webhook_url,
        "drop_pending_updates": True,
    }
    if secret_token:
        payload_set["secret_token"] = secret_token

    try:
        res_wh = TELEGRAM_HTTP.post(
            f"https://api.telegram.org/bot{TOKEN}/setWebhook",
            data=payload_set,
            timeout=15,
        ).json()
        print(f"🌐 Telegram setWebhook ({webhook_url}): {res_wh}")
    except Exception as err_wh:
        print(f"⚠️ Gagal mendaftarkan webhook Telegram: {err_wh}")

    class _WebhookHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.rstrip("/") in ("", "/health"):
                body = json.dumps({"status": "ok", "mode": "webhook"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            if self.path.rstrip("/") not in ("", "/webhook"):
                self.send_response(404)
                self.end_headers()
                return

            if secret_token:
                header_secret = self.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
                if header_secret != secret_token:
                    self.send_response(403)
                    self.end_headers()
                    return

            try:
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                update_obj = json.loads(raw_body.decode("utf-8"))
                threading.Thread(
                    target=_proses_satu_update,
                    args=(update_obj,),
                    daemon=True,
                ).start()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"OK")
            except Exception as err_post:
                print(f"⚠️ Error memproses webhook POST: {err_post}")
                self.send_response(400)
                self.end_headers()

        def log_message(self, format: str, *args: Any):
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), _WebhookHandler)
    print(f"🚀 Webhook server mendengarkan di 0.0.0.0:{port} (target: {webhook_url})")
    server.serve_forever()


def jalankan_listener():
    """Menjalankan listener Telegram tunggal (Webhook jika TELEGRAM_WEBHOOK_URL diset, atau Polling)."""
    global LAST_UPDATE_ID, REATTEMPT_MODE, LISTENER_ACTIVE, BOT_STANDBY_ENABLED
    if not _kunci_instance_tunggal():
        print("ℹ️ Instance bot_telegram.py sudah berjalan di background. Keluar agar tidak duplikat.")
        sys.exit(2)

    if not muat_session_file():
        print("ℹ️ Sesi login lokal belum ada. Bot akan mencoba auto re-login jika session.json tersedia.")

    thread_radar = threading.Thread(target=radar_pengingat_terjadwal, daemon=True)
    thread_radar.start()

    webhook_url = (os.getenv("TELEGRAM_WEBHOOK_URL") or "").strip()
    if webhook_url:
        LISTENER_ACTIVE = True
        _kirim_bantuan()
        webhook_port = int(os.getenv("WEBHOOK_PORT", "8080"))
        webhook_secret = (os.getenv("TELEGRAM_WEBHOOK_SECRET") or "").strip()
        _jalankan_webhook_server(webhook_url, webhook_port, webhook_secret)
        return

    # Mode Polling: pastikan webhook lama dihapus agar getUpdates tidak konflik
    try:
        TELEGRAM_HTTP.post(
            f"https://api.telegram.org/bot{TOKEN}/deleteWebhook",
            data={"drop_pending_updates": False},
            timeout=10,
        )
    except Exception:
        pass

    bersihkan_antrean_chat()
    LISTENER_ACTIVE = True
    _kirim_bantuan()

    while True:
        try:
            res = TELEGRAM_HTTP.get(
                URL_UPDATES,
                params={"offset": LAST_UPDATE_ID + 1, "timeout": 20},
                timeout=25,
            ).json()

            for update in res.get("result", []):
                _proses_satu_update(update)

        except Exception as e:
            kirim_notif_telegram(f"⚠️ Bot mengalami gangguan sementara: `{str(e)}` — mencoba pulih otomatis...")
            time.sleep(5)


if __name__ == "__main__":
    jalankan_listener()
