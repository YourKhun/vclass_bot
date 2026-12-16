import os
import time
from typing import Any, Callable

from playwright.sync_api import sync_playwright

import state
from generator import SYSTEM_PROMPT_NATURAL, panggil_gemini_dengan_fallback
from main import (
    kirim_notif_dengan_tombol,
    kirim_notif_telegram,
    muat_session_file,
)
from worker import (
    LivePreviewMonitor,
    WorkerControl,
    ambil_konteks_materi_pertemuan,
    catat_aktivitas_selesai,
    cek_ikon_centang_selesai,
    ekstrak_metadata_aktivitas,
    launch_chromium_browser,
    navigasi_dengan_retry,
    pastikan_login_vclass,
)


def pindai_forum_di_halaman(page: Any) -> list[dict[str, str]]:
    """Mengekstrak daftar tautan forum diskusi (/mod/forum/view.php atau discuss.php) dari halaman."""
    hasil: list[dict[str, str]] = []
    terlihat: set[str] = set()
    try:
        links = page.locator("a[href*='/mod/forum/view.php'], a[href*='/mod/forum/discuss.php']").all()
        for el in links:
            href = (el.get_attribute("href") or "").strip()
            if not href or href in terlihat:
                continue
            judul = (el.inner_text() or "").strip().replace("\n", " ") or "Forum Diskusi"
            terlihat.add(href)
            hasil.append({"url": href, "title": judul})
    except Exception as e:
        print(f"⚠️ Gagal memindai link forum di halaman: {e}")
    return hasil


def _cek_penulis_sendiri(post_authors: list[str], nama_mahasiswa: str) -> bool:
    """Mengecek apakah nama mahasiswa muncul di daftar penulis balasan forum."""
    nama_clean = (nama_mahasiswa or "").strip().lower()
    if not nama_clean:
        return False
    bagian_nama = [b for b in nama_clean.split() if len(b) >= 3]
    for author in post_authors:
        a_low = author.strip().lower()
        if not a_low:
            continue
        if nama_clean in a_low or (len(bagian_nama) >= 2 and all(b in a_low for b in bagian_nama[:2])):
            return True
    return False


def ekstrak_konten_forum(
    page: Any,
    forum_url: str,
    nama_mahasiswa: str = "",
) -> dict[str, Any]:
    """
    Membaca topik diskusi dosen, balasan teman (maksimal 5), serta mendeteksi
    apakah user sudah membalas di thread diskusi tersebut.
    Jika forum_url adalah view.php, otomatis membuka thread discuss.php terbaru jika ada.
    """
    nama_target = (nama_mahasiswa or os.getenv("NAMA_MAHASISWA", "")).strip()
    meta = ekstrak_metadata_aktivitas(page, forum_url)
    discussion_url = forum_url

    # Jika berada di halaman daftar diskusi (/mod/forum/view.php), masuk ke topik terbaru
    if "/mod/forum/view.php" in (page.url or forum_url).lower():
        discuss_links = page.locator(
            "table.forumheaderlist a[href*='/mod/forum/discuss.php'], "
            ".discussion a[href*='/mod/forum/discuss.php'], "
            "a[href*='/mod/forum/discuss.php']"
        )
        if discuss_links.count() > 0:
            href_d = discuss_links.first.get_attribute("href") or ""
            if href_d:
                discussion_url = href_d
                navigasi_dengan_retry(page, href_d)
                time.sleep(0.8)

    # Ekstrak artikel postingan Moodle (.forumpost)
    posts = page.locator("article.forum-post-container, .forumpost").all()
    topik_dosen = ""
    balasan_teman: list[str] = []
    penulis_list: list[str] = []

    for idx, post in enumerate(posts):
        try:
            author_el = post.locator(".author a, .author, [data-region='post-author'], header .mb-3 a").first
            author_txt = author_el.inner_text().strip() if author_el.count() > 0 else ""
            if author_txt:
                penulis_list.append(author_txt)

            body_el = post.locator(".post-content-container, .posting, .content .no-overflow, .body-content-container").first
            body_txt = body_el.inner_text().strip() if body_el.count() > 0 else post.inner_text().strip()
            body_txt = body_txt[:1500]
            if not body_txt:
                continue

            if idx == 0:
                topik_dosen = body_txt
            elif len(balasan_teman) < 5:
                label_penulis = f"{author_txt}: " if author_txt else ""
                balasan_teman.append(f"{label_penulis}{body_txt[:500]}")
        except Exception:
            continue

    # Fallback jika halaman forum belum memakai .forumpost (mis. deskripsi di #intro)
    if not topik_dosen:
        intro_el = page.locator("#intro, .activity-description").first
        if intro_el.count() > 0:
            topik_dosen = intro_el.inner_text().strip()[:1500]

    sudah_balas = _cek_penulis_sendiri(penulis_list[1:] if len(penulis_list) > 1 else penulis_list, nama_target)
    if not sudah_balas and cek_ikon_centang_selesai(page):
        sudah_balas = True

    return {
        "title": meta.get("title") or page.title(),
        "course": meta.get("course") or "",
        "forum_url": forum_url,
        "discussion_url": discussion_url,
        "topik_dosen": topik_dosen,
        "balasan_teman": balasan_teman,
        "sudah_balas_sendiri": sudah_balas,
    }


