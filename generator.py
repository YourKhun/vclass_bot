import importlib
import json
import os
import re
import time
from io import BytesIO
from typing import Any

from dotenv import load_dotenv
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.shared import Pt
from fpdf import FPDF, XPos, YPos
from google import genai
from google.genai import types
from google.genai.errors import APIError
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pptx import Presentation

load_dotenv()

_CLIENT_CACHE: dict[str, genai.Client] = {}


def _get_client(api_version: str | None = None) -> genai.Client:
    """Mengambil atau membuat instance genai.Client dengan timeout dan api_version terkonfigurasi."""
    cache_key = api_version or "default"
    if cache_key not in _CLIENT_CACHE:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise ValueError("GEMINI_API_KEY belum diatur di file .env.")
        http_opts = (
            types.HttpOptions(timeout=25000, api_version=api_version)
            if api_version
            else types.HttpOptions(timeout=25000)
        )
        _CLIENT_CACHE[cache_key] = genai.Client(api_key=api_key, http_options=http_opts)
    return _CLIENT_CACHE[cache_key]


client: genai.Client | None = None
try:
    if os.getenv("GEMINI_API_KEY", "").strip():
        client = _get_client()
except Exception:
    client = None

SYSTEM_PROMPT_NATURAL = f"""
Kamu adalah asisten belajar mahasiswa S1 Akuntansi ({os.getenv('NAMA_MAHASISWA', 'Mahasiswa')}, NPM {os.getenv('NPM', '-')}, Kelas {os.getenv('KELAS', '-')}).
Gunakan gaya bahasa Indonesia akademik yang natural, jelas, mengalir, dan logis seperti tulisan mahasiswa pada umumnya.
Hindari frasa klise buatan AI seperti "Dalam era digital yang terus berkembang", "Kesimpulannya adalah", atau penggunaan bullet point berlebihan jika diminta menjawab dalam bentuk paragraf.
"""

SYSTEM_PROMPT_KUIS_CEPAT = (
    "Kamu asisten kuis akademik. Berikan HANYA jawaban akhir yang paling tepat sesuai instruksi "
    "tanpa kalimat pembuka, tanpa alasan, dan tanpa penjelasan tambahan."
)

_STICKY_TARGET: tuple[str, str | None] | None = None
_STICKY_TS: float = 0.0


def _import_opsional(nama_modul: str) -> Any | None:
    """Mengimpor modul opsional secara dinamis agar tidak memicu false warning Pylance."""
    try:
        return importlib.import_module(nama_modul)
    except ImportError:
        return None


def ekstrak_teks_pdf(sumber: str | bytes) -> str:
    """Mengekstrak teks dari file PDF lokal atau bytes menggunakan PyMuPDF (fitz) atau pypdf."""
    teks_halaman: list[str] = []

    # 1. Coba PyMuPDF (fitz) jika terpasang di environment
    fitz = _import_opsional("fitz")
    if fitz is not None:
        try:
            doc = fitz.open(stream=sumber, filetype="pdf") if isinstance(sumber, bytes) else fitz.open(sumber)
            for page in doc:
                t = page.get_text()
                if t:
                    teks_halaman.append(t)
            doc.close()
            if teks_halaman:
                return "\n".join(teks_halaman).strip()
        except Exception as e:
            print(f"⚠️ PyMuPDF gagal membaca PDF: {e}")

    # 2. Fallback ke pypdf / PyPDF2
    pypdf_mod = _import_opsional("pypdf") or _import_opsional("PyPDF2")
    if pypdf_mod is not None:
        stream = None
        try:
            stream = BytesIO(sumber) if isinstance(sumber, bytes) else open(sumber, "rb")
            reader = pypdf_mod.PdfReader(stream)
            for page in reader.pages:
                t = page.extract_text()
                if t:
                    teks_halaman.append(t)
            if teks_halaman:
                return "\n".join(teks_halaman).strip()
        except Exception as e:
            print(f"⚠️ pypdf gagal membaca PDF: {e}")
        finally:
            if stream is not None and not isinstance(sumber, bytes):
                stream.close()

    return "\n".join(teks_halaman).strip()


def ekstrak_teks_pptx(sumber: str | bytes) -> str:
    """Mengekstrak teks dari file PPTX lokal atau bytes menggunakan python-pptx."""
    try:
        stream = BytesIO(sumber) if isinstance(sumber, bytes) else sumber
        prs = Presentation(stream)
        teks_slide: list[str] = []
        for slide in prs.slides:
            for shape in slide.shapes:
                if shape.has_text_frame:
                    for paragraph in shape.text_frame.paragraphs:
                        val = paragraph.text.strip()
                        if val:
                            teks_slide.append(val)
        return "\n".join(teks_slide).strip()
    except Exception as e:
        print(f"⚠️ Gagal membaca PPTX: {e}")
        return ""


def _apakah_error_bisa_fallback(err: Exception) -> bool:
    """Menentukan apakah error Gemini API layak dialihkan ke model fallback berikutnya."""
    if isinstance(err, APIError) and err.code in {404, 429, 500, 503, 504}:
        return True
    pesan = str(err).lower()
    kata_kunci = (
        "404",
        "429",
        "500",
        "503",
        "504",
        "not_found",
        "resource_exhausted",
        "unavailable",
        "deadline_exceeded",
        "quota",
        "rate limit",
        "timeout",
    )
    return any(k in pesan for k in kata_kunci)


def panggil_gemini_dengan_fallback(
    prompt: str,
    system_instruction: str = SYSTEM_PROMPT_NATURAL,
    temperature: float = 0.2,
    response_mime_type: str | None = None,
    max_output_tokens: int | None = None,
) -> str:
    """
    Memanggil Gemini dengan sticky-fast model caching dan rantai fallback cepat.
    Jika satu model terbukti merespons sukses, model tersebut diprioritaskan selama 5 menit
    agar soal-soal berikutnya terjawab instan tanpa tertahan model yang sedang 503/429.
    """
    global _STICKY_TARGET, _STICKY_TS

    daftar_dasar: list[tuple[str, str | None]] = [
        ("gemini-3.5-flash-lite", "v1beta"),
        ("gemini-3.1-flash-lite", "v1beta"),
        ("gemini-3.8-flash", None),
        ("gemini-3.5-flash", "v1beta"),
        ("gemini-3.1-pro-preview", "v1beta"),
        ("gemini-4-hydrogen", None),
        ("gemini-3.7-flash", None),
    ]

    now = time.time()
    if _STICKY_TARGET is not None and (now - _STICKY_TS) < 300:
        daftar_target = [_STICKY_TARGET] + [t for t in daftar_dasar if t != _STICKY_TARGET]
    else:
        daftar_target = daftar_dasar

    error_terakhir: Exception | None = None
    total_target = len(daftar_target)

    for percobaan, (nama_model, api_version) in enumerate(daftar_target, start=1):
        try:
            active_client = _get_client(api_version)
            config = types.GenerateContentConfig(
                system_instruction=system_instruction,
                temperature=temperature,
                response_mime_type=response_mime_type,
                max_output_tokens=max_output_tokens,
            )
            response = active_client.models.generate_content(
                model=nama_model,
                contents=prompt,
                config=config,
            )
            teks = (response.text or "").strip()
            if teks:
                _STICKY_TARGET = (nama_model, api_version)
                _STICKY_TS = time.time()
                return teks
            raise RuntimeError(f"Model {nama_model} mengembalikan respons kosong.")
        except Exception as e:
            error_terakhir = e
            if _apakah_error_bisa_fallback(e) and percobaan < total_target:
                model_berikut, ver_berikut = daftar_target[percobaan]
                jeda = 0.4 if ("404" in str(e) or "429" in str(e) or "503" in str(e)) else 1.0
                print(
                    f"⚠️ Kendala {nama_model} ({api_version or 'default'}): {str(e)[:90]}. "
                    f"Beralih cepat ke {model_berikut} ({ver_berikut or 'default'}) [{percobaan}/{total_target}]..."
                )
                time.sleep(jeda)
                continue
            raise

    if error_terakhir is not None:
        raise error_terakhir
    raise RuntimeError("Semua percobaan model Gemini gagal merespons.")


def jawab_pertanyaan_natural(pertanyaan: str, tipe: str = "pilihan_ganda", konteks_materi: str = "") -> str:
    """Menjawab soal PG, Benar/Salah, Isian Singkat, atau Esai secara cepat dengan prompt ringkas."""
    if tipe == "pilihan_ganda":
        instruksi = "Pilih 1 opsi paling tepat. Tulis HANYA teks/huruf opsi yang benar tanpa penjelasan."
        temp = 0.1
        sys_prompt = SYSTEM_PROMPT_KUIS_CEPAT
        max_tok = 64
    elif tipe == "benar_salah":
        instruksi = "Tulis HANYA kata 'Benar' atau 'Salah' (atau 'True'/'False')."
        temp = 0.1
        sys_prompt = SYSTEM_PROMPT_KUIS_CEPAT
        max_tok = 16
    elif tipe == "isian_singkat":
        instruksi = "Jawab dengan 1-3 kata/angka inti saja tanpa kalimat pengantar."
        temp = 0.1
        sys_prompt = SYSTEM_PROMPT_KUIS_CEPAT
        max_tok = 48
    else:  # esai
        instruksi = "Jawab esai secara ringkas, jelas, dan natural (1-2 paragraf padat)."
        temp = 0.45
        sys_prompt = SYSTEM_PROMPT_NATURAL
        max_tok = 450

    potongan_konteks = (konteks_materi or "").strip()[:2000]
    prompt_lengkap = f"Konteks:\n{potongan_konteks}\n\n" if potongan_konteks else ""
    prompt_lengkap += f"{instruksi}\n{pertanyaan.strip()}"

    return panggil_gemini_dengan_fallback(
        prompt=prompt_lengkap,
        system_instruction=sys_prompt,
        temperature=temp,
        max_output_tokens=max_tok,
    )


