import json
import os
import shutil
import threading
import time
from typing import Any

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright

load_dotenv()
os.makedirs("output", exist_ok=True)
os.makedirs("templates", exist_ok=True)

VCLASS_DASHBOARD = "https://v-class.gunadarma.ac.id/my/"
SESSION_FILE = "session.json"
LEGACY_SESSION_FILE = "session_state.json"
CHAT_MESSAGES_FILE = "output/chat_messages.json"
COLLAPSED_OLD_MESSAGES_FILE = "output/collapsed_old_messages.json"

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
VIDEO_EXTENSIONS = {".mp4", ".webm", ".mkv", ".avi", ".mov"}
AUDIO_EXTENSIONS = {".mp3", ".wav", ".ogg", ".m4a"}
MEDIA_EXTENSIONS = IMAGE_EXTENSIONS | VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

_MSG_LOCK = threading.Lock()
_PENDING_MEDIA_LOCK = threading.Lock()
_PENDING_MEDIA: dict[str, dict[str, str]] = {}
_LIVE_STREAM_TOGGLE_HANDLER: Any = None

# HTTP Connection Pooling untuk mempercepat request ke Telegram API
TELEGRAM_HTTP = requests.Session()


def set_live_stream_toggle_handler(handler_fn: Any):
    """Mendaftarkan callback pengaktif/penonaktif Live Stream Layar pada LivePreviewMonitor aktif."""
    global _LIVE_STREAM_TOGGLE_HANDLER
    _LIVE_STREAM_TOGGLE_HANDLER = handler_fn


def muat_session_file() -> str | None:
    """Mengembalikan path file sesi Playwright yang tersedia (session.json atau fallback legacy)."""
    if os.path.exists(SESSION_FILE):
        return SESSION_FILE
    if os.path.exists(LEGACY_SESSION_FILE):
        try:
            shutil.copy2(LEGACY_SESSION_FILE, SESSION_FILE)
            return SESSION_FILE
        except Exception:
            return LEGACY_SESSION_FILE
    return None


def simpan_session_context(context: Any) -> str:
    """Menyimpan storage_state Playwright terbaru ke session.json (dan sinkronisasi ke legacy bila ada)."""
    context.storage_state(path=SESSION_FILE)
    if os.path.exists(LEGACY_SESSION_FILE):
        try:
            shutil.copy2(SESSION_FILE, LEGACY_SESSION_FILE)
        except Exception:
            pass
    return SESSION_FILE


# ==============================================================================
# PELACAK MESSAGE ID & FITUR CLEAN CHAT (/clear)
# ==============================================================================


def _muat_daftar_msg_id() -> list[int]:
    if not os.path.exists(CHAT_MESSAGES_FILE):
        return []
    try:
        with open(CHAT_MESSAGES_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, list):
            return [int(x) for x in data if isinstance(x, (int, str)) and str(x).isdigit()]
    except Exception:
        pass
    return []


def _simpan_daftar_msg_id(daftar: list[int]):
    try:
        os.makedirs(os.path.dirname(CHAT_MESSAGES_FILE) or ".", exist_ok=True)
        unik = sorted(set(daftar))[-600:]
        with open(CHAT_MESSAGES_FILE, "w", encoding="utf-8") as f:
            json.dump(unik, f)
    except Exception:
        pass


def catat_message_id(message_id: int | None):
    """Mencatat message_id yang dikirim/diterima agar dapat dihapus bersih dengan perintah /clear."""
    if not message_id:
        return
    with _MSG_LOCK:
        daftar = _muat_daftar_msg_id()
        if int(message_id) not in daftar:
            daftar.append(int(message_id))
            _simpan_daftar_msg_id(daftar)