def buat_draft_balasan_forum(
    data_forum: dict[str, Any],
    konteks_materi: str = "",
    catatan_revisi: str = "",
    draft_sebelumnya: str = "",
) -> str:
    """Menyusun draf balasan forum diskusi V-Class yang natural dan orisinal dengan Gemini."""
    topik = (data_forum.get("topik_dosen") or data_forum.get("title") or "").strip()
    balasan_teman = data_forum.get("balasan_teman") or []
    teman_teks = "\n".join(f"- {b}" for b in balasan_teman[:5]) if balasan_teman else "(Belum ada balasan teman)"
    konteks_potong = (konteks_materi or "").strip()[:2200]

    prompt = (
        f"Mata Kuliah: {data_forum.get('course') or '-'}\n"
        f"Judul Forum: {data_forum.get('title') or '-'}\n\n"
        f"TOPIK / PERTANYAAN DOSEN:\n{topik}\n\n"
        f"RINGKASAN DISKUSI TEMAN (sebagai referensi sudut pandang, JANGAN menjiplak):\n{teman_teks}\n\n"
    )
    if konteks_potong:
        prompt += f"MATERI MODUL PERTEMUAN:\n{konteks_potong}\n\n"
    if draft_sebelumnya and catatan_revisi:
        prompt += f"DRAF SEBELUMNYA:\n{draft_sebelumnya}\n\n"
    if catatan_revisi:
        prompt += f"INSTRUKSI REVISI PENGGUNA (WAJIB DIIKUTI):\n{catatan_revisi}\n\n"

    prompt += (
        "Tugasmu: Tulis 1 balasan forum diskusi mahasiswa S1 Akuntansi yang orisinal, sopan, logis, "
        "dan langsung menjawab topik dosen dalam 1-2 paragraf natural (sekitar 80-150 kata). "
        "Jangan gunakan salam pembuka yang terlalu kaku atau frasa klise AI."
    )

    return panggil_gemini_dengan_fallback(
        prompt=prompt,
        system_instruction=SYSTEM_PROMPT_NATURAL,
        temperature=0.55,
        max_output_tokens=500,
    )