def jawab_batch_soal_kuis(daftar_soal: list[dict[str, Any]], konteks_materi: str = "") -> dict[int, str]:
    """
    Menjawab banyak soal dalam 1 halaman kuis sekaligus dalam 1 kali request API JSON
    untuk mempercepat pengerjaan multi-soal secara drastis.
    Input daftar_soal: [{"no": 1, "tipe": "pilihan_ganda"|"benar_salah"|"isian_singkat"|"esai", "pertanyaan": "...", "opsi": [...]}]
    Mengembalikan dict {no_soal: jawaban_str}.
    """
    if not daftar_soal:
        return {}
    if len(daftar_soal) == 1:
        item = daftar_soal[0]
        no = int(item.get("no", item.get("id", 1)))
        opsi_list = item.get("opsi") or []
        teks_q = item["pertanyaan"]
        if opsi_list:
            teks_q += "\nPilihan:\n" + "\n".join(opsi_list)
        return {no: jawab_pertanyaan_natural(teks_q, tipe=item.get("tipe", "pilihan_ganda"), konteks_materi=konteks_materi)}

    potongan_konteks = (konteks_materi or "").strip()[:2200]
    blok_item: list[str] = []
    for idx_s, s in enumerate(daftar_soal, start=1):
        no = int(s.get("no", s.get("id", idx_s)))
        tipe = s.get("tipe", "pilihan_ganda")
        q = s.get("pertanyaan", "").strip()
        opsi = s.get("opsi") or []
        opsi_str = ("\nPilihan:\n" + "\n".join(opsi)) if opsi else ""
        blok_item.append(f"[{no}] ({tipe}) {q}{opsi_str}")

    prompt = (
        (f"Konteks Materi:\n{potongan_konteks}\n\n" if potongan_konteks else "")
        + "Jawab seluruh soal berikut dalam format JSON murni dengan key nomor soal (string) dan value jawaban langsung.\n"
        + "- Untuk pilihan_ganda: tulis teks opsi yang benar persis seperti pilihannya.\n"
        + "- Untuk benar_salah: tulis 'Benar' atau 'Salah'.\n"
        + "- Untuk isian_singkat: tulis 1-3 kata/angka inti.\n"
        + "- Untuk esai: tulis jawaban ringkas 2-4 kalimat.\n\n"
        + "\n\n".join(blok_item)
        + '\n\nContoh format output JSON: {"1": "a. Jawaban", "2": "Benar"}'
    )

    hasil_map: dict[int, str] = {}
    try:
        resp = panggil_gemini_dengan_fallback(
            prompt=prompt,
            system_instruction=SYSTEM_PROMPT_KUIS_CEPAT,
            temperature=0.1,
            response_mime_type="application/json",
        )
        data_json = _ekstrak_json_dari_respons(resp)
        for k, v in data_json.items():
            digits = re.findall(r"\d+", str(k))
            if digits and str(v).strip():
                hasil_map[int(digits[0])] = str(v).strip()
    except Exception as e:
        print(f"⚠️ Batch API gagal ({e}), beralih ke pengisian per nomor yang belum terjawab...")

    # Pastikan setiap soal memiliki jawaban (fallback per nomor bila ada yang terlewat di batch)
    for idx_s, s in enumerate(daftar_soal, start=1):
        no = int(s.get("no", s.get("id", idx_s)))
        if no not in hasil_map or not hasil_map[no]:
            opsi_list = s.get("opsi") or []
            teks_q = s["pertanyaan"]
            if opsi_list:
                teks_q += "\nPilihan:\n" + "\n".join(opsi_list)
            hasil_map[no] = jawab_pertanyaan_natural(
                teks_q,
                tipe=s.get("tipe", "pilihan_ganda"),
                konteks_materi=konteks_materi,
            )

    return hasil_map


def _ekstrak_json_dari_respons(teks_respons: str) -> dict[str, Any]:
    """Membersihkan wrapper markdown dan mengekstrak objek JSON dari respons model AI."""
    teks = teks_respons.strip()
    teks = re.sub(r"^```(?:json)?\s*", "", teks, flags=re.IGNORECASE)
    teks = re.sub(r"\s*```$", "", teks)
    teks = teks.strip()

    try:
        hasil = json.loads(teks)
        if isinstance(hasil, dict):
            return hasil
    except json.JSONDecodeError:
        pass

    awal = teks.find("{")
    akhir = teks.rfind("}")
    if awal != -1 and akhir > awal:
        potongan = teks[awal : akhir + 1]
        hasil = json.loads(potongan)
        if isinstance(hasil, dict):
            return hasil

    raise ValueError(f"Respons AI bukan JSON objek yang valid: {teks[:200]}")


