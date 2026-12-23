"""
Robust yt-dlp downloading engine for Zingy Web App.

Features:
- Checks and updates yt-dlp to the latest PyPI release before downloading.
- Supports 1,000+ yt-dlp sites (not restricted to a hard-coded allowlist).
- URL normalization and SSRF protection against private/loopback targets.
- Load-bearing extractor workarounds (YouTube player_client, Instagram skip dash)
  with multi-strategy fallback chains.
- Automatic ffmpeg detection: prefers progressive single-file streams when
  ffmpeg is absent (such as Vercel serverless environments).
- Cookie support via YTDLP_COOKIES (file path) or YTDLP_COOKIES_B64 (base64 env var).
- Serverless-safe cache/temp directories (/tmp).
- Stateless stream resolution for zero-state serverless streaming & direct downloads.
"""

import base64
import importlib
import ipaddress
import mimetypes
import os
import re
import shutil
import socket
import sys
import tempfile
from urllib.parse import urlparse

from ytdlp_updater import activate_existing_overlay, ensure_latest_ytdlp, get_installed_version

# Activate any previously updated yt-dlp overlay before first import.
activate_existing_overlay()

TEMP_PREFIX = "zingy_dl_"
COOKIES_TMP_PATH = os.path.join(tempfile.gettempdir(), "zingy_ytdlp_cookies.txt")
CACHE_TMP_DIR = os.path.join(tempfile.gettempdir(), "zingy_ytdlp_cache")

SUPPORTED_PLATFORMS = [
    {"name": "YouTube", "icon": "▶️", "domain": "youtube.com"},
    {"name": "Instagram", "icon": "📷", "domain": "instagram.com"},
    {"name": "TikTok", "icon": "🎵", "domain": "tiktok.com"},
    {"name": "Twitter/X", "icon": "🐦", "domain": "x.com"},
    {"name": "Facebook", "icon": "📘", "domain": "facebook.com"},
    {"name": "Reddit", "icon": "🤖", "domain": "reddit.com"},
    {"name": "Twitch", "icon": "🎮", "domain": "twitch.tv"},
    {"name": "Vimeo", "icon": "🎬", "domain": "vimeo.com"},
    {"name": "SoundCloud", "icon": "🎧", "domain": "soundcloud.com"},
    {"name": "Spotify", "icon": "🟢", "domain": "spotify.com"},
    {"name": "Bilibili", "icon": "📺", "domain": "bilibili.com"},
    {"name": "Dailymotion", "icon": "🎥", "domain": "dailymotion.com"},
    {"name": "Pinterest", "icon": "📌", "domain": "pinterest.com"},
    {"name": "Snapchat", "icon": "👻", "domain": "snapchat.com"},
    {"name": "Threads", "icon": "🧵", "domain": "threads.net"},
]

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

MEDIA_EXTENSIONS = (".mp4", ".mkv", ".webm", ".m4a", ".mp3", ".opus", ".ogg", ".mov", ".flv", ".wav")
MANIFEST_PROTOCOLS = {"m3u8", "m3u8_native", "http_dash_segments", "f4m", "ism", "rtmp", "rtsp"}


def _get_yt_dlp():
    """Always fetch the currently active (possibly hot-reloaded) yt_dlp module."""
    return sys.modules.get("yt_dlp") or importlib.import_module("yt_dlp")


def has_ffmpeg():
    """Return True if ffmpeg is available on PATH."""
    return shutil.which("ffmpeg") is not None


def _is_private_host(hostname):
    """Block loopback, link-local, and private network hosts (SSRF guard)."""
    if not hostname:
        return True
    host_lower = hostname.lower().rstrip(".")
    if host_lower in ("localhost", "localhost.localdomain", "metadata.google.internal"):
        return True
    if host_lower.endswith(".local") or host_lower.endswith(".internal"):
        return True
    try:
        ip = ipaddress.ip_address(host_lower)
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
    except ValueError:
        return False