def bersihkan_chat_telegram(upto_message_id: int | None = None) -> int:
    """
    Menghapus semua pesan di chat Telegram (/clear) secara hemat kuota API:
    - Menggunakan deleteMessages (batch 100 ID dalam 1 request) untuk semua pesan < 48 jam.
    - Untuk pesan bot lama (> 48 jam) yang belum pernah dikempiskan, mengempiskan isinya sekali
      dan mencatatnya di COLLAPSED_OLD_MESSAGES_FILE agar tidak membebani API pada /clear berikutnya.
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return 0

    with _MSG_LOCK:
        terlacak = set(_muat_daftar_msg_id())

    sudah_kempis: set[int] = set()
    if os.path.exists(COLLAPSED_OLD_MESSAGES_FILE):
        try:
            with open(COLLAPSED_OLD_MESSAGES_FILE, encoding="utf-8") as f:
                sudah_kempis = {int(x) for x in json.load(f)}
        except Exception:
            sudah_kempis = set()

    akhir = int(upto_message_id) if (upto_message_id and int(upto_message_id) > 0) else (max(terlacak) if terlacak else 0)
    kandidat_id = set(terlacak)
    if akhir > 0:
        # Sapu 100 ID terakhir untuk pesan < 48 jam yang mungkin belum terlacak
        for mid in range(max(1, akhir - 100), akhir + 1):
            if mid not in sudah_kempis:
                kandidat_id.add(mid)

    if not kandidat_id:
        return 0

    url_batch_del = f"https://api.telegram.org/bot{token}/deleteMessages"
    url_del = f"https://api.telegram.org/bot{token}/deleteMessage"
    url_edit_txt = f"https://api.telegram.org/bot{token}/editMessageText"
    url_edit_cap = f"https://api.telegram.org/bot{token}/editMessageCaption"

    urut_terbaru = sorted(kandidat_id, reverse=True)
    berhasil = 0

    # 1. Batch deleteMessages per 100 ID (1 request per 100 pesan — bebas flood limit 429)
    for i in range(0, len(urut_terbaru), 100):
        potongan = urut_terbaru[i : i + 100]
        try:
            r = requests.post(
                url_batch_del,
                data={"chat_id": chat_id, "message_ids": json.dumps(potongan)},
                timeout=10,
            ).json()
            if r.get("ok"):
                berhasil += len(potongan)
        except Exception:
            pass

    # 2. Hanya jika belum ada catatan pesan lama yang dikempiskan, sapu pesan lama (1..145) sekali saja
    if not sudah_kempis and akhir > 0:
        batas_lama = min(145, akhir)
        for mid in range(1, batas_lama + 1):
            try:
                res = requests.post(url_del, data={"chat_id": chat_id, "message_id": mid}, timeout=5).json()
                if res.get("ok"):
                    sudah_kempis.add(mid)
                    continue
                desc = str(res.get("description", "")).lower()
                if "can't be deleted for everyone" in desc:
                    r_txt = requests.post(url_edit_txt, data={"chat_id": chat_id, "message_id": mid, "text": "·"}, timeout=5).json()
                    if not r_txt.get("ok"):
                        requests.post(url_edit_cap, data={"chat_id": chat_id, "message_id": mid, "caption": ""}, timeout=5)
                        # Ganti gambar/file lama >48 jam dengan 1x1 pixel gelap agar tidak memakan ruang layar
                        tiny_png = (
                            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
                            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc`\x18\x19"
                            b"\x00\x00\x00<\x00\x1d\xd2\x04\x16\x00\x00\x00\x00IEND\xaeB`\x82"
                        )
                        requests.post(
                            f"https://api.telegram.org/bot{token}/editMessageMedia",
                            data={
                                "chat_id": chat_id,
                                "message_id": mid,
                                "media": json.dumps({"type": "photo", "media": "attach://p", "caption": ""}),
                            },
                            files={"p": ("tiny.png", tiny_png, "image/png")},
                            timeout=8,
                        )
                sudah_kempis.add(mid)
            except Exception:
                pass
        try:
            with open(COLLAPSED_OLD_MESSAGES_FILE, "w", encoding="utf-8") as f:
                json.dump(sorted(sudah_kempis), f)
        except Exception:
            pass

    with _MSG_LOCK:
        _simpan_daftar_msg_id([])

    for fname in os.listdir("output"):
        if fname.startswith("preview_kuis_") and fname.endswith(".webm"):
            try:
                os.remove(os.path.join("output", fname))
            except Exception:
                pass

    return max(berhasil, len(terlacak))


# ==============================================================================
# PERMISSION GATE UNTUK MEDIA PREVIEW (PNG/JPEG, MP4/WebM, MP3/WAV)
# ==============================================================================


def _kategori_media(file_path: str) -> str | None:
    ext = os.path.splitext(file_path)[1].lower()
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    if ext in AUDIO_EXTENSIONS:
        return "audio"
    return None


def simpan_media_tertunda(file_path: str, caption: str = "") -> str | None:
    """Menyimpan file media (image/video/audio) ke antrean izin preview tanpa langsung mengirimkannya."""
    if not file_path or not os.path.exists(file_path):
        return None
    kategori = _kategori_media(file_path)
    if not kategori:
        return None
    with _PENDING_MEDIA_LOCK:
        _PENDING_MEDIA[kategori] = {"path": file_path, "caption": caption}
        _PENDING_MEDIA["latest"] = {"path": file_path, "caption": caption, "kategori": kategori}
    return kategori


def ambil_status_media_tertunda() -> dict[str, dict[str, str]]:
    with _PENDING_MEDIA_LOCK:
        return dict(_PENDING_MEDIA)


def hapus_media_tertunda(kategori: str | None = None):
    with _PENDING_MEDIA_LOCK:
        if kategori is None:
            _PENDING_MEDIA.clear()
        else:
            _PENDING_MEDIA.pop(kategori, None)


def buat_baris_tombol_izin_media(sertakan_video_tertunda: bool = False) -> list[dict[str, str]]:
    """Menyusun baris tombol inline untuk meminta izin user sebelum menampilkan gambar/video/audio."""
    with _PENDING_MEDIA_LOCK:
        ada_img = "image" in _PENDING_MEDIA and os.path.exists(_PENDING_MEDIA["image"]["path"])
        ada_vid = "video" in _PENDING_MEDIA and os.path.exists(_PENDING_MEDIA["video"]["path"])
        ada_aud = "audio" in _PENDING_MEDIA and os.path.exists(_PENDING_MEDIA["audio"]["path"])

    tombol: list[dict[str, str]] = []
    if ada_img:
        tombol.append({"text": "🖼️ Tampilkan Gambar", "callback_data": "ACTION_SHOW_IMAGE"})
    if ada_vid and (sertakan_video_tertunda or not ada_img):
        tombol.append({"text": "🎬 Tampilkan Video", "callback_data": "ACTION_SHOW_VIDEO"})
    if ada_aud:
        tombol.append({"text": "🎵 Tampilkan Audio", "callback_data": "ACTION_SHOW_AUDIO"})
    if tombol:
        tombol.append({"text": "🙈 Tanpa Preview", "callback_data": "ACTION_HIDE_MEDIA"})
    return tombol


def kirim_media_tertunda_sekarang(kategori: str = "latest") -> bool:
    """Mengirimkan file media yang tertunda setelah pengguna menekan tombol izin Tampilkan Preview."""
    with _PENDING_MEDIA_LOCK:
        info = _PENDING_MEDIA.get(kategori) or _PENDING_MEDIA.get("latest")
        if not info:
            return False
        file_path = info.get("path", "")
        caption = info.get("caption", "") or "📎 Preview Media"
        kat_asli = info.get("kategori") or _kategori_media(file_path) or "image"
        _PENDING_MEDIA.pop(kat_asli, None)
        if _PENDING_MEDIA.get("latest", {}).get("path") == file_path:
            _PENDING_MEDIA.pop("latest", None)

    if not file_path or not os.path.exists(file_path):
        return False

    if kat_asli == "image":
        kirim_foto_telegram(caption, file_path, paksa_kirim=True)
        return True
    if kat_asli == "video":
        kirim_video_telegram(caption, file_path, paksa_kirim=True)
        return True
    if kat_asli == "audio":
        _kirim_dokumen_langsung(file_path, caption=caption)
        return True
    return False


# ==============================================================================
# PENGIRIMAN PESAN & MEDIA TELEGRAM
# ==============================================================================


def _post_telegram_text(
    pesan: str,
    reply_markup: dict[str, Any] | None = None,
    parse_mode: str | None = "Markdown",
) -> int | None:
    """Mengirim pesan teks Telegram (opsional dengan inline keyboard) dan mencatat message_id."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("⚠️ Token atau Chat ID Telegram belum diatur di .env.")
        return None

    url_msg = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, Any] = {"chat_id": chat_id, "text": pesan[:4096]}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)

    try:
        res = TELEGRAM_HTTP.post(url_msg, data=payload, timeout=15).json()
        if not res.get("ok") and parse_mode:
            payload.pop("parse_mode", None)
            res = TELEGRAM_HTTP.post(url_msg, data=payload, timeout=15).json()
        if res.get("ok"):
            mid = res.get("result", {}).get("message_id")
            catat_message_id(mid)
            return mid
    except Exception as e:
        print(f"⚠️ Gagal mengirim pesan Telegram: {e}")
    return None


def _kirim_dokumen_langsung(file_path: str, caption: str = "") -> int | None:
    """Mengirim file dokumen ke Telegram secara langsung dan mencatat message_id."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id or not file_path or not os.path.exists(file_path):
        return None
    url_doc = f"https://api.telegram.org/bot{token}/sendDocument"
    data: dict[str, Any] = {"chat_id": chat_id}
    if caption:
        data["caption"] = caption[:1024]
    try:
        with open(file_path, "rb") as f:
            res = TELEGRAM_HTTP.post(url_doc, data=data, files={"document": f}, timeout=45).json()
        if res.get("ok"):
            mid = res.get("result", {}).get("message_id")
            catat_message_id(mid)
            return mid
    except Exception as e:
        print(f"⚠️ Gagal mengirim dokumen ke Telegram: {e}")
    return None


def kirim_notif_telegram(
    pesan: str,
    file_path: str | None = None,
    paksa_kirim_media: bool = False,
) -> int | None:
    """
    Mengirim pesan teks ke Telegram.
    Jika file_path adalah media (PNG/JPEG/MP4/WebM/MP3) dan paksa_kirim_media=False,
    bot meminta izin terlebih dahulu lewat tombol inline agar tidak memenuhi chat dengan file media.
    Jika file_path adalah dokumen tugas (.pdf/.pptx), tetap dikirim atau ditawarkan sesuai alur.
    """
    if file_path and os.path.exists(file_path):
        kategori = _kategori_media(file_path)
        if kategori and not paksa_kirim_media:
            simpan_media_tertunda(file_path, caption=f"📸 Preview: `{os.path.basename(file_path)}`")
            baris_izin = buat_baris_tombol_izin_media(sertakan_video_tertunda=False)
            pesan_izin = f"{pesan}\n\n_(🖼️ Preview media tersedia — tampilkan di chat?)_"
            return _post_telegram_text(pesan_izin, reply_markup={"inline_keyboard": [baris_izin]} if baris_izin else None)

        msg_id = _post_telegram_text(pesan)
        _kirim_dokumen_langsung(file_path)
        return msg_id

    return _post_telegram_text(pesan)


def kirim_notif_dengan_tombol(
    pesan: str,
    tombol_baris: list[list[dict[str, str]]],
    file_path: str | None = None,
    paksa_kirim_media: bool = False,
) -> int | None:
    """
    Mengirim notifikasi beserta tombol inline keyboard Telegram.
    Jika file_path berupa media gambar/video/audio, tidak langsung dikirim melainkan ditambahkan
    baris tombol izin '[🖼️ Tampilkan Gambar] / [🎬 Tampilkan Video] / [🙈 Tanpa Preview]'.
    """
    baris_gabungan = [list(baris) for baris in tombol_baris]

    if file_path and os.path.exists(file_path):
        kategori = _kategori_media(file_path)
        if kategori and not paksa_kirim_media:
            simpan_media_tertunda(file_path, caption=f"📸 Preview: `{os.path.basename(file_path)}`")
        elif not kategori:
            # Untuk dokumen tugas (.pdf / .pptx), kirimkan dokumennya agar bisa diperiksa isinya
            _kirim_dokumen_langsung(file_path, caption=f"📎 Draf: {os.path.basename(file_path)}")
        else:
            kirim_foto_telegram("📸 Preview sebelum konfirmasi:", file_path, paksa_kirim=True)

    baris_izin = buat_baris_tombol_izin_media(sertakan_video_tertunda=True)
    if baris_izin:
        baris_gabungan.insert(0, baris_izin)

    markup = {"inline_keyboard": baris_gabungan}
    return _post_telegram_text(pesan, reply_markup=markup)


def jawab_callback_telegram(callback_query_id: str, teks_notifikasi: str = ""):
    """Memberi respons callback_query Telegram agar tombol inline berhenti berputar."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token or not callback_query_id:
        return
    try:
        TELEGRAM_HTTP.post(
            f"https://api.telegram.org/bot{token}/answerCallbackQuery",
            data={"callback_query_id": callback_query_id, "text": teks_notifikasi[:200]},
            timeout=10,
        )
    except Exception:
        pass


