# CI Doctor

Personal agent untuk **Fly.io Hack-mas** yang hidup di Sprite ini dan memakai **Sprites GitHub Connector** (tanpa token GitHub manual, tanpa header `Authorization`).

CI Doctor memantau workflow run GitHub Actions, membaca **annotations + job logs** lewat connector, menjelaskan penyebabnya dalam **Bahasa Indonesia santai** (maks. 5 kalimat), dan mengusulkan **fix konkret** dalam bentuk diff/konfigurasi siap pakai.

> **Read-only by design:** tidak pernah membuka PR atau mengubah isi repo tanpa persetujuan eksplisit.

## Instalasi

Tidak butuh `pip install` atau dependensi eksternal — murni Python 3 standard library.

Set URL Sprites GitHub Connector gateway (diperlukan untuk mode `check`, `watch`, dan `digest --refresh`):

```bash
export GITHUB_GATEWAY_URL="http://sprite.internal/v1/gateway/github/<connector-id>"
```

Daftar repo yang dipantau diatur di `repos.txt` (satu `owner/repo` per baris, baris `#` diabaikan).

## Mode Penggunaan

### 1. Cek Sekali Jalan (`check`)

```bash
# Default repo (Mubarok982/data-scraping)
python3 ci_doctor.py

# Atau repo lain
python3 ci_doctor.py owner/repo
```

Kalau tidak ada run gagal: `CI aman! Tidak ada workflow run yang gagal di owner/repo.`

### 2. Mode Pantau (`watch`)

Memeriksa semua repo di `repos.txt` secara berkala, menyimpan `run_id` gagal yang sudah pernah dilihat ke `state.json`, dan **hanya melaporkan kegagalan baru**.

```bash
# Satu siklus (cocok untuk Sprite automation / demo cepat)
python3 ci_doctor.py watch --once

# Polling berkala setiap 5 menit
python3 ci_doctor.py watch --interval 300
```

### 3. Dashboard Web (`serve`)

Menyajikan halaman web sederhana (auto-refresh 60 detik) berisi status CI terakhir tiap repo, waktu pemeriksaan terakhir, diagnosa Bahasa Indonesia, dan usulan fix. Endpoint JSON tersedia di `/api/status` dan health check di `/health`.

```bash
python3 ci_doctor.py serve --port 8081
```

Di Sprite, jalankan sebagai service agar tetap hidup:

```bash
sprite-env services create ci-doctor --restart always --cmd /usr/bin/python3 --args /path/to/ci_doctor.py,serve,--port,8081 --http-port 8081
```

### 4. Ringkasan Harian (`digest`)

Merangkum status semua repo yang dipantau dalam teks singkat siap kirim.

```bash
# Dari state terakhir
python3 ci_doctor.py digest

# Cek ulang dulu lalu rangkum
python3 ci_doctor.py digest --refresh
```

## Contoh Output (Kasus Runner Group `server local`)

```text
CI Doctor
========================================================
Repo     : Mubarok982/data-scraping
Workflow : Deploy Dev (.github/workflows/ci-cd.yml) #51
Waktu    : 2026-12-16 09:05:32 UTC (gagal dalam 2 detik)
Job      : SonarQube [failure] | Deploy [skipped], CI [skipped]
Link     : https://github.com/Mubarok982/data-scraping/actions/runs/49759970314

Error Kunci:
  - [SonarQube] Required runner group 'server local' not found

Penjelasan:
  Workflow ini langsung gagal dalam 2 detik bahkan sebelum kode sempat dicheckout atau dijalanin. Akar masalahnya simpel: job SonarQube minta runner group 'server local', tapi runner group itu nggak ditemukan di repo/org GitHub ini. Karena job SonarQube berhenti di awal, job lanjutan (Deploy, CI) ikut ke-skip otomatis. Jadi GitHub nggak bisa nyari mesin runner buat ngejalanin job-nya dan langsung bikin run jadi merah. Tinggal pastiin nama runner group-nya benar (cek Settings > Actions > Runners) atau hapus baris `group:` di workflow.

Usulan Fix (read-only, tidak mengubah repo):
  Opsi 1 — Hapus baris `group:` kalau runner sudah langsung bisa diakses lewat label:
  --- a/.github/workflows/ci-cd.yml
  +++ b/.github/workflows/ci-cd.yml
  @@ baris 20-23 @@
       environment: dev
       runs-on:
  -      group: server local
         labels: [fedora]
  @@ baris 112-115 @@
       needs: sonarqube
       runs-on:
  -      group: server local
         labels: [self-hosted]
  @@ baris 126-129 @@
       needs: ci
       runs-on:
  -      group: server local
         labels: [fedora]

  Opsi 2 — Kalau memang butuh self-hosted runner group, buat runner group 'server local' di Settings → Actions → Runner groups (atau ganti ke nama group yang sudah ada, misalnya `Default`).
```

## Arsitektur Singkat

```text
[repos.txt] ──► [ci_doctor.py watch] ──(tanpa Authorization)──► [Sprites GitHub Connector]
                        │                                                 │
                        ▼                                                 ▼
                  [state.json]                                    [GitHub REST API]
                    ├──► [ci_doctor.py digest]                    runs / jobs / annotations / logs / contents
                    └──► [ci_doctor.py serve] ──► Dashboard Web (/, /api/status, /health)
```

Ketika job gagal sebelum runner sempat aktif (mis. `Required runner group 'server local' not found`), endpoint `actions/jobs/{id}/logs` mengembalikan 404 (`BlobNotFound`). Karena itu CI Doctor juga selalu membaca `check-runs/{id}/annotations`.

`state.json` hanya menyimpan ringkasan status repo dan `run_id` yang sudah dilihat — tidak pernah menyimpan token atau URL connector.
