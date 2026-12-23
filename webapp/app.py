"""
Zingy Web App - Serverless-ready Flask backend with robust yt-dlp engine.

Works both:
- Serverlessly on Vercel (stateless /api/formats, /api/download, /api/stream;
  no background threads, no writes outside /tmp).
- Locally as a standalone Flask server on PORT (default 4321) with full
  backwards-compatible async polling (/api/progress/<id>, /api/file/<id>).
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone

# Ensure sibling modules (engine.py, ytdlp_updater.py) are importable whether
# launched via `python webapp/app.py` or imported by Vercel's `api/index.py`.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from flask import Flask, Response, jsonify, render_template, request, stream_with_context
from flask_cors import CORS

import engine
from ytdlp_updater import ensure_latest_ytdlp, get_installed_version

IS_SERVERLESS = bool(
    os.environ.get("VERCEL")
    or os.environ.get("AWS_LAMBDA_FUNCTION_NAME")
    or os.environ.get("ZINGY_SERVERLESS")
)

# Vercel Python serverless functions enforce a 4.5 MB response payload limit.
# Above this threshold on serverless, we hand the browser the resolved direct
# CDN URL so large videos download cleanly without hitting HTTP 413.
SERVERLESS_PROXY_MAX_BYTES = int(
    os.environ.get("ZINGY_SERVERLESS_PROXY_MAX_BYTES", str(4 * 1024 * 1024))
)

TOKEN_TTL_SECONDS = 600
TOKEN_SECRET = (
    os.environ.get("ZINGY_TOKEN_SECRET")
    or os.environ.get("VERCEL_URL")
    or "zingy-stateless-stream-secret"
).encode("utf-8")

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static"),
)
CORS(app)

# Visit tracking — use /tmp on read-only serverless filesystems
VISIT_LOG = (
    os.path.join(tempfile.gettempdir(), "zingy_visit_logs.json")
    if IS_SERVERLESS
    else os.path.join(BASE_DIR, "visit_logs.json")
)

# Stateful in-memory tracking (used only in non-serverless local mode)
downloads = {}
downloads_lock = threading.Lock()
DOWNLOAD_TTL_SECONDS = 900
TEMP_PREFIX = engine.TEMP_PREFIX


def _sign_token(payload_dict):
    """Create a compact URL-safe HMAC-signed stateless token."""
    raw = json.dumps(payload_dict, separators=(",", ":"), sort_keys=True).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii")
    sig = hmac.new(TOKEN_SECRET, body.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{body}.{sig}"


def _verify_token(token):
    """Verify and decode a stateless stream token. Returns dict or None."""
    if not token or "." not in token:
        return None
    try:
        body, sig = token.rsplit(".", 1)
        expected = hmac.new(TOKEN_SECRET, body.encode("ascii"), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body.encode("ascii")).decode("utf-8"))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def log_visit():
    """Log requests best-effort; never fail a request on read-only filesystems."""
    if request.path in ("/api/health", "/favicon.ico"):
        return
    ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    if ip and "," in ip:
        ip = ip.split(",")[0].strip()

    visit = {
        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "ip_address": ip or "unknown",
        "user_agent": request.headers.get("User-Agent", ""),
        "path": request.path,
        "referrer": request.headers.get("Referer", ""),
        "method": request.method,
        "host": request.headers.get("Host", ""),
    }

    try:
        visits = []
        if os.path.exists(VISIT_LOG):
            with open(VISIT_LOG, "r", encoding="utf-8") as f:
                content = f.read().strip()
                if content:
                    visits = json.loads(content)
        visits.append(visit)
        if len(visits) > 10000:
            visits = visits[-10000:]
        with open(VISIT_LOG, "w", encoding="utf-8") as f:
            json.dump(visits, f, indent=2, ensure_ascii=False)
    except OSError:
        pass
    except Exception:
        pass


@app.before_request
def before_request():
    log_visit()


class DownloadProgress:
    """Track download progress for local stateful Flask mode."""

    def __init__(self, download_id):
        self.download_id = download_id
        self.progress = 0
        self.status = "starting"
        self.filename = ""
        self.mime_type = "video/mp4"
        self.error = None
        self.speed = ""
        self.eta = ""
        self.title = ""
        self.created_at = time.time()
        self._filepath = None
        self._workdir = None

    def hook(self, d):
        status = d.get("status", "unknown")
        if status == "downloading":
            self.status = "downloading"
            total = d.get("total_bytes") or d.get("total_bytes_estimate", 0)
            downloaded = d.get("downloaded_bytes", 0)
            if total > 0:
                self.progress = int((downloaded / total) * 100)
            speed = d.get("speed", 0)
            if speed:
                self.speed = f"{speed / 1024 / 1024:.1f} MB/s"
            eta = d.get("eta", 0)
            if eta:
                self.eta = f"{int(eta)}s"
        elif status == "finished":
            self.status = "processing"
            self.progress = 100
        elif status == "error":
            self.status = "error"
            self.error = str(d.get("error", "Unknown error"))

    def to_dict(self):
        return {
            "id": self.download_id,
            "progress": self.progress,
            "status": self.status,
            "filename": os.path.basename(self.filename) if self.filename else "",
            "error": self.error,
            "speed": self.speed,
            "eta": self.eta,
            "title": self.title,
        }


def _remove_workdir(progress):
    workdir = getattr(progress, "_workdir", None)
    if workdir and os.path.isdir(workdir):
        shutil.rmtree(workdir, ignore_errors=True)
    progress._workdir = None
    progress._filepath = None


def download_video_task(download_id, url, format_id):
    """Background task for local stateful mode."""
    progress = downloads.get(download_id)
    if not progress:
        return

    workdir = tempfile.mkdtemp(prefix=TEMP_PREFIX)
    progress._workdir = workdir
    progress.status = "checking"

    result = engine.download_to_workdir(
        url=url,
        format_id=format_id,
        workdir=workdir,
        progress_hook=progress.hook,
    )

    if result.get("success"):
        progress._filepath = result["filepath"]
        progress.filename = result["filename"]
        progress.mime_type = result.get("mime_type", "video/mp4")
        progress.title = result.get("title", "Unknown")
        progress.progress = 100
        progress.status = "completed"
    else:
        progress.status = "error"
        progress.error = result.get("error", "Download failed")
        _remove_workdir(progress)


def _sweep_downloads(now=None):
    now = now if now is not None else time.time()
    with downloads_lock:
        expired = [
            did
            for did, p in downloads.items()
            if p.status in ("completed", "error", "starting", "checking")
            and now - p.created_at > DOWNLOAD_TTL_SECONDS
        ]
        victims = [downloads.pop(did) for did in expired]
    for p in victims:
        _remove_workdir(p)


def _sweep_orphan_dirs():
    tmp = tempfile.gettempdir()
    cutoff = time.time() - DOWNLOAD_TTL_SECONDS
    try:
        names = os.listdir(tmp)
    except OSError:
        return
    for name in names:
        path = os.path.join(tmp, name)
        if not name.startswith(TEMP_PREFIX) or not os.path.isdir(path):
            continue
        try:
            if os.path.getmtime(path) < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def _download_sweeper():
    _sweep_orphan_dirs()
    while True:
        time.sleep(60)
        try:
            _sweep_downloads()
            _sweep_orphan_dirs()
        except Exception:
            pass


# Only run background cleanup thread in long-lived local server mode.
if not IS_SERVERLESS:
    threading.Thread(target=_download_sweeper, daemon=True).start()


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/terms")
def terms():
    return render_template("terms.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/api/health")
def api_health():
    return jsonify({
        "status": "ok",
        "serverless": IS_SERVERLESS,
        "yt_dlp_version": get_installed_version(),
        "ffmpeg": engine.has_ffmpeg(),
    })


@app.route("/api/ytdlp/check", methods=["POST", "GET"])
def api_ytdlp_check():
    """Explicitly check and update yt-dlp to the latest PyPI release."""
    info = ensure_latest_ytdlp()
    return jsonify({"success": True, **info})


@app.route("/api/formats", methods=["POST"])
def api_formats():
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    normalized_url, err = engine.normalize_and_validate_url(url)
    if err:
        return jsonify({"success": False, "error": err}), 400

    result = engine.get_available_formats(normalized_url, check_update=True)
    return jsonify(result)


@app.route("/api/download", methods=["POST"])
def api_download():
    """Start a download.

    - In serverless mode (Vercel) or when `stateless: true` is passed:
      Checks/updates yt-dlp, resolves the media stream statelessly, and returns
      a signed `/api/stream?token=...` URL (plus `direct_url` when the file
      exceeds Vercel's 4.5 MB proxy payload limit).
    - In local server mode:
      Starts an async download task and returns `download_id` for polling.
    """
    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()
    format_id = (data.get("format") or "best").strip()
    prefer_stateless = IS_SERVERLESS or bool(data.get("stateless"))

    normalized_url, err = engine.normalize_and_validate_url(url)
    if err:
        return jsonify({"success": False, "error": err}), 400

    if prefer_stateless:
        resolved = engine.resolve_download_stream(normalized_url, format_id)
        if not resolved.get("success"):
            return jsonify(resolved), 400

        token = _sign_token({
            "url": normalized_url,
            "format": format_id,
            "filename": resolved["filename"],
            "mime_type": resolved["mime_type"],
            "exp": int(time.time()) + TOKEN_TTL_SECONDS,
        })
        stream_url = f"/api/stream?token={token}"
        direct_url = resolved.get("direct_url")
        filesize = resolved.get("filesize") or 0
        is_manifest = resolved.get("is_manifest", False)

        # On Vercel, proxy files <= 4 MB through /api/stream; for larger files
        # with a direct CDN URL, use direct browser download to avoid 413.
        if (
            IS_SERVERLESS
            and direct_url
            and not is_manifest
            and (filesize == 0 or filesize > SERVERLESS_PROXY_MAX_BYTES)
        ):
            mode = "direct"
        else:
            mode = "stream"

        return jsonify({
            "success": True,
            "mode": mode,
            "stream_url": stream_url,
            "direct_url": direct_url,
            "filename": resolved["filename"],
            "mime_type": resolved["mime_type"],
            "filesize": filesize,
            "title": resolved["title"],
            "yt_dlp_version": resolved.get("yt_dlp_version"),
            "yt_dlp_updated": resolved.get("yt_dlp_updated", False),
        })

    # Local long-lived Flask mode (backwards-compatible async polling)
    download_id = str(uuid.uuid4())[:8]
    progress = DownloadProgress(download_id)

    with downloads_lock:
        downloads[download_id] = progress

    thread = threading.Thread(
        target=download_video_task, args=(download_id, normalized_url, format_id), daemon=True
    )
    thread.start()

    return jsonify({
        "success": True,
        "mode": "async",
        "download_id": download_id,
        "message": "Download started",
    })


@app.route("/api/stream")
def api_stream():
    """Stateless streaming endpoint for serverless deployments (Vercel-ready).

    Verifies the signed token, checks/updates yt-dlp, and streams the media
    directly to the client without persisting any state across requests.
    """
    token = request.args.get("token", "")
    payload = _verify_token(token)
    if not payload:
        return jsonify({"success": False, "error": "Invalid or expired download link."}), 403

    url = payload["url"]
    format_id = payload.get("format", "best")

    resolved = engine.resolve_download_stream(url, format_id)
    if not resolved.get("success"):
        return jsonify(resolved), 400

    filename = resolved["filename"]
    mime_type = resolved["mime_type"]
    direct_url = resolved.get("direct_url")
    is_manifest = resolved.get("is_manifest", False)

    # Fast path: stream directly from upstream CDN without touching /tmp
    if direct_url and not is_manifest:
        req_headers = dict(resolved.get("http_headers") or {})
        req_headers.setdefault("User-Agent", "Mozilla/5.0")
        upstream_req = urllib.request.Request(direct_url, headers=req_headers)
        try:
            upstream = urllib.request.urlopen(upstream_req, timeout=30)
        except Exception as exc:
            return jsonify({"success": False, "error": engine.classify_error(exc)}), 502

        content_length = upstream.headers.get("Content-Length")

        def generate_upstream():
            try:
                while True:
                    chunk = upstream.read(65536)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

        headers = {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-store",
        }
        if content_length:
            headers["Content-Length"] = content_length

        return Response(
            stream_with_context(generate_upstream()),
            mimetype=mime_type,
            headers=headers,
        )

    # Fallback path: download to /tmp within this single invocation, stream, and clean up
    result = engine.download_to_workdir(url=url, format_id=format_id)
    if not result.get("success"):
        return jsonify(result), 400

    filepath = result["filepath"]
    workdir = result["workdir"]
    filename = result["filename"]
    mime_type = result["mime_type"]
    file_size = os.path.getsize(filepath)

    def generate_file():
        try:
            with open(filepath, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    yield chunk
        finally:
            if workdir and os.path.isdir(workdir):
                shutil.rmtree(workdir, ignore_errors=True)

    return Response(
        stream_with_context(generate_file()),
        mimetype=mime_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Content-Length": str(file_size),
            "X-Accel-Buffering": "no",
            "Cache-Control": "no-store",
        },
    )


@app.route("/api/progress/<download_id>")
def api_progress(download_id):
    """Get download progress (local stateful mode)."""
    if IS_SERVERLESS:
        return jsonify({
            "success": False,
            "error": "Progress polling is disabled in serverless mode; use stateless streaming.",
        }), 400
    progress = downloads.get(download_id)
    if not progress:
        return jsonify({"success": False, "error": "Download not found"}), 404
    return jsonify({"success": True, **progress.to_dict()})


@app.route("/api/file/<download_id>")
def api_file(download_id):
    """Stream the completed download to client, then delete the temp file (local mode)."""
    if IS_SERVERLESS:
        return jsonify({
            "success": False,
            "error": "Stateful file collection is disabled in serverless mode; use /api/stream.",
        }), 400

    progress = downloads.get(download_id)
    if not progress:
        return jsonify({"success": False, "error": "Download not found"}), 404

    if progress.status != "completed":
        return jsonify({"success": False, "error": "Download not complete yet"}), 400

    filepath = progress._filepath
    if not filepath or not os.path.exists(filepath):
        return jsonify({"success": False, "error": "File no longer available"}), 404

    download_name = progress.filename or engine.sanitize_filename(progress.title or "video", "mp4")
    mime_type = progress.mime_type or "video/mp4"
    file_size = os.path.getsize(filepath)

    def stream_and_cleanup():
        try:
            with open(filepath, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    yield chunk
        finally:
            _remove_workdir(progress)
            with downloads_lock:
                downloads.pop(download_id, None)

    return Response(
        stream_with_context(stream_and_cleanup()),
        mimetype=mime_type,
        headers={
            "Content-Disposition": f'attachment; filename="{download_name}"',
            "Content-Length": str(file_size),
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/stats")
def api_stats():
    """Return visit stats and engine info."""
    visits = []
    if os.path.exists(VISIT_LOG):
        try:
            with open(VISIT_LOG, "r", encoding="utf-8") as f:
                visits = json.load(f)
        except Exception:
            pass
    return jsonify({
        "total_visits": len(visits),
        "recent": visits[-20:],
        "serverless": IS_SERVERLESS,
        "yt_dlp_version": get_installed_version(),
    })


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "4321"))
    print("Zingy Web App — streaming mode (no disk storage)")
    print(f"Serverless mode: {IS_SERVERLESS}")
    print(f"Visit logs -> {VISIT_LOG}")
    print(f"Starting server on http://localhost:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