def susun_materi_dokumen(
    instruksi_tugas: str,
    format_file: str,
    konteks_materi: str = "",
    catatan_revisi: str = "",
) -> dict[str, Any]:
    """Menyusun struktur konten PDF/DOCX/XLSX/PPTX dengan gaya bahasa mahasiswa natural dan konteks modul dosen."""
    konteks_teks = ""
    if konteks_materi:
        konteks_teks = (
            "\n=== KONTEKS MATERI / MODUL DOSEN UNTUK TUGAS INI ===\n"
            f"{konteks_materi}\n"
            "====================================================\n"
        )

    npm = os.getenv("NPM", "mahasiswa")
    kelas = os.getenv("KELAS", "kelas")

    fmt = (format_file or "pdf").strip().lower()
    if fmt == "pptx":
        prompt = f"""
        Berdasarkan instruksi tugas berikut dan materi modul dosen terlampir, susun materi presentasi (5-6 slide) dalam format JSON murni.
        {konteks_teks}
        Instruksi Tugas:
        {instruksi_tugas}

        Format output WAJIB JSON valid seperti ini tanpa markdown ```json:
        {{
            "judul_file": "Tugas_Presentasi_{npm}.pptx",
            "slides": [
                {{"judul": "Judul Utama Presentasi", "poin": ""}},
                {{"judul": "Latar Belakang / Pendahuluan", "poin": "- Poin 1\\n- Poin 2\\n- Poin 3"}},
                {{"judul": "Pembahasan Utama", "poin": "- Poin analisis 1\\n- Poin analisis 2"}}
            ]
        }}
        """
    elif fmt == "docx":
        prompt = f"""
        Berdasarkan instruksi tugas berikut dan materi modul dosen terlampir, susun draf dokumen Word terstruktur dalam format JSON murni.
        {konteks_teks}
        Instruksi Tugas:
        {instruksi_tugas}

        Format output WAJIB JSON valid seperti ini tanpa markdown ```json:
        {{
            "judul_dokumen": "Judul Tugas yang Relevan",
            "nama_file": "Tugas_{npm}_{kelas}.docx",
            "sub_bagian": [
                {{"judul": "1. Pendahuluan", "isi": "Paragraf pendahuluan yang natural dan relevan..."}},
                {{"judul": "2. Pembahasan", "isi": "Paragraf analisis mendalam berbasis materi dosen..."}},
                {{"judul": "3. Kesimpulan", "isi": "Ringkasan kesimpulan yang jelas..."}}
            ],
            "isi_lengkap": "Teks lengkap gabungan jika diperlukan."
        }}
        """
    elif fmt == "xlsx":
        prompt = f"""
        Berdasarkan instruksi tugas berikut dan materi modul dosen terlampir, susun data spreadsheet Excel dengan rumus Excel sungguhan dalam format JSON murni.
        CATATAN PENTING KOORDINAT SEL:
        - Baris 1 = Judul dokumen, Baris 2 = Identitas mahasiswa, Baris 3 = Kosong, Baris 4 = Header tabel (Kolom A, B, C, ...).
        - Baris data PERTAMA dimulai di Baris 5 (misalnya A5, B5, C5...).
        - Gunakan rumus Excel sungguhan diawali '=' seperti =B5*C5, =SUM(D5:D8), =AVERAGE(B5:B8) pada kolom hasil/ringkasan dengan koordinat baris yang tepat.
        {konteks_teks}
        Instruksi Tugas:
        {instruksi_tugas}

        Format output WAJIB JSON valid seperti ini tanpa markdown ```json:
        {{
            "judul_dokumen": "Judul Spreadsheet Tugas",
            "nama_file": "Tugas_{npm}_{kelas}.xlsx",
            "sheets": [
                {{
                    "nama": "Analisis_Data",
                    "headers": ["No", "Komponen", "Nilai A", "Nilai B", "Total"],
                    "rows": [
                        [1, "Item 1", 100, 200, "=C5+D5"],
                        [2, "Item 2", 150, 250, "=C6+D6"]
                    ],
                    "summary_row": ["", "TOTAL", "=SUM(C5:C6)", "=SUM(D5:D6)", "=SUM(E5:E6)"]
                }}
            ]
        }}
        """
    else:
        prompt = f"""
        Berdasarkan instruksi tugas berikut dan materi modul dosen terlampir, susun draf jawaban makalah/tugas tertulis dalam format JSON murni.
        {konteks_teks}
        Instruksi Tugas:
        {instruksi_tugas}

        Format output WAJIB JSON valid seperti ini tanpa markdown ```json:
        {{
            "judul_dokumen": "Judul Tugas yang Relevan",
            "nama_file": "Tugas_{npm}_{kelas}.pdf",
            "isi_lengkap": "Paragraf pembahasan lengkap yang mengalir natural seperti tulisan mahasiswa..."
        }}
        """

    if catatan_revisi:
        prompt += f"\n\nINSTRUKSI REVISI PENGGUNA (WAJIB DIIKUTI):\n{catatan_revisi.strip()}\n"

    teks_respons = panggil_gemini_dengan_fallback(
        prompt=prompt,
        system_instruction=SYSTEM_PROMPT_NATURAL,
        temperature=0.45,
        response_mime_type="application/json",
    )
    return _ekstrak_json_dari_respons(teks_respons)


