#!/usr/bin/env python3
import base64
import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
import urllib.request
import urllib.error

JOBS_DIR = "/tmp/jobs"
# Two chunk sets: A = 30 s from the start, B = 45 s with a 15 s offset.
# Different cut boundaries make the model produce different errors, so merging yields a fuller transcript.
CHUNK_SETS = (("a", 30, 0), ("b", 45, 15))
MAX_JOB_AGE = 3 * 3600
N8N_INTERNAL = os.environ.get("N8N_INTERNAL", "http://n8n-main:5678")
N8N_FORM_PATH = os.environ.get("N8N_FORM_PATH", "/form/youtube-transcript")
COOKIE_FILE = os.environ.get("YT_COOKIES", "/app/cookies.txt")
YT_RE = re.compile(r"^https?://(?:www\.|m\.|music\.)?(?:youtube\.com|youtu\.be)/", re.I)

os.makedirs(JOBS_DIR, exist_ok=True)
jobs = {}
progress = {}
PROGRESS_JOBS = {}
job_to_exec = {}
state = {"pending_exec": None}
lock = threading.Lock()


def cleanup_old_jobs():
    now = time.time()
    try:
        for name in os.listdir(JOBS_DIR):
            path = os.path.join(JOBS_DIR, name)
            if os.path.isdir(path) and now - os.path.getmtime(path) > MAX_JOB_AGE:
                shutil.rmtree(path, ignore_errors=True)
    except Exception:
        pass
    try:
        for key, value in list(progress.items()):
            if now - value.get("updated", 0) > 6 * 3600:
                progress.pop(key, None)
    except Exception:
        pass


def run(cmd, timeout=900):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def short_error(stderr, stdout=""):
    text = (stderr or stdout or "").strip()
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    msg = lines[-1] if lines else "unknown error"
    if msg.startswith("ERROR:"):
        msg = msg[6:].strip()
    return msg[:400]


def extract(url):
    if not YT_RE.match(url):
        raise ValueError("This is not a valid YouTube link.")

    job_id = uuid.uuid4().hex
    job_dir = os.path.join(JOBS_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)

    out_tpl = os.path.join(job_dir, "source.%(ext)s")
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--no-progress",
        "--no-warnings",
        "--no-part",
        "--retries", "3",
        "--socket-timeout", "30",
        "-f", "bestaudio/best",
        "-o", out_tpl,
        "--print", "after_move:%(title)s",
        url,
    ]
    cookie_args = []
    cookie_tmp = None
    try:
        if os.path.isfile(COOKIE_FILE) and os.path.getsize(COOKIE_FILE) > 0:
            cookie_tmp = os.path.join(job_dir, "cookies.txt")
            shutil.copyfile(COOKIE_FILE, cookie_tmp)
            os.chmod(cookie_tmp, 0o600)
            cookie_args = ["--cookies", cookie_tmp]
    except OSError:
        cookie_tmp = None
        cookie_args = []
    if cookie_args:
        cmd = cmd[:-1] + cookie_args + [cmd[-1]]

    try:
        res = run(cmd, timeout=900)
    finally:
        if cookie_tmp:
            try:
                os.remove(cookie_tmp)
            except OSError:
                pass
    if res.returncode != 0:
        shutil.rmtree(job_dir, ignore_errors=True)
        msg = short_error(res.stderr, res.stdout)
        if "Sign in to confirm" in msg or "not a bot" in msg:
            msg = "YouTube requires verification (bot check). Add a cookies.txt file (browser cookies for youtube.com) and try again."
        raise RuntimeError(msg)

    title = ""
    out_lines = [l.strip() for l in (res.stdout or "").splitlines() if l.strip()]
    if out_lines:
        title = out_lines[-1]

    files = [p for p in glob.glob(os.path.join(job_dir, "source.*")) if os.path.isfile(p)]
    if not files:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise RuntimeError("Failed to download audio from the video.")
    source = files[0]

    probe = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", source], timeout=60)
    try:
        duration = float((probe.stdout or "0").strip())
    except Exception:
        duration = 0.0

    chunk_map = {}
    for tag, seconds, offset in CHUNK_SETS:
        pattern = os.path.join(job_dir, "chunk%s_%%03d.mp3" % tag.upper())
        ff_cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        if offset:
            ff_cmd += ["-ss", str(offset)]
        ff_cmd += [
            "-i", source, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "32k",
            "-f", "segment", "-segment_time", str(seconds), "-reset_timestamps", "1",
            pattern,
        ]
        ff = run(ff_cmd, timeout=900)
        if ff.returncode != 0:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise RuntimeError("Failed to process audio: " + short_error(ff.stderr))

        items = []
        for idx, path in enumerate(sorted(glob.glob(pattern.replace("%03d", "*")))):
            start = offset + idx * seconds
            end = min(start + seconds, duration) if duration else start + seconds
            items.append({
                "set": tag,
                "index": idx,
                "file": os.path.basename(path),
                "start": start,
                "end": end,
            })
        chunk_map[tag] = items

    try:
        os.remove(source)
    except OSError:
        pass

    total = sum(len(v) for v in chunk_map.values())
    if total == 0:
        shutil.rmtree(job_dir, ignore_errors=True)
        raise RuntimeError("No audio chunks were generated.")

    with lock:
        jobs[job_id] = {"dir": job_dir, "chunks": chunk_map, "title": title, "duration": duration, "created": time.time()}

    flat = []
    for tag, _, _ in CHUNK_SETS:
        for c in chunk_map.get(tag, []):
            flat.append({
                "set": c["set"],
                "index": c["index"],
                "start": c["start"],
                "end": c["end"],
            })

    return {
        "job_id": job_id,
        "title": title,
        "duration": int(duration) if duration else None,
        "chunk_count": total,
        "chunks": flat,
    }


