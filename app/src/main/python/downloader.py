"""
Video Downloader - Robust yt-dlp wrapper for Android (Chaquopy).

Before every download:
- Checks PyPI for the latest yt-dlp release and atomically updates the local
  pure-Python wheel overlay in app storage if outdated, hot-reloading yt_dlp.
- Uses multi-strategy extractor workarounds (YouTube player_client, Instagram
  skip dash) and progressive format fallbacks when ffmpeg is absent.
- Downloads into an isolated staging folder and moves the final file into
  output_dir so failed/partial downloads never pollute the user's gallery.
"""

import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from datetime import datetime
from urllib.parse import urlparse

from ytdlp_updater import activate_existing_overlay, ensure_latest_ytdlp, get_installed_version

activate_existing_overlay()

MEDIA_EXTENSIONS = (".mp4", ".mkv", ".webm", ".m4a", ".mp3", ".opus", ".ogg", ".mov", ".flv", ".wav")

PLATFORM_DOMAINS = (
    (("instagram.com", "instagr.am"), "instagram"),
    (("youtube.com", "youtu.be", "music.youtube.com"), "youtube"),
    (("tiktok.com", "vm.tiktok.com", "vt.tiktok.com"), "tiktok"),
    (("twitter.com", "x.com", "t.co"), "twitter"),
    (("facebook.com", "fb.com", "fb.watch"), "facebook"),
    (("reddit.com", "redd.it"), "reddit"),
    (("twitch.tv", "clips.twitch.tv"), "twitch"),
    (("vimeo.com",), "vimeo"),
    (("soundcloud.com", "on.soundcloud.com"), "soundcloud"),
    (("spotify.com",), "spotify"),
    (("bilibili.com", "b23.tv"), "bilibili"),
    (("dailymotion.com", "dai.ly"), "dailymotion"),
    (("pinterest.com", "pin.it"), "pinterest"),
    (("snapchat.com",), "snapchat"),
    (("threads.net", "threads.com"), "threads"),
)


def _get_yt_dlp():
    """Return the active (possibly hot-reloaded) yt_dlp module."""
    return sys.modules.get("yt_dlp") or importlib.import_module("yt_dlp")


class Logger:
    """Collects log messages with timestamps."""

    def __init__(self):
        self.logs = []

    def log(self, message, level="INFO"):
        timestamp = datetime.now().strftime("%H:%M:%S")
        entry = f"[{timestamp}] [{level}] {message}"
        self.logs.append(entry)
        print(entry)

    def get_logs(self):
        return self.logs

    def debug(self, msg):
        self.log(msg, "DEBUG")

    def warning(self, msg):
        self.log(msg, "WARN")

    def error(self, msg):
        self.log(msg, "ERROR")


class DownloadProgress:
    """Tracks download progress from yt-dlp hooks."""

    def __init__(self, logger, callback=None):
        self.callback = callback
        self.progress = 0
        self.status = "idle"
        self.filename = ""
        self.actual_filename = None
        self.error = None
        self.logger = logger
        self.hook_call_count = 0

    def hook(self, d):
        self.hook_call_count += 1
        status = d.get("status", "unknown")

        if status == "downloading":
            self.status = "downloading"
            total = d.get("total_bytes") or d.get("total_bytes_estimate", 0)
            downloaded = d.get("downloaded_bytes", 0)
            if total > 0:
                self.progress = int((downloaded / total) * 100)
            if self.hook_call_count == 1 or self.hook_call_count % 25 == 0:
                self.logger.log(f"Downloading: {self.progress}% ({downloaded}/{total} bytes)")
            if self.callback:
                try:
                    self.callback(self.progress, self.status, "")
                except Exception:
                    pass

        elif status == "finished":
            self.status = "finished"
            self.filename = d.get("filename", "")
            self.actual_filename = self.filename
            self.progress = 100
            self.logger.log(f"Download finished: {self.actual_filename}")
            if self.callback:
                try:
                    self.callback(100, self.status, self.filename)
                except Exception:
                    pass

        elif status == "error":
            self.status = "error"
            self.error = str(d.get("error", "Unknown"))
            self.logger.error(f"Hook error: {self.error}")


def normalize_url(raw_url):
    """Trim and normalize a user-supplied URL."""
    url = (raw_url or "").strip()
    if not url:
        return ""
    if "://" not in url and re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(/|$)", url):
        url = "https://" + url
    return url


def detect_platform(url):
    """Detect known platform or return 'generic' for any valid HTTP(S) URL."""
    norm = normalize_url(url)
    if not norm:
        return "unknown"
    try:
        parsed = urlparse(norm)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            return "unknown"
        host = parsed.hostname.lower()
    except Exception:
        return "unknown"

    url_lower = norm.lower()
    for domains, name in PLATFORM_DOMAINS:
        for domain in domains:
            if host == domain or host.endswith("." + domain) or domain in url_lower:
                return name
    return "generic"


