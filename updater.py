"""RepoRelay Windows 版本检查与自动更新。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from relay import Stop
from version import APP_VERSION, RELEASE_MANIFEST_URL, REPO_SLUG

EXE_NAME = "syntecRepoRelay.exe"
ALLOWED_ASSET_PREFIX = f"https://github.com/{REPO_SLUG}/releases/"
ALLOWED_REDIRECT_HOSTS = {"github.com"}


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag: str
    url: str
    sha256: str
    notes: str = ""
    published_at: str = ""


@dataclass(frozen=True)
class UpdateCheck:
    available: bool
    current: str
    release: ReleaseInfo | None = None
    no_release: bool = False


def parse_version(text):
    cleaned = str(text).strip().lstrip("vV")
    match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", cleaned)
    if not match:
        raise Stop(f"无效的版本号格式 · {text}")
    return tuple(int(part) for part in match.groups())


def is_newer(remote_version, current_version=APP_VERSION):
    return parse_version(remote_version) > parse_version(current_version)


def _allowed_url(url, *, allow_cdn=False):
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host:
        return False
    if host in ALLOWED_REDIRECT_HOSTS:
        return url.startswith(ALLOWED_ASSET_PREFIX) if not allow_cdn else True
    return allow_cdn and host.endswith(".githubusercontent.com")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _allowed_url(resolved, allow_cdn=True):
            raise Stop(f"更新跳转地址不受信任 · {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _opener():
    ctx = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=ctx),
        _SafeRedirectHandler(),
    )


def _open(url, timeout=15):
    if not _allowed_url(url, allow_cdn=False):
        raise Stop(f"更新地址不受信任 · {url}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"RepoRelay/{APP_VERSION}",
            "Accept": "application/json, application/octet-stream",
        },
    )
    return _opener().open(req, timeout=timeout)


def _parse_manifest(data):
    if not isinstance(data, dict):
        raise Stop("更新清单格式无效")
    raw_version = str(data.get("version", "")).strip()
    parsed = parse_version(raw_version)
    normalized = ".".join(map(str, parsed))
    tag = str(data.get("tag") or f"v{normalized}").strip()
    url = str(data.get("url", "")).strip()
    sha256 = str(data.get("sha256", "")).strip().lower()
    if not _allowed_url(url, allow_cdn=False):
        raise Stop("更新包下载地址无效")
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise Stop("更新包缺少有效的 SHA-256 校验值")
    notes = str(data.get("notes", "")).strip()
    published_at = str(data.get("published_at", "")).strip()
    return ReleaseInfo(normalized, tag, url, sha256, notes, published_at)


def check_update(current_version=APP_VERSION, manifest_url=RELEASE_MANIFEST_URL, timeout=15):
    """查询最新发布清单并与当前版本比对。"""
    try:
        with _open(manifest_url, timeout=timeout) as resp:
            raw = resp.read(256 * 1024)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return UpdateCheck(False, current_version, None, no_release=True)
        raise Stop(f"检查更新失败 · HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise Stop(f"检查更新失败 · {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Stop("更新清单解析失败") from exc
    info = _parse_manifest(data)
    return UpdateCheck(is_newer(info.version, current_version), current_version, info)


def _safe_extract(zip_path, extract_dir):
    root = extract_dir.resolve()
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            mode = info.external_attr >> 16
            if stat.S_ISLNK(mode):
                raise Stop(f"更新包包含不受支持的符号链接 · {info.filename}")
            rel = Path(info.filename)
            if rel.is_absolute() or ".." in rel.parts:
                raise Stop(f"更新包路径非法 · {info.filename}")
            target = (root / rel).resolve()
            if target != root and root not in target.parents:
                raise Stop(f"更新包路径越界 · {info.filename}")
        archive.extractall(root)


def download_update(release, *, progress=None, timeout=60):
    """下载更新压缩包、校验 SHA-256 并解压到临时目录。"""
    if not _allowed_url(release.url, allow_cdn=False):
        raise Stop("更新包下载地址不受信任")
    staging = Path(tempfile.mkdtemp(prefix="reporelay-update-"))
    zip_path = staging / "RepoRelay-win64.zip"
    extract_dir = staging / "extracted"
    extract_dir.mkdir()
    hasher = hashlib.sha256()
    received = 0
    try:
        with _open(release.url, timeout=timeout) as resp, zip_path.open("wb") as out:
            total_header = resp.headers.get("Content-Length")
            total = int(total_header) if total_header and total_header.isdigit() else 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                received += len(chunk)
                if progress:
                    progress(received, total)
        digest = hasher.hexdigest().lower()
        if digest != release.sha256.lower():
            raise Stop("安装包 SHA-256 校验失败，已取消更新")
        _safe_extract(zip_path, extract_dir)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    if (extract_dir / "RepoRelay" / EXE_NAME).is_file():
        return extract_dir / "RepoRelay", staging
    if (extract_dir / EXE_NAME).is_file():
        return extract_dir, staging
    shutil.rmtree(staging, ignore_errors=True)
    raise Stop(f"更新包中未找到 {EXE_NAME}")


def _dir_writable(path):
    try:
        probe = path / f".reporelay-write-test-{os.getpid()}"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def self_update_target():
    """检查当前运行形态是否支持 Windows 原地自动替换。"""
    if os.name != "nt":
        return None, "仅 Windows 客户端支持原地自动更新"
    if not getattr(sys, "frozen", False):
        return None, f"当前以源码方式运行，请通过 git pull 更新源码，或使用打包版 {EXE_NAME}"
    app_dir = Path(sys.executable).resolve().parent
    if not _dir_writable(app_dir):
        return None, f"程序目录没有写入权限（{app_dir}），请移到可写目录或手动下载覆盖"
    return app_dir, ""


def build_windows_updater_script(parent_pid, source_dir, target_dir, staging_dir, exe_name=EXE_NAME, *, relaunch=True):
    exe_path = Path(target_dir) / exe_name
    log_path = Path(staging_dir).parent / "reporelay-update.log"
    relaunch_line = 'start "" /D "%REPORELAY_DST%" "%REPORELAY_EXE%"\r\n' if relaunch else ""
    script = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "echo [RepoRelay] start update > \"%REPORELAY_LOG%\"\r\n"
        "for /L %%i in (1,1,30) do (\r\n"
        "    tasklist /NH /FI \"PID eq %REPORELAY_PID%\" 2>nul | findstr /C:\" %REPORELAY_PID% \" >nul\r\n"
        "    if errorlevel 1 goto copy\r\n"
        "    ping -n 2 127.0.0.1 >nul\r\n"
        ")\r\n"
        ":copy\r\n"
        "if exist \"%REPORELAY_SRC%\\_internal\" (\r\n"
        "    robocopy \"%REPORELAY_SRC%\\_internal\" \"%REPORELAY_DST%\\_internal\" /MIR /R:20 /W:1 /NFL /NDL /NJH /NJS >> \"%REPORELAY_LOG%\" 2>&1\r\n"
        "    if errorlevel 8 goto fail\r\n"
        ")\r\n"
        "robocopy \"%REPORELAY_SRC%\" \"%REPORELAY_DST%\" /E /IS /IT /R:20 /W:1 /XD _internal /NFL /NDL /NJH /NJS >> \"%REPORELAY_LOG%\" 2>&1\r\n"
        "if errorlevel 8 goto fail\r\n"
        f"{relaunch_line}"
        "rmdir /s /q \"%REPORELAY_STAGING%\" >nul 2>&1\r\n"
        "(goto) 2>nul & del /q \"%~f0\"\r\n"
        ":fail\r\n"
        "echo [RepoRelay] robocopy failed errorlevel=%ERRORLEVEL% >> \"%REPORELAY_LOG%\"\r\n"
        "exit /b 1\r\n"
    )
    staging = Path(staging_dir)
    script_path = staging.with_name(f"{staging.name}-apply.cmd")
    script_path.write_bytes(script.encode("ascii"))
    env = {
        "REPORELAY_PID": str(parent_pid),
        "REPORELAY_SRC": str(source_dir),
        "REPORELAY_DST": str(target_dir),
        "REPORELAY_EXE": str(exe_path),
        "REPORELAY_STAGING": str(staging_dir),
        "REPORELAY_LOG": str(log_path),
    }
    return ["cmd.exe", "/d", "/c", str(script_path)], env


def launch_windows_update(source_dir, staging_dir, target_dir):
    cmd, extra_env = build_windows_updater_script(os.getpid(), source_dir, target_dir, staging_dir)
    env = dict(os.environ, **extra_env)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        cmd,
        cwd=tempfile.gettempdir(),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )
    time.sleep(0.2)
    if proc.poll() not in (None, 0):
        raise Stop(f"更新脚本启动失败（退出码 {proc.returncode}），请查看 {extra_env['REPORELAY_LOG']}")
