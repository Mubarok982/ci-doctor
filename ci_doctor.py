#!/usr/bin/env python3
"""CI Doctor - Diagnosa cepat workflow GitHub Actions yang gagal.

Membaca data via Sprites GitHub Connector gateway (tanpa token manual
dan tanpa header Authorization). Read-only: hanya mengusulkan fix.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

DEFAULT_REPO = "Mubarok982/data-scraping"
TIMEOUT_SECONDS = 20

GATEWAY_URL = os.environ.get("GITHUB_GATEWAY_URL", "").rstrip("/")


class _NoAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Ikuti redirect (mis. ke Azure Blob log) tanpa mengirim header sensitif."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            for key in list(new_req.headers.keys()):
                if key.lower() == "authorization":
                    del new_req.headers[key]
        return new_req


_OPENER = urllib.request.build_opener(_NoAuthRedirectHandler())


def _http_get(url: str, accept: str = "application/vnd.github+json") -> tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": "ci-doctor-mvp/1.0",
        },
        method="GET",
    )
    try:
        with _OPENER.open(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def github_get_json(path: str) -> Any:
    url = f"{GATEWAY_URL}/{path.lstrip('/')}"
    status, body = _http_get(url)
    if status >= 400:
        raise RuntimeError(f"GitHub API error {status} untuk {path}: {body.decode('utf-8', 'replace')[:300]}")
    return json.loads(body.decode("utf-8"))


def get_job_annotations(repo: str, job_id: int) -> list[str]:
    try:
        items = github_get_json(f"repos/{repo}/check-runs/{job_id}/annotations")
    except RuntimeError:
        return []
    messages: list[str] = []
    for item in items:
        msg = (item.get("message") or "").strip()
        if msg:
            messages.append(msg)
    return messages


def get_job_logs(repo: str, job_id: int) -> str:
    url = f"{GATEWAY_URL}/repos/{repo}/actions/jobs/{job_id}/logs"
    status, body = _http_get(url, accept="*/*")
    if status != 200 or not body:
        return ""
    return body.decode("utf-8", errors="replace")


def get_workflow_file(repo: str, workflow_path: str, ref: str) -> str:
    if not workflow_path:
        return ""
    encoded_path = urllib.parse.quote(workflow_path, safe="/")
    encoded_ref = urllib.parse.quote(ref, safe="")
    try:
        data = github_get_json(f"repos/{repo}/contents/{encoded_path}?ref={encoded_ref}")
    except RuntimeError:
        return ""
    content = data.get("content") or ""
    if not content:
        return ""
    return base64.b64decode(content).decode("utf-8", errors="replace")


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def format_duration(start_ts: str | None, end_ts: str | None) -> str:
    start = parse_iso(start_ts)
    end = parse_iso(end_ts)
    if not start or not end:
        return "durasi tidak diketahui"
    seconds = max(0, int((end - start).total_seconds()))
    if seconds < 60:
        return f"{seconds} detik"
    minutes, secs = divmod(seconds, 60)
    return f"{minutes} menit {secs} detik"


def format_timestamp(ts: str | None) -> str:
    dt = parse_iso(ts)
    if not dt:
        return ts or "-"
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def extract_error_lines(log_text: str, limit: int = 8) -> list[str]:
    patterns = (
        r"##\[error\]",
        r"\bERROR\b:",
        r"\bError\b:",
        r"\bfatal\b:",
        r"Required runner group .* not found",
        r"No runner matching",
        r"Process completed with exit code [1-9]",
    )
    compiled = re.compile("|".join(patterns), re.IGNORECASE)
    found: list[str] = []
    for raw in log_text.splitlines():
        line = re.sub(r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s+", "", raw).strip()
        if not line:
            continue
        if compiled.search(line) and line not in found:
            found.append(line)
            if len(found) >= limit:
                break
    return found


def build_runner_group_diff(workflow_path: str, workflow_yaml: str, group_name: str) -> str:
    if not workflow_yaml:
        return (
            f"--- a/{workflow_path or '.github/workflows/ci-cd.yml'}\n"
            f"+++ b/{workflow_path or '.github/workflows/ci-cd.yml'}\n"
            "     runs-on:\n"
            f"-      group: {group_name}\n"
            "       labels: [self-hosted]  # sesuaikan dengan label runner yang aktif"
        )

    lines = workflow_yaml.splitlines()
    hunks: list[str] = []
    target_re = re.compile(rf"^\s*group:\s*['\"]?{re.escape(group_name)}['\"]?\s*$")

    for idx, line in enumerate(lines):
        if target_re.match(line):
            start = max(0, idx - 2)
            end = min(len(lines), idx + 2)
            hunks.append(f"@@ baris {start + 1}-{end} @@")
            for pos in range(start, end):
                prefix = "-" if pos == idx else " "
                hunks.append(f"{prefix}{lines[pos]}")

    if not hunks:
        return (
            f"Tidak menemukan baris `group: {group_name}` secara persis di {workflow_path}.\n"
            "Cek kembali pengaturan `runs-on:` pada file workflow tersebut."
        )

    header = [f"--- a/{workflow_path}", f"+++ b/{workflow_path}"]
    return "\n".join(header + hunks)


def diagnose(
    run: dict[str, Any],
    failed_jobs: list[dict[str, Any]],
    skipped_jobs: list[dict[str, Any]],
    error_items: list[tuple[str, str]],
    workflow_yaml: str,
) -> tuple[str, str]:
    duration = format_duration(run.get("created_at"), run.get("updated_at"))
    workflow_path = run.get("path") or ".github/workflows/ci-cd.yml"
    skipped_names = ", ".join(j.get("name", "?") for j in skipped_jobs)
    failed_names = ", ".join(j.get("name", "?") for j in failed_jobs)

    combined_errors = "\n".join(msg for _, msg in error_items)
    group_match = re.search(r"Required runner group '([^']+)' not found", combined_errors)

    if group_match:
        group_name = group_match.group(1)
        skip_note = (
            f" Karena job {failed_names} berhenti di awal, job lanjutan ({skipped_names}) ikut ke-skip otomatis."
            if skipped_names
            else ""
        )
        explanation = (
            f"Workflow ini langsung gagal dalam {duration} bahkan sebelum kode sempat dicheckout atau dijalanin. "
            f"Akar masalahnya simpel: job {failed_names} minta runner group '{group_name}', tapi runner group itu "
            f"nggak ditemukan di repo/org GitHub ini.{skip_note} "
            f"Jadi GitHub nggak bisa nyari mesin runner buat ngejalanin job-nya dan langsung bikin run jadi merah. "
            f"Tinggal pastiin nama runner group-nya benar (cek Settings > Actions > Runners) atau hapus baris `group:` di workflow."
        )
        diff = build_runner_group_diff(workflow_path, workflow_yaml, group_name)
        fix = (
            "Opsi 1 — Hapus baris `group:` kalau runner sudah langsung bisa diakses lewat label:\n"
            f"{diff}\n\n"
            "Opsi 2 — Kalau memang butuh self-hosted runner group, buat runner group "
            f"'{group_name}' di Settings → Actions → Runner groups (atau ganti ke nama group yang sudah ada, "
            "misalnya `Default`)."
        )
        return explanation, fix

    if re.search(r"No runner matching", combined_errors, re.IGNORECASE):
        explanation = (
            f"Workflow gagal dalam {duration} karena GitHub nggak nemu runner yang cocok dengan label di `runs-on`. "
            "Kemungkinan self-hosted runner lagi offline atau label di workflow beda dengan label runner. "
            "Cek status runner di Settings > Actions > Runners dulu ya."
        )
        fix = (
            f"--- a/{workflow_path}\n"
            f"+++ b/{workflow_path}\n"
            "-    runs-on: [self-hosted]\n"
            "+    runs-on: ubuntu-latest  # atau sesuaikan label runner yang online"
        )
        return explanation, fix

    if re.search(r"SECRET|TOKEN|INFISICAL|kosong", combined_errors, re.IGNORECASE):
        explanation = (
            f"Workflow gagal dalam {duration} karena ada secret atau kredensial yang belum tersedia atau kosong. "
            "Biasanya ini terjadi saat secret belum didaftarkan di GitHub Environments/Secrets atau service eksternal seperti Infisical gagal diakses. "
            "Cek nama variable dan environment yang dipakai di step yang gagal."
        )
        fix = (
            "Pastikan secret berikut sudah terisi di Settings → Secrets and variables → Actions "
            "(atau environment terkait di workflow), lalu jalankan ulang workflow."
        )
        return explanation, fix

    explanation = (
        f"Workflow {run.get('name', '-')} gagal dalam {duration} di job {failed_names or '-'}. "
        "Dari log/annotation yang berhasil diambil, error utamanya ada pada bagian yang tertera di atas. "
        "Cek baris error paling awal dulu karena biasanya error di bawahnya cuma efek samping. "
        "Kalau sudah ketemu penyebabnya di config atau kode, perbaiki lalu push/re-run workflow."
    )
    fix = (
        f"Tinjau konfigurasi pada `{workflow_path}` dan sesuaikan langkah yang memunculkan error di atas. "
        "Untuk MVP read-only ini, silakan terapkan perubahan secara manual atau minta approval sebelum membuka PR."
    )
    return explanation, fix


def check_repo(repo: str) -> int:
    data = github_get_json(f"repos/{repo}/actions/runs?conclusion=failure&per_page=5")
    runs = data.get("workflow_runs") or []
    if not runs:
        print(f"CI aman! Tidak ada workflow run yang gagal di {repo}.")
        return 0

    run = runs[0]
    run_id = run["id"]
    workflow_name = run.get("name") or "(tanpa nama)"
    workflow_path = run.get("path") or ""
    run_number = run.get("run_number", "-")
    duration = format_duration(run.get("created_at"), run.get("updated_at"))
    failed_at = format_timestamp(run.get("updated_at") or run.get("created_at"))
    html_url = run.get("html_url") or ""

    jobs_data = github_get_json(f"repos/{repo}/actions/runs/{run_id}/jobs")
    jobs = jobs_data.get("jobs") or []
    failed_jobs = [j for j in jobs if j.get("conclusion") in ("failure", "timed_out", "startup_failure")]
    skipped_jobs = [j for j in jobs if j.get("conclusion") == "skipped"]

    error_items: list[tuple[str, str]] = []
    for job in failed_jobs:
        job_id = job["id"]
        job_name = job.get("name") or str(job_id)

        annotations = get_job_annotations(repo, job_id)
        for msg in annotations:
            error_items.append((job_name, msg))

        logs = get_job_logs(repo, job_id)
        if logs:
            for line in extract_error_lines(logs):
                error_items.append((job_name, line))

    if not error_items:
        error_items.append(("run", "Log job tidak tersedia (kemungkinan gagal sebelum runner berjalan)."))

    workflow_yaml = get_workflow_file(repo, workflow_path, run.get("head_sha") or "HEAD")
    explanation, fix = diagnose(run, failed_jobs, skipped_jobs, error_items, workflow_yaml)

    failed_summary = ", ".join(f"{j.get('name')} [{j.get('conclusion')}]" for j in failed_jobs) or "-"
    skipped_summary = ", ".join(f"{j.get('name')} [skipped]" for j in skipped_jobs)
    job_line = f"{failed_summary} | {skipped_summary}" if skipped_summary else failed_summary

    print("CI Doctor")
    print("=" * 56)
    print(f"Repo     : {repo}")
    print(f"Workflow : {workflow_name} ({workflow_path}) #{run_number}")
    print(f"Waktu    : {failed_at} (gagal dalam {duration})")
    print(f"Job      : {job_line}")
    if html_url:
        print(f"Link     : {html_url}")
    print()
    print("Error Kunci:")
    for job_name, msg in error_items[:8]:
        print(f"  - [{job_name}] {msg}")
    print()
    print("Penjelasan:")
    print(f"  {explanation}")
    print()
    print("Usulan Fix (read-only, tidak mengubah repo):")
    for line in fix.splitlines():
        print(f"  {line}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) > 1 and argv[1] in ("-h", "--help"):
        print(f"Penggunaan: python3 {argv[0]} [owner/repo]")
        print(f"Default repo: {DEFAULT_REPO}")
        return 0
    repo = argv[1] if len(argv) > 1 else DEFAULT_REPO
    if "/" not in repo:
        print(f"Format repo tidak valid: '{repo}'. Gunakan format owner/repo.", file=sys.stderr)
        return 2
    if not GATEWAY_URL:
        print(
            "Environment variable GITHUB_GATEWAY_URL belum di-set.\n"
            "Contoh: export GITHUB_GATEWAY_URL=\"http://sprite.internal/v1/gateway/github/<connector-id>\"",
            file=sys.stderr,
        )
        return 2
    try:
        return check_repo(repo)
    except Exception as exc:
        print(f"CI Doctor gagal menghubungi GitHub connector: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
