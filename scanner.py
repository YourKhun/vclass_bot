import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from playwright.sync_api import sync_playwright

import state
from main import (
    VCLASS_DASHBOARD,
    kirim_notif_dengan_tombol,
    kirim_notif_telegram,
    muat_session_file,
)
from worker import (
    LivePreviewMonitor,
    WorkerControl,
    cek_filter_kursus,
    launch_chromium_browser,
    navigasi_dengan_retry,
    pastikan_login_vclass,
)

WIB = timezone(timedelta(hours=7))

_BULAN_MAP = {
    "januari": 1,
    "january": 1,
    "jan": 1,
    "februari": 2,
    "february": 2,
    "feb": 2,
    "maret": 3,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "mei": 5,
    "may": 5,
    "juni": 6,
    "june": 6,
    "jun": 6,
    "juli": 7,
    "july": 7,
    "jul": 7,
    "agustus": 8,
    "august": 8,
    "agu": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "oktober": 10,
    "october": 10,
    "okt": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "desember": 12,
    "december": 12,
    "des": 12,
    "dec": 12,
}


def _ekstrak_jam_menit(teks: str) -> tuple[int, int]:
    """Mengekstrak jam dan menit dari string waktu (mendukung 24-jam HH:MM / HH.MM dan AM/PM)."""
    m_ampm = re.search(r"(\d{1,2})[:.](\d{2})\s*(am|pm)", teks, re.IGNORECASE)
    if m_ampm:
        jam = int(m_ampm.group(1))
        menit = int(m_ampm.group(2))
        ampm = m_ampm.group(3).lower()
        if ampm == "pm" and jam < 12:
            jam += 12
        elif ampm == "am" and jam == 12:
            jam = 0
        return jam, menit

    m_24 = re.search(r"(\d{1,2})[:.](\d{2})", teks)
    if m_24:
        jam = min(23, max(0, int(m_24.group(1))))
        menit = min(59, max(0, int(m_24.group(2))))
        return jam, menit

    return 23, 59


def parse_deadline_moodle(teks_deadline: str, now_wib: datetime | None = None) -> datetime | None:
    """Mem-parsing teks tenggat Moodle (bahasa Indonesia & Inggris) menjadi datetime WIB."""
    if not teks_deadline:
        return None
    teks = re.sub(r"\s+", " ", teks_deadline).strip()
    teks_low = teks.lower()
    ref = now_wib or datetime.now(WIB)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=WIB)

    jam, menit = _ekstrak_jam_menit(teks_low)

    if any(k in teks_low for k in ("hari ini", "today")):
        return ref.replace(hour=jam, minute=menit, second=0, microsecond=0)

    if any(k in teks_low for k in ("besok", "tomorrow")):
        besok = ref + timedelta(days=1)
        return besok.replace(hour=jam, minute=menit, second=0, microsecond=0)

    m_tgl = re.search(r"\b(\d{1,2})\s+([a-z]+)\s+(\d{4})\b", teks_low)
    if m_tgl:
        hari = int(m_tgl.group(1))
        bulan_str = m_tgl.group(2)
        tahun = int(m_tgl.group(3))
        bulan = _BULAN_MAP.get(bulan_str)
        if bulan:
            try:
                return datetime(tahun, bulan, hari, jam, menit, 0, tzinfo=WIB)
            except ValueError:
                return None

    m_tgl_en = re.search(r"\b([a-z]+)\s+(\d{1,2}),?\s+(\d{4})\b", teks_low)
    if m_tgl_en:
        bulan_str = m_tgl_en.group(1)
        hari = int(m_tgl_en.group(2))
        tahun = int(m_tgl_en.group(3))
        bulan = _BULAN_MAP.get(bulan_str)
        if bulan:
            try:
                return datetime(tahun, bulan, hari, jam, menit, 0, tzinfo=WIB)
            except ValueError:
                return None

    return None


def hitung_urgensi_deadline(
    teks_deadline: str,
    now_wib: datetime | None = None,
) -> tuple[str | None, float | None]:
    """Mengembalikan (tier_urgensi, sisa_jam) dengan tier 'H-2', 'H-6', 'H-24', atau None."""
    dt = parse_deadline_moodle(teks_deadline, now_wib=now_wib)
    if dt is None:
        return None, None
    ref = now_wib or datetime.now(WIB)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=WIB)
    sisa_jam = (dt - ref).total_seconds() / 3600.0
    if sisa_jam <= 0:
        return None, sisa_jam
    if sisa_jam <= 2.0:
        return "H-2", sisa_jam
    if sisa_jam <= 6.0:
        return "H-6", sisa_jam
    if sisa_jam <= 24.0:
        return "H-24", sisa_jam
    return None, sisa_jam


