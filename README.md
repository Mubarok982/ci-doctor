# CI Doctor

Personal agent untuk **Fly.io Hack-mas** yang berjalan di Sprite ini dan memakai **Sprites GitHub Connector** (tanpa token GitHub manual, tanpa header `Authorization`).

CI Doctor mengecek workflow run GitHub Actions gagal terbaru, mengambil **annotations + job logs** lewat connector, menjelaskan penyebabnya dalam **Bahasa Indonesia santai** (maks. 5 kalimat), dan mengusulkan **fix konkret** dalam bentuk diff/konfigurasi siap pakai.

> **Read-only by design:** MVP ini tidak pernah membuka PR atau mengubah isi repo tanpa persetujuan eksplisit.

## Cara Menjalankan

Tidak butuh `pip install` atau dependensi eksternal — murni Python 3 standard library.

```bash
# Set URL Sprites GitHub Connector gateway (tanpa token manual)
export GITHUB_GATEWAY_URL="http://sprite.internal/v1/gateway/github/<connector-id>"

# Default repo (Mubarok982/data-scraping)
python3 ci_doctor.py

# Atau repo pilihan lain
python3 ci_doctor.py owner/repo
```

Kalau tidak ada workflow run yang gagal, outputnya singkat:

```text
CI aman! Tidak ada workflow run yang gagal di owner/repo.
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
[CLI: ci_doctor.py owner/repo]
            │  GET (tanpa header Authorization)
            ▼
[Sprites GitHub Connector Gateway]
  http://sprite.internal/v1/gateway/github/<id>
            │  (gateway menyuntikkan kredensial)
            ▼
[GitHub REST API]
  1. /repos/{repo}/actions/runs?conclusion=failure&per_page=5
  2. /repos/{repo}/actions/runs/{run_id}/jobs
  3. /repos/{repo}/check-runs/{job_id}/annotations
  4. /repos/{repo}/actions/jobs/{job_id}/logs  (jika runner sempat jalan)
  5. /repos/{repo}/contents/{workflow_path}?ref={head_sha}
            │
            ▼
[Diagnosa + Generator Diff]
  • Deteksi runner group missing / no runner / secret kosong / error log umum
  • Ringkasan terstruktur + penjelasan Bahasa Indonesia santai + diff konkret
```

Catatan penting: ketika job gagal sebelum runner sempat aktif (seperti kasus `Required runner group 'server local' not found`), endpoint `actions/jobs/{id}/logs` mengembalikan 404 (`BlobNotFound`). Karena itu CI Doctor juga selalu membaca `check-runs/{id}/annotations` agar error intinya tetap tertangkap.

Redirect handler (`_NoAuthRedirectHandler`) memastikan header `Authorization` tidak pernah dikirim saat mengikuti redirect ke Azure Blob logs.
