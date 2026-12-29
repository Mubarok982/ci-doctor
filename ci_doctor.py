#!/usr/bin/env python3
"""CI Doctor - Personal agent untuk memantau & mendiagnosa GitHub Actions yang gagal.

Membaca data via Sprites GitHub Connector gateway (tanpa token manual
dan tanpa header Authorization). Read-only: tidak pernah membuka PR atau
mengubah isi repo.

Mode:
  python3 ci_doctor.py [owner/repo]      Cek sekali & tampilkan diagnosa
  python3 ci_doctor.py watch [--once]    Pantau repo berkala, lapor gagal baru
  python3 ci_doctor.py digest            Ringkasan teks harian siap kirim
  python3 ci_doctor.py serve [--port N]  Jalankan dashboard web status CI
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_REPO = "Mubarok982/data-scraping"
BASE_DIR = Path(__file__).resolve().parent
DEFAULT_CONFIG = BASE_DIR / "repos.txt"
DEFAULT_STATE = BASE_DIR / "state.json"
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


def _require_gateway() -> str:
    url = os.environ.get("GITHUB_GATEWAY_URL", GATEWAY_URL).rstrip("/")
    if not url:
        raise RuntimeError(
            "Environment variable GITHUB_GATEWAY_URL belum di-set. "
            'Contoh: export GITHUB_GATEWAY_URL="http://sprite.internal/v1/gateway/github/<connector-id>"'
        )
    return url


def _http_get(url: str, accept: str = "application/vnd.github+json") -> tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": "ci-doctor-agent/2.0",
        },
        method="GET",
    )
    try:
        with _OPENER.open(req, timeout=TIMEOUT_SECONDS) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def github_get_json(path: str) -> Any:
    base = _require_gateway()
    url = f"{base}/{path.lstrip('/')}"
    status, body = _http_get(url)
    if status >= 400:
        raise RuntimeError(
            f"GitHub API error {status} untuk {path}: {body.decode('utf-8', 'replace')[:300]}"
        )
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
    base = _require_gateway()
    url = f"{base}/repos/{repo}/actions/jobs/{job_id}/logs"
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


def now_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
) -> tuple[str, str, str]:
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
        short_reason = f"Runner group '{group_name}' tidak ditemukan"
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
        return short_reason, explanation, fix

    if re.search(r"No runner matching", combined_errors, re.IGNORECASE):
        short_reason = "Tidak ada runner yang cocok/online"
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
        return short_reason, explanation, fix

    if re.search(r"SECRET|TOKEN|INFISICAL|kosong", combined_errors, re.IGNORECASE):
        short_reason = "Secret/kredensial belum tersedia atau kosong"
        explanation = (
            f"Workflow gagal dalam {duration} karena ada secret atau kredensial yang belum tersedia atau kosong. "
            "Biasanya ini terjadi saat secret belum didaftarkan di GitHub Environments/Secrets atau service eksternal seperti Infisical gagal diakses. "
            "Cek nama variable dan environment yang dipakai di step yang gagal."
        )
        fix = (
            "Pastikan secret berikut sudah terisi di Settings → Secrets and variables → Actions "
            "(atau environment terkait di workflow), lalu jalankan ulang workflow."
        )
        return short_reason, explanation, fix

    short_reason = f"Gagal di job {failed_names or '-'}"
    explanation = (
        f"Workflow {run.get('name', '-')} gagal dalam {duration} di job {failed_names or '-'}. "
        "Dari log/annotation yang berhasil diambil, error utamanya ada pada bagian yang tertera di atas. "
        "Cek baris error paling awal dulu karena biasanya error di bawahnya cuma efek samping. "
        "Kalau sudah ketemu penyebabnya di config atau kode, perbaiki lalu push/re-run workflow."
    )
    fix = (
        f"Tinjau konfigurasi pada `{workflow_path}` dan sesuaikan langkah yang memunculkan error di atas. "
        "Untuk agent read-only ini, silakan terapkan perubahan secara manual atau minta approval sebelum membuka PR."
    )
    return short_reason, explanation, fix


def inspect_repo(repo: str) -> dict[str, Any]:
    checked_at = now_utc_iso()
    data = github_get_json(f"repos/{repo}/actions/runs?conclusion=failure&per_page=5")
    runs = data.get("workflow_runs") or []
    if not runs:
        return {
            "repo": repo,
            "status": "ok",
            "checked_at": checked_at,
            "run_id": None,
            "summary": f"CI aman! Tidak ada workflow run yang gagal di {repo}.",
        }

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

    error_items: list[dict[str, str]] = []
    error_tuples: list[tuple[str, str]] = []
    for job in failed_jobs:
        job_id = job["id"]
        job_name = job.get("name") or str(job_id)

        for msg in get_job_annotations(repo, job_id):
            error_items.append({"job": job_name, "message": msg})
            error_tuples.append((job_name, msg))

        logs = get_job_logs(repo, job_id)
        if logs:
            for line in extract_error_lines(logs):
                error_items.append({"job": job_name, "message": line})
                error_tuples.append((job_name, line))

    if not error_items:
        fallback = "Log job tidak tersedia (kemungkinan gagal sebelum runner berjalan)."
        error_items.append({"job": "run", "message": fallback})
        error_tuples.append(("run", fallback))

    workflow_yaml = get_workflow_file(repo, workflow_path, run.get("head_sha") or "HEAD")
    short_reason, explanation, fix = diagnose(run, failed_jobs, skipped_jobs, error_tuples, workflow_yaml)

    return {
        "repo": repo,
        "status": "failure",
        "checked_at": checked_at,
        "run_id": run_id,
        "run_number": run_number,
        "workflow_name": workflow_name,
        "workflow_path": workflow_path,
        "failed_at": failed_at,
        "duration": duration,
        "failed_jobs": [j.get("name") for j in failed_jobs],
        "skipped_jobs": [j.get("name") for j in skipped_jobs],
        "html_url": html_url,
        "errors": error_items[:8],
        "short_reason": short_reason,
        "explanation": explanation,
        "fix": fix,
    }


def format_report(result: dict[str, Any]) -> str:
    if result.get("status") == "ok":
        return result.get("summary") or f"CI aman! Tidak ada workflow run yang gagal di {result['repo']}."
    if result.get("status") == "error":
        return f"CI Doctor gagal mengecek {result['repo']}: {result.get('error', 'unknown error')}"

    failed_summary = ", ".join(f"{name} [failure]" for name in result.get("failed_jobs") or []) or "-"
    skipped_summary = ", ".join(f"{name} [skipped]" for name in result.get("skipped_jobs") or [])
    job_line = f"{failed_summary} | {skipped_summary}" if skipped_summary else failed_summary

    lines = [
        "CI Doctor",
        "=" * 56,
        f"Repo     : {result['repo']}",
        f"Workflow : {result['workflow_name']} ({result['workflow_path']}) #{result['run_number']}",
        f"Waktu    : {result['failed_at']} (gagal dalam {result['duration']})",
        f"Job      : {job_line}",
    ]
    if result.get("html_url"):
        lines.append(f"Link     : {result['html_url']}")
    lines.extend(["", "Error Kunci:"])
    for item in result.get("errors") or []:
        lines.append(f"  - [{item['job']}] {item['message']}")
    lines.extend([
        "",
        "Penjelasan:",
        f"  {result['explanation']}",
        "",
        "Usulan Fix (read-only, tidak mengubah repo):",
    ])
    for line in (result.get("fix") or "").splitlines():
        lines.append(f"  {line}")
    return "\n".join(lines)


def load_repos(config_path: Path) -> list[str]:
    repos: list[str] = []
    if config_path.exists():
        for raw in config_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "/" in line and line not in repos:
                repos.append(line)
    if not repos:
        repos.append(DEFAULT_REPO)
    return repos


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"seen_failures": {}, "repos": {}, "last_watch_at": None}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("seen_failures", {})
            data.setdefault("repos", {})
            data.setdefault("last_watch_at", None)
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"seen_failures": {}, "repos": {}, "last_watch_at": None}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp_path.replace(state_path)


def run_watch_cycle(repos: list[str], state_path: Path) -> list[dict[str, Any]]:
    state = load_state(state_path)
    seen: dict[str, list[int]] = state["seen_failures"]
    new_failures: list[dict[str, Any]] = []

    for repo in repos:
        try:
            result = inspect_repo(repo)
        except Exception as exc:
            print(f"[{format_timestamp(now_utc_iso())}] Gagal mengecek {repo}: {exc}", file=sys.stderr)
            state["repos"][repo] = {
                "repo": repo,
                "status": "error",
                "checked_at": now_utc_iso(),
                "error": str(exc),
            }
            continue

        state["repos"][repo] = result
        if result["status"] == "failure":
            run_id = int(result["run_id"])
            repo_seen = [int(x) for x in seen.get(repo, [])]
            if run_id not in repo_seen:
                repo_seen.append(run_id)
                seen[repo] = repo_seen[-50:]
                new_failures.append(result)
                print(f"\n[BARU] Kegagalan baru terdeteksi di {repo}!")
                print(format_report(result))
            else:
                print(
                    f"[{format_timestamp(result['checked_at'])}] {repo}: "
                    f"tidak ada kegagalan baru (terakhir #{result['run_number']} sudah tercatat)."
                )
        else:
            print(f"[{format_timestamp(result['checked_at'])}] {repo}: CI aman.")

    state["last_watch_at"] = now_utc_iso()
    save_state(state_path, state)
    return new_failures


def build_digest_text(repos: list[str], state: dict[str, Any]) -> str:
    checked_at = format_timestamp(state.get("last_watch_at")) if state.get("last_watch_at") else "belum pernah dicek"
    ok_count = 0
    fail_count = 0
    unknown_count = 0
    lines: list[str] = []

    for repo in repos:
        info = state.get("repos", {}).get(repo)
        if not info:
            unknown_count += 1
            lines.append(f"- [?] {repo}: belum pernah diperiksa")
        elif info.get("status") == "ok":
            ok_count += 1
            lines.append(f"- [OK] {repo}: CI aman")
        elif info.get("status") == "failure":
            fail_count += 1
            wf = info.get("workflow_name", "-")
            num = info.get("run_number", "-")
            reason = info.get("short_reason") or "gagal"
            dur = info.get("duration", "-")
            lines.append(f"- [FAIL] {repo}: {wf} #{num} ({dur}) — {reason}")
        else:
            unknown_count += 1
            lines.append(f"- [ERR] {repo}: {info.get('error', 'gagal menghubungi connector')}")

    header = [
        f"CI Doctor — Ringkasan Harian ({format_timestamp(now_utc_iso())})",
        f"Total repo: {len(repos)} | Aman: {ok_count} | Gagal: {fail_count} | Belum/Error: {unknown_count}",
        f"Pemeriksaan terakhir: {checked_at}",
        "",
    ]
    return "\n".join(header + lines)


def render_dashboard_html(repos: list[str], state: dict[str, Any]) -> str:
    last_watch = format_timestamp(state.get("last_watch_at")) if state.get("last_watch_at") else "Belum pernah dicek"
    cards: list[str] = []

    for repo in repos:
        info = state.get("repos", {}).get(repo)
        esc_repo = html.escape(repo)
        if not info:
            cards.append(
                f"""
                <section class="card">
                  <div class="card-head">
                    <h2>{esc_repo}</h2>
                    <span class="badge unknown">BELUM DICEK</span>
                  </div>
                  <p class="meta">Jalankan <code>python3 ci_doctor.py watch --once</code> untuk memeriksa repo ini.</p>
                </section>
                """
            )
            continue

        checked = html.escape(format_timestamp(info.get("checked_at")))
        status = info.get("status")
        if status == "ok":
            cards.append(
                f"""
                <section class="card">
                  <div class="card-head">
                    <h2>{esc_repo}</h2>
                    <span class="badge ok">AMAN</span>
                  </div>
                  <p class="meta">Terakhir dicek: {checked}</p>
                  <p class="explanation">CI aman! Tidak ada workflow run yang gagal.</p>
                </section>
                """
            )
        elif status == "error":
            err_msg = html.escape(info.get("error", "Unknown error"))
            cards.append(
                f"""
                <section class="card">
                  <div class="card-head">
                    <h2>{esc_repo}</h2>
                    <span class="badge unknown">ERROR</span>
                  </div>
                  <p class="meta">Terakhir dicek: {checked}</p>
                  <p class="explanation">{err_msg}</p>
                </section>
                """
            )
        else:
            wf = html.escape(str(info.get("workflow_name", "-")))
            wf_path = html.escape(str(info.get("workflow_path", "-")))
            run_num = html.escape(str(info.get("run_number", "-")))
            failed_at = html.escape(str(info.get("failed_at", "-")))
            dur = html.escape(str(info.get("duration", "-")))
            link = html.escape(str(info.get("html_url", "")))
            reason = html.escape(str(info.get("short_reason", "")))
            explanation = html.escape(str(info.get("explanation", "")))
            fix = html.escape(str(info.get("fix", "")))
            failed_jobs = ", ".join(html.escape(str(j)) for j in (info.get("failed_jobs") or [])) or "-"
            skipped_jobs = ", ".join(html.escape(str(j)) for j in (info.get("skipped_jobs") or []))
            err_html = "".join(
                f"<li><strong>[{html.escape(e.get('job', '-'))}]</strong> {html.escape(e.get('message', ''))}</li>"
                for e in (info.get("errors") or [])
            )
            job_line = f"{failed_jobs} gagal"
            if skipped_jobs:
                job_line += f" &middot; {skipped_jobs} skipped"
            link_html = f'<a href="{link}" target="_blank" rel="noopener">Lihat run di GitHub &rarr;</a>' if link else ""

            cards.append(
                f"""
                <section class="card card-fail">
                  <div class="card-head">
                    <div>
                      <h2>{esc_repo}</h2>
                      <div class="sub">{wf} ({wf_path}) #{run_num} &middot; {dur}</div>
                    </div>
                    <span class="badge fail">GAGAL</span>
                  </div>
                  <p class="meta">Gagal: {failed_at} &middot; Dicek: {checked} &middot; Job: {job_line} {link_html}</p>
                  <div class="block">
                    <h3>Error Kunci &mdash; {reason}</h3>
                    <ul class="errors">{err_html}</ul>
                  </div>
                  <div class="block">
                    <h3>Penyebab</h3>
                    <p class="explanation">{explanation}</p>
                  </div>
                  <div class="block">
                    <h3>Usulan Fix <span class="readonly">read-only</span></h3>
                    <pre><code>{fix}</code></pre>
                  </div>
                </section>
                """
            )

    cards_html = "\n".join(cards)
    esc_last_watch = html.escape(last_watch)
    return f"""<!doctype html>