def edit_teks_pesan_telegram(message_id: int | None, teks_baru: str):
    """Memperbarui teks pesan Telegram yang sudah ada."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id or not message_id:
        return
    try:
        TELEGRAM_HTTP.post(
            f"https://api.telegram.org/bot{token}/editMessageText",
            data={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": teks_baru[:4096],
                "parse_mode": "Markdown",
            },
            timeout=10,
        )
    except Exception:
        pass


def kirim_foto_telegram(caption: str, foto_path: str, paksa_kirim: bool = False):
    """
    Mengirim foto/screenshot ke Telegram.
    Jika paksa_kirim=False, hanya menyimpan ke antrean izin preview agar tidak nyampah di chat.
    """
    if not foto_path or not os.path.exists(foto_path):
        return
    if not paksa_kirim:
        simpan_media_tertunda(foto_path, caption=caption)
        return

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return

    url_photo = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        with open(foto_path, "rb") as f:
            res = requests.post(
                url_photo,
                data={"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "Markdown"},
                files={"photo": f},
                timeout=20,
            ).json()
            if res.get("ok"):
                catat_message_id(res.get("result", {}).get("message_id"))
    except Exception as e:
        print(f"⚠️ Gagal mengirim foto ke Telegram: {e}")


def kirim_video_telegram(caption: str, video_path: str, paksa_kirim: bool = False):
    """
    Menyiapkan atau mengirim file video rekaman (WebM / MP4) ke Telegram.
    Jika paksa_kirim=False, video disimpan dulu dan ditawarkan lewat tombol izin '[🎬 Tampilkan Video]'.
    """
    if not video_path or not os.path.exists(video_path):
        return
    if not paksa_kirim:
        simpan_media_tertunda(video_path, caption=caption)
        return

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return

    url_video = f"https://api.telegram.org/bot{token}/sendVideo"
    try:
        with open(video_path, "rb") as f:
            res = requests.post(
                url_video,
                data={"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "Markdown"},
                files={"video": f},
                timeout=90,
            )
            if res.status_code == 200 and res.json().get("ok"):
                catat_message_id(res.json().get("result", {}).get("message_id"))
            else:
                url_doc = f"https://api.telegram.org/bot{token}/sendDocument"
                f.seek(0)
                res_doc = requests.post(
                    url_doc,
                    data={"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "Markdown"},
                    files={"document": f},
                    timeout=90,
                ).json()
                if res_doc.get("ok"):
                    catat_message_id(res_doc.get("result", {}).get("message_id"))
    except Exception as e:
        print(f"⚠️ Gagal mengirim video ke Telegram: {e}")


def ekstrak_aksi_dari_update(update: dict[str, Any], target_chat_id: str) -> tuple[str | None, str]:
    """
    Mengekstrak input user dari satu item getUpdates Telegram (teks maupun callback_query).
    Klik tombol izin preview media (ACTION_SHOW_IMAGE / ACTION_SHOW_VIDEO / ACTION_HIDE_MEDIA)
    ditangani langsung di sini tanpa mengganggu antrean keputusan SUBMIT / BATAL.
    """
    if "callback_query" in update:
        cb = update["callback_query"]
        cb_chat_id = str(cb.get("message", {}).get("chat", {}).get("id") or cb.get("from", {}).get("id", ""))
        if cb_chat_id != target_chat_id:
            return None, ""
        data = str(cb.get("data", "")).strip().upper()
        cb_id = str(cb.get("id", ""))
        msg_obj = cb.get("message", {})
        msg_id = msg_obj.get("message_id")
        catat_message_id(msg_id)
        teks_lama = msg_obj.get("text") or ""

        # Penanganan langsung tombol Live Streaming Layar & izin preview media
        if data == "ACTION_ENABLE_LIVE_STREAM":
            if callable(_LIVE_STREAM_TOGGLE_HANDLER) and _LIVE_STREAM_TOGGLE_HANDLER(True):
                jawab_callback_telegram(cb_id, "📺 Live Stream Layar diaktifkan! Layar akan ter-update otomatis.")
            else:
                if kirim_media_tertunda_sekarang("image"):
                    jawab_callback_telegram(cb_id, "🖼️ Menampilkan preview gambar...")
                else:
                    jawab_callback_telegram(cb_id, "ℹ️ Live monitor belum aktif.")
            return None, ""

        if data == "ACTION_DISABLE_LIVE_STREAM":
            if callable(_LIVE_STREAM_TOGGLE_HANDLER):
                _LIVE_STREAM_TOGGLE_HANDLER(False)
            hapus_media_tertunda()
            jawab_callback_telegram(cb_id, "🙈 Live Stream Layar disembunyikan.")
            return None, ""

        if data == "ACTION_SHOW_IMAGE":
            if kirim_media_tertunda_sekarang("image"):
                jawab_callback_telegram(cb_id, "🖼️ Menampilkan preview gambar...")
            else:
                jawab_callback_telegram(cb_id, "ℹ️ Tidak ada preview gambar baru.")
            return None, ""

        if data == "ACTION_SHOW_VIDEO":
            if kirim_media_tertunda_sekarang("video"):
                jawab_callback_telegram(cb_id, "🎬 Mengirimkan preview video...")
            else:
                jawab_callback_telegram(cb_id, "ℹ️ Tidak ada preview video baru.")
            return None, ""

        if data == "ACTION_SHOW_AUDIO":
            if kirim_media_tertunda_sekarang("audio"):
                jawab_callback_telegram(cb_id, "🎵 Mengirimkan preview audio...")
            else:
                jawab_callback_telegram(cb_id, "ℹ️ Tidak ada preview audio baru.")
            return None, ""

        if data == "ACTION_HIDE_MEDIA":
            hapus_media_tertunda()
            jawab_callback_telegram(cb_id, "🙈 Preview media dilewati agar chat tetap bersih.")
            return None, ""

        peta_aksi = {
            "ACTION_SUBMIT": ("SUBMIT", "✅ Dikonfirmasi: Submit diproses...", "✅ *Dipilih oleh Anda: SUBMIT*"),
            "ACTION_BATAL": ("BATAL", "❌ Dibatalkan: Disimpan sebagai draf.", "❌ *Dipilih oleh Anda: BATAL*"),
            "ACTION_MULAI": ("MULAI", "▶️ Memulai pengerjaan...", "▶️ *Dipilih oleh Anda: MULAI*"),
            "ACTION_SKIP": ("SKIP", "⏭️ Aktivitas dilewati.", "⏭️ *Dipilih oleh Anda: SKIP*"),
            "ACTION_ULANG": ("ULANG", "🔄 Memulai re-attempt...", "🔄 *Dipilih oleh Anda: ULANG*"),
            "ACTION_PDF": ("PDF", "📄 Memilih format PDF...", "📄 *Format dipilih: PDF*"),
            "ACTION_DOCX": ("DOCX", "📝 Memilih format Word (DOCX)...", "📝 *Format dipilih: DOCX*"),
            "ACTION_XLSX": ("XLSX", "📊 Memilih format Excel (XLSX)...", "📊 *Format dipilih: XLSX*"),
            "ACTION_PPTX": ("PPTX", "📽️ Memilih format PowerPoint (PPTX)...", "📽️ *Format dipilih: PPTX*"),
            "ACTION_AUTO": ("AUTO", "🤖 Memilih format otomatis...", "🤖 *Format dipilih: AUTO*"),
            "ACTION_REGENERATE": ("REGENERATE", "🔄 Membuat ulang draft...", "🔄 *Diminta buat ulang draft*"),
        }
        if data in peta_aksi:
            nilai, toast, label_edit = peta_aksi[data]
            hapus_media_tertunda()
            jawab_callback_telegram(cb_id, toast)
            if msg_id and teks_lama:
                edit_teks_pesan_telegram(msg_id, f"{teks_lama}\n\n{label_edit}")
            return "callback", nilai
        if data:
            jawab_callback_telegram(cb_id, f"Diterima: {data}")
            return "callback", data

    pesan = update.get("message", {})
    if str(pesan.get("chat", {}).get("id", "")) == target_chat_id:
        catat_message_id(pesan.get("message_id"))
        doc = pesan.get("document")
        if isinstance(doc, dict):
            fname = str(doc.get("file_name", "")).strip().lower()
            file_id = str(doc.get("file_id", "")).strip()
            if fname == "session.json" and file_id:
                return "document_session", file_id
        teks = str(pesan.get("text", "")).strip()
        if teks:
            return "text", teks

    return None, ""


def unduh_dan_pasang_session_telegram(file_id: str) -> tuple[bool, str]:
    """Mengunduh dokumen session.json dari Telegram, memvalidasi cookies, membackup, dan memasangnya."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token or not file_id:
        return False, "Token Telegram atau file_id tidak valid."

    try:
        info_res = TELEGRAM_HTTP.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={"file_id": file_id},
            timeout=15,
        ).json()
        file_path_tg = info_res.get("result", {}).get("file_path")
        if not info_res.get("ok") or not file_path_tg:
            return False, f"Gagal mendapatkan path file dari Telegram: {info_res}"

        raw_res = TELEGRAM_HTTP.get(
            f"https://api.telegram.org/bot{token}/file/bot{token}/{file_path_tg}",
            timeout=30,
        )
        if raw_res.status_code != 200:
            return False, f"Gagal mengunduh file (HTTP {raw_res.status_code})."

        obj = json.loads(raw_res.content.decode("utf-8"))
        if not isinstance(obj, dict) or not isinstance(obj.get("cookies"), list):
            return False, "Format JSON tidak valid: key 'cookies' (list) tidak ditemukan."

        if os.path.exists(SESSION_FILE):
            os.makedirs("data", exist_ok=True)
            shutil.copy2(SESSION_FILE, os.path.join("data", "session.json.bak"))

        tmp_path = f"{SESSION_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, SESSION_FILE)

        if os.path.exists(LEGACY_SESSION_FILE):
            try:
                shutil.copy2(SESSION_FILE, LEGACY_SESSION_FILE)
            except Exception:
                pass

        return True, f"`session.json` berhasil diperbarui ({len(obj['cookies'])} cookies)."
    except Exception as e:
        return False, f"Error memproses session.json: {e}"