def normalize_and_validate_url(raw_url):
    """Validate and normalize a user-supplied media URL.

    Returns (normalized_url, error_message). If error_message is not None,
    the URL is invalid or disallowed.
    """
    if not raw_url or not isinstance(raw_url, str):
        return None, "URL is required."

    url = raw_url.strip()
    if not url:
        return None, "URL is required."

    if len(url) > 2048:
        return None, "URL is too long."

    # Allow pasting bare domains like "youtube.com/watch?v=..."
    if "://" not in url and re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(/|$)", url):
        url = "https://" + url

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return None, "Only http:// and https:// URLs are supported."

    if not parsed.hostname or "." not in parsed.hostname:
        return None, "Please enter a valid video URL."

    if _is_private_host(parsed.hostname):
        return None, "Private or local network URLs are not allowed."

    return url, None


def detect_platform(url):
    """Detect known platform for UI badges & extractor hints, or 'generic' for any valid URL."""
    if not url:
        return "unknown"
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""
    url_lower = url.lower()

    for domains, name in PLATFORM_DOMAINS:
        for domain in domains:
            if host == domain or host.endswith("." + domain) or domain in url_lower:
                return name

    if url_lower.startswith(("http://", "https://")):
        return "generic"
    return "unknown"


def resolve_cookie_file():
    """Return a path to a Netscape cookies.txt file if configured via env vars."""
    cookie_path = os.environ.get("YTDLP_COOKIES", "").strip()
    if cookie_path and os.path.isfile(cookie_path):
        return cookie_path

    cookie_b64 = os.environ.get("YTDLP_COOKIES_B64", "").strip()
    if cookie_b64:
        try:
            raw = base64.b64decode(cookie_b64)
            with open(COOKIES_TMP_PATH, "wb") as f:
                f.write(raw)
            try:
                os.chmod(COOKIES_TMP_PATH, 0o600)
            except OSError:
                pass
            return COOKIES_TMP_PATH
        except Exception:
            pass
    return None


def _get_cache_dir():
    try:
        os.makedirs(CACHE_TMP_DIR, exist_ok=True)
        return CACHE_TMP_DIR
    except OSError:
        return False


def sanitize_filename(title, ext="mp4"):
    """Build a safe download filename with the appropriate extension."""
    clean_ext = re.sub(r"[^a-zA-Z0-9]", "", (ext or "mp4").lstrip(".")).lower() or "mp4"
    safe_title = "".join(c for c in (title or "video") if c.isalnum() or c in " ._-").strip()
    safe_title = re.sub(r"\s+", " ", safe_title)[:80].strip(" ._")
    if not safe_title:
        safe_title = "video"
    return f"{safe_title}.{clean_ext}"


def guess_mime_type(ext):
    clean = (ext or "mp4").lstrip(".").lower()
    mapping = {
        "mp4": "video/mp4",
        "webm": "video/webm",
        "mkv": "video/x-matroska",
        "mov": "video/quicktime",
        "m4a": "audio/mp4",
        "mp3": "audio/mpeg",
        "opus": "audio/opus",
        "ogg": "audio/ogg",
        "wav": "audio/wav",
    }
    if clean in mapping:
        return mapping[clean]
    guessed, _ = mimetypes.guess_type(f"file.{clean}")
    return guessed or "application/octet-stream"


def classify_error(exc):
    """Turn raw yt-dlp exceptions into clear, human-readable error messages."""
    msg = str(exc or "").strip()
    low = msg.lower()

    if "private video" in low or "video is private" in low:
        return "This video is private and cannot be downloaded."
    if "sign in to confirm your age" in low or "age-restricted" in low:
        return "This video is age-restricted and requires authentication cookies."
    if "sign in to confirm you" in low or "confirm you're not a bot" in low or "bot" in low and "sign in" in low:
        return "The platform requested sign-in verification. Configure YTDLP_COOKIES or try again later."
    if "login required" in low or "cookies" in low and "authentication" in low:
        return "This content requires login cookies on the server."
    if "geo" in low and ("blocked" in low or "not available in your country" in low):
        return "This video is geo-restricted in the server's region."
    if "video unavailable" in low or "not available" in low and "format" not in low:
        return "This video is unavailable or has been removed."
    if "http error 429" in low or "too many requests" in low or "rate-limit" in low:
        return "Rate-limited by the source platform. Please wait a moment and try again."
    if "unsupported url" in low:
        return "This URL is not supported by yt-dlp."
    if "timed out" in low or "timeout" in low:
        return "The connection to the source platform timed out. Please retry."
    if "ffmpeg" in low and ("not installed" in low or "not found" in low):
        return "That format requires server-side ffmpeg merging. Choose a single-file format (Video+Audio) or Best MP4."

    # Strip ANSI escape codes from yt-dlp errors
    clean = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    return clean or "Download failed due to an unexpected error."