def posting_balasan_forum(page: Any, teks_balasan: str) -> tuple[bool, str]:
    """Mengklik tombol Reply/Balas, mengisi teks balasan, men-submit, dan memverifikasi hasil posting."""
    os.makedirs("output", exist_ok=True)
    try:
        reply_btn = page.locator(
            "a[data-action='collapsible-link']:has-text('Reply'), "
            "a[data-action='collapsible-link']:has-text('Balas'), "
            "a:has-text('Reply'), a:has-text('Balas'), "
            "button:has-text('Reply'), button:has-text('Balas')"
        )
        if reply_btn.count() == 0:
            ss = f"output/error_forum_{int(time.time())}.png"
            page.screenshot(path=ss, full_page=True)
            return False, f"Tombol Reply/Balas tidak ditemukan (screenshot: {ss})"

        reply_btn.first.click()
        time.sleep(1.0)

        textarea = page.locator("textarea[name='post'], .inpage-reply-content textarea, textarea")
        if textarea.count() > 0 and textarea.first.is_visible():
            textarea.first.fill(teks_balasan)
        else:
            editor = page.locator("[contenteditable='true']")
            if editor.count() == 0:
                ss = f"output/error_forum_{int(time.time())}.png"
                page.screenshot(path=ss, full_page=True)
                return False, f"Kolom input balasan forum tidak ditemukan (screenshot: {ss})"
            editor.first.evaluate("(el, txt) => el.innerText = txt", teks_balasan)

        submit_btn = page.locator(
            "button[data-action='forum-inpage-submit'], "
            "button:has-text('Submit'), button:has-text('Kirim'), "
            "input#id_submitbutton, button#id_submitbutton"
        )
        if submit_btn.count() == 0:
            ss = f"output/error_forum_{int(time.time())}.png"
            page.screenshot(path=ss, full_page=True)
            return False, f"Tombol Submit balasan forum tidak ditemukan (screenshot: {ss})"

        submit_btn.first.click()
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        time.sleep(1.5)

        cuplikan = teks_balasan.strip()[:35].lower()
        body_after = page.inner_text("body").lower()
        if cuplikan and cuplikan in body_after:
            return True, "Balasan forum berhasil diposting dan terverifikasi muncul di thread."
        return True, "Balasan forum telah dikirim (menunggu refresh tampilan thread)."
    except Exception as e:
        ss = f"output/error_forum_{int(time.time())}.png"
        try:
            page.screenshot(path=ss, full_page=True)
        except Exception:
            ss = ""
        return False, f"Gagal memposting balasan forum: {e}" + (f" (screenshot: {ss})" if ss else "")


def eksekusi_forum_pada_page(
    page: Any,
    context: Any,
    url: str,
    tunggu_balasan_fn: Callable[..., str],
    monitor: LivePreviewMonitor | None = None,
    control: WorkerControl | None = None,
    allow_repost: bool = False,
) -> str:
    """Alur lengkap forum pada Playwright page yang sudah terbuka: ekstrak, draft, approval, posting."""
    if not allow_repost:
        riwayat = state.sudah_selesai(url)
        if riwayat:
            if monitor:
                monitor.log_status(f"⏭️ Forum skip dari SQLite state: _{riwayat.get('title', url)[:40]}_")
            return "skipped"

    if monitor:
        monitor.log_status("💬 Membaca topik & diskusi forum...")
    data_forum = ekstrak_konten_forum(page, url)
    judul = data_forum["title"]
    kursus = data_forum["course"]

    if data_forum["sudah_balas_sendiri"] and not allow_repost:
        alasan = "Sudah terdapat balasan atas nama mahasiswa di thread forum"
        catat_aktivitas_selesai(url, judul, "forum", status="posted", alasan=alasan, course=kursus)
        if monitor:
            monitor.log_status(f"⏭️ Forum dilewati: {alasan}")
        kirim_notif_telegram(f"⏭️ *Forum Dilewati (Sudah Dibalas):*\n_{judul}_")
        return "skipped"

    if not data_forum["topik_dosen"]:
        kirim_notif_telegram(f"⚠️ Topik diskusi tidak ditemukan pada forum:\n_{judul}_\n`{url}`")
        return "error"

    konteks_materi = ambil_konteks_materi_pertemuan(page, context)
    catatan_revisi = ""
    draft = ""

    while True:
        if control and control.cek_berhenti():
            return "stopped"
        if monitor:
            monitor.log_status("✍️ Menyusun draf balasan forum dengan Gemini...")

        draft = buat_draft_balasan_forum(
            data_forum,
            konteks_materi=konteks_materi,
            catatan_revisi=catatan_revisi,
            draft_sebelumnya=draft,
        )

        pesan = (
            f"💬 *DRAF BALASAN FORUM DISKUSI*\n"
            f"• *Forum:* _{judul}_\n"
            f"• *Mata Kuliah:* {kursus or '-'}\n\n"
            f"*Topik Dosen (ringkas):*\n_{data_forum['topik_dosen'][:250]}..._\n\n"
            f"*Draf Balasan Anda:*\n{draft}\n\n"
            "Klik *[✅ Posting]* untuk kirim, *[🔄 Buat Ulang]* untuk regenerasi, *[❌ Batal]*, "
            "atau balas dengan teks instruksi revisi (misal: _\"persingkat jadi 1 paragraf\"_)."
        )
        tombol = [
            [
                {"text": "✅ Posting", "callback_data": "ACTION_SUBMIT"},
                {"text": "🔄 Buat Ulang", "callback_data": "ACTION_REGENERATE"},
                {"text": "❌ Batal", "callback_data": "ACTION_BATAL"},
            ]
        ]
        kirim_notif_dengan_tombol(pesan[:4000], tombol)
        keputusan = (tunggu_balasan_fn() or "").strip()
        keputusan_upper = keputusan.upper()

        if keputusan_upper == "REGENERATE":
            catatan_revisi = "Buat variasi kalimat & sudut pandang baru yang tetap relevan dengan topik."
            continue
        if keputusan_upper and keputusan_upper not in {"SUBMIT", "BATAL", "SKIP", "STOP"}:
            catatan_revisi = keputusan
            if monitor:
                monitor.log_status(f"✏️ Merevisi draf forum sesuai catatan: {keputusan[:45]}...")
            continue
        if keputusan_upper == "SUBMIT":
            if monitor:
                monitor.log_status("🚀 Memposting balasan ke forum V-Class...")
            ok, info_post = posting_balasan_forum(page, draft)
            if ok:
                catat_aktivitas_selesai(
                    url,
                    judul,
                    "forum",
                    status="posted",
                    alasan=info_post,
                    course=kursus,
                )
                if data_forum["discussion_url"] != url:
                    catat_aktivitas_selesai(
                        data_forum["discussion_url"],
                        judul,
                        "forum",
                        status="posted",
                        alasan=info_post,
                        course=kursus,
                    )
                if monitor:
                    monitor.log_status("✅ Balasan forum berhasil diposting!")
                    monitor.update_screen_from_page(page, f"✅ *Forum Diposting:* _{judul[:60]}_")
                kirim_notif_telegram(f"✅ *Forum Berhasil Dibalas:*\n_{judul}_\n• {info_post}")
                return "posted"

            state.catat_aktivitas(
                url,
                judul,
                "forum",
                status="error",
                reason=info_post,
                course=kursus,
            )
            kirim_notif_telegram(f"❌ *Gagal Posting Forum:*\n_{judul}_\n• {info_post}")
            return "error"

        if monitor:
            monitor.log_status("⏸️ Posting forum dibatalkan oleh user.")
        kirim_notif_telegram(f"⏸️ Posting forum _{judul}_ dibatalkan.")
        return "skipped"


