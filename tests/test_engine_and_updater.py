"""Unit tests for Zingy yt-dlp auto-updater, robust download engines, and serverless config."""

import base64
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
import zipfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEBAPP_DIR = os.path.join(ROOT, "webapp")
ANDROID_PY_DIR = os.path.join(ROOT, "app", "src", "main", "python")


def _make_fake_wheel_bytes(version_str, include_zipslip=False):
    """Build a real pure-Python .whl zip archive containing a dummy yt_dlp package."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("yt_dlp/__init__.py", "from . import version\n")
        zf.writestr("yt_dlp/version.py", f'__version__ = "{version_str}"\n')
        zf.writestr(f"yt_dlp-{version_str}.dist-info/METADATA", f"Name: yt-dlp\nVersion: {version_str}\n")
        if include_zipslip:
            zf.writestr("yt_dlp/../../evil.txt", "pwned")
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest()


class _FakeResponse:
    def __init__(self, data):
        self._stream = io.BytesIO(data)

    def read(self, n=-1):
        return self._stream.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestYtDlpUpdater(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="zingy_test_updater_")
        self._orig_path = list(sys.path)
        self._orig_modules = {k: v for k, v in sys.modules.items() if k == "yt_dlp" or k.startswith("yt_dlp.")}
        if WEBAPP_DIR not in sys.path:
            sys.path.insert(0, WEBAPP_DIR)

    def tearDown(self):
        for k in list(sys.modules.keys()):
            if k == "yt_dlp" or k.startswith("yt_dlp."):
                sys.modules.pop(k, None)
        sys.modules.update(self._orig_modules)
        sys.path[:] = self._orig_path
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _install_fake_ytdlp_module(self, version_str):
        mod = types.ModuleType("yt_dlp")
        ver = types.ModuleType("yt_dlp.version")
        ver.__version__ = version_str
        mod.version = ver
        mod.__file__ = "/fake/site-packages/yt_dlp/__init__.py"
        sys.modules["yt_dlp"] = mod
        sys.modules["yt_dlp.version"] = ver

    def test_parse_version_normalizes_leading_zeros(self):
        import ytdlp_updater

        self.assertEqual(ytdlp_updater.parse_version("2026.08.19"), ytdlp_updater.parse_version("2026.8.19"))
        self.assertLess(ytdlp_updater.parse_version("2024.12.1"), ytdlp_updater.parse_version("2026.08.19"))
        self.assertEqual(ytdlp_updater.parse_version(""), (0,))

    def test_already_latest_skips_wheel_download(self):
        import ytdlp_updater

        self._install_fake_ytdlp_module("2026.08.19")
        pypi_payload = json.dumps({
            "info": {"version": "2026.8.19"},
            "urls": [{
                "packagetype": "bdist_wheel",
                "filename": "yt_dlp-2026.8.19-py3-none-any.whl",
                "url": "https://files.pythonhosted.org/yt_dlp-2026.8.19-py3-none-any.whl",
                "digests": {"sha256": "deadbeef"},
            }],
        }).encode("utf-8")

        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(pypi_payload)) as m_open:
            result = ytdlp_updater.ensure_latest_ytdlp(storage_dir=self.tmpdir)

        self.assertTrue(result["checked"])
        self.assertFalse(result["updated"])
        self.assertEqual(result["current_version"], "2026.08.19")
        self.assertEqual(m_open.call_count, 1)

    def test_outdated_downloads_verifies_and_hot_reloads(self):
        import ytdlp_updater

        self._install_fake_ytdlp_module("2024.12.01")
        wheel_bytes, sha256 = _make_fake_wheel_bytes("2026.9.1")
        pypi_payload = json.dumps({
            "info": {"version": "2026.9.1"},
            "urls": [{
                "packagetype": "bdist_wheel",
                "filename": "yt_dlp-2026.9.1-py3-none-any.whl",
                "url": "https://files.pythonhosted.org/yt_dlp-2026.9.1-py3-none-any.whl",
                "digests": {"sha256": sha256},
            }],
        }).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "pypi.org" in url:
                return _FakeResponse(pypi_payload)
            return _FakeResponse(wheel_bytes)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = ytdlp_updater.ensure_latest_ytdlp(storage_dir=self.tmpdir)

        self.assertTrue(result["checked"])
        self.assertTrue(result["updated"])
        self.assertEqual(result["previous_version"], "2024.12.01")
        self.assertEqual(result["current_version"], "2026.9.1")
        self.assertEqual(sys.modules["yt_dlp"].version.__version__, "2026.9.1")

    def test_sha256_mismatch_aborts_cleanly(self):
        import ytdlp_updater

        self._install_fake_ytdlp_module("2024.12.01")
        wheel_bytes, _ = _make_fake_wheel_bytes("2026.9.1")
        pypi_payload = json.dumps({
            "info": {"version": "2026.9.1"},
            "urls": [{
                "packagetype": "bdist_wheel",
                "filename": "yt_dlp-2026.9.1-py3-none-any.whl",
                "url": "https://files.pythonhosted.org/yt_dlp-2026.9.1-py3-none-any.whl",
                "digests": {"sha256": "0" * 64},
            }],
        }).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "pypi.org" in url:
                return _FakeResponse(pypi_payload)
            return _FakeResponse(wheel_bytes)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = ytdlp_updater.ensure_latest_ytdlp(storage_dir=self.tmpdir)

        self.assertFalse(result["updated"])
        self.assertIn("SHA256 mismatch", result["error"])
        self.assertEqual(sys.modules["yt_dlp"].version.__version__, "2024.12.01")

    def test_network_error_falls_back_gracefully(self):
        import ytdlp_updater

        self._install_fake_ytdlp_module("2025.01.01")
        with mock.patch("urllib.request.urlopen", side_effect=OSError("offline")):
            result = ytdlp_updater.ensure_latest_ytdlp(storage_dir=self.tmpdir)

        self.assertFalse(result["checked"])
        self.assertFalse(result["updated"])
        self.assertEqual(result["current_version"], "2025.01.01")
        self.assertIn("offline", result["error"])


class TestWebappEngine(unittest.TestCase):
    def setUp(self):
        if WEBAPP_DIR not in sys.path:
            sys.path.insert(0, WEBAPP_DIR)

    def test_url_validation_and_ssrf_guard(self):
        import engine

        url, err = engine.normalize_and_validate_url("youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertIsNone(err)
        self.assertEqual(url, "https://youtube.com/watch?v=dQw4w9WgXcQ")

        url, err = engine.normalize_and_validate_url("https://streamable.com/abc123")
        self.assertIsNone(err)
        self.assertEqual(engine.detect_platform(url), "generic")

        for bad in [
            "",
            "file:///etc/passwd",
            "http://localhost:8080/secret",
            "http://127.0.0.1/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.1/router",
            "http://10.0.0.5/internal",
        ]:
            _, err = engine.normalize_and_validate_url(bad)
            self.assertIsNotNone(err, f"Expected error for {bad}")

    def test_error_classification(self):
        import engine

        self.assertIn("private", engine.classify_error(Exception("ERROR: Private video")).lower())
        self.assertIn("age-restricted", engine.classify_error(Exception("Sign in to confirm your age")).lower())
        self.assertIn("rate-limited", engine.classify_error(Exception("HTTP Error 429: Too Many Requests")).lower())
        self.assertIn("ffmpeg", engine.classify_error(Exception("ffmpeg is not installed")).lower())

    def test_cookies_b64_resolution(self):
        import engine

        sample = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tabc\n"
        b64 = base64.b64encode(sample).decode("ascii")
        with mock.patch.dict(os.environ, {"YTDLP_COOKIES": "", "YTDLP_COOKIES_B64": b64}):
            path = engine.resolve_cookie_file()
            self.assertTrue(path and os.path.isfile(path))
            with open(path, "rb") as f:
                self.assertEqual(f.read(), sample)

    def test_resolve_stream_checks_update_and_retries_strategies(self):
        import engine

        calls = []

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                calls.append(self.opts.get("extractor_args"))
                if len(calls) == 1:
                    raise RuntimeError("primary client failed")
                return {
                    "title": "Sample Clip",
                    "ext": "mp4",
                    "url": "https://cdn.example.com/video.mp4",
                    "filesize": 1024 * 1024,
                    "protocol": "https",
                    "http_headers": {"User-Agent": "TestUA"},
                }

        fake_mod = types.SimpleNamespace(YoutubeDL=FakeYDL, version=types.SimpleNamespace(__version__="2026.9.1"))

        with mock.patch.object(engine, "ensure_latest_ytdlp", return_value={"checked": True, "updated": True, "current_version": "2026.9.1"}) as m_upd, \
             mock.patch.object(engine, "_get_yt_dlp", return_value=fake_mod):
            res = engine.resolve_download_stream("https://www.youtube.com/watch?v=abc123", "best")

        self.assertTrue(res["success"])
        self.assertTrue(m_upd.called)
        self.assertEqual(res["filename"], "Sample Clip.mp4")
        self.assertEqual(res["direct_url"], "https://cdn.example.com/video.mp4")
        self.assertEqual(res["yt_dlp_version"], "2026.9.1")
        self.assertEqual(calls[0], {"youtube": {"player_client": ["android", "web"]}})


class TestAndroidDownloader(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="zingy_test_android_")
        self.output_dir = os.path.join(self.tmpdir, "Movies")
        self.storage_dir = os.path.join(self.tmpdir, "files")
        if ANDROID_PY_DIR not in sys.path:
            sys.path.insert(0, ANDROID_PY_DIR)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_download_video_updates_ytdlp_and_uses_clean_staging(self):
        import downloader

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                outtmpl = self.opts["outtmpl"]
                staging = os.path.dirname(outtmpl)
                fp = os.path.join(staging, "demo_clip.mp4")
                with open(fp, "wb") as f:
                    f.write(b"fake-mp4-data" * 100)
                return {"title": "Demo Clip", "filepath": fp}

        fake_mod = types.SimpleNamespace(YoutubeDL=FakeYDL, version=types.SimpleNamespace(__version__="2026.9.1"))

        with mock.patch.object(downloader, "ensure_latest_ytdlp", return_value={"checked": True, "updated": True, "current_version": "2026.9.1"}) as m_upd, \
             mock.patch.object(downloader, "_get_yt_dlp", return_value=fake_mod):
            raw = downloader.download_video(
                "https://vimeo.com/123456789",
                self.output_dir,
                None,
                self.storage_dir,
            )

        data = json.loads(raw)
        self.assertTrue(data["success"])
        self.assertEqual(data["platform"], "vimeo")
        self.assertEqual(data["yt_dlp_version"], "2026.9.1")
        self.assertTrue(data["yt_dlp_updated"])
        self.assertTrue(os.path.isfile(data["filename"]))
        m_upd.assert_called_once()
        # Staging folder must be cleaned up
        leftovers = [n for n in os.listdir(self.output_dir) if n.startswith(".zingy_tmp_")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
