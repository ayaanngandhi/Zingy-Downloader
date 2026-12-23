"""
Runtime yt-dlp version checker and atomic pure-Python wheel updater.

Works across local Python environments, read-only serverless runtimes (Vercel
Lambda where only /tmp is writable), and Android Chaquopy (where pip is not
bundled and APK assets are read-only).

Before downloading, call `ensure_latest_ytdlp()` to check PyPI for the latest
yt-dlp release and hot-swap it into a writable overlay directory if outdated.
"""

import hashlib
import importlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile

PYPI_JSON_URL = "https://pypi.org/pypi/yt-dlp/json"
USER_AGENT = "Zingy-Downloader/2.0"

_update_lock = threading.Lock()


def parse_version(version_str):
    """Parse a yt-dlp CalVer string into a comparable tuple of integers.

    PyPI normalizes '2026.08.19' to '2026.8.19', whereas yt_dlp.__version__
    may retain leading zeros. Normalizing numeric segments prevents spurious
    re-downloads when both refer to the same release.
    """
    if not version_str:
        return (0,)
    parts = re.findall(r"\d+", str(version_str))
    if not parts:
        return (0,)
    return tuple(int(p) for p in parts)


def get_overlay_base(storage_dir=None):
    """Return a writable base directory for storing the updated yt-dlp package."""
    base = storage_dir or os.environ.get("ZINGY_YTDLP_DIR")
    if not base:
        base = os.path.join(tempfile.gettempdir(), "zingy_yt_dlp_overlay")
    return os.path.abspath(base)


def get_overlay_pkg_dir(storage_dir=None):
    """Return the site-packages-style overlay directory containing `yt_dlp/`."""
    return os.path.join(get_overlay_base(storage_dir), "pkg")


def _prepend_sys_path(pkg_dir):
    """Ensure pkg_dir is at the front of sys.path without duplicating entries."""
    norm = os.path.abspath(pkg_dir)
    sys.path[:] = [p for p in sys.path if os.path.abspath(p) != norm]
    sys.path.insert(0, norm)


def activate_existing_overlay(storage_dir=None):
    """If an updated yt-dlp overlay already exists on disk, put it on sys.path."""
    pkg_dir = get_overlay_pkg_dir(storage_dir)
    init_file = os.path.join(pkg_dir, "yt_dlp", "__init__.py")
    if os.path.isfile(init_file):
        _prepend_sys_path(pkg_dir)
        return pkg_dir
    return None


def _reload_yt_dlp(pkg_dir=None):
    """Evict cached yt_dlp modules and re-import from the active sys.path."""
    if pkg_dir:
        _prepend_sys_path(pkg_dir)
    to_remove = [
        name for name in list(sys.modules.keys())
        if name == "yt_dlp" or name.startswith("yt_dlp.")
    ]
    for name in to_remove:
        sys.modules.pop(name, None)
    importlib.invalidate_caches()
    return importlib.import_module("yt_dlp")


def get_installed_version():
    """Return the version string of the currently loaded yt_dlp module."""
    try:
        yt_dlp = sys.modules.get("yt_dlp") or importlib.import_module("yt_dlp")
        return getattr(getattr(yt_dlp, "version", None), "__version__", "0.0.0")
    except Exception:
        return "0.0.0"