def proses_forum_url(
    url: str,
    tunggu_balasan_fn: Callable[..., str],
    control: WorkerControl | None = None,
    allow_repost: bool = False,
) -> str:
    """Menangani perintah `/forum <url>` secara mandiri dengan browser headless/GUI sesuai OS."""
    ctrl = control or WorkerControl()
    ctrl.mulai_siklus(1)
    monitor = LivePreviewMonitor(judul="Live Forum Diskusi V-Class", control=ctrl)
    monitor.start(f"💬 *Membuka Forum V-Class:* `{url}`")

    if not allow_repost:
        riwayat = state.sudah_selesai(url)
        if riwayat:
            judul_r = riwayat.get("title") or url
            ctrl.tambah_skip(f"{judul_r} (SQLite: {riwayat.get('status')})")
            kirim_notif_telegram(f"⏭️ *Forum Sudah Dibalas Sebelumnya (SQLite):*\n_{judul_r}_")
            monitor.stop()
            ctrl.selesai_siklus()
            return "skipped"

    browser = None
    hasil = "error"
    try:
        with sync_playwright() as p:
            browser = launch_chromium_browser(p, slow_mo=50)
            session_path = muat_session_file()
            context = browser.new_context(storage_state=session_path) if session_path else browser.new_context()
            page = context.new_page()

            navigasi_dengan_retry(page, url, control=ctrl)
            if not pastikan_login_vclass(page, context, url_tujuan=url):
                ctrl.tambah_gagal("Sesi V-Class kedaluwarsa saat membuka forum")
                return "error"

            hasil = eksekusi_forum_pada_page(
                page,
                context,
                url,
                tunggu_balasan_fn=tunggu_balasan_fn,
                monitor=monitor,
                control=ctrl,
                allow_repost=allow_repost,
            )
            if hasil == "posted":
                ctrl.tambah_berhasil(page.title())
            elif hasil == "skipped":
                ctrl.tambah_skip(page.title())
            elif hasil == "error":
                ctrl.tambah_gagal(page.title())
            return hasil
    finally:
        monitor.stop()
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        kirim_notif_telegram(ctrl.format_rekap_telegram(dihentikan_manual=ctrl.cek_berhenti()))
        ctrl.selesai_siklus()