def pindai_daftar_kursus(page: Any) -> list[dict[str, str]]:
    """Mengambil daftar mata kuliah aktif dari dashboard /my/ (dengan fallback /my/courses.php)."""
    hasil: list[dict[str, str]] = []
    id_terlihat: set[str] = set()

    def _kumpulkan():
        links = page.locator("a[href*='/course/view.php?id=']").all()
        for el in links:
            try:
                href = (el.get_attribute("href") or "").strip()
                m_id = re.search(r"/course/view\.php\?id=(\d+)", href)
                if not m_id:
                    continue
                cid = m_id.group(1)
                if cid in id_terlihat:
                    continue
                nama = re.sub(r"\s+", " ", (el.inner_text() or "")).strip()
                if not nama or nama.lower() in ("course", "kursus", "view", "lihat"):
                    continue
                lolos, _ = cek_filter_kursus(nama)
                if not lolos:
                    continue
                id_terlihat.add(cid)
                hasil.append(
                    {
                        "id": cid,
                        "name": nama,
                        "url": f"https://v-class.gunadarma.ac.id/course/view.php?id={cid}",
                    }
                )
            except Exception:
                continue

    _kumpulkan()
    if not hasil:
        try:
            navigasi_dengan_retry(page, "https://v-class.gunadarma.ac.id/my/courses.php")
            time.sleep(0.8)
            _kumpulkan()
        except Exception:
            pass

    return hasil


def _aktivitas_element_selesai(el: Any) -> bool:
    """Mengecek apakah elemen aktivitas Moodle di halaman kursus sudah bertanda selesai."""
    try:
        indikator = el.locator(
            ".btn-success, .badge-success, [data-completionstate='1'], "
            "img[src*='completion-auto-y'], img[src*='completion-manual-y'], "
            "img[alt*='Completed' i], img[title*='Completed' i], "
            "img[alt*='Selesai' i], img[title*='Selesai' i]"
        )
        if indikator.count() > 0:
            for item in indikator.all():
                gabung = " ".join(
                    [
                        (item.inner_text() or ""),
                        (item.get_attribute("alt") or ""),
                        (item.get_attribute("title") or ""),
                    ]
                ).lower()
                if "not completed" not in gabung and "belum selesai" not in gabung and "to do" not in gabung:
                    return True
    except Exception:
        pass
    return False


def ekstrak_aktivitas_dari_halaman_kursus(
    page: Any,
    course_name: str = "",
) -> dict[str, list[dict[str, str]]]:
    """Mengekstrak forum, absensi (attendance), dan tugas upload yang belum selesai dari halaman kursus."""
    forums: list[dict[str, str]] = []
    attendances: list[dict[str, str]] = []
    assignments: list[dict[str, str]] = []
    url_terlihat: set[str] = set()

    def _daftarkan(href: str, judul: str):
        clean_href = href.split("#")[0].strip()
        if not clean_href or clean_href in url_terlihat:
            return
        if state.sudah_selesai(clean_href):
            return
        url_terlihat.add(clean_href)
        entri = {
            "url": clean_href,
            "title": re.sub(r"\s+", " ", judul or "Aktivitas").strip(),
            "course": course_name,
        }
        low = clean_href.lower()
        if "/mod/forum/view.php" in low:
            forums.append(entri)
        elif "/mod/attendance/view.php" in low:
            attendances.append(entri)
        elif "/mod/assign/view.php" in low:
            assignments.append(entri)

    blok_aktivitas = page.locator("li.activity, .activity-item, .activity").all()
    for akt in blok_aktivitas:
        try:
            if _aktivitas_element_selesai(akt):
                continue
            link = akt.locator(
                "a[href*='/mod/forum/view.php'], "
                "a[href*='/mod/attendance/view.php'], "
                "a[href*='/mod/assign/view.php']"
            ).first
            if link.count() == 0:
                continue
            href = link.get_attribute("href") or ""
            judul = link.inner_text().strip()
            _daftarkan(href, judul)
        except Exception:
            continue

    # Fallback jika tema Moodle tidak memakai wrapper .activity standar
    if not (forums or attendances or assignments):
        for link in page.locator(
            "a[href*='/mod/forum/view.php'], "
            "a[href*='/mod/attendance/view.php'], "
            "a[href*='/mod/assign/view.php']"
        ).all():
            try:
                href = link.get_attribute("href") or ""
                judul = link.inner_text().strip()
                _daftarkan(href, judul)
            except Exception:
                continue

    return {
        "forums": forums,
        "attendances": attendances,
        "assignments": assignments,
    }