def fetch_latest_release(timeout=6.0):
    """Query PyPI for the latest yt-dlp version and its pure-Python wheel URL."""
    req = urllib.request.Request(
        PYPI_JSON_URL,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    latest_version = payload.get("info", {}).get("version")
    if not latest_version:
        raise RuntimeError("PyPI response missing info.version")

    wheel_url = None
    wheel_sha256 = None
    for entry in payload.get("urls", []):
        if entry.get("packagetype") != "bdist_wheel":
            continue
        filename = entry.get("filename", "")
        if not filename.endswith(".whl"):
            continue
        wheel_url = entry.get("url")
        wheel_sha256 = (entry.get("digests") or {}).get("sha256")
        if "py3-none-any" in filename:
            break

    if not wheel_url:
        raise RuntimeError(f"No pure-Python wheel found on PyPI for yt-dlp {latest_version}")

    return latest_version, wheel_url, wheel_sha256


def _safe_extract_wheel(wheel_path, staging_dir):
    """Extract only yt_dlp/ and dist-info entries safely (blocks zip-slip)."""
    staging_real = os.path.realpath(staging_dir)
    extracted_any = False

    with zipfile.ZipFile(wheel_path, "r") as zf:
        for member in zf.infolist():
            name = member.filename
            if name.endswith("/"):
                continue
            # Only extract the yt_dlp package and its dist-info metadata
            if not (name.startswith("yt_dlp/") or ".dist-info/" in name):
                continue
            target = os.path.realpath(os.path.join(staging_real, name))
            if not target.startswith(staging_real + os.sep):
                raise RuntimeError(f"Unsafe path in wheel: {name}")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(member, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted_any = True

    init_py = os.path.join(staging_dir, "yt_dlp", "__init__.py")
    version_py = os.path.join(staging_dir, "yt_dlp", "version.py")
    if not (extracted_any and os.path.isfile(init_py) and os.path.isfile(version_py)):
        raise RuntimeError("Extracted wheel did not contain a valid yt_dlp package")


def _install_wheel_to_overlay(wheel_url, expected_sha256, pkg_dir, timeout=25.0):
    """Download, verify SHA256, extract, and atomically swap into pkg_dir."""
    base_dir = os.path.dirname(pkg_dir)
    os.makedirs(base_dir, exist_ok=True)

    token = f"{os.getpid()}_{int(time.time() * 1000)}"
    wheel_tmp = os.path.join(base_dir, f"yt_dlp_{token}.whl")
    staging_dir = os.path.join(base_dir, f"pkg_staging_{token}")
    backup_dir = os.path.join(base_dir, f"pkg_backup_{token}")

    try:
        req = urllib.request.Request(wheel_url, headers={"User-Agent": USER_AGENT})
        hasher = hashlib.sha256()
        with urllib.request.urlopen(req, timeout=timeout) as resp, open(wheel_tmp, "wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
                out.write(chunk)

        if expected_sha256:
            actual_sha256 = hasher.hexdigest().lower()
            if actual_sha256 != expected_sha256.lower():
                raise RuntimeError(
                    f"Wheel SHA256 mismatch: expected {expected_sha256}, got {actual_sha256}"
                )

        os.makedirs(staging_dir, exist_ok=True)
        _safe_extract_wheel(wheel_tmp, staging_dir)

        # Atomic swap: move old pkg_dir out of the way, rename staging -> pkg_dir
        if os.path.exists(pkg_dir):
            os.replace(pkg_dir, backup_dir)
        try:
            os.replace(staging_dir, pkg_dir)
        except Exception:
            if os.path.exists(backup_dir) and not os.path.exists(pkg_dir):
                os.replace(backup_dir, pkg_dir)
            raise
    finally:
        if os.path.exists(wheel_tmp):
            try:
                os.remove(wheel_tmp)
            except OSError:
                pass
        if os.path.isdir(staging_dir):
            shutil.rmtree(staging_dir, ignore_errors=True)
        if os.path.isdir(backup_dir):
            shutil.rmtree(backup_dir, ignore_errors=True)


def _log(logger, message, level="INFO"):
    if logger is None:
        return
    if hasattr(logger, "log") and callable(logger.log):
        try:
            logger.log(message, level)
            return
        except TypeError:
            pass
    if level == "ERROR" and hasattr(logger, "error"):
        logger.error(message)
    elif level == "WARN" and hasattr(logger, "warning"):
        logger.warning(message)
    elif hasattr(logger, "info"):
        logger.info(message)


def ensure_latest_ytdlp(storage_dir=None, logger=None, timeout=6.0, download_timeout=25.0):
    """Ensure the running process has the latest yt-dlp release from PyPI.

    Always safe to call before every download:
    - If already on the latest version, returns quickly (~150-300ms).
    - If outdated, downloads and verifies the pure-Python wheel from PyPI,
      installs it atomically into a writable overlay directory, and hot-reloads
      `yt_dlp` in-process.
    - If PyPI is unreachable or an error occurs, logs a warning and continues
      with the currently installed copy so downloads are never blocked.
    """
    with _update_lock:
        existing_pkg = activate_existing_overlay(storage_dir)
        if existing_pkg and "yt_dlp" in sys.modules:
            loaded_file = getattr(sys.modules["yt_dlp"], "__file__", "") or ""
            if not os.path.abspath(loaded_file).startswith(os.path.abspath(existing_pkg)):
                try:
                    _reload_yt_dlp(existing_pkg)
                except Exception:
                    pass

        current_version = get_installed_version()

        if os.environ.get("ZINGY_SKIP_YTDLP_UPDATE", "").strip().lower() in ("1", "true", "yes"):
            _log(logger, f"yt-dlp update check skipped (installed: {current_version})")
            return {
                "checked": False,
                "updated": False,
                "previous_version": current_version,
                "current_version": current_version,
                "latest_version": None,
                "error": None,
            }

        try:
            _log(logger, f"Checking yt-dlp version (installed: {current_version})...")
            latest_version, wheel_url, wheel_sha256 = fetch_latest_release(timeout=timeout)

            if parse_version(current_version) >= parse_version(latest_version):
                _log(logger, f"yt-dlp is up to date ({current_version})")
                return {
                    "checked": True,
                    "updated": False,
                    "previous_version": current_version,
                    "current_version": current_version,
                    "latest_version": latest_version,
                    "error": None,
                }

            _log(logger, f"Updating yt-dlp: {current_version} -> {latest_version}...")
            pkg_dir = get_overlay_pkg_dir(storage_dir)
            _install_wheel_to_overlay(wheel_url, wheel_sha256, pkg_dir, timeout=download_timeout)
            yt_dlp = _reload_yt_dlp(pkg_dir)
            new_version = getattr(getattr(yt_dlp, "version", None), "__version__", latest_version)
            _log(logger, f"yt-dlp updated successfully to {new_version}")

            return {
                "checked": True,
                "updated": True,
                "previous_version": current_version,
                "current_version": new_version,
                "latest_version": latest_version,
                "error": None,
            }
        except Exception as exc:
            _log(
                logger,
                f"yt-dlp update check failed ({exc}); continuing with installed {current_version}",
                "WARN",
            )
            return {
                "checked": False,
                "updated": False,
                "previous_version": current_version,
                "current_version": current_version,
                "latest_version": None,
                "error": str(exc),
            }