def _extractor_strategies(platform):
    """Return ordered list of extractor_args dicts to try for a platform.

    Preserves load-bearing workarounds from README:
    - YouTube starts with player_client=['android', 'web']
    - Instagram starts with skip=['dash']
    """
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


def _base_ydl_opts(extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 25,
        "retries": 5,
        "fragment_retries": 5,
        "extractor_retries": 3,
        "file_access_retries": 3,
        "geo_bypass": True,
        "restrictfilenames": True,
        "cachedir": _get_cache_dir(),
    }
    cookiefile = resolve_cookie_file()
    if cookiefile:
        opts["cookiefile"] = cookiefile
    if extra:
        opts.update(extra)
    return opts


def _build_format_candidates(platform, requested_format, ffmpeg_available):
    """Return an ordered list of yt-dlp format strings to try."""
    req = (requested_format or "best").strip()

    if req == "bestaudio":
        return [
            "bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio[ext=webm]/bestaudio",
            "bestaudio/best",
        ]

    if req in ("best", "best[ext=mp4]", ""):
        if ffmpeg_available:
            return [
                "best[ext=mp4][acodec!=none][vcodec!=none]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best[acodec!=none][vcodec!=none]/best",
                "best[ext=mp4]/best",
                "best",
            ]
        # Without ffmpeg (e.g. Vercel serverless), stick to pre-merged single-file streams first
        if platform == "youtube":
            return [
                "best[ext=mp4][acodec!=none][vcodec!=none]/22/18/best[acodec!=none][vcodec!=none]/best",
                "best[ext=mp4]/best",
                "best",
            ]
        return [
            "best[ext=mp4][acodec!=none][vcodec!=none]/best[acodec!=none][vcodec!=none]/best[ext=mp4]/best",
            "best",
        ]

    # User picked a specific format_id
    if ffmpeg_available:
        return [
            f"{req}+bestaudio[ext=m4a]/{req}+bestaudio/{req}",
            req,
            "best[ext=mp4][acodec!=none][vcodec!=none]/best",
        ]
    return [
        req,
        "best[ext=mp4][acodec!=none][vcodec!=none]/best[acodec!=none][vcodec!=none]/best",
    ]