<html lang="id">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="60">
  <title>CI Doctor — Status Dashboard</title>
  <style>
    :root {{
      --bg: #0f172a;
      --surface: #111827;
      --card: #1e293b;
      --border: #334155;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --ok: #22c55e;
      --fail: #ef4444;
      --warn: #f59e0b;
      --accent: #38bdf8;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.55;
    }}
    .wrap {{
      max-width: 920px;
      margin: 0 auto;
      padding: 32px 20px 48px;
    }}
    header {{
      display: flex;
      justify-content: space-between;
      align-items: flex-end;
      flex-wrap: wrap;
      gap: 12px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 16px;
      margin-bottom: 24px;
    }}
    header h1 {{
      margin: 0;
      font-size: 1.75rem;
      letter-spacing: -0.02em;
    }}
    header .tagline {{
      margin: 4px 0 0;
      color: var(--muted);
      font-size: 0.92rem;
    }}
    .stamp {{
      font-size: 0.85rem;
      color: var(--muted);
      background: var(--surface);
      border: 1px solid var(--border);
      padding: 6px 12px;
      border-radius: 999px;
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 20px 22px;
      margin-bottom: 20px;
    }}
    .card-fail {{ border-left: 4px solid var(--fail); }}
    .card-head {{
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
    }}
    .card-head h2 {{ margin: 0; font-size: 1.25rem; }}
    .sub {{ color: var(--muted); font-size: 0.9rem; margin-top: 2px; }}
    .badge {{
      font-size: 0.75rem;
      font-weight: 700;
      letter-spacing: 0.06em;
      padding: 4px 10px;
      border-radius: 999px;
      white-space: nowrap;
    }}
    .badge.ok {{ background: rgba(34, 197, 94, 0.16); color: var(--ok); border: 1px solid rgba(34, 197, 94, 0.4); }}
    .badge.fail {{ background: rgba(239, 68, 68, 0.16); color: #fca5a5; border: 1px solid rgba(239, 68, 68, 0.45); }}
    .badge.unknown {{ background: rgba(245, 158, 11, 0.16); color: #fcd34d; border: 1px solid rgba(245, 158, 11, 0.4); }}
    .meta {{
      color: var(--muted);
      font-size: 0.85rem;
      margin: 10px 0 14px;
    }}
    .meta a {{ color: var(--accent); text-decoration: none; margin-left: 6px; }}
    .meta a:hover {{ text-decoration: underline; }}
    .block {{ margin-top: 14px; }}
    .block h3 {{
      margin: 0 0 6px;
      font-size: 0.88rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
    }}
    .readonly {{
      font-size: 0.7rem;
      padding: 1px 6px;
      border-radius: 4px;
      border: 1px solid var(--border);
      text-transform: lowercase;
      margin-left: 6px;
    }}
    .errors {{
      margin: 0;
      padding-left: 18px;
      color: #fecaca;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
      font-size: 0.88rem;
    }}
    .explanation {{ margin: 0; font-size: 0.96rem; }}
    pre {{
      margin: 0;
      background: #0b1220;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      overflow-x: auto;
      font-size: 0.84rem;
      line-height: 1.45;
      color: #e2e8f0;
    }}
    footer {{
      margin-top: 28px;
      color: var(--muted);
      font-size: 0.82rem;
      text-align: center;
    }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>CI Doctor</h1>
        <p class="tagline">Personal agent read-only untuk memantau GitHub Actions lewat Sprites Connector</p>
      </div>
      <div class="stamp">Dicek terakhir: {esc_last_watch}</div>
    </header>
    {cards_html}
    <footer>Auto-refresh setiap 60 detik &middot; Data JSON: <code>/api/status</code> &middot; Read-only, tanpa token manual</footer>
  </div>
</body>
</html>
"""


def make_handler(config_path: Path, state_path: Path):
    class DashboardHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                repos = load_repos(config_path)
                state = load_state(state_path)
                body = render_dashboard_html(repos, state).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/status":
                repos = load_repos(config_path)
                state = load_state(state_path)
                payload = {
                    "last_watch_at": state.get("last_watch_at"),
                    "repos": {repo: state.get("repos", {}).get(repo) for repo in repos},
                }
                body = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/health":
                body = b'{"ok":true}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Not found\n")

        def log_message(self, format: str, *args: Any) -> None:
            sys.stderr.write(f"[ci-doctor-web] {self.address_string()} - {format % args}\n")

    return DashboardHandler


def cmd_check(repo: str) -> int:
    if "/" not in repo:
        print(f"Format repo tidak valid: '{repo}'. Gunakan format owner/repo.", file=sys.stderr)
        return 2
    result = inspect_repo(repo)
    print(format_report(result))
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    state_path = Path(args.state)
    repos = load_repos(config_path)
    print(f"CI Doctor watch aktif untuk {len(repos)} repo: {', '.join(repos)}")
    if args.once:
        run_watch_cycle(repos, state_path)
        return 0
    while True:
        run_watch_cycle(repos, state_path)
        time.sleep(max(10, args.interval))


def cmd_digest(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    state_path = Path(args.state)
    repos = load_repos(config_path)
    if args.refresh:
        run_watch_cycle(repos, state_path)
    state = load_state(state_path)
    print(build_digest_text(repos, state))
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    config_path = Path(args.config)
    state_path = Path(args.state)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(config_path, state_path))
    print(f"CI Doctor dashboard berjalan di http://{args.host}:{args.port} (read-only)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard dihentikan.")
    finally:
        server.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CI Doctor - Personal agent read-only untuk diagnosa GitHub Actions."
    )
    sub = parser.add_subparsers(dest="command")

    p_check = sub.add_parser("check", help="Cek satu repo sekali jalan")
    p_check.add_argument("repo", nargs="?", default=DEFAULT_REPO, help="Format owner/repo")

    p_watch = sub.add_parser("watch", help="Pantau repo berkala & lapor hanya kegagalan baru")
    p_watch.add_argument("--config", default=str(DEFAULT_CONFIG), help="File daftar repo")
    p_watch.add_argument("--state", default=str(DEFAULT_STATE), help="File state JSON lokal")
    p_watch.add_argument("--interval", type=int, default=300, help="Interval polling (detik)")
    p_watch.add_argument("--once", action="store_true", help="Jalankan satu siklus lalu keluar")

    p_digest = sub.add_parser("digest", help="Ringkasan harian singkat siap kirim")
    p_digest.add_argument("--config", default=str(DEFAULT_CONFIG), help="File daftar repo")
    p_digest.add_argument("--state", default=str(DEFAULT_STATE), help="File state JSON lokal")
    p_digest.add_argument("--refresh", action="store_true", help="Periksa ulang repo sebelum merangkum")

    p_serve = sub.add_parser("serve", help="Sajikan halaman web dashboard status CI")
    p_serve.add_argument("--config", default=str(DEFAULT_CONFIG), help="File daftar repo")
    p_serve.add_argument("--state", default=str(DEFAULT_STATE), help="File state JSON lokal")
    p_serve.add_argument("--host", default="0.0.0.0", help="Alamat bind")
    p_serve.add_argument("--port", type=int, default=8081, help="Port HTTP")

    return parser


def main(argv: list[str]) -> int:
    # Kompatibel dengan pemanggilan lama: python3 ci_doctor.py [owner/repo]
    if len(argv) == 1:
        args_to_parse = ["check"]
    elif argv[1] in ("check", "watch", "digest", "serve", "-h", "--help"):
        args_to_parse = argv[1:]
    else:
        args_to_parse = ["check", argv[1]]

    parser = build_parser()
    args = parser.parse_args(args_to_parse)
    try:
        if args.command == "watch":
            return cmd_watch(args)
        if args.command == "digest":
            return cmd_digest(args)
        if args.command == "serve":
            return cmd_serve(args)
        return cmd_check(args.repo)
    except Exception as exc:
        print(f"CI Doctor error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
