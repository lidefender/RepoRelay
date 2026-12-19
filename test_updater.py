import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest.mock import patch

import relay
import updater
from relay import Stop


class _FakeResponse:
    def __init__(self, body, headers=None):
        self._stream = io.BytesIO(body)
        self.headers = headers or {"Content-Length": str(len(body))}

    def read(self, size=-1):
        return self._stream.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class UpdaterTests(unittest.TestCase):
    def test_version_parsing_and_comparison(self):
        self.assertEqual(updater.parse_version("v0.11.0"), (0, 11, 0))
        self.assertTrue(updater.is_newer("0.12.0", "0.11.0"))
        self.assertFalse(updater.is_newer("0.11.0", "0.11.0"))
        self.assertFalse(updater.is_newer("0.10.9", "0.11.0"))
        with self.assertRaises(Stop):
            updater.parse_version("0.11.0-beta")

    def test_url_allowlist_and_manifest_validation(self):
        self.assertTrue(updater._allowed_url(
            "https://github.com/lidefender/RepoRelay/releases/download/v0.12.0/RepoRelay-win64.zip"))
        self.assertFalse(updater._allowed_url(
            "http://github.com/lidefender/RepoRelay/releases/download/v0.12.0/RepoRelay-win64.zip"))
        self.assertFalse(updater._allowed_url(
            "https://example.com/RepoRelay-win64.zip"))
        self.assertTrue(updater._allowed_url(
            "https://objects.githubusercontent.com/github-production-release-asset/1", allow_cdn=True))
        self.assertFalse(updater._allowed_url(
            "https://objects.githubusercontent.com/github-production-release-asset/1", allow_cdn=False))

    def test_check_update_handles_404_and_newer_release(self):
        err = urllib.error.HTTPError("https://github.com/x", 404, "Not Found", {}, None)
        with patch("updater._open", side_effect=err):
            result = updater.check_update("0.11.0")
        self.assertFalse(result.available)
        self.assertTrue(result.no_release)

        payload = json.dumps({
            "version": "0.12.0",
            "tag": "v0.12.0",
            "url": "https://github.com/lidefender/RepoRelay/releases/download/v0.12.0/RepoRelay-win64.zip",
            "sha256": "a" * 64,
            "notes": "修复问题",
        }).encode("utf-8")
        with patch("updater._open", return_value=_FakeResponse(payload)):
            result = updater.check_update("0.11.0")
        self.assertTrue(result.available)
        self.assertEqual(result.release.version, "0.12.0")
        self.assertEqual(result.release.notes, "修复问题")

    def test_download_verifies_sha256_and_blocks_zip_slip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr(f"RepoRelay/{updater.EXE_NAME}", b"exe-bytes")
            zf.writestr("RepoRelay/_internal/github_known_hosts", b"hosts")
        valid_bytes = buf.getvalue()
        digest = hashlib.sha256(valid_bytes).hexdigest()

        bad_release = updater.ReleaseInfo(
            "0.12.0", "v0.12.0",
            "https://github.com/lidefender/RepoRelay/releases/download/v0.12.0/RepoRelay-win64.zip",
            "0" * 64,
        )
        with patch("updater._open", return_value=_FakeResponse(valid_bytes)):
            with self.assertRaisesRegex(Stop, "SHA-256"):
                updater.download_update(bad_release)

        good_release = updater.ReleaseInfo(
            "0.12.0", "v0.12.0", bad_release.url, digest
        )
        seen = []
        with patch("updater._open", return_value=_FakeResponse(valid_bytes)):
            pkg_dir, staging = updater.download_update(
                good_release, progress=lambda got, total: seen.append((got, total))
            )
        self.addCleanup(lambda: __import__("shutil").rmtree(staging, ignore_errors=True))
        self.assertTrue((pkg_dir / updater.EXE_NAME).is_file())
        self.assertTrue(seen and seen[-1][0] == len(valid_bytes))

        slip = io.BytesIO()
        with zipfile.ZipFile(slip, "w") as zf:
            zf.writestr("../evil.txt", b"bad")
        slip_bytes = slip.getvalue()
        slip_release = updater.ReleaseInfo(
            "0.12.0", "v0.12.0", bad_release.url, hashlib.sha256(slip_bytes).hexdigest()
        )
        with patch("updater._open", return_value=_FakeResponse(slip_bytes)):
            with self.assertRaisesRegex(Stop, "路径"):
                updater.download_update(slip_release)

    def test_windows_updater_script_and_resource_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            staging.mkdir()
            cmd, env = updater.build_windows_updater_script(
                42, staging / "pkg", Path(r"D:\软件\RepoRelay"), staging
            )
            script = staging.with_name("staging-apply.cmd")
            self.assertTrue(script.is_file())
            self.assertEqual(cmd[:3], ["cmd.exe", "/d", "/c"])
            self.assertEqual(env["REPORELAY_PID"], "42")
            self.assertTrue(env["REPORELAY_EXE"].endswith(updater.EXE_NAME))
            self.assertIn("robocopy", script.read_text(encoding="ascii"))

            meipass = staging / "bundle"
            meipass.mkdir()
            with patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", str(meipass), create=True):
                self.assertEqual(relay.resource_path("github_known_hosts"), meipass / "github_known_hosts")

    @unittest.skipUnless(os.name == "nt", "Windows 原地替换脚本实测")
    def test_windows_updater_script_replaces_files_and_cleans_stale_internal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            staging = root / "staging"
            source = staging / "RepoRelay"
            target = root / "软件目录"
            (source / "_internal").mkdir(parents=True)
            (target / "_internal").mkdir(parents=True)
            (source / updater.EXE_NAME).write_bytes(b"new-exe")
            (source / "_internal" / "new.dll").write_bytes(b"new-dll")
            (target / updater.EXE_NAME).write_bytes(b"old-exe")
            (target / "_internal" / "stale.dll").write_bytes(b"old-dll")
            (target / "user-notes.txt").write_text("keep", encoding="utf-8")

            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.5)"])
            cmd, extra_env = updater.build_windows_updater_script(
                sleeper.pid, source, target, staging, relaunch=False
            )
            result = subprocess.run(
                cmd,
                cwd=tmp,
                env=dict(os.environ, **extra_env),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
            self.assertEqual((target / updater.EXE_NAME).read_bytes(), b"new-exe")
            self.assertTrue((target / "_internal" / "new.dll").is_file())
            self.assertFalse((target / "_internal" / "stale.dll").exists())
            self.assertEqual((target / "user-notes.txt").read_text(encoding="utf-8"), "keep")
            self.assertFalse(staging.exists())


if __name__ == "__main__":
    unittest.main()