def classify_error(exc):
    """Return a clean user-facing error message for common yt-dlp failures."""
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc or "")).strip()
    low = msg.lower()
    if "private video" in low or "video is private" in low:
        return "This video is private and cannot be downloaded."
    if "age-restricted" in low or "sign in to confirm your age" in low:
        return "This video is age-restricted and requires sign-in."
    if "geo" in low and ("blocked" in low or "not available in your country" in low):
        return "This video is geo-restricted in your region."
    if "video unavailable" in low:
        return "This video is unavailable or has been removed."
    if "http error 429" in low or "too many requests" in low:
        return "Rate-limited by the platform. Please wait a moment and try again."
    if "unsupported url" in low:
        return "This URL is not supported by yt-dlp."
    if "timed out" in low or "timeout" in low:
        return "Connection timed out. Check your network and try again."
    return msg or "Download failed."


def _extractor_strategies(platform):
    """Preserve load-bearing extractor workarounds with progressive fallbacks."""
    if platform == "youtube":
        return [
            {"youtube": {"player_client": ["android", "web"]}},
            {"youtube": {"player_client": ["tv_embedded", "web"]}},
            {"youtube": {"player_client": ["ios", "web"]}},
            {},
        ]
    if platform == "instagram":
        return [
            {"instagram": {"skip": ["dash"]}},
            {},
        ]
    return [{}]


def _format_candidates(platform, ffmpeg_available):
    """Return ordered format selectors tailored to platform and ffmpeg presence."""
    if platform == "youtube":
        if ffmpeg_available:
            return [
                "best[ext=mp4][acodec!=none][vcodec!=none]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/22/18/best[acodec!=none][vcodec!=none]/best",
                "best[ext=mp4]/best",
                "best",
            ]
        return [
            "best[ext=mp4][acodec!=none][vcodec!=none]/22/18/best[acodec!=none][vcodec!=none]",
            "best[ext=mp4]/best",
            "best",
        ]

    if ffmpeg_available:
        return [
            "best[ext=mp4][acodec!=none][vcodec!=none]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "best",
        ]
    return [
        "best[ext=mp4][acodec!=none][vcodec!=none]/best[acodec!=none][vcodec!=none]/best[ext=mp4]",
        "best",
    ]


def _resolve_downloaded_file(info, workdir, hook_filename=None):
    """Find the real downloaded media file inside workdir."""
    candidates = []
    for entry in (info or {}).get("requested_downloads") or []:
        fp = entry.get("filepath")
        if fp:
            candidates.append(fp)
    if (info or {}).get("filepath"):
        candidates.append(info["filepath"])
    if hook_filename:
        candidates.append(hook_filename)

    try:
        for name in os.listdir(workdir):
            full = os.path.join(workdir, name)
            if os.path.isfile(full) and not name.endswith((".part", ".ytdl", ".temp")):
                candidates.append(full)
    except OSError:
        pass

    existing = [p for p in candidates if p and os.path.isfile(p) and os.path.getsize(p) > 0]
    if not existing:
        return None
    # Prefer recognized media extensions, then largest file
    media = [p for p in existing if p.lower().endswith(MEDIA_EXTENSIONS)]
    pool = media or existing
    return max(pool, key=os.path.getsize)


def _move_to_output_dir(src_path, abs_output_dir):
    """Move completed file from staging dir into output_dir, avoiding overwrites."""
    filename = os.path.basename(src_path)
    dest = os.path.join(abs_output_dir, filename)
    if os.path.exists(dest):
        stem, ext = os.path.splitext(filename)
        for i in range(1, 1000):
            candidate = os.path.join(abs_output_dir, f"{stem}_{i}{ext}")
            if not os.path.exists(candidate):
                dest = candidate
                break
    shutil.move(src_path, dest)
    return dest


def ensure_ytdlp_updated(storage_dir=None):
    """Callable from Kotlin to explicitly check/update yt-dlp and return JSON."""
    logger = Logger()
    info = ensure_latest_ytdlp(storage_dir=storage_dir, logger=logger)
    info["logs"] = logger.get_logs()
    return json.dumps(info)