def register_start(exec_id):
    with lock:
        state["pending_exec"] = str(exec_id)
        progress[str(exec_id)] = {"stage": "downloading", "done": 0, "total": 0, "note": "", "updated": time.time()}


def note_chunk_served(job_id, total):
    with lock:
        st = PROGRESS_JOBS.setdefault(job_id, {"done": 0, "total": total, "stage": "transcription"})
        st["done"] = min(st["total"], st["done"] + 1)
        st["stage"] = "transcription"
        exec_id = job_to_exec.get(job_id)
        if not exec_id and state.get("pending_exec"):
            exec_id = state["pending_exec"]
            job_to_exec[job_id] = exec_id
        if exec_id:
            progress[str(exec_id)] = {
                "stage": "transcription",
                "done": st["done"],
                "total": st["total"],
                "note": "",
                "updated": time.time(),
            }


def get_chunk(job_id, tag, index):
    with lock:
        job = jobs.get(job_id)
    if not job:
        raise KeyError("Job not found (expired?).")
    items = job["chunks"].get(tag) or []
    if index < 0 or index >= len(items):
        raise KeyError("No such chunk.")
    c = items[index]
    path = os.path.join(job["dir"], c["file"])
    if not os.path.isfile(path):
        raise KeyError("Chunk file no longer exists.")
    with open(path, "rb") as f:
        data = f.read()
    note_chunk_served(job_id, sum(len(v) for v in job["chunks"].values()))
    return {
        "set": c["set"],
        "index": c["index"],
        "start": c["start"],
        "end": c["end"],
        "audio_base64": base64.b64encode(data).decode("ascii"),
    }



UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>YouTube Transcript</title>
<style>
:root { color-scheme: light; }
body { margin:0; background:#f7f7f5; color:#1a1a1a; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif; line-height:1.6; }
.wrap { max-width:780px; margin:0 auto; padding:40px 20px 64px; }
h1 { font-size:26px; line-height:1.3; margin:0 0 8px; }
.lead { margin:0 0 24px; color:#555; font-size:16px; }
label { display:block; font-weight:600; font-size:15px; margin:0 0 6px; }
input { width:100%; box-sizing:border-box; padding:11px 13px; font-size:16px; border:1px solid #d6d6d0; border-radius:8px; background:#fff; margin:0 0 16px; }
input:focus-visible { outline:3px solid #1a4fd6; outline-offset:1px; }
button { padding:11px 20px; font-size:16px; border:0; border-radius:8px; background:#1a1a1a; color:#fff; cursor:pointer; }
button:hover { background:#333; }
button:disabled { background:#8a8a8a; cursor:default; }
.box { background:#fff; border:1px solid #e2e2de; border-radius:10px; padding:20px 22px; }
.err { color:#8a1b1b; }
.bar { height:10px; background:#e8e8e4; border-radius:6px; overflow:hidden; margin:12px 0 8px; }
.bar > div { height:100%; width:0; background:#1a1a1a; transition:width .4s ease; }
.mono { font-variant-numeric:tabular-nums; }
.hidden { display:none; }
iframe { width:100%; border:0; border-radius:10px; background:#fff; min-height:70vh; }
</style>
</head>
<body>
<div class="wrap">
  <h1>YouTube Transcript</h1>
  <p class="lead">Paste a video link and enter the password. You will see live progress and the finished transcript.</p>

  <form id="f" class="box">
    <label for="link">YouTube video link</label>
    <input id="link" name="link" type="url" required placeholder="https://www.youtube.com/watch?v=...">
    <label for="password">Password</label>
    <input id="password" name="password" type="password" required>
    <button id="go" type="submit">Transcribe</button>
    <p id="err" class="err hidden"></p>
  </form>

  <div id="prog" class="box hidden" style="margin-top:18px">
    <strong id="stage">Starting…</strong>
    <div class="bar"><div id="fill"></div></div>
    <p class="mono" id="detail" style="margin:0;color:#555;font-size:15px"></p>
  </div>

  <div id="result" style="margin-top:18px" class="hidden">
    <iframe id="frame" title="Transcript"></iframe>
  </div>
</div>
<script>
const form = document.getElementById('f');
const go = document.getElementById('go');
const err = document.getElementById('err');
const prog = document.getElementById('prog');
const stageEl = document.getElementById('stage');
const fillEl = document.getElementById('fill');
const detailEl = document.getElementById('detail');
const resultEl = document.getElementById('result');
const frame = document.getElementById('frame');

const LABELS = {
  downloading: 'Downloading audio from YouTube',
  transcription: 'Transcribing chunks',
  merging: 'Assembling transcript',
  speakers: 'Identifying speakers',
  done: 'Done',
  unknown: 'Waiting for server'
};

function fmtTime(sec) {
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return m + ':' + (s < 10 ? '0' + s : s);
}

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  err.classList.add('hidden');
  go.disabled = true;
  resultEl.classList.add('hidden');
  const started = Date.now();

  let resp;
  try {
    resp = await fetch('/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ link: document.getElementById('link').value, password: document.getElementById('password').value })
    });
  } catch (e) {
    err.textContent = 'Could not connect to the server.';
    err.classList.remove('hidden');
    go.disabled = false;
    return;
  }

  const data = await resp.json().catch(() => ({}));
  if (!resp.ok || !data.id) {
    err.textContent = data.error || 'Failed to start.';
    err.classList.remove('hidden');
    go.disabled = false;
    return;
  }

  prog.classList.remove('hidden');
  const poll = async () => {
    let p = {};
    try {
      const r = await fetch('/progress/' + encodeURIComponent(data.id));
      p = await r.json();
    } catch (e) {}
    let status = 'running';
    try {
      const sr = await fetch('/status/' + encodeURIComponent(data.id) + (data.signature ? '?signature=' + encodeURIComponent(data.signature) : ''));
      status = (await sr.text()).trim();
    } catch (e) {}
    const label = LABELS[p.stage] || p.stage || 'Working';
    const pct = p.total ? Math.min(100, Math.round(100 * p.done / p.total)) : (p.stage === 'done' ? 100 : 5);
    stageEl.textContent = label;
    fillEl.style.width = pct + '%';
    const elapsed = Math.round((Date.now() - started) / 1000);
    let extra = 'elapsed ' + fmtTime(elapsed);
    if (p.total) extra += ' · ' + p.done + '/' + p.total + ' chunks';
    if (p.stage && p.stage !== 'done' && p.total && p.done > 0) {
      const per = elapsed / p.done;
      extra += ' · about ' + fmtTime(Math.max(0, Math.round(per * (p.total - p.done)))) + ' remaining';
    }
    detailEl.textContent = extra;

    if (status === 'form-waiting' || (p.stage === 'done' && p.total > 0 && p.done >= p.total)) {
      prog.classList.add('hidden');
      resultEl.classList.remove('hidden');
      frame.src = '/result/' + encodeURIComponent(data.id) + (data.signature ? '?signature=' + encodeURIComponent(data.signature) : '');
      go.disabled = false;
      return;
    }
    setTimeout(poll, 1500);
  };
  poll();
});
</script>
</body>
</html>
"""

class Handler(BaseHTTPRequestHandler):
    server_version = "yt-transcriber"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass

    def send_json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                return self.send_json(200, {"ok": True})

            if parsed.path in ("/", "/index.html"):
                body = UI_HTML.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path.startswith("/result/"):
                exec_id = parsed.path.split("/")[-1]
                query = ("?" + parsed.query) if parsed.query else ""
                url = N8N_INTERNAL + "/form-waiting/" + exec_id + query
                try:
                    with urllib.request.urlopen(url, timeout=60) as r:
                        html = r.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html)))
                    self.end_headers()
                    self.wfile.write(html)
                except Exception as e:
                    self.send_json(502, {"error": str(e)[:200]})
                return

            m = re.match(r"^/progress/([0-9A-Za-z_-]{4,64})$", parsed.path)
            if m:
                with lock:
                    data = progress.get(m.group(1))
                if not data:
                    data = {"stage": "downloading", "done": 0, "total": 0, "updated": 0}
                return self.send_json(200, data)

            if parsed.path.startswith("/status/"):
                exec_id = parsed.path.split("/")[-1]
                query = ("?" + parsed.query) if parsed.query else ""
                url = N8N_INTERNAL + "/form-waiting/" + exec_id + "/n8n-execution-status" + query
                try:
                    with urllib.request.urlopen(url, timeout=30) as r:
                        body = r.read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except Exception as e:
                    self.send_json(502, {"error": str(e)[:200]})
                return

            m = re.match(r"^/jobs/([0-9a-f]{32})/chunks/([a-z])/(\d+)$", parsed.path)
            if m:
                try:
                    return self.send_json(200, get_chunk(m.group(1), m.group(2), int(m.group(3))))
                except KeyError as e:
                    return self.send_json(404, {"error": str(e.args[0])})
                except Exception as e:
                    return self.send_json(500, {"error": str(e)})

            m = re.match(r"^/jobs/([0-9a-f]{32})/chunks/(\d+)$", parsed.path)
            if m:
                try:
                    return self.send_json(200, get_chunk(m.group(1), "a", int(m.group(2))))
                except KeyError as e:
                    return self.send_json(404, {"error": str(e.args[0])})
                except Exception as e:
                    return self.send_json(500, {"error": str(e)})

            return self.send_json(404, {"error": "not found"})
        except Exception as e:
            try:
                self.send_json(500, {"error": str(e)})
            except Exception:
                pass

    def do_POST(self):
        try:
            parsed = urlparse(self.path)

            if parsed.path.startswith("/result/"):
                exec_id = parsed.path.split("/")[-1]
                query = ("?" + parsed.query) if parsed.query else ""
                url = N8N_INTERNAL + "/form-waiting/" + exec_id + query
                req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=30) as r:
                        body = r.read()
                        code = r.status
                except urllib.error.HTTPError as e:
                    body = e.read()
                    code = e.code
                except Exception as e:
                    return self.send_json(502, {"error": str(e)[:200]})
                self.send_response(code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            m = re.match(r"^/progress/([0-9A-Za-z_-]{4,64})$", parsed.path)
            if m:
                length = int(self.headers.get("Content-Length", "0") or "0")
                payload = {}
                if length > 0:
                    try:
                        payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    except Exception:
                        payload = {}
                with lock:
                    progress[m.group(1)] = {
                        "stage": str(payload.get("stage", ""))[:60],
                        "done": int(payload.get("done", 0) or 0),
                        "total": int(payload.get("total", 0) or 0),
                        "note": str(payload.get("note", ""))[:120],
                        "updated": time.time(),
                    }
                return self.send_json(200, {"ok": True})

            if parsed.path == "/start":
                length = int(self.headers.get("Content-Length", "0") or "0")
                payload = {}
                if length > 0:
                    try:
                        payload = json.loads(self.rfile.read(length).decode("utf-8"))
                    except Exception:
                        payload = {}
                link = str(payload.get("link", "")).strip()
                password = str(payload.get("password", ""))
                if not link or not password:
                    return self.send_json(400, {"error": "Provide a link and password."})
                boundary = "----n8nform%s" % uuid.uuid4().hex
                parts = []
                for name, value in (("field-0", link), ("field-1", password)):
                    parts.append("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, name, value))
                parts.append("--%s--\r\n" % boundary)
                body = "".join(parts).encode("utf-8")
                req = urllib.request.Request(
                    N8N_INTERNAL + N8N_FORM_PATH,
                    data=body,
                    headers={"Content-Type": "multipart/form-data; boundary=" + boundary},
                )
                try:
                    with urllib.request.urlopen(req, timeout=60) as r:
                        raw = r.read().decode("utf-8", "replace")
                except urllib.error.HTTPError as e:
                    return self.send_json(502, {"error": "n8n rejected the request (%s)" % e.code})
                except Exception as e:
                    return self.send_json(502, {"error": "no connection to n8n: " + str(e)[:120]})
                m = re.search(r"form-waiting/(\d+)\?signature=([0-9a-f]+)", raw)
                if not m:
                    return self.send_json(502, {"error": "n8n did not return a result URL"})
                register_start(m.group(1))
                return self.send_json(200, {"id": m.group(1), "signature": m.group(2)})

            if parsed.path != "/extract":
                return self.send_json(404, {"error": "not found"})

            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0 or length > 100000:
                return self.send_json(400, {"error": "no data"})
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return self.send_json(400, {"error": "invalid JSON"})
            url = str(body.get("url", "")).strip()
            cleanup_old_jobs()
            try:
                result = extract(url)
            except ValueError as e:
                return self.send_json(400, {"error": str(e)})
            except subprocess.TimeoutExpired:
                return self.send_json(504, {"error": "Audio download took too long."})
            except Exception as e:
                return self.send_json(422, {"error": str(e)})
            return self.send_json(200, result)
        except Exception as e:
            try:
                self.send_json(500, {"error": str(e)})
            except Exception:
                pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8790"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.serve_forever()