def get_available_formats(url, check_update=True):
    """Inspect a URL and return metadata + available formats with retry/fallback."""
    normalized_url, err = normalize_and_validate_url(url)
    if err:
        return {"success": False, "error": err}

    update_info = ensure_latest_ytdlp() if check_update else {
        "checked": False,
        "updated": False,
        "current_version": get_installed_version(),
    }

    yt_dlp = _get_yt_dlp()
    platform = detect_platform(normalized_url)
    ffmpeg_available = has_ffmpeg()
    strategies = _extractor_strategies(platform)

    info = None
    last_error = None
    for idx, extractor_args in enumerate(strategies):
        opts = _base_ydl_opts()
        if extractor_args:
            opts["extractor_args"] = extractor_args
        if idx > 0 and last_error and "ssl" in str(last_error).lower():
            opts["nocheckcertificate"] = True
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(normalized_url, download=False)
                if info:
                    break
        except Exception as exc:
            last_error = exc
            continue

    if not info:
        return {
            "success": False,
            "error": classify_error(last_error),
            "platform": platform,
            "yt_dlp_version": update_info.get("current_version"),
        }

    # Handle playlist/multi-entry responses gracefully by taking the first entry
    if "entries" in info and info["entries"]:
        entries = [e for e in info["entries"] if e]
        if entries:
            info = entries[0]

    formats = []
    seen = set()

    for f in info.get("formats") or []:
        format_id = f.get("format_id", "")
        if not format_id:
            continue
        ext = f.get("ext", "unknown")
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"
        has_video = vcodec != "none"
        has_audio = acodec != "none"

        if not has_video and not has_audio:
            continue

        height = f.get("height") or 0
        resolution = f.get("resolution") or (f"{height}p" if height else "audio only")
        filesize = f.get("filesize") or f.get("filesize_approx") or 0
        size_label = f" · {filesize / (1024 * 1024):.1f} MB" if filesize else ""

        if has_video and has_audio:
            label = f"{resolution} ({ext}) - Video+Audio{size_label}"
        elif has_video:
            suffix = "Video only" if not ffmpeg_available else "Video+Auto Audio"
            label = f"{resolution} ({ext}) - {suffix}{size_label}"
        else:
            abr = f.get("abr")
            abr_label = f" {int(abr)}kbps" if abr else ""
            label = f"Audio{abr_label} ({ext}){size_label}"

        key = f"{height}_{ext}_{has_video}_{has_audio}"
        if key not in seen:
            seen.add(key)
            formats.append({
                "id": format_id,
                "label": label,
                "ext": ext,
                "height": height,
                "has_video": has_video,
                "has_audio": has_audio,
                "filesize": filesize,
            })

    # Prioritize ready-to-play progressive formats when ffmpeg is unavailable
    formats.sort(
        key=lambda x: (
            (x["has_video"] and x["has_audio"]) if not ffmpeg_available else x["has_video"],
            x["has_video"],
            x["height"],
        ),
        reverse=True,
    )

    presets = [
        {
            "id": "best",
            "label": "Best Quality (Auto)",
            "ext": "mp4",
            "height": 9999,
            "has_video": True,
            "has_audio": True,
        },
        {
            "id": "best[ext=mp4]",
            "label": "Best MP4",
            "ext": "mp4",
            "height": 9998,
            "has_video": True,
            "has_audio": True,
        },
        {
            "id": "bestaudio",
            "label": "Audio Only (Best)",
            "ext": "m4a",
            "height": 0,
            "has_video": False,
            "has_audio": True,
        },
    ]

    return {
        "success": True,
        "platform": platform,
        "title": info.get("title", "Unknown"),
        "thumbnail": info.get("thumbnail", ""),
        "duration": info.get("duration", 0),
        "formats": presets + formats[:20],
        "yt_dlp_version": update_info.get("current_version"),
        "yt_dlp_updated": bool(update_info.get("updated")),
    }


def resolve_download_stream(url, format_id="best"):
    """Statelessly resolve a downloadable stream URL & metadata (serverless-ready).

    Checks/updates yt-dlp first, then resolves the best matching format without
    writing any media to disk.
    """
    normalized_url, err = normalize_and_validate_url(url)
    if err:
        return {"success": False, "error": err}

    update_info = ensure_latest_ytdlp()
    yt_dlp = _get_yt_dlp()
    platform = detect_platform(normalized_url)
    ffmpeg_available = has_ffmpeg()
    strategies = _extractor_strategies(platform)
    format_candidates = _build_format_candidates(platform, format_id, ffmpeg_available=False)

    info = None
    last_error = None
    for extractor_args in strategies:
        for fmt in format_candidates:
            opts = _base_ydl_opts({"format": fmt})
            if extractor_args:
                opts["extractor_args"] = extractor_args
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(normalized_url, download=False)
                    if info:
                        break
            except Exception as exc:
                last_error = exc
                continue
        if info:
            break

    if not info:
        return {
            "success": False,
            "error": classify_error(last_error),
            "yt_dlp_version": update_info.get("current_version"),
        }

    if "entries" in info and info["entries"]:
        entries = [e for e in info["entries"] if e]
        if entries:
            info = entries[0]

    selected = info
    if info.get("requested_formats"):
        # Multi-stream format: pick the progressive or first stream if available
        selected = info["requested_formats"][0]

    direct_url = selected.get("url") or info.get("url")
    protocol = (selected.get("protocol") or info.get("protocol") or "").lower()
    ext = selected.get("ext") or info.get("ext") or "mp4"
    title = info.get("title") or "video"
    filesize = selected.get("filesize") or selected.get("filesize_approx") or info.get("filesize") or info.get("filesize_approx") or 0
    http_headers = dict(selected.get("http_headers") or info.get("http_headers") or {})
    is_manifest = (
        protocol in MANIFEST_PROTOCOLS
        or (direct_url and (".m3u8" in direct_url or ".mpd" in direct_url))
    )

    return {
        "success": True,
        "title": title,
        "ext": ext,
        "filename": sanitize_filename(title, ext),
        "mime_type": guess_mime_type(ext),
        "filesize": int(filesize) if filesize else 0,
        "direct_url": direct_url,
        "http_headers": http_headers,
        "protocol": protocol,
        "is_manifest": bool(is_manifest),
        "ffmpeg_available": ffmpeg_available,
        "platform": platform,
        "yt_dlp_version": update_info.get("current_version"),
        "yt_dlp_updated": bool(update_info.get("updated")),
    }