def download_video(url, output_dir, progress_callback=None, storage_dir=None):
    """Download video from URL to output_dir after ensuring yt-dlp is latest."""
    logger = Logger()
    staging_dir = None

    try:
        norm_url = normalize_url(url)
        logger.log("========== DOWNLOAD START ==========")
        logger.log(f"URL: {norm_url}")
        logger.log(f"Target dir: {output_dir}")

        platform = detect_platform(norm_url)
        if platform == "unknown":
            return json.dumps({
                "success": False,
                "error": "Please enter a valid http:// or https:// URL.",
                "logs": logger.get_logs(),
            })

        # Step 1: Ensure yt-dlp is the latest version before downloading
        update_info = ensure_latest_ytdlp(storage_dir=storage_dir, logger=logger)
        yt_dlp = _get_yt_dlp()
        ytdlp_version = update_info.get("current_version") or get_installed_version()
        logger.log(f"Active yt-dlp version: {ytdlp_version}")

        # Step 2: Prepare output directory and verify write access
        abs_output_dir = os.path.abspath(output_dir)
        try:
            os.makedirs(abs_output_dir, exist_ok=True)
        except Exception as dir_err:
            logger.error(f"Cannot create dir: {dir_err}")
            return json.dumps({
                "success": False,
                "error": f"Cannot create directory: {dir_err}",
                "yt_dlp_version": ytdlp_version,
                "yt_dlp_updated": bool(update_info.get("updated")),
                "logs": logger.get_logs(),
            })

        test_file = os.path.join(abs_output_dir, ".zingy_write_test")
        try:
            with open(test_file, "w") as f:
                f.write("ok")
            os.remove(test_file)
        except Exception as e:
            logger.error(f"Write test FAILED: {e}")
            return json.dumps({
                "success": False,
                "error": f"Cannot write to directory: {e}",
                "yt_dlp_version": ytdlp_version,
                "yt_dlp_updated": bool(update_info.get("updated")),
                "logs": logger.get_logs(),
            })

        # Isolated staging directory keeps partial downloads out of user gallery
        staging_dir = os.path.join(abs_output_dir, f".zingy_tmp_{os.getpid()}_{int(time.time() * 1000)}")
        os.makedirs(staging_dir, exist_ok=True)

        cache_base = storage_dir or tempfile.gettempdir()
        cache_dir = os.path.join(cache_base, "ytdlp_cache")
        try:
            os.makedirs(cache_dir, exist_ok=True)
        except OSError:
            cache_dir = False

        ffmpeg_available = shutil.which("ffmpeg") is not None
        logger.log(f"Platform: {platform}, ffmpeg: {ffmpeg_available}")

        progress = DownloadProgress(logger, progress_callback)
        strategies = _extractor_strategies(platform)
        formats = _format_candidates(platform, ffmpeg_available)

        info = None
        actual_file = None
        last_error = None

        for strat_idx, extractor_args in enumerate(strategies):
            for fmt in formats:
                ydl_opts = {
                    "format": fmt,
                    "outtmpl": os.path.join(staging_dir, "%(title).80s.%(ext)s"),
                    "progress_hooks": [progress.hook],
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "socket_timeout": 30,
                    "retries": 5,
                    "fragment_retries": 5,
                    "extractor_retries": 3,
                    "file_access_retries": 3,
                    "geo_bypass": True,
                    "restrictfilenames": True,
                    "windowsfilenames": True,
                    "overwrites": True,
                    "cachedir": cache_dir,
                }
                if ffmpeg_available:
                    ydl_opts["merge_output_format"] = "mp4"
                if extractor_args:
                    ydl_opts["extractor_args"] = extractor_args
                if strat_idx > 0 and last_error and "ssl" in str(last_error).lower():
                    ydl_opts["nocheckcertificate"] = True

                logger.log(f"Trying strategy #{strat_idx + 1}, format '{fmt}'")
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(norm_url, download=True) or {}
                    candidate = _resolve_downloaded_file(info, staging_dir, progress.actual_filename)
                    if candidate:
                        actual_file = candidate
                        break
                    last_error = RuntimeError("Download finished but no output file was produced")
                except Exception as extract_err:
                    last_error = extract_err
                    logger.warning(f"Attempt failed: {extract_err}")
                    continue
            if actual_file:
                break

        if not actual_file:
            friendly = classify_error(last_error)
            logger.error(f"All attempts failed: {friendly}")
            return json.dumps({
                "success": False,
                "error": friendly,
                "yt_dlp_version": ytdlp_version,
                "yt_dlp_updated": bool(update_info.get("updated")),
                "logs": logger.get_logs(),
            })

        final_path = _move_to_output_dir(actual_file, abs_output_dir)
        size = os.path.getsize(final_path)
        title = (info or {}).get("title", "Unknown")

        logger.log("========== SUCCESS ==========")
        logger.log(f"File: {final_path} ({size / 1024 / 1024:.2f} MB)")

        return json.dumps({
            "success": True,
            "filename": final_path,
            "title": title,
            "platform": platform,
            "file_size": size,
            "yt_dlp_version": ytdlp_version,
            "yt_dlp_updated": bool(update_info.get("updated")),
            "logs": logger.get_logs(),
        })

    except Exception as e:
        logger.error(f"Exception: {e}")
        logger.error(f"Traceback: {traceback.format_exc()}")
        return json.dumps({
            "success": False,
            "error": classify_error(e),
            "logs": logger.get_logs(),
        })
    finally:
        if staging_dir and os.path.isdir(staging_dir):
            shutil.rmtree(staging_dir, ignore_errors=True)


def validate_url(url):
    """Check if URL is a valid HTTP(S) URL supported by Zingy."""
    platform = detect_platform(url)
    if platform == "unknown":
        return json.dumps({
            "valid": False,
            "error": "Please enter a valid http:// or https:// URL",
        })
    return json.dumps({
        "valid": True,
        "platform": platform,
    })