def cek_tugas_vclass():
    """Membuka dasbor V-Class, memastikan sesi aktif (auto re-login / simpan session.json), dan melaporkan tugas."""
    from worker import launch_chromium_browser, navigasi_dengan_retry, pastikan_login_vclass

    with sync_playwright() as p:
        browser = launch_chromium_browser(p, slow_mo=50)

        session_path = muat_session_file()
        context = browser.new_context(storage_state=session_path) if session_path else browser.new_context()
        page = context.new_page()

        navigasi_dengan_retry(page, VCLASS_DASHBOARD)
        if not pastikan_login_vclass(page, context, url_tujuan=VCLASS_DASHBOARD):
            if "login" in page.url.lower() or "microsoftonline" in page.url.lower():
                print("Silakan selesaikan login akun Anda di jendela Brave...")
                page.wait_for_url("**/my/**", timeout=120000)
                simpan_session_context(context)
                print(f"Sesi login berhasil disimpan ke {SESSION_FILE}!")

        page.wait_for_load_state("domcontentloaded")
        time.sleep(0.8)

        tugas_items = page.locator('[data-region="event-list-item"], .eventlist .event').all()

        daftar_tugas: list[str] = []
        for item in tugas_items:
            teks = item.inner_text().strip().replace("\n", " - ")
            if teks:
                daftar_tugas.append(teks)

        screenshot_path = "output/dasbor_vclass.png"
        page.screenshot(path=screenshot_path)

        if daftar_tugas:
            ringkasan = "📚 *Laporan Tugas V-Class Minggu Ini:*\n\n"
            for i, t in enumerate(daftar_tugas, 1):
                ringkasan += f"{i}. {t}\n"
            ringkasan += "\nBalas / lanjutkan melalui bot Telegram (`/cek` / `/kerjakan`) untuk mulai memproses."
        else:
            ringkasan = "✅ Tidak ada tenggat tugas mendesak yang terdeteksi di Timeline Dasbor hari ini."

        print(ringkasan)
        kirim_notif_telegram(ringkasan, screenshot_path)

        input("\nTekan ENTER di terminal untuk menutup browser...")
        browser.close()


if __name__ == "__main__":
    cek_tugas_vclass()
