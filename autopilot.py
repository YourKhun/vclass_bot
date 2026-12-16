import os
import threading
import time
from typing import Any

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

from generator import (
    buat_pdf_tugas,
    buat_pptx_dari_template,
    generate_dokumen_tugas,
)
from main import (
    TELEGRAM_HTTP,
    bersihkan_chat_telegram,
    ekstrak_aksi_dari_update,
    kirim_media_tertunda_sekarang,
    kirim_notif_dengan_tombol,
    kirim_notif_telegram,
    muat_session_file,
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
    launch_chromium_browser,
    is_confirm_before_submit_enabled,
    is_reattempt_mode_enabled,
    jeda_acak,
    klik_halaman_kuis_berikutnya,
    lakukan_auto_submit_darurat,
    navigasi_dengan_retry,
    pastikan_login_vclass,
    periksa_dan_lengkapi_summary_kuis,
    proses_semua_soal_di_halaman,
    submit_kuis_ke_vclass,
    susun_materi_dokumen,
    tunggu_halaman_siap_cepat,
)

load_dotenv()

VCLASS_UPCOMING = "https://v-class.gunadarma.ac.id/calendar/view.php?view=upcoming"


def tunggu_balasan_telegram(timeout_detik: int = 3600, control: WorkerControl | None = None) -> str:
    """Memantau chat Telegram (teks maupun klik tombol inline) untuk menerima perintah balasan."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = str(os.getenv("TELEGRAM_CHAT_ID"))
    url_updates = f"https://api.telegram.org/bot{token}/getUpdates"

    last_update_id = 0
    try:
        res_awal = TELEGRAM_HTTP.get(url_updates, timeout=10).json()
        if res_awal.get("result"):
            last_update_id = res_awal["result"][-1]["update_id"]
    except Exception:
        pass

    print("⏳ Menunggu balasan perintah dari Telegram kamu...")
    waktu_mulai = time.time()
    while time.time() - waktu_mulai < timeout_detik:
        if control and control.cek_berhenti():
            return "STOP"
        try:
            res = TELEGRAM_HTTP.get(url_updates, params={"offset": last_update_id + 1, "timeout": 10}, timeout=15).json()
            for update in res.get("result", []):
                last_update_id = update["update_id"]
                jenis, nilai = ekstrak_aksi_dari_update(update, chat_id)
                if not jenis or not nilai:
                    continue
                upper = nilai.strip().upper()
                if upper in ("/CLEAR", "/BERSIH", "/CLEANCHAT"):
                    cur_mid = update.get("message", {}).get("message_id")
                    jml_hapus = bersihkan_chat_telegram(upto_message_id=cur_mid)
                    kirim_notif_telegram(f"🧹 *Kolom chat telah dibersihkan!* (`{jml_hapus}` pesan dihapus).")
                    continue
                if upper == "/PREVIEW":
                    if not kirim_media_tertunda_sekarang("latest"):
                        kirim_notif_telegram("ℹ️ Tidak ada preview media yang sedang tertunda.")
                    continue
                if upper == "/PAUSE" and control:
                    control.pause()
                    kirim_notif_telegram("⏸️ *Autopilot dijeda.* Kirim `/resume` untuk lanjut atau `/stop` untuk berhenti.")
                    continue
                if upper == "/RESUME" and control:
                    control.resume()
                    kirim_notif_telegram("▶️ *Autopilot dilanjutkan!*")
                    continue
                if upper == "/STATUS" and control:
                    kirim_notif_telegram(control.format_status_telegram())
                    continue
                if upper == "/STOP" and control:
                    control.request_stop()
                    return "STOP"
                print(f"📩 Perintah diterima dari Telegram ({jenis}): {upper}")
                return upper
        except Exception:
            pass
        time.sleep(2)
    return "SKIP"


def update_live_status_telegram(message_id: int, teks_baru: str):
    """Memperbarui satu pesan status di Telegram secara live dan non-blocking."""
    if not message_id:
        return

    def _kirim():
        token = os.getenv("TELEGRAM_BOT_TOKEN")
        chat_id = os.getenv("TELEGRAM_CHAT_ID")
        url_edit = f"https://api.telegram.org/bot{token}/editMessageText"
        try:
            TELEGRAM_HTTP.post(
                url_edit,
                data={
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": teks_baru,
                    "parse_mode": "Markdown",
                },
                timeout=10,
            )
        except Exception:
            pass

    threading.Thread(target=_kirim, daemon=True).start()


def kerjakan_kuis_via_telegram(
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
    """Mengerjakan soal kuis Moodle secara live dengan batching, verifikasi jawaban, cek ringkasan, dan approval."""
    owns_monitor = monitor is None
    if monitor is None:
        monitor = LivePreviewMonitor(judul="Live Preview Kuis (Autopilot)", control=control)
        monitor.start("🎬 *Live Preview Dimulai:* Membaca soal kuis di layar...")

    monitor.update_screen_from_page(
        page,
        "🎬 *Live Preview Kuis Dimulai:* Layar akan ter-update berkala saat bot menjawab soal...",
    )

    log_preview = ["📝 *RINGKASAN JAWABAN KUIS (BELUM DI-SUBMIT):*\n"]
    halaman_ke = 1
    visited_signatures: set[str] = set()

    try:
        while True:
            if control and not control.tunggu_jika_dijeda(monitor):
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
                    f"⚠️ *BUTUH TINDAKAN MANUAL PADA KUIS:*\n"
                    f"• *Mata Kuliah:* {kursus or '-'}\n"
                    f"• *Judul:* _{judul_aktivitas or page.title()}_\n"
                    f"• *Deadline:* {deadline or '-'}\n"
                    f"• *Alasan:* {alasan_manual}"
                )
                return "manual_needed"

            status_hal, log_hal = proses_semua_soal_di_halaman(
                page,
                halaman_ke=halaman_ke,
                konteks_materi=konteks_materi,
                monitor=monitor,
                control=control,
            )
            if status_hal == "stopped":
                return "stopped"
            if status_hal == "empty":
                screenshot_gagal = "output/gagal_baca_soal.png"
                page.screenshot(path=screenshot_gagal, full_page=True)
                monitor.log_status("⚠️ Elemen soal tidak ditemukan di halaman.")
                kirim_notif_telegram("⚠️ Bot gagal membaca elemen soal di halaman ini. Cek screenshot:", screenshot_gagal)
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
            control=control,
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
                "Bot membatalkan klik *Kumpulkan semua dan selesai* karena masih ada soal berstatus *Belum dijawab*.",
                ss_kosong,
            )
            return "error"

        monitor.log_status("✅ Seluruh soal berstatus Jawaban disimpan! Mengirim preview akhir...")
    finally:
        if owns_monitor:
            monitor.stop()

    screenshot_kuis = "output/preview_kuis.png"
    page.screenshot(path=screenshot_kuis, full_page=True)
    ringkasan_teks = "\n".join(log_preview)

    if is_confirm_before_submit_enabled():
        pesan_preview = (
            f"{ringkasan_teks[:3200]}\n"
            "✅ *Verifikasi Ringkasan:* Semua soal berstatus *Jawaban disimpan* (BELUM di-submit).\n"
            "Klik *[✅ Submit]* / *[❌ Batal]* atau balas *SUBMIT* / *SKIP*."
        )
        kirim_notif_dengan_tombol(
            pesan_preview,
            [[{"text": "✅ Submit", "callback_data": "ACTION_SUBMIT"}, {"text": "❌ Batal", "callback_data": "ACTION_BATAL"}]],
            file_path=screenshot_kuis,
        )
        keputusan = tunggu_balasan_telegram(control=control)
        if keputusan == "STOP":
            return "stopped"
        setuju_submit = keputusan == "SUBMIT"
    else:
        kirim_notif_telegram(f"{ringkasan_teks[:3500]}\n⚡ Auto-submit aktif (`CONFIRM_BEFORE_SUBMIT=false`)...", screenshot_kuis)
        setuju_submit = True

    if setuju_submit:
        berhasil_submit = submit_kuis_ke_vclass(
            page,
            context=context,
            konteks_materi=konteks_materi,
            monitor=monitor,
            control=control,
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
                alasan="Berhasil dikumpulkan via autopilot",
                course=kursus,
            )
        kirim_notif_telegram("🚀 Kuis telah berhasil di-submit ke V-Class!")
        return "submitted"

    kirim_notif_telegram("⏸️ Submit dibatalkan. Jawaban tersimpan sebagai draf di V-Class.")
    return "draft_skipped"


def eksekusi_upload_via_telegram(
    page: Any,
    context: Any = None,
    konteks_materi: str = "",
    allow_reattempt: bool = False,
    url_aktivitas: str = "",
    kursus: str = "",
):
    """Menanyakan format (PDF/DOCX/XLSX/PPTX/AUTO) lewat Telegram, mengirim preview, dan submit jika disetujui."""
    instruksi_el = page.locator("#intro, .activity-description")
    instruksi = instruksi_el.inner_text().strip() if instruksi_el.count() > 0 else page.title()

    kirim_notif_dengan_tombol(
        f"📄 *Ditemukan Tugas Upload File:*\n_{page.title()}_\n\n"
        "Pilih format (*PDF / DOCX / XLSX / PPTX / AUTO*) atau *SKIP* untuk melewati.",
        [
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
        ],
    )
    pilihan = tunggu_balasan_telegram()
    if pilihan not in ["PDF", "DOCX", "XLSX", "PPTX", "AUTO"]:
        kirim_notif_telegram("⏭️ Tugas dilewati.")
        return

    format_file = pilihan.lower()

    if not konteks_materi and context:
        konteks_materi = ambil_konteks_materi_pertemuan(page, context)

    try:
        file_hasil, fmt_aktual, _ = generate_dokumen_tugas(
            instruksi_tugas=instruksi,
            format_file=format_file,
            konteks_materi=konteks_materi,
            judul=page.title(),
        )
    except FileNotFoundError as err_tpl:
        kirim_notif_telegram(f"❌ {err_tpl}")
        return

    kirim_notif_dengan_tombol(
        f"📎 *PREVIEW DRAF ({fmt_aktual.upper()}) SUDAH JADI!*\n\n"
        "Silakan periksa file terlampir. Klik *[✅ Submit]* atau balas *SUBMIT*, atau *[❌ Batal]*.",
        [[{"text": "✅ Submit", "callback_data": "ACTION_SUBMIT"}, {"text": "❌ Batal", "callback_data": "ACTION_BATAL"}]],
        file_path=file_hasil,
    )

    if tunggu_balasan_telegram() == "SUBMIT":
        if allow_reattempt:
            add_btn = page.locator(
                "button:has-text('Add submission'), button:has-text('Tambahkan pengajuan'), "
                "button:has-text('Edit submission'), button:has-text('Ubah pengajuan')"
            )
        else:
            add_btn = page.locator("button:has-text('Add submission'), button:has-text('Tambahkan pengajuan')")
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
        kirim_notif_telegram(f"🚀 Tugas *{os.path.basename(file_hasil)}* berhasil di-submit ke V-Class!")
    else:
        kirim_notif_telegram("⏸️ Pengumpulan dibatalkan. File tetap tersimpan di folder `output/`.")


def jalankan_autopilot():
    """Mode autopilot penuh: history guard, filter kursus, auto re-login, live preview, dan rekap siklus."""
    control = WorkerControl()
    reattempt_aktif = is_reattempt_mode_enabled()

    with sync_playwright() as p:
        browser = launch_chromium_browser(p, slow_mo=50)
        session_path = muat_session_file()
        context = browser.new_context(storage_state=session_path) if session_path else browser.new_context()
        page = context.new_page()

        navigasi_dengan_retry(page, VCLASS_UPCOMING)
        if not pastikan_login_vclass(page, context, url_tujuan=VCLASS_UPCOMING):
            browser.close()
            return
        time.sleep(1.0)

        kartu_event = page.locator(".eventlist .event").all()
        daftar_item: list[dict[str, str]] = []
        daftar_info: list[str] = []
        url_terlihat: set[str] = set()

        for event in kartu_event:
            judul = event.locator("h3.name, .name").inner_text().strip()
            waktu_el = event.locator(".date, .col-11").first
            waktu = waktu_el.inner_text().strip() if waktu_el.count() > 0 else "Cek kalender"
            kursus_el = event.locator("a[href*='/course/view.php']").first
            kursus = kursus_el.inner_text().strip() if kursus_el.count() > 0 else ""

            link_aktivitas = event.locator("a[href*='/mod/quiz/'], a[href*='/mod/assign/']").first
            if link_aktivitas.count() == 0:
                continue

            href = link_aktivitas.get_attribute("href")
            if not href or href in url_terlihat:
                continue

            lolos_filter, alasan_filter = cek_filter_kursus(kursus)
            if not lolos_filter:
                print(f"⏭️ Skip filter kursus ({kursus}): {alasan_filter}")
                continue

            url_terlihat.add(href)
            daftar_item.append({"url": href, "title": judul, "course": kursus, "deadline": waktu})
            info_kursus = f"\n   ├ Mata Kuliah: {kursus}" if kursus else ""
            daftar_info.append(f"*{judul}*{info_kursus}\n   └ Tenggat: {waktu}")

        screenshot_kalender = "output/kalender_tugas.png"
        page.screenshot(path=screenshot_kalender, full_page=True)

        if not daftar_item:
            pesan = "✅ *Cek Kalender Selesai:* Tidak ada tugas/kuis aktif yang lolos filter di Upcoming Events."
            print(pesan)
            kirim_notif_telegram(pesan, screenshot_kalender)
            browser.close()
            return

        laporan = f"🔔 *Ditemukan {len(daftar_item)} Tugas/Kuis Mendatang:*\n\n"
        for i, info in enumerate(daftar_info, 1):
            laporan += f"{i}. {info}\n\n"
        laporan += "Balas *KERJAKAN* di Telegram untuk memulai, atau *BATAL* untuk berhenti."

        print(laporan)
        kirim_notif_telegram(laporan, screenshot_kalender)

        if tunggu_balasan_telegram(control=control) != "KERJAKAN":
            kirim_notif_telegram("🛑 Mode autopilot dihentikan.")
            browser.close()
            return

        control.mulai_siklus(len(daftar_item))
        monitor = LivePreviewMonitor(judul="Live Monitoring Autopilot V-Class", control=control)
        monitor.start(f"🎬 *Autopilot Dimulai:* Memproses {len(daftar_item)} aktivitas V-Class...")

        try:
            for idx_url, item in enumerate(daftar_item, start=1):
                if not control.tunggu_jika_dijeda(monitor):
                    break

                url = item["url"]
                control.set_progress(aktivitas=item["title"] or url, kursus=item["course"], index=idx_url)

                if not reattempt_aktif:
                    riwayat = cek_sudah_di_history(url)
                    if riwayat:
                        monitor.log_status(f"⏭️ Skip history.json: _{item['title'][:45]}_")
                        control.tambah_skip(f"{item['title']} (history.json)")
                        continue

                monitor.log_status(f"🌐 [{idx_url}/{len(daftar_item)}] Membuka aktivitas...")
                navigasi_dengan_retry(page, url, control=control)
                if not pastikan_login_vclass(page, context, url_tujuan=url):
                    monitor.log_status("🔐 Sesi V-Class kedaluwarsa. Autopilot dihentikan.")
                    control.tambah_gagal("Sesi V-Class kedaluwarsa")
                    break

                if not jeda_acak(0.3, 0.8, control=control):
                    break

                konten_halaman = page.inner_text("body")
                meta = ekstrak_metadata_aktivitas(
                    page,
                    url,
                    default_course=item["course"],
                    default_deadline=item["deadline"],
                )
                judul_aktivitas = meta["title"]
                control.set_progress(aktivitas=judul_aktivitas, kursus=meta["course"], index=idx_url)

                lolos_filter, alasan_filter = cek_filter_kursus(meta["course"])
                if not lolos_filter:
                    monitor.log_status(f"⏭️ Filter kursus: {alasan_filter}")
                    control.tambah_skip(f"{judul_aktivitas} ({alasan_filter})")
                    continue

                if "mod/quiz" in url:
                    status_kuis = cek_status_kuis_vclass(page, konten_halaman)
                    if status_kuis["status"] == "not_available":
                        monitor.log_status(f"⏳ Kuis belum dibuka: _{judul_aktivitas[:45]}_")
                        control.tambah_skip(f"{judul_aktivitas} (belum dibuka)")
                        kirim_notif_telegram(
                            f"⏳ *Dilewati Sementara (Kuis Belum Dibuka):*\n"
                            f"• *Mata Kuliah:* {meta['course']}\n"
                            f"• *Judul:* _{judul_aktivitas}_\n"
                            f"• *Jadwal/Tenggat:* {meta['deadline']}"
                        )
                        continue

                    if status_kuis["status"] == "completed":
                        catat_aktivitas_selesai(
                            url,
                            judul_aktivitas,
                            "quiz",
                            status="completed",
                            alasan=status_kuis["alasan"],
                            course=meta["course"],
                        )
                        monitor.log_status(f"⏭️ Dilewati (Sudah Selesai): {status_kuis['alasan']}")
                        control.tambah_skip(f"{judul_aktivitas} ({status_kuis['alasan']})")
                        kirim_notif_telegram(
                            f"⏭️ *Dilewati (Kuis Sudah Selesai):*\n"
                            f"• *Mata Kuliah:* {meta['course']}\n"
                            f"• *Judul:* _{judul_aktivitas}_\n"
                            f"• *Alasan:* {status_kuis['alasan']}\n"
                            "• *Kebijakan:* `Blokir Re-Attempt (Selesai mengerjakan)`"
                        )
                        continue

                    if is_confirm_before_submit_enabled():
                        kirim_notif_dengan_tombol(
                            f"📝 *Kuis Siap Dikerjakan:*\n"
                            f"• *Mata Kuliah:* {meta['course']}\n"
                            f"• *Judul:* _{judul_aktivitas}_\n"
                            f"• *Tenggat:* {meta['deadline']}\n\n"
                            "Klik *[▶️ Mulai]* / balas *MULAI* untuk mengerjakan, atau *[⏭️ Skip]*.",
                            [[{"text": "▶️ Mulai", "callback_data": "ACTION_MULAI"}, {"text": "⏭️ Skip", "callback_data": "ACTION_SKIP"}]],
                        )
                        balasan = tunggu_balasan_telegram(control=control)
                        if balasan == "STOP":
                            break
                        if balasan != "MULAI":
                            monitor.log_status("⏭️ Kuis dilewati.")
                            control.tambah_skip(f"{judul_aktivitas} (dilewati user)")
                            continue

                    konteks_materi = ambil_konteks_materi_pertemuan(page, context)

                    if status_kuis["status"] == "in_progress":
                        tombol_mulai = page.locator(
                            "button:has-text('Lanjutkan upaya'), button:has-text('Lanjutkan pengerjaan'), "
                            "button:has-text('Continue your attempt'), button:has-text('Continue the last attempt')"
                        )
                    else:
                        tombol_mulai = page.locator(
                            "button:has-text('Kerjakan kuis'), button:has-text('Attempt quiz'), button:has-text('Mencoba kuis')"
                        )

                    if tombol_mulai.count() > 0:
                        tombol_mulai.first.click()
                        jeda_acak(0.3, 0.8, control=control)

                        popup_mulai = page.locator(".modal-footer button.btn-primary, input#id_submitbutton[value*='Mulai'], button:has-text('Mulai usaha')")
                        if popup_mulai.count() > 0:
                            popup_mulai.first.click()
                            tunggu_halaman_siap_cepat(page)
                            jeda_acak(0.3, 0.7, control=control)

                    hasil = kerjakan_kuis_via_telegram(
                        page,
                        context=context,
                        konteks_materi=konteks_materi,
                        monitor=monitor,
                        url_aktivitas=url,
                        judul_aktivitas=judul_aktivitas,
                        kursus=meta["course"],
                        deadline=meta["deadline"],
                        control=control,
                    )
                    if hasil in ("submitted", "auto_submitted"):
                        control.tambah_berhasil(f"{judul_aktivitas} ({hasil})")
                    elif hasil == "manual_needed":
                        control.tambah_manual(f"{judul_aktivitas} ({meta['course']})")
                    elif hasil == "draft_skipped":
                        control.tambah_skip(f"{judul_aktivitas} (draf / batal submit)")
                    elif hasil == "stopped":
                        break
                    else:
                        control.tambah_gagal(judul_aktivitas)

                elif "mod/assign" in url:
                    assign_selesai, alasan_assign = cek_status_tugas_selesai(page, konten_halaman)
                    if assign_selesai:
                        catat_aktivitas_selesai(
                            url,
                            judul_aktivitas,
                            "assign",
                            status="submitted",
                            alasan=alasan_assign,
                            course=meta["course"],
                        )
                        if not reattempt_aktif:
                            monitor.log_status(f"⏭️ Dilewati (Sudah Dikumpulkan): {alasan_assign}")
                            control.tambah_skip(f"{judul_aktivitas} ({alasan_assign})")
                            kirim_notif_telegram(
                                f"⏭️ *Dilewati (Tugas Sudah Dikumpulkan):*\n_{judul_aktivitas}_\n• *Alasan:* {alasan_assign}"
                            )
                            continue

                    monitor.log_status(f"⚠️ Tugas manual/upload terdeteksi: _{judul_aktivitas[:45]}_")
                    kirim_notif_telegram(
                        f"⚠️ *BUTUH TINDAKAN MANUAL (Tugas Upload / Esai Kompleks):*\n\n"
                        f"• *Mata Kuliah:* {meta['course']}\n"
                        f"• *Judul Tugas:* _{judul_aktivitas}_\n"
                        f"• *Tenggat Waktu (Deadline):* `{meta['deadline']}`\n"
                        f"• *Link:* {url}"
                    )
                    control.tambah_manual(f"{judul_aktivitas} — {meta['course']} (Deadline: {meta['deadline']})")
                    continue

            monitor.log_status("🎉 Seluruh daftar tugas selesai diproses!")
        finally:
            monitor.stop()
            browser.close()
            kirim_notif_telegram(control.format_rekap_telegram(dihentikan_manual=control.cek_berhenti()))
            control.selesai_siklus()


if __name__ == "__main__":
    jalankan_autopilot()
