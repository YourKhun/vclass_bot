import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

WIB = timezone(timedelta(hours=7))
DEFAULT_DB_PATH = os.getenv("STATE_DB_PATH", "data/vclass_state.db")
FINAL_STATUSES = {"completed", "submitted", "graded", "posted", "auto_submitted"}

_DB_LOCK = threading.Lock()
_INITIALIZED_PATHS: set[str] = set()


def _resolve_db_path(db_path: str | None = None) -> str:
    return (db_path or os.getenv("STATE_DB_PATH") or DEFAULT_DB_PATH).strip()


def _connect(db_path: str | None = None) -> sqlite3.Connection:
    path = _resolve_db_path(db_path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def ekstrak_kunci_aktivitas(url: str) -> str:
    """Mengubah URL aktivitas Moodle menjadi kunci kanonik (quiz/assign/forum/forum_discuss)."""
    if not url:
        return ""
    clean = url.strip()

    match_discuss = re.search(r"/mod/forum/discuss\.php\?[^#]*\bd=(\d+)", clean, re.IGNORECASE)
    if match_discuss:
        return f"forum_discuss:{match_discuss.group(1)}"

    match_mod = re.search(r"/mod/(quiz|assign|forum)/[^?]*\?[^#]*\bid=(\d+)", clean, re.IGNORECASE)
    if match_mod:
        return f"{match_mod.group(1).lower()}:{match_mod.group(2)}"

    return clean.split("#")[0].rstrip("/")


def init_db(db_path: str | None = None) -> str:
    """Menginisialisasi database SQLite (tabel activities dan action_logs) dalam mode WAL."""
    path = _resolve_db_path(db_path)
    with _DB_LOCK:
        conn = _connect(path)
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS activities (
                    activity_key TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    title TEXT DEFAULT '',
                    course TEXT DEFAULT '',
                    activity_type TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    draft_path TEXT DEFAULT '',
                    error_screenshot TEXT DEFAULT '',
                    attempts INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS action_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    activity_key TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_action_logs_key ON action_logs(activity_key)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_history (
                    alert_key TEXT PRIMARY KEY,
                    sent_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
            _INITIALIZED_PATHS.add(os.path.abspath(path))
        finally:
            conn.close()
    return path


def _ensure_initialized(db_path: str | None = None) -> str:
    path = _resolve_db_path(db_path)
    abs_path = os.path.abspath(path)
    if abs_path not in _INITIALIZED_PATHS or not os.path.exists(path):
        init_db(path)
    return path


def migrasi_dari_history_json(
    history_file: str = "history.json",
    db_path: str | None = None,
) -> int:
    """Mengimpor entri lama dari history.json ke SQLite tanpa menghapus history.json."""
    path = _ensure_initialized(db_path)
    if not history_file or not os.path.exists(history_file):
        return 0

    try:
        with open(history_file, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return 0
    except Exception:
        return 0

    migrated = 0
    now_iso = datetime.now(WIB).isoformat()
    with _DB_LOCK:
        conn = _connect(path)
        try:
            for key_raw, entri in data.items():
                if not isinstance(entri, dict):
                    continue
                url = str(entri.get("url") or key_raw)
                key = str(entri.get("key") or ekstrak_kunci_aktivitas(url) or key_raw)
                status = str(entri.get("status") or "completed")
                title = str(entri.get("title") or "")
                course = str(entri.get("course") or "")
                act_type = str(entri.get("type") or "")
                reason = str(entri.get("reason") or "")
                updated_at = str(entri.get("updated_at") or now_iso)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO activities (
                        activity_key, url, title, course, activity_type,
                        status, reason, draft_path, error_screenshot,
                        attempts, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '', 1, ?, ?)
                    """,
                    (key, url, title, course, act_type, status, reason, updated_at, updated_at),
                )
                if cur.rowcount > 0:
                    migrated += 1
            conn.commit()
        finally:
            conn.close()
    return migrated


def ambil_aktivitas(url: str, db_path: str | None = None) -> dict[str, Any] | None:
    """Mengambil baris aktivitas dari SQLite berdasarkan URL atau activity_key."""
    key = ekstrak_kunci_aktivitas(url)
    if not key:
        return None
    path = _ensure_initialized(db_path)
    with _DB_LOCK:
        conn = _connect(path)
        try:
            row = conn.execute(
                "SELECT * FROM activities WHERE activity_key = ?",
                (key,),
            ).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()


def sudah_selesai(url: str, db_path: str | None = None) -> dict[str, Any] | None:
    """Mengembalikan record aktivitas jika sudah berstatus final (anti-submit ganda)."""
    row = ambil_aktivitas(url, db_path=db_path)
    if row and row.get("status") in FINAL_STATUSES:
        return row
    return None


def catat_aktivitas(
    url: str,
    title: str,
    activity_type: str,
    status: str = "completed",
    reason: str = "",
    course: str = "",
    draft_path: str = "",
    error_screenshot: str = "",
    db_path: str | None = None,
) -> dict[str, Any]:
    """Menyimpan atau memperbarui status aktivitas di SQLite dan menambahkan audit log."""
    key = ekstrak_kunci_aktivitas(url)
    if not key:
        return {}
    path = _ensure_initialized(db_path)
    now_iso = datetime.now(WIB).isoformat()

    with _DB_LOCK:
        conn = _connect(path)
        try:
            conn.execute(
                """
                INSERT INTO activities (
                    activity_key, url, title, course, activity_type,
                    status, reason, draft_path, error_screenshot,
                    attempts, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(activity_key) DO UPDATE SET
                    url = excluded.url,
                    title = CASE WHEN excluded.title != '' THEN excluded.title ELSE activities.title END,
                    course = CASE WHEN excluded.course != '' THEN excluded.course ELSE activities.course END,
                    activity_type = CASE WHEN excluded.activity_type != '' THEN excluded.activity_type ELSE activities.activity_type END,
                    status = excluded.status,
                    reason = CASE WHEN excluded.reason != '' THEN excluded.reason ELSE activities.reason END,
                    draft_path = CASE WHEN excluded.draft_path != '' THEN excluded.draft_path ELSE activities.draft_path END,
                    error_screenshot = CASE WHEN excluded.error_screenshot != '' THEN excluded.error_screenshot ELSE activities.error_screenshot END,
                    attempts = activities.attempts + 1,
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    url,
                    title or "",
                    course or "",
                    activity_type or "",
                    status,
                    reason or "",
                    draft_path or "",
                    error_screenshot or "",
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                "INSERT INTO action_logs (activity_key, action, detail, created_at) VALUES (?, ?, ?, ?)",
                (key, status, reason or title or url, now_iso),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM activities WHERE activity_key = ?",
                (key,),
            ).fetchone()
            return dict(row) if row is not None else {}
        finally:
            conn.close()


def ambil_ringkasan_status(db_path: str | None = None) -> dict[str, int]:
    """Mengembalikan jumlah aktivitas yang tercatat di SQLite dikelompokkan berdasarkan status."""
    path = _ensure_initialized(db_path)
    with _DB_LOCK:
        conn = _connect(path)
        try:
            rows = conn.execute(
                "SELECT status, COUNT(*) AS jml FROM activities GROUP BY status"
            ).fetchall()
            return {str(r["status"]): int(r["jml"]) for r in rows}
        finally:
            conn.close()


def ambil_aktivitas_terbaru(limit: int = 8, db_path: str | None = None) -> list[dict[str, Any]]:
    """Mengembalikan daftar aktivitas terbaru dari SQLite diurutkan berdasarkan updated_at DESC."""
    path = _ensure_initialized(db_path)
    with _DB_LOCK:
        conn = _connect(path)
        try:
            rows = conn.execute(
                "SELECT * FROM activities ORDER BY updated_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


def sudah_kirim_alert(
    alert_key: str,
    cooldown_hours: float = 12.0,
    db_path: str | None = None,
) -> bool:
    """Mengecek apakah alert dengan key tersebut sudah dikirim dalam jendela cooldown."""
    if not alert_key:
        return False
    path = _ensure_initialized(db_path)
    with _DB_LOCK:
        conn = _connect(path)
        try:
            row = conn.execute(
                "SELECT sent_at FROM alert_history WHERE alert_key = ?",
                (alert_key,),
            ).fetchone()
            if not row or not row["sent_at"]:
                return False
            try:
                sent_dt = datetime.fromisoformat(str(row["sent_at"]))
                if sent_dt.tzinfo is None:
                    sent_dt = sent_dt.replace(tzinfo=WIB)
                elapsed_hours = (datetime.now(WIB) - sent_dt).total_seconds() / 3600.0
                return elapsed_hours < cooldown_hours
            except Exception:
                return False
        finally:
            conn.close()


def catat_alert(alert_key: str, db_path: str | None = None):
    """Mencatat waktu pengiriman alert ke SQLite agar tidak terjadi spam notifikasi."""
    if not alert_key:
        return
    path = _ensure_initialized(db_path)
    now_iso = datetime.now(WIB).isoformat()
    with _DB_LOCK:
        conn = _connect(path)
        try:
            conn.execute(
                """
                INSERT INTO alert_history (alert_key, sent_at)
                VALUES (?, ?)
                ON CONFLICT(alert_key) DO UPDATE SET sent_at = excluded.sent_at
                """,
                (alert_key, now_iso),
            )
            conn.commit()
        finally:
            conn.close()