def _bersihkan_teks_latin1(teks: str) -> str:
    """Mengonversi karakter Unicode typographic agar aman dicetak font Helvetica (Latin-1) FPDF."""
    peta_karakter = {
        "\u2014": "-",
        "\u2013": "-",
        "\u2212": "-",
        "\u201c": '"',
        "\u201d": '"',
        "\u2018": "'",
        "\u2019": "'",
        "\u2022": "-",
        "\u2026": "...",
        "\u00a0": " ",
    }
    hasil = teks or ""
    for src, dst in peta_karakter.items():
        hasil = hasil.replace(src, dst)
    return hasil.encode("latin-1", "replace").decode("latin-1")


def _sanitasi_nama_file(nama_file: str, ekstensi_wajib: str) -> str:
    """Membersihkan nama file dari karakter terlarang OS Windows dan memastikan ekstensinya sesuai."""
    dasar = os.path.basename((nama_file or "").strip())
    dasar = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", dasar).strip(". ")
    if not dasar:
        dasar = f"Tugas_{os.getenv('NPM', 'VClass')}"
    if not dasar.lower().endswith(ekstensi_wajib.lower()):
        dasar = f"{dasar}{ekstensi_wajib}"
    return dasar


def buat_pdf_tugas(judul: str, isi_teks: str, nama_file: str) -> str:
    """Membuat file PDF rapi lengkap dengan identitas mahasiswa."""
    os.makedirs("output", exist_ok=True)
    pdf = FPDF()
    pdf.add_page()
    pdf.set_auto_page_break(auto=True, margin=15)

    judul_aman = _bersihkan_teks_latin1(judul or "Tugas Kuliah")
    pdf.set_font("Helvetica", "B", 14)
    pdf.multi_cell(0, 8, judul_aman, new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
    pdf.ln(3)

    pdf.set_font("Helvetica", "", 10)
    identitas = _bersihkan_teks_latin1(
        f"Nama: {os.getenv('NAMA_MAHASISWA', '-')} | "
        f"NPM: {os.getenv('NPM', '-')} | "
        f"Kelas: {os.getenv('KELAS', '-')} | "
        f"Absen: {os.getenv('ABSEN', '-')}"
    )
    pdf.multi_cell(0, 7, identitas, new_x=XPos.LMARGIN, new_y=YPos.NEXT, align="C")
    pdf.line(10, pdf.get_y() + 1, 200, pdf.get_y() + 1)
    pdf.ln(8)

    pdf.set_font("Helvetica", "", 11)
    teks_aman = _bersihkan_teks_latin1(isi_teks)
    pdf.multi_cell(0, 7, teks_aman)

    nama_aman = _sanitasi_nama_file(nama_file, ".pdf")
    output_path = os.path.join("output", nama_aman)
    pdf.output(output_path)
    return output_path


def _atur_teks_shape(shape: Any, teks_baru: str):
    """Mengganti teks pada shape PPTX sambil mempertahankan styling font paragraf pertama bila tersedia."""
    tf = shape.text_frame
    if tf.paragraphs and tf.paragraphs[0].runs:
        p0 = tf.paragraphs[0]
        font_src = p0.runs[0].font
        font_name = font_src.name
        font_size = font_src.size
        font_bold = font_src.bold
        try:
            font_color = font_src.color.rgb if font_src.color and font_src.color.type == 1 else None
        except Exception:
            font_color = None

        tf.clear()
        baris_list = str(teks_baru).splitlines() or [""]
        for idx_baris, baris in enumerate(baris_list):
            p = tf.paragraphs[0] if idx_baris == 0 else tf.add_paragraph()
            run = p.add_run()
            run.text = baris
            if font_name:
                run.font.name = font_name
            if font_size:
                run.font.size = font_size
            if font_bold is not None:
                run.font.bold = font_bold
            if font_color is not None:
                run.font.color.rgb = font_color
    else:
        shape.text = str(teks_baru)


def _ambil_shape_teks_berisi(slide: Any) -> list[Any]:
    """Mengambil shape ber-text_frame yang memiliki teks awal pada slide (diurutkan dari atas ke bawah)."""
    kandidat = [sh for sh in slide.shapes if sh.has_text_frame and (sh.text or "").strip()]
    return sorted(kandidat, key=lambda sh: (sh.top, sh.left))


def buat_pptx_dari_template(template_path: str, data_slides: list[dict[str, Any]], nama_file: str) -> str:
    """Mengisi template PPTX (baik berbasis placeholder maupun textbox bebas) dengan materi dan identitas mahasiswa."""
    os.makedirs("output", exist_ok=True)
    prs = Presentation(template_path)

    identitas_singkat = (
        f"{os.getenv('NAMA_MAHASISWA', '-')} ({os.getenv('NPM', '-')})\n"
        f"Kelas {os.getenv('KELAS', '-')} - Absen {os.getenv('ABSEN', '-')}"
    )

    if len(prs.slides) > 0:
        slide_judul = prs.slides[0]
        judul_utama = str(data_slides[0].get("judul", "Tugas Presentasi")) if data_slides else "Tugas Presentasi"
        if slide_judul.shapes.title or len(slide_judul.placeholders) > 0:
            if slide_judul.shapes.title:
                slide_judul.shapes.title.text = judul_utama
            if len(slide_judul.placeholders) > 1:
                slide_judul.placeholders[1].text = identitas_singkat
        else:
            teks_shapes = _ambil_shape_teks_berisi(slide_judul)
            if len(teks_shapes) >= 3:
                _atur_teks_shape(teks_shapes[0], "TUGAS KULIAH - S1 AKUNTANSI")
                _atur_teks_shape(teks_shapes[1], judul_utama)
                _atur_teks_shape(teks_shapes[2], identitas_singkat)
                for extra in teks_shapes[3:]:
                    _atur_teks_shape(extra, "")
            elif len(teks_shapes) == 2:
                _atur_teks_shape(teks_shapes[0], judul_utama)
                _atur_teks_shape(teks_shapes[1], identitas_singkat)
            elif len(teks_shapes) == 1:
                _atur_teks_shape(teks_shapes[0], f"{judul_utama}\n\n{identitas_singkat}")

    # Deteksi apakah slide terakhir template adalah slide penutup ("TERIMA KASIH")
    indeks_penutup = None
    slide_id_penutup = None
    if len(prs.slides) > 1:
        teks_akhir = " ".join(sh.text for sh in _ambil_shape_teks_berisi(prs.slides[-1])).lower()
        if "terima kasih" in teks_akhir or "thank you" in teks_akhir:
            indeks_penutup = len(prs.slides) - 1
            slide_id_penutup = prs.slides._sldIdLst[indeks_penutup]
            for sh in _ambil_shape_teks_berisi(prs.slides[-1]):
                t_low = sh.text.lower()
                if "terima kasih" not in t_low and "thank you" not in t_low:
                    _atur_teks_shape(sh, identitas_singkat.replace("\n", " | "))

    materi_slides = data_slides[1:]
    tambah_slide_baru = False
    for idx, materi in enumerate(materi_slides, start=1):
        judul_slide = str(materi.get("judul", f"Pembahasan {idx}"))
        poin_val = materi.get("poin", "")
        if isinstance(poin_val, list):
            poin_val = "\n".join(str(p) for p in poin_val)
        poin_teks = str(poin_val)

        # Hindari menimpa slide penutup; tambahkan slide baru jika materi melebihi slot template
        target_slot_habis = idx >= len(prs.slides) or (indeks_penutup is not None and idx >= indeks_penutup)
        if not target_slot_habis:
            slide = prs.slides[idx]
        else:
            tambah_slide_baru = True
            layout_idx = 1 if len(prs.slide_layouts) > 1 else 0
            slide = prs.slides.add_slide(prs.slide_layouts[layout_idx])

        if slide.shapes.title or len(slide.placeholders) > 1:
            if slide.shapes.title:
                slide.shapes.title.text = judul_slide
            if len(slide.placeholders) > 1:
                slide.placeholders[1].text = poin_teks
        else:
            teks_shapes = _ambil_shape_teks_berisi(slide)
            if teks_shapes:
                header_shape = teks_shapes[0]
                _atur_teks_shape(header_shape, f"{idx:02d} | {judul_slide}")
                body_shapes = teks_shapes[1:]
                if body_shapes:
                    # Pilih area konten terluas untuk isi materi, dan kosongkan sisa teks dummy template
                    utama = max(body_shapes, key=lambda sh: sh.width * sh.height)
                    _atur_teks_shape(utama, poin_teks)
                    for sisa in body_shapes:
                        if sisa is not utama:
                            _atur_teks_shape(sisa, "")

    # Pastikan slide penutup tetap berada di urutan paling akhir jika ada slide tambahan
    if tambah_slide_baru and slide_id_penutup is not None:
        prs.slides._sldIdLst.remove(slide_id_penutup)
        prs.slides._sldIdLst.append(slide_id_penutup)

    nama_aman = _sanitasi_nama_file(nama_file, ".pptx")
    output_path = os.path.join("output", nama_aman)
    prs.save(output_path)
    return output_path


def buat_docx_tugas(
    judul: str,
    isi_teks: str,
    nama_file: str,
    sub_bagian: list[dict[str, Any]] | None = None,
) -> str:
    """Membuat dokumen Word (.docx) rapi dengan judul, identitas mahasiswa, dan isi terstruktur."""
    os.makedirs("output", exist_ok=True)
    doc = Document()

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Calibri"
    normal_style.font.size = Pt(11)

    p_judul = doc.add_paragraph()
    p_judul.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run_judul = p_judul.add_run((judul or "Tugas Kuliah").strip())
    run_judul.bold = True
    run_judul.font.size = Pt(14)

    identitas = (
        f"Nama: {os.getenv('NAMA_MAHASISWA', '-')} | "
        f"NPM: {os.getenv('NPM', '-')} | "
        f"Kelas: {os.getenv('KELAS', '-')} | "
        f"Absen: {os.getenv('ABSEN', '-')}"
    )
    p_id = doc.add_paragraph()
    p_id.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run_id = p_id.add_run(identitas)
    run_id.font.size = Pt(10)

    doc.add_paragraph("─" * 50)

    if sub_bagian and isinstance(sub_bagian, list):
        for bag in sub_bagian:
            if not isinstance(bag, dict):
                continue
            sub_judul = str(bag.get("judul", "")).strip()
            sub_isi = str(bag.get("isi", "")).strip()
            if sub_judul:
                doc.add_heading(sub_judul, level=2)
            for paragraf in sub_isi.split("\n"):
                baris = paragraf.strip()
                if not baris:
                    continue
                if baris.startswith(("- ", "* ")):
                    doc.add_paragraph(baris[2:].strip(), style="List Bullet")
                else:
                    doc.add_paragraph(baris)
    else:
        for baris_raw in (isi_teks or "").splitlines():
            baris = baris_raw.strip()
            if not baris:
                continue
            if baris.startswith("### "):
                doc.add_heading(baris[4:].strip(), level=3)
            elif baris.startswith("## "):
                doc.add_heading(baris[3:].strip(), level=2)
            elif baris.startswith("# "):
                doc.add_heading(baris[2:].strip(), level=1)
            elif baris.startswith(("- ", "* ")):
                doc.add_paragraph(baris[2:].strip(), style="List Bullet")
            else:
                doc.add_paragraph(baris)

    nama_aman = _sanitasi_nama_file(nama_file, ".docx")
    output_path = os.path.join("output", nama_aman)
    doc.save(output_path)
    return output_path


def buat_xlsx_tugas(
    judul: str,
    sheets: list[dict[str, Any]],
    nama_file: str,
) -> str:
    """Membuat workbook Excel (.xlsx) dengan styling tabel dan dukungan rumus Excel sungguhan (=SUM, dll.)."""
    os.makedirs("output", exist_ok=True)
    wb = Workbook()
    # Hapus sheet default setelah sheet baru dibuat
    sheet_list = sheets if sheets else [{"nama": "Data", "headers": ["Keterangan", "Nilai"], "rows": [["Data Kosong", 0]]}]

    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    summary_fill = PatternFill(start_color="E8EEF5", end_color="E8EEF5", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    title_font = Font(bold=True, size=13, color="1F4E78")
    bold_font = Font(bold=True, size=10)
    thin_side = Side(style="thin", color="BFBFBF")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    for idx_sheet, sh_data in enumerate(sheet_list):
        raw_name = str(sh_data.get("nama") or f"Sheet{idx_sheet + 1}")
        clean_name = re.sub(r'[\\/*?:\[\]]', "_", raw_name).strip()[:31] or f"Sheet{idx_sheet + 1}"
        ws = wb.active if idx_sheet == 0 else wb.create_sheet(title=clean_name)
        if idx_sheet == 0:
            ws.title = clean_name

        headers = list(sh_data.get("headers") or [])
        rows = list(sh_data.get("rows") or [])
        summary_row = sh_data.get("summary_row")
        num_cols = max(len(headers), max((len(r) for r in rows), default=1), 2)

        # Baris 1: Judul
        ws.cell(row=1, column=1, value=judul or clean_name).font = title_font
        if num_cols > 1:
            ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=num_cols)

        # Baris 2: Identitas mahasiswa
        identitas = (
            f"Nama: {os.getenv('NAMA_MAHASISWA', '-')} | "
            f"NPM: {os.getenv('NPM', '-')} | "
            f"Kelas: {os.getenv('KELAS', '-')} | "
            f"Absen: {os.getenv('ABSEN', '-')}"
        )
        ws.cell(row=2, column=1, value=identitas).font = Font(italic=True, size=10)
        if num_cols > 1:
            ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=num_cols)

        # Baris 4: Header
        if headers:
            for col_idx, h_val in enumerate(headers, start=1):
                c = ws.cell(row=4, column=col_idx, value=str(h_val))
                c.fill = header_fill
                c.font = header_font
                c.alignment = Alignment(horizontal="center", vertical="center")
                c.border = cell_border

        # Baris 5+: Data
        current_row = 5
        for row_vals in rows:
            for col_idx, val in enumerate(row_vals, start=1):
                cell = ws.cell(row=current_row, column=col_idx, value=val)
                cell.border = cell_border
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    cell.number_format = "#,##0.##"
                elif isinstance(val, str) and val.startswith("="):
                    cell.number_format = "#,##0.##"
            current_row += 1

        if isinstance(summary_row, list) and summary_row:
            for col_idx, val in enumerate(summary_row, start=1):
                cell = ws.cell(row=current_row, column=col_idx, value=val)
                cell.fill = summary_fill
                cell.font = bold_font
                cell.border = cell_border
                if isinstance(val, (int, float)) or (isinstance(val, str) and val.startswith("=")):
                    cell.number_format = "#,##0.##"

        # Auto-lebar kolom
        for col_idx in range(1, num_cols + 1):
            col_letter = get_column_letter(col_idx)
            max_len = 10
            for r_idx in range(4, current_row + 1):
                val = ws.cell(row=r_idx, column=col_idx).value
                if val is not None:
                    max_len = max(max_len, min(len(str(val)) + 3, 45))
            ws.column_dimensions[col_letter].width = max_len

    nama_aman = _sanitasi_nama_file(nama_file, ".xlsx")
    output_path = os.path.join("output", nama_aman)
    wb.save(output_path)
    return output_path