def _kunci_absen_harian(attendance_url: str) -> str:
    m = re.search(r"/mod/attendance/view\.php\?[^#]*\bid=(\d+)", attendance_url, re.IGNORECASE)
    aid = m.group(1) if m else attendance_url
    tgl = datetime.now(WIB).strftime("%Y-%m-%d")
    return f"attendance:{aid}:{tgl}"


def cek_dan_isi_absen_pada_page(
    page: Any,
    attendance_url: str,
    course_name: str,
    tunggu_balasan_fn: Callable[..., str] | None = None,
    monitor: LivePreviewMonitor | None = None,
) -> dict[str, Any]:
    """Memeriksa apakah sesi absensi sedang terbuka dan mengisi Hadir/Present atas izin Telegram."""
    kunci_harian = _kunci_absen_harian(attendance_url)
    if state.sudah_selesai(kunci_harian):
        return {"status": "already_done", "url": attendance_url, "course": course_name}

    navigasi_dengan_retry(page, attendance_url)
    time.sleep(0.5)

    submit_link = page.locator(
        "a[href*='attendance.php']:has-text('Submit attendance'), "
        "a[href*='attendance.php']:has-text('Kirim kehadiran'), "
        "a[href*='attendance.php']:has-text('Ajukan kehadiran'), "
        "a:has-text('Submit attendance'), "
        "a:has-text('Kirim kehadiran'), "
        "a:has-text('Ajukan kehadiran')"
    )
    if submit_link.count() == 0:
        return {"status": "closed", "url": attendance_url, "course": course_name}

    judul_absen = page.title() or "Presensi Kehadiran"
    if monitor:
        monitor.log_status(f"🟢 Sesi absen terbuka: {course_name}")

    if tunggu_balasan_fn is None:
        return {"status": "open", "url": attendance_url, "course": course_name, "title": judul_absen}

    tombol = [
        [
            {"text": "✅ Isi Hadir", "callback_data": "ACTION_SUBMIT"},
            {"text": "⏭️ Lewati", "callback_data": "ACTION_SKIP"},
        ]
    ]
    kirim_notif_dengan_tombol(
        f"📋 *SESI ABSENSI TERBUKA*\n"
        f"• *Mata Kuliah:* {course_name or '-'}\n"
        f"• *Aktivitas:* _{judul_absen}_\n\n"
        "Klik *[✅ Isi Hadir]* untuk mengirim kehadiran sekarang, atau *[⏭️ Lewati]*.",
        tombol,
    )
    keputusan = tunggu_balasan_fn()
    if keputusan != "SUBMIT":
        kirim_notif_telegram(f"⏭️ Absensi _{course_name}_ dilewati.")
        return {"status": "skipped", "url": attendance_url, "course": course_name}

    try:
        submit_link.first.click()
        page.wait_for_load_state("domcontentloaded")
        time.sleep(0.8)

        radio_hadir = page.locator(
            "label:has-text('Present') input[type='radio'], "
            "label:has-text('Hadir') input[type='radio'], "
            ".statusdesc:has-text('Present') input[type='radio'], "
            ".statusdesc:has-text('Hadir') input[type='radio']"
        )
        if radio_hadir.count() > 0:
            radio_hadir.first.check()
        else:
            radios = page.locator("input[type='radio']")
            if radios.count() == 0:
                return {"status": "error", "url": attendance_url, "course": course_name, "reason": "Opsi radio kehadiran tidak ditemukan"}
            radios.first.check()

        simpan_btn = page.locator(
            "input#id_submitbutton, button#id_submitbutton, "
            "input[value*='Save changes' i], input[value*='Simpan perubahan' i], "
            "button:has-text('Save changes'), button:has-text('Simpan perubahan')"
        )
        if simpan_btn.count() > 0:
            simpan_btn.first.click()
            page.wait_for_load_state("domcontentloaded")
            time.sleep(1.0)

        state.catat_aktivitas(
            url=kunci_harian,
            title=judul_absen,
            activity_type="attendance",
            status="submitted",
            reason="Presensi Hadir dikirim via Telegram",
            course=course_name,
        )
        kirim_notif_telegram(f"✅ *Presensi Berhasil Diisi (Hadir):*\n• {course_name}\n• _{judul_absen}_")
        return {"status": "submitted", "url": attendance_url, "course": course_name}
    except Exception as e:
        kirim_notif_telegram(f"❌ Gagal mengisi absensi _{course_name}_: `{e}`")
        return {"status": "error", "url": attendance_url, "course": course_name, "reason": str(e)}


