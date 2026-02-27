import os
import re
import uuid
import json
import time
import threading
import subprocess
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, request, jsonify, send_from_directory, render_template_string

APP_TITLE = "Bulk Video Downloader (yt-dlp)"
BASE_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = BASE_DIR / "downloads"
JOBS_DIR = BASE_DIR / "jobs"
DOWNLOAD_DIR.mkdir(exist_ok=True)
JOBS_DIR.mkdir(exist_ok=True)

# Optional: put your cookies in cookies.txt (exported from browser) for private FB videos.
COOKIES_FILE = BASE_DIR / "cookies.txt"

# If you want to limit output filename length / make filesystem-safe:
def safe_filename(s: str, max_len: int = 120) -> str:
    s = re.sub(r"[\\/:*?\"<>|]+", "_", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_len:
        s = s[:max_len].rstrip()
    return s

# Keep jobs in memory for fast status access
jobs = {}
jobs_lock = threading.Lock()

def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def load_job(job_id: str):
    p = JOBS_DIR / f"{job_id}.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return None

def save_job(job: dict):
    p = JOBS_DIR / f"{job['job_id']}.json"
    p.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")


def reset_state():
    """
    Clear previous jobs and downloaded files so each run starts fresh.
    """
    # Remove old job metadata
    for p in JOBS_DIR.glob("*.json"):
        try:
            p.unlink()
        except OSError:
            pass

    # Remove downloaded files and empty subdirectories under downloads/
    for p in DOWNLOAD_DIR.rglob("*"):
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass
    # Clean up empty directories but keep the root downloads/ itself
    for p in sorted(DOWNLOAD_DIR.rglob("*"), reverse=True):
        if p.is_dir():
            try:
                p.rmdir()
            except OSError:
                pass

def ensure_yt_dlp_available():
    # We rely on 'yt-dlp' being installed in the same venv (pip install yt-dlp)
    # This check helps show a friendly error in UI.
    try:
        subprocess.run(["yt-dlp", "--version"], check=True, capture_output=True, text=True)
        return True, None
    except Exception as e:
        return False, str(e)

def normalize_urls(raw: str):
    """
    Parse pasted text into a URL list.
    Accepts:
    - one per line
    - spaces
    - comma-separated
    """
    if not raw:
        return []
    parts = re.split(r"[\s,]+", raw.strip())
    urls = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        # Very light validation
        if p.startswith("http://") or p.startswith("https://"):
            urls.append(p)
    # De-dup preserving order
    seen = set()
    out = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out

def build_output_template():
    """
    Save each video in downloads/<uploader>/<title>.ext.
    """
    # yt-dlp template variables: https://github.com/yt-dlp/yt-dlp#output-template
    return str(DOWNLOAD_DIR / "%(uploader,channel,creator,author)s" / "%(title).120s.%(ext)s")

def run_download_job(job_id: str):
    job = load_job(job_id)
    if not job:
        return

    ok, err = ensure_yt_dlp_available()
    if not ok:
        job["status"] = "error"
        job["log"].append(f"[{now_iso()}] ERROR: yt-dlp not available. Install it with: pip install yt-dlp")
        job["log"].append(f"[{now_iso()}] Details: {err}")
        save_job(job)
        with jobs_lock:
            jobs[job_id] = job
        return

    job["status"] = "running"
    job["started_at"] = now_iso()
    save_job(job)
    with jobs_lock:
        jobs[job_id] = job

    urls = job["urls"]
    total = len(urls)
    job["total"] = total
    job["done"] = 0
    job["failed"] = 0

    # Base command:
    # -N: concurrent fragments (safe)
    # --retries/--fragment-retries: resilience
    # --no-playlist: avoid pulling entire playlists unintentionally
    # --no-part: optional, but can help if you don't want .part files. We keep .part by default.
    cmd_base = [
        "yt-dlp",
        "--no-playlist",
        "-N", "4",
        "--retries", "5",
        "--fragment-retries", "5",
        "-o", build_output_template(),
    ]

    # If cookies.txt exists, use it (helps for private FB videos you can access)
    if COOKIES_FILE.exists():
        cmd_base += ["--cookies", str(COOKIES_FILE)]
        job["log"].append(f"[{now_iso()}] Using cookies from: {COOKIES_FILE.name}")
    else:
        job["log"].append(f"[{now_iso()}] No cookies.txt found. Public links should work; private FB may fail.")

    save_job(job)
    with jobs_lock:
        jobs[job_id] = job

    for idx, url in enumerate(urls, start=1):
        if job.get("cancelled"):
            job["status"] = "cancelled"
            job["log"].append(f"[{now_iso()}] Cancelled by user.")
            save_job(job)
            with jobs_lock:
                jobs[job_id] = job
            return

        job["current"] = {"index": idx, "url": url}
        job["log"].append(f"[{now_iso()}] ({idx}/{total}) Downloading: {url}")
        save_job(job)
        with jobs_lock:
            jobs[job_id] = job

        # Run yt-dlp for this single URL
        try:
            proc = subprocess.run(
                cmd_base + [url],
                capture_output=True,
                text=True
            )

            if proc.returncode == 0:
                job["done"] += 1
                job["log"].append(f"[{now_iso()}] ✅ DONE ({idx}/{total})")
            else:
                job["failed"] += 1
                job["log"].append(f"[{now_iso()}] ❌ FAILED ({idx}/{total}) returncode={proc.returncode}")
                # Add last few lines of stderr for debugging (not huge spam)
                stderr_tail = "\n".join((proc.stderr or "").splitlines()[-12:])
                if stderr_tail.strip():
                    job["log"].append(f"[{now_iso()}] stderr tail:\n{stderr_tail}")

        except Exception as e:
            job["failed"] += 1
            job["log"].append(f"[{now_iso()}] ❌ EXCEPTION ({idx}/{total}): {e}")

        save_job(job)
        with jobs_lock:
            jobs[job_id] = job

    job["status"] = "finished"
    job["finished_at"] = now_iso()
    job["log"].append(f"[{now_iso()}] Finished. Done={job['done']}, Failed={job['failed']}.")
    save_job(job)
    with jobs_lock:
        jobs[job_id] = job


HTML = """
<!doctype html>
<html>
<head>
  <meta charset="utf-8" />
  <title>{{title}}</title>
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <style>
    body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Arial; margin: 0; background:#0b0f14; color:#e8eef7; }
    .wrap { max-width: 980px; margin: 0 auto; padding: 24px; }
    .card { background:#0f1621; border:1px solid #1f2a3a; border-radius: 14px; padding: 16px; margin: 14px 0; }
    textarea { width: 100%; min-height: 160px; background:#0b0f14; color:#e8eef7; border:1px solid #243044; border-radius: 12px; padding: 12px; font-size: 14px; }
    input[type="text"] { width:100%; background:#0b0f14; color:#e8eef7; border:1px solid #243044; border-radius: 12px; padding: 10px; font-size: 14px; }
    button { background:#2d6cdf; border:0; color:white; padding: 10px 14px; border-radius: 12px; cursor:pointer; font-weight: 600; }
    button.secondary { background:#1a2332; border:1px solid #2b3a55; }
    button.danger { background:#d93b3b; }
    .row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
    .muted { color:#a9b4c2; font-size: 13px; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono"; font-size: 12.5px; white-space: pre-wrap; }
    a { color:#8bb7ff; text-decoration:none; }
    .pill { display:inline-block; padding: 4px 10px; border-radius: 999px; border:1px solid #2b3a55; background:#0b0f14; font-size: 12px; }
    .grid2 { display:grid; grid-template-columns: 1fr 1fr; gap: 12px; }
    @media (max-width: 760px) { .grid2 { grid-template-columns: 1fr; } }
  </style>
</head>
<body>
  <div class="wrap">
    <h1 style="margin:0 0 6px 0;">{{title}}</h1>
    <div class="muted">Paste many links → download sequentially using <span class="pill">yt-dlp</span>. Runs locally on your machine.</div>

    <div class="card">
      <div class="grid2">
        <div>
          <div style="margin: 8px 0 6px;">Links (one per line or space-separated)</div>
          <textarea id="urls" placeholder="https://www.facebook.com/...&#10;https://www.youtube.com/watch?v=..."></textarea>
          <div class="muted" style="margin-top:8px;">
            Tip: Put <b>cookies.txt</b> in the same folder (optional) to download videos you can access while logged in (useful for private FB).
          </div>
        </div>
        <div>
          <div style="margin: 8px 0 6px;">Job name (optional)</div>
          <input id="jobname" type="text" placeholder="e.g. Feb24 batch" />
          <div class="row" style="margin-top:12px;">
            <button onclick="startJob()">Start download</button>
            <button class="secondary" onclick="resetForm()">Reset</button>
            <button class="secondary" onclick="refreshJobs()">Refresh jobs</button>
            <a href="/downloads" style="margin-left:auto;">Open downloads</a>
          </div>
          <div id="startMsg" class="muted" style="margin-top:12px;"></div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="row">
        <div style="font-weight:700;">Jobs</div>
        <div class="muted">Auto refresh every 2s</div>
      </div>
      <div id="jobs"></div>
    </div>
  </div>

<script>
let timer = null;

async function startJob() {
  const urls = document.getElementById("urls").value;
  const name = document.getElementById("jobname").value;
  const res = await fetch("/api/jobs", {
    method: "POST",
    headers: {"Content-Type":"application/json"},
    body: JSON.stringify({ urls, name })
  });
  const data = await res.json();
  if (!res.ok) {
    document.getElementById("startMsg").innerText = "Error: " + (data.error || "unknown");
    return;
  }
  document.getElementById("startMsg").innerHTML = `Started: <a href="#${data.job_id}">${data.job_id}</a>`;
  document.getElementById("urls").value = "";
  refreshJobs();
  if (!timer) timer = setInterval(refreshJobs, 2000);
}

function resetForm() {
  document.getElementById("urls").value = "";
  document.getElementById("jobname").value = "";
  document.getElementById("startMsg").innerText = "";
}

function badge(status) {
  const s = (status || "").toLowerCase();
  if (s === "running") return "🟦 running";
  if (s === "finished") return "🟩 finished";
  if (s === "error") return "🟥 error";
  if (s === "cancelled") return "🟨 cancelled";
  return "⬜ queued";
}

async function cancel(jobId) {
  await fetch(`/api/jobs/${jobId}/cancel`, { method: "POST" });
  refreshJobs();
}

async function refreshJobs() {
  const res = await fetch("/api/jobs");
  const data = await res.json();
  const wrap = document.getElementById("jobs");
  wrap.innerHTML = "";

  const jobs = data.jobs || [];
  if (!jobs.length) {
    wrap.innerHTML = `<div class="muted" style="margin-top:10px;">No jobs yet.</div>`;
    return;
  }

  for (const j of jobs) {
    const div = document.createElement("div");
    div.className = "card";
    div.id = j.job_id;

    const current = j.current ? `(${j.current.index}/${j.total}) ${j.current.url}` : "";
    const logTail = (j.log_tail || []).join("\\n");

    div.innerHTML = `
      <div class="row">
        <div style="font-weight:800;">${j.name || j.job_id}</div>
        <div class="pill">${badge(j.status)}</div>
        <div class="muted" style="margin-left:auto;">Created: ${j.created_at}</div>
      </div>
      <div class="muted" style="margin-top:8px;">
        Done: <b>${j.done}</b> / ${j.total} &nbsp; | &nbsp; Failed: <b>${j.failed}</b>
      </div>
      <div class="muted" style="margin-top:6px;">${current}</div>

      <div class="row" style="margin-top:10px;">
        <button class="secondary" onclick="window.location='/downloads'">Downloads</button>
        ${j.status === "running" ? `<button class="danger" onclick="cancel('${j.job_id}')">Cancel</button>` : ``}
      </div>

      <div class="mono" style="margin-top:10px; border-top:1px solid #1f2a3a; padding-top:10px;">${escapeHtml(logTail)}</div>
    `;
    wrap.appendChild(div);
  }
}

function escapeHtml(s) {
  return (s || "").replace(/[&<>"']/g, c => ({
    "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"
  }[c]));
}

refreshJobs();
timer = setInterval(refreshJobs, 2000);
</script>

</body>
</html>
"""

app = Flask(__name__)

@app.route("/")
def index():
    return render_template_string(HTML, title=APP_TITLE)

@app.route("/api/jobs", methods=["GET"])
def list_jobs():
    # Load job files and return summary
    job_files = sorted(JOBS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in job_files[:50]:
        j = json.loads(p.read_text(encoding="utf-8"))
        out.append({
            "job_id": j["job_id"],
            "name": j.get("name", ""),
            "status": j.get("status", "queued"),
            "created_at": j.get("created_at", ""),
            "started_at": j.get("started_at", ""),
            "finished_at": j.get("finished_at", ""),
            "total": j.get("total", 0),
            "done": j.get("done", 0),
            "failed": j.get("failed", 0),
            "current": j.get("current"),
            "log_tail": j.get("log", [])[-25:],
        })
    return jsonify({"jobs": out})

@app.route("/api/jobs", methods=["POST"])
def create_job():
    payload = request.get_json(force=True, silent=True) or {}
    raw_urls = payload.get("urls", "")
    name = payload.get("name", "").strip()

    urls = normalize_urls(raw_urls)
    if not urls:
        return jsonify({"error": "No valid URLs found. Paste http(s) links."}), 400

    job_id = uuid.uuid4().hex[:10]
    job = {
        "job_id": job_id,
        "name": name,
        "status": "queued",
        "created_at": now_iso(),
        "started_at": "",
        "finished_at": "",
        "urls": urls,
        "total": len(urls),
        "done": 0,
        "failed": 0,
        "current": None,
        "cancelled": False,
        "log": [
            f"[{now_iso()}] Job created with {len(urls)} URLs."
        ],
    }
    save_job(job)
    with jobs_lock:
        jobs[job_id] = job

    t = threading.Thread(target=run_download_job, args=(job_id,), daemon=True)
    t.start()

    return jsonify({"job_id": job_id, "total": len(urls)})

@app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
def cancel_job(job_id):
    job = load_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    job["cancelled"] = True
    job["log"].append(f"[{now_iso()}] Cancel requested.")
    save_job(job)
    with jobs_lock:
        jobs[job_id] = job
    return jsonify({"ok": True})

@app.route("/downloads")
def downloads_page():
    # Simple listing of downloaded files
    files = []
    for p in DOWNLOAD_DIR.rglob("*"):
        if p.is_file():
            rel = p.relative_to(DOWNLOAD_DIR).as_posix()
            files.append(rel)
    files.sort(reverse=True)

    html = """
    <!doctype html>
    <html><head><meta charset="utf-8" />
      <title>Downloads</title>
      <meta name="viewport" content="width=device-width, initial-scale=1" />
      <style>
        body { font-family: ui-sans-serif, system-ui; background:#0b0f14; color:#e8eef7; margin:0; }
        .wrap { max-width: 980px; margin: 0 auto; padding: 24px; }
        a { color:#8bb7ff; text-decoration:none; }
        .card { background:#0f1621; border:1px solid #1f2a3a; border-radius: 14px; padding: 16px; margin: 14px 0; }
        .muted { color:#a9b4c2; font-size: 13px; }
        .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas; font-size: 13px; }
      </style>
    </head>
    <body>
      <div class="wrap">
        <div style="display:flex; gap:10px; align-items:center;">
          <h1 style="margin:0;">Downloads</h1>
          <div style="margin-left:auto; display:flex; gap:8px; align-items:center;">
            <button onclick="clearAll()" style="background:#d93b3b; border:0; color:white; padding:6px 10px; border-radius:10px; cursor:pointer; font-size:12px;">Clear all</button>
            <a href="/">← Back</a>
          </div>
        </div>
        <div class="muted">Files are saved under <span class="mono">downloads/</span></div>

        <div class="card">
          {% if files %}
            <div class="muted" style="margin-bottom:10px;">{{files|length}} files</div>
            <ul>
              {% for f in files %}
                <li class="mono"><a href="/download/{{f}}">{{f}}</a></li>
              {% endfor %}
            </ul>
          {% else %}
            <div class="muted">No files yet.</div>
          {% endif %}
        </div>
      </div>
      <script>
      async function clearAll() {
        if (!confirm("Clear all downloaded files and job history?")) return;
        const res = await fetch("/api/clear", { method: "POST" });
        if (res.ok) {
          window.location.reload();
        } else {
          alert("Failed to clear. Please try again.");
        }
      }
      </script>
    </body></html>
    """
    return render_template_string(html, files=files)

@app.route("/download/<path:relpath>")
def download_file(relpath):
    # Serve files from downloads directory
    return send_from_directory(DOWNLOAD_DIR, relpath, as_attachment=True)


@app.route("/api/clear", methods=["POST"])
def api_clear():
    """
    Clear all downloaded files and job metadata.
    """
    reset_state()
    return jsonify({"ok": True})

if __name__ == "__main__":
    print(f"\n{APP_TITLE}")
    print("Running on http://127.0.0.1:5050")
    app.run(host="127.0.0.1", port=5050, debug=True)