def deteksi_format_dokumen(instruksi_tugas: str, judul: str = "") -> str:
    """Router penentu format dokumen otomatis (xlsx / pptx / docx / pdf) berdasarkan teks instruksi."""
    gabung = f"{judul or ''} {instruksi_tugas or ''}".lower()

    if any(k in gabung for k in ("excel", ".xlsx", "spreadsheet", "neraca", "jurnal", "laba rugi", "tabel perhitungan", "kasus angka", "rumus")):
        return "xlsx"
    if any(k in gabung for k in ("ppt", ".pptx", "powerpoint", "presentasi", "slide", "deck")):
        return "pptx"
    if any(k in gabung for k in ("word", ".docx", "dokumen word", "ms word")):
        return "docx"
    return "pdf"


def generate_dokumen_tugas(
    instruksi_tugas: str,
    format_file: str = "auto",
    konteks_materi: str = "",
    judul: str = "",
    template_pptx: str = "templates/template_kuliah.pptx",
    catatan_revisi: str = "",
) -> tuple[str, str, dict[str, Any]]:
    """Router terpadu untuk menyusun konten via Gemini dan merender file PDF, DOCX, XLSX, atau PPTX."""
    fmt = (format_file or "auto").strip().lower()
    if fmt == "auto":
        fmt = deteksi_format_dokumen(instruksi_tugas, judul=judul)
    if fmt not in {"pdf", "docx", "xlsx", "pptx"}:
        fmt = "pdf"

    if fmt == "pptx" and not os.path.exists(template_pptx):
        raise FileNotFoundError(f"Template PPTX tidak ditemukan: {template_pptx}")

    data_konten = susun_materi_dokumen(
        instruksi_tugas,
        fmt,
        konteks_materi=konteks_materi,
        catatan_revisi=catatan_revisi,
    )

    if fmt == "pptx":
        file_hasil = buat_pptx_dari_template(
            template_pptx,
            data_konten.get("slides") or [],
            str(data_konten.get("judul_file") or f"Tugas_{os.getenv('NPM', 'VClass')}.pptx"),
        )
    elif fmt == "docx":
        file_hasil = buat_docx_tugas(
            str(data_konten.get("judul_dokumen") or judul or "Tugas Kuliah"),
            str(data_konten.get("isi_lengkap") or ""),
            str(data_konten.get("nama_file") or f"Tugas_{os.getenv('NPM', 'VClass')}.docx"),
            sub_bagian=data_konten.get("sub_bagian"),
        )
    elif fmt == "xlsx":
        file_hasil = buat_xlsx_tugas(
            str(data_konten.get("judul_dokumen") or judul or "Tugas Spreadsheet"),
            list(data_konten.get("sheets") or []),
            str(data_konten.get("nama_file") or f"Tugas_{os.getenv('NPM', 'VClass')}.xlsx"),
        )
    else:
        file_hasil = buat_pdf_tugas(
            str(data_konten.get("judul_dokumen") or judul or "Tugas Kuliah"),
            str(data_konten.get("isi_lengkap") or ""),
            str(data_konten.get("nama_file") or f"Tugas_{os.getenv('NPM', 'VClass')}.pdf"),
        )

    return file_hasil, fmt, data_konten
