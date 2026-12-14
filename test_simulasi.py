import os
from playwright.sync_api import sync_playwright

# Mengambil path absolut file dummy_vclass.html
file_path = os.path.abspath("dummy_vclass.html")
local_url = f"file:///{file_path.replace(os.sep, '/')}"

with sync_playwright() as p:
    # headless=False supaya browser terbuka dan bisa kamu lihat langsung
    browser = p.chromium.launch(headless=False)
    page = browser.new_page()
    
    print(f"Membuka simulasi lokal: {local_url}")
    page.goto(local_url)
    
    # Ambil seluruh teks halaman untuk mengecek kata kunci status selesai
    konten_halaman = page.inner_text("body")
    
    kata_kunci_selesai = [
        "Selesai mengerjakan",
        "Sudah tidak diizinkan mengerjakan lagi",
        "Sudah dikumpulkan",
        "Submitted for grading"
    ]
    sudah_selesai = any(kata in konten_halaman for kata in kata_kunci_selesai)
    
    if sudah_selesai:
        print("✅ Status terdeteksi SUDAH SELESAI -> Bot berhasil SKIP tugas ini!")
    else:
        print("⚠️ Status terdeteksi BELUM SELESAI -> Bot akan mulai mengerjakan.")
        
    page.wait_for_timeout(5000) # Tahan layar 5 detik supaya sempat dilihat
    browser.close()