def jalankan_scan_kursus(
    mode: str = "courses",
    tunggu_balasan_fn: Callable[..., str] | None = None,
    control: WorkerControl | None = None,
) -> dict[str, Any]:
    """
    Memindai daftar kursus aktif di /my/ dan menelusuri tiap kursus untuk menemukan:
    - mode='courses': ringkasan daftar kursus aktif
    - mode='forum': forum diskusi yang belum selesai beserta perintah `/forum <url>`
    - mode='attendance': sesi absen yang sedang terbuka + opsi isi Hadir via Telegram
    """
    ctrl = control or WorkerControl()
    monitor = LivePreviewMonitor(judul=f"Pemindaian Kursus ({mode.upper()})", control=ctrl)
    monitor.start(f"🔍 *Memindai daftar mata kuliah V-Class ({mode})...*")

    hasil: dict[str, Any] = {
        "courses": [],
        "forums": [],
        "attendances": [],
        "assignments": [],
    }
    browser = None
    try:
        with sync_playwright() as p:
            browser = launch_chromium_browser(p, headless=True, slow_mo=0)
            session_path = muat_session_file()
            context = browser.new_context(storage_state=session_path) if session_path else browser.new_context()
            page = context.new_page()

            navigasi_dengan_retry(page, VCLASS_DASHBOARD, control=ctrl)
            if not pastikan_login_vclass(page, context, url_tujuan=VCLASS_DASHBOARD):
                kirim_notif_telegram("🔐 Sesi V-Class & SSO Microsoft kedaluwarsa. Kirim file `session.json` baru ke chat ini.")
                return hasil

            time.sleep(0.8)
            courses = pindai_daftar_kursus(page)
            hasil["courses"] = courses

            if mode == "courses":
                if not courses:
                    kirim_notif_telegram("ℹ️ Tidak ada mata kuliah yang ditemukan di halaman `/my/` (atau terfilter).")
                else:
                    daftar_txt = "\n".join(f"{i}. *{c['name']}*" for i, c in enumerate(courses, 1))
                    kirim_notif_telegram(f"📚 *Daftar Mata Kuliah Aktif ({len(courses)}):*\n\n{daftar_txt}"[:4000])
                return hasil

            for idx, course in enumerate(courses, start=1):
                if ctrl.cek_berhenti():
                    break
                monitor.log_status(f"📖 [{idx}/{len(courses)}] Memindai: {course['name'][:40]}")
                try:
                    navigasi_dengan_retry(page, course["url"], control=ctrl)
                    time.sleep(0.4)
                    akt = ekstrak_aktivitas_dari_halaman_kursus(page, course_name=course["name"])
                    hasil["forums"].extend(akt["forums"])
                    hasil["assignments"].extend(akt["assignments"])

                    if mode == "attendance":
                        for att in akt["attendances"]:
                            if ctrl.cek_berhenti():
                                break
                            res_att = cek_dan_isi_absen_pada_page(
                                page,
                                att["url"],
                                course["name"],
                                tunggu_balasan_fn=tunggu_balasan_fn,
                                monitor=monitor,
                            )
                            hasil["attendances"].append(res_att)
                except Exception as err_c:
                    print(f"⚠️ Gagal memindai kursus {course['name']}: {err_c}")

            if mode == "forum":
                forums_list = hasil["forums"]
                if not forums_list:
                    kirim_notif_telegram("✅ Tidak ada forum diskusi belum selesai yang terdeteksi di seluruh mata kuliah.")
                else:
                    baris = []
                    for i, f_item in enumerate(forums_list[:15], 1):
                        baris.append(
                            f"{i}. *{f_item['title']}* ({f_item['course']})\n"
                            f"   └ `/forum {f_item['url']}`"
                        )
                    teks = (
                        f"💬 *Ditemukan {len(forums_list)} Forum Diskusi:*\n\n"
                        + "\n\n".join(baris)
                        + "\n\nSalin & kirim perintah `/forum ...` di atas untuk membuat draf balasan."
                    )
                    kirim_notif_telegram(teks[:4000])

            elif mode == "attendance":
                terbuka = [a for a in hasil["attendances"] if a.get("status") in ("open", "submitted", "skipped")]
                if not terbuka:
                    kirim_notif_telegram("ℹ️ Tidak ada sesi absensi yang sedang terbuka saat ini di seluruh mata kuliah.")

            return hasil
    finally:
        monitor.stop()
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