def downloaded_filepath(info, workdir):
    """Resolve the real file yt-dlp wrote inside workdir (handles merges)."""
    candidates = []
    for entry in info.get("requested_downloads") or []:
        fp = entry.get("filepath")
        if fp:
            candidates.append(fp)
    if info.get("filepath"):
        candidates.append(info["filepath"])
    try:
        candidates.extend(
            os.path.join(workdir, name)
            for name in os.listdir(workdir)
            if os.path.isfile(os.path.join(workdir, name))
            and not name.endswith((".part", ".ytdl", ".temp"))
        )
    except OSError:
        pass

    existing = [p for p in candidates if p and os.path.exists(p)]
    if not existing:
        return None
    best = max(existing, key=os.path.getsize)
    return best if os.path.getsize(best) > 0 else None


def download_to_workdir(url, format_id="best", workdir=None, progress_hook=None):
    """Download media into an isolated workdir with full retry/fallback robustness.

    Checks and updates yt-dlp before downloading.
    Returns dict with keys: success, filepath, title, ext, filename, mime_type,
    workdir, yt_dlp_version, yt_dlp_updated, error.
    """
    normalized_url, err = normalize_and_validate_url(url)
    if err:
        return {"success": False, "error": err, "workdir": workdir}

    update_info = ensure_latest_ytdlp()
    yt_dlp = _get_yt_dlp()
    platform = detect_platform(normalized_url)
    ffmpeg_available = has_ffmpeg()

    created_workdir = False
    if not workdir:
        workdir = tempfile.mkdtemp(prefix=TEMP_PREFIX)
        created_workdir = True

    strategies = _extractor_strategies(platform)
    format_candidates = _build_format_candidates(platform, format_id, ffmpeg_available=ffmpeg_available)

    info = None
    last_error = None
    for extractor_args in strategies:
        for fmt in format_candidates:
            extra = {
                "format": fmt,
                "outtmpl": os.path.join(workdir, "%(title).80s.%(ext)s"),
                "overwrites": True,
            }
            if ffmpeg_available:
                extra["merge_output_format"] = "mp4"
            if progress_hook:
                extra["progress_hooks"] = [progress_hook]
            if extractor_args:
                extra["extractor_args"] = extractor_args

            opts = _base_ydl_opts(extra)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.extract_info(normalized_url, download=True) or {}
                    filepath = downloaded_filepath(info, workdir)
                    if filepath:
                        ext = os.path.splitext(filepath)[1].lstrip(".") or info.get("ext") or "mp4"
                        title = info.get("title", "Unknown")
                        return {
                            "success": True,
                            "filepath": filepath,
                            "workdir": workdir,
                            "title": title,
                            "ext": ext,
                            "filename": sanitize_filename(title, ext),
                            "mime_type": guess_mime_type(ext),
                            "yt_dlp_version": update_info.get("current_version"),
                            "yt_dlp_updated": bool(update_info.get("updated")),
                            "error": None,
                        }
                    last_error = RuntimeError("Download finished but no output file was produced")
            except Exception as exc:
                last_error = exc
                continue

    if created_workdir and os.path.isdir(workdir):
        shutil.rmtree(workdir, ignore_errors=True)

    return {
        "success": False,
        "error": classify_error(last_error),
        "workdir": None if created_workdir else workdir,
        "yt_dlp_version": update_info.get("current_version"),
        "yt_dlp_updated": bool(update_info.get("updated")),
    }
