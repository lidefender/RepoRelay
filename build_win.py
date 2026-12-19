"""打包 Windows 绿色发布包并生成 version.json。"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from version import APP_VERSION, REPO_SLUG


EXE_BASENAME = "syntecRepoRelay"
PACKAGE_DIR = "RepoRelay"


def build(tag=None, notes=""):
    root = Path(__file__).resolve().parent
    dist_dir = root / "dist"
    build_dir = root / "build"
    shutil.rmtree(dist_dir, ignore_errors=True)
    shutil.rmtree(build_dir, ignore_errors=True)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onedir",
        "--name", EXE_BASENAME,
        "--add-data", f"github_known_hosts{os.pathsep}.",
        "--add-data", f"lidefender-code.json{os.pathsep}.",
        "app.py",
    ]
    subprocess.run(cmd, cwd=root, check=True)

    built_dir = dist_dir / EXE_BASENAME
    app_dir = dist_dir / PACKAGE_DIR
    if built_dir != app_dir:
        built_dir.rename(app_dir)
    exe_name = f"{EXE_BASENAME}.exe" if os.name == "nt" else EXE_BASENAME
    if not (app_dir / exe_name).is_file():
        raise FileNotFoundError(f"打包结果缺少 {app_dir / exe_name}")

    zip_path = dist_dir / "RepoRelay-win64.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for item in sorted(app_dir.rglob("*")):
            if item.is_file():
                archive.write(item, item.relative_to(dist_dir))

    sha256 = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    release_tag = tag or f"v{APP_VERSION}"
    manifest = {
        "version": APP_VERSION,
        "tag": release_tag,
        "asset": zip_path.name,
        "url": f"https://github.com/{REPO_SLUG}/releases/download/{release_tag}/{zip_path.name}",
        "sha256": sha256,
        "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notes": notes.strip() or f"RepoRelay {release_tag} Windows 64 位绿色发布包",
    }
    (dist_dir / "version.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"Built {zip_path} ({sha256})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--tag", default="")
    parser.add_argument("--notes", default="")
    args = parser.parse_args()
    build(args.tag or None, args.notes)
