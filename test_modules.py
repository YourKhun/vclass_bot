import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from docx import Document
from openpyxl import load_workbook
from playwright.sync_api import sync_playwright

import forum
import generator
import main
import scanner
import state
import worker


class _DummyLoc:
    def __init__(self, count_val: int = 0):
        self._count = count_val

    def count(self) -> int:
        return self._count

    def all(self) -> list:
        return []


class _DummyPage:
    def __init__(self, selectors: dict[str, int] | None = None):
        self._selectors = selectors or {}

    def locator(self, selector: str) -> _DummyLoc:
        for key, val in self._selectors.items():
            if key in selector:
                return _DummyLoc(val)
        return _DummyLoc(0)


class TestStateSQLite(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_state.db")
        state.init_db(self.db_path)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_ekstrak_kunci_aktivitas(self):
        self.assertEqual(
            state.ekstrak_kunci_aktivitas("https://v-class.gunadarma.ac.id/mod/quiz/view.php?id=101"),
            "quiz:101",
        )
        self.assertEqual(
            state.ekstrak_kunci_aktivitas("https://v-class.gunadarma.ac.id/mod/assign/view.php?id=202"),
            "assign:202",
        )
        self.assertEqual(
            state.ekstrak_kunci_aktivitas("https://v-class.gunadarma.ac.id/mod/forum/view.php?id=303"),
            "forum:303",
        )
        self.assertEqual(
            state.ekstrak_kunci_aktivitas("https://v-class.gunadarma.ac.id/mod/forum/discuss.php?d=404#p1"),
            "forum_discuss:404",
        )

    def test_catat_dan_anti_duplikat(self):
        url = "https://v-class.gunadarma.ac.id/mod/assign/view.php?id=555"
        self.assertIsNone(state.sudah_selesai(url, db_path=self.db_path))

        state.catat_aktivitas(
            url=url,
            title="Tugas Analisis Rasio",
            activity_type="assign",
            status="submitted",
            reason="Upload PDF disubmit",
            course="Akuntansi Keuangan",
            db_path=self.db_path,
        )
        entri = state.sudah_selesai(url, db_path=self.db_path)
        self.assertIsNotNone(entri)
        assert entri is not None
        self.assertEqual(entri["status"], "submitted")
        self.assertEqual(entri["course"], "Akuntansi Keuangan")

        ringkasan = state.ambil_ringkasan_status(db_path=self.db_path)
        self.assertEqual(ringkasan.get("submitted"), 1)

    def test_migrasi_dari_history_json(self):
        hist_path = os.path.join(self.tmp_dir.name, "history.json")
        sample = {
            "quiz:777": {
                "key": "quiz:777",
                "url": "https://v-class.gunadarma.ac.id/mod/quiz/view.php?id=777",
                "title": "Kuis Pertemuan 5",
                "course": "Auditing",
                "type": "quiz",
                "status": "completed",
                "reason": "Selesai mengerjakan",
            }
        }
        with open(hist_path, "w", encoding="utf-8") as f:
            json.dump(sample, f)

        jml = state.migrasi_dari_history_json(hist_path, db_path=self.db_path)
        self.assertEqual(jml, 1)
        entri = state.sudah_selesai("https://v-class.gunadarma.ac.id/mod/quiz/view.php?id=777", db_path=self.db_path)
        self.assertIsNotNone(entri)
        assert entri is not None
        self.assertEqual(entri["title"], "Kuis Pertemuan 5")


class TestGeneratorDokumen(unittest.TestCase):
    def setUp(self):
        self.generated_files: list[str] = []

    def tearDown(self):
        for fp in self.generated_files:
            if fp and os.path.exists(fp):
                try:
                    os.remove(fp)
                except Exception:
                    pass

    def test_deteksi_format_dokumen(self):
        self.assertEqual(generator.deteksi_format_dokumen("Buat laporan neraca dan perhitungan rumus di Excel"), "xlsx")
        self.assertEqual(generator.deteksi_format_dokumen("Susun slide presentasi PowerPoint 5 halaman"), "pptx")
        self.assertEqual(generator.deteksi_format_dokumen("Kumpulkan makalah dalam format Word (.docx)"), "docx")
        self.assertEqual(generator.deteksi_format_dokumen("Buat ringkasan materi kuliah pertemuan 3"), "pdf")

    def test_buat_docx_tugas(self):
        path = generator.buat_docx_tugas(
            judul="Analisis Laporan Keuangan",
            isi_teks="",
            nama_file="unit_test_doc.docx",
            sub_bagian=[
                {"judul": "1. Pendahuluan", "isi": "Paragraf pembuka.\n- Poin pertama"},
                {"judul": "2. Kesimpulan", "isi": "Paragraf penutup."},
            ],
        )
        self.generated_files.append(path)
        self.assertTrue(os.path.exists(path))
        doc = Document(path)
        teks_semua = "\n".join(p.text for p in doc.paragraphs)
        self.assertIn("Analisis Laporan Keuangan", teks_semua)
        self.assertIn("1. Pendahuluan", teks_semua)
        self.assertIn("Poin pertama", teks_semua)

    def test_buat_xlsx_tugas_dengan_rumus(self):
        path = generator.buat_xlsx_tugas(
            judul="Rekap Biaya",
            sheets=[
                {
                    "nama": "Biaya",
                    "headers": ["Item", "Nominal"],
                    "rows": [["Listrik", 100000], ["Internet", 250000]],
                    "summary_row": ["Total", "=SUM(B5:B6)"],
                }
            ],
            nama_file="unit_test_sheet.xlsx",
        )
        self.generated_files.append(path)
        self.assertTrue(os.path.exists(path))
        wb = load_workbook(path, data_only=False)
        ws = wb["Biaya"]
        self.assertEqual(ws["A4"].value, "Item")
        self.assertEqual(ws["B5"].value, 100000)
        self.assertEqual(ws["B7"].value, "=SUM(B5:B6)")

    def test_buat_pdf_tugas(self):
        path = generator.buat_pdf_tugas(
            judul="Ringkasan Akuntansi",
            isi_teks="Ini adalah isi ringkasan uji coba.",
            nama_file="unit_test_pdf.pdf",
        )
        self.generated_files.append(path)
        self.assertTrue(os.path.exists(path))
        self.assertGreater(os.path.getsize(path), 500)


class TestForumOfflineSimulation(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_ekstrak_konten_forum_belum_dan_sudah_balas(self):
        html_belum = """
        <!DOCTYPE html>
        <html>
        <head><title>Forum Diskusi Pertemuan 4</title></head>
        <body>
          <nav aria-label="Breadcrumb">
            <a href="https://v-class.gunadarma.ac.id/course/view.php?id=99">Akuntansi Manajemen</a>
          </nav>
          <article class="forum-post-container">
            <div class="author"><a href="#">Dosen Pengampu</a></div>
            <div class="post-content-container">Jelaskan perbedaan biaya tetap dan biaya variabel!</div>
          </article>
          <article class="forum-post-container">
            <div class="author"><a href="#">Budi Santoso</a></div>
            <div class="post-content-container">Menurut saya biaya tetap tidak berubah sesuai volume produksi.</div>
          </article>
        </body>
        </html>
        """
        html_sudah = html_belum.replace(
            "</body>",
            """
            <article class="forum-post-container">
              <div class="author"><a href="#">Muhamad Rafi Hibatullah</a></div>
              <div class="post-content-container">Saya setuju bahwa biaya tetap konstan dalam rentang relevan.</div>
            </article>
            </body>
            """,
        )

        f1 = os.path.join(self.tmp_dir.name, "forum_belum.html")
        f2 = os.path.join(self.tmp_dir.name, "forum_sudah.html")
        with open(f1, "w", encoding="utf-8") as fp:
            fp.write(html_belum)
        with open(f2, "w", encoding="utf-8") as fp:
            fp.write(html_sudah)

        with sync_playwright() as p:
            browser = worker.launch_chromium_browser(p, headless=True, slow_mo=0)
            try:
                page = browser.new_page()
                page.goto(f"file:///{f1.replace(os.sep, '/')}")
                res1 = forum.ekstrak_konten_forum(
                    page,
                    "https://v-class.gunadarma.ac.id/mod/forum/discuss.php?d=12",
                    nama_mahasiswa="Muhamad Rafi Hibatullah",
                )
                self.assertIn("biaya tetap", res1["topik_dosen"].lower())
                self.assertEqual(len(res1["balasan_teman"]), 1)
                self.assertFalse(res1["sudah_balas_sendiri"])

                page.goto(f"file:///{f2.replace(os.sep, '/')}")
                res2 = forum.ekstrak_konten_forum(
                    page,
                    "https://v-class.gunadarma.ac.id/mod/forum/discuss.php?d=12",
                    nama_mahasiswa="Muhamad Rafi Hibatullah",
                )
                self.assertTrue(res2["sudah_balas_sendiri"])
            finally:
                browser.close()


class TestWorkerCrossPlatformDanStatus(unittest.TestCase):
    def test_is_headless_mode_env_override(self):
        lama = os.environ.get("HEADLESS")
        try:
            os.environ["HEADLESS"] = "true"
            self.assertTrue(worker.is_headless_mode(False))
            os.environ["HEADLESS"] = "false"
            self.assertEqual(worker.is_headless_mode(True), (os.name != "nt" or os.path.exists("/.dockerenv")))
        finally:
            if lama is None:
                os.environ.pop("HEADLESS", None)
            else:
                os.environ["HEADLESS"] = lama

    def test_cek_status_tugas_dan_kuis(self):
        s_belum, _ = worker.cek_status_tugas_selesai(
            _DummyPage(),
            "Submission status: No attempt\nGrading status: Not graded",
        )
        self.assertFalse(s_belum)

        s_sudah, _ = worker.cek_status_tugas_selesai(
            _DummyPage(),
            "Submission status: Submitted for grading\nGrading status: Not graded",
        )
        self.assertTrue(s_sudah)

        k_selesai = worker.cek_status_kuis_vclass(
            _DummyPage({"Re-attempt quiz": 1}),
            "Summary of your previous attempts: Finished",
        )
        self.assertEqual(k_selesai["status"], "completed")


class TestStateAlertsDanRecent(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, "test_alert.db")
        state.init_db(self.db_path)

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_alert_cooldown_dan_recent(self):
        self.assertFalse(state.sudah_kirim_alert("urgent:quiz:1:H-2", cooldown_hours=24.0, db_path=self.db_path))
        state.catat_alert("urgent:quiz:1:H-2", db_path=self.db_path)
        self.assertTrue(state.sudah_kirim_alert("urgent:quiz:1:H-2", cooldown_hours=24.0, db_path=self.db_path))

        state.catat_aktivitas(
            url="https://v-class.gunadarma.ac.id/mod/forum/view.php?id=900",
            title="Forum Audit",
            activity_type="forum",
            status="posted",
            db_path=self.db_path,
        )
        terbaru = state.ambil_aktivitas_terbaru(limit=5, db_path=self.db_path)
        self.assertEqual(len(terbaru), 1)
        self.assertEqual(terbaru[0]["title"], "Forum Audit")


class TestScannerDanDeadline(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.wib = timezone(timedelta(hours=7))

    def tearDown(self):
        self.tmp_dir.cleanup()

    def test_parse_deadline_dan_urgensi(self):
        now = datetime(2026, 12, 16, 15, 0, 0, tzinfo=self.wib)

        dt_id = scanner.parse_deadline_moodle("Rabu, 16 Desember 2026, 16:30", now_wib=now)
        self.assertIsNotNone(dt_id)
        tier_2, jam_2 = scanner.hitung_urgensi_deadline("Hari ini, 16:30", now_wib=now)
        self.assertEqual(tier_2, "H-2")
        self.assertIsNotNone(jam_2)

        tier_6, _ = scanner.hitung_urgensi_deadline("Today, 20:00", now_wib=now)
        self.assertEqual(tier_6, "H-6")

        tier_24, _ = scanner.hitung_urgensi_deadline("Tomorrow, 10:00 AM", now_wib=now)
        self.assertEqual(tier_24, "H-24")

        tier_jauh, _ = scanner.hitung_urgensi_deadline("25 December 2026, 23:59", now_wib=now)
        self.assertIsNone(tier_jauh)

    def test_ekstrak_aktivitas_halaman_kursus(self):
        html_course = """
        <!DOCTYPE html>
        <html>
        <head><title>Course: Auditing</title></head>
        <body>
          <ul class="section">
            <li class="activity">
              <a href="https://v-class.gunadarma.ac.id/mod/forum/view.php?id=101">Forum Diskusi 1</a>
              <span class="badge-success">Done</span>
            </li>
            <li class="activity">
              <a href="https://v-class.gunadarma.ac.id/mod/forum/view.php?id=102">Forum Diskusi 2</a>
            </li>
            <li class="activity">
              <a href="https://v-class.gunadarma.ac.id/mod/attendance/view.php?id=201">Presensi Pertemuan 5</a>
            </li>
            <li class="activity">
              <a href="https://v-class.gunadarma.ac.id/mod/assign/view.php?id=301">Tugas Makalah</a>
            </li>
          </ul>
        </body>
        </html>
        """
        fpath = os.path.join(self.tmp_dir.name, "course.html")
        with open(fpath, "w", encoding="utf-8") as f:
            f.write(html_course)

        with sync_playwright() as p:
            browser = worker.launch_chromium_browser(p, headless=True, slow_mo=0)
            try:
                page = browser.new_page()
                page.goto(f"file:///{fpath.replace(os.sep, '/')}")
                res = scanner.ekstrak_aktivitas_dari_halaman_kursus(page, course_name="Auditing")
                self.assertEqual(len(res["forums"]), 1)
                self.assertEqual(res["forums"][0]["title"], "Forum Diskusi 2")
                self.assertEqual(len(res["attendances"]), 1)
                self.assertEqual(len(res["assignments"]), 1)
            finally:
                browser.close()


class TestRemoteSessionTelegram(unittest.TestCase):
    def test_ekstrak_dokumen_session_json(self):
        upd_ok = {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "chat": {"id": 999999},
                "document": {"file_name": "session.json", "file_id": "FILE_ABC_123"},
            },
        }
        jenis, val = main.ekstrak_aksi_dari_update(upd_ok, "999999")
        self.assertEqual(jenis, "document_session")
        self.assertEqual(val, "FILE_ABC_123")

        # Chat ID tidak dikenal wajib diabaikan
        jenis_bad, val_bad = main.ekstrak_aksi_dari_update(upd_ok, "111111")
        self.assertIsNone(jenis_bad)
        self.assertEqual(val_bad, "")


if __name__ == "__main__":
    unittest.main()
