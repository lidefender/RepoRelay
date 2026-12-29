"""仓库离屏基准：在仓库根运行 `python tools/scan_bench.py`，方法与结果见 scan-performance.md。"""
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

import app
import catalog
from relay import run


def fixture(base, size):
    seed = base / "seed"
    run(base, "init", "-b", "main", str(seed))
    run(seed, "config", "user.name", "test")
    run(seed, "config", "user.email", "test@example.invalid")
    (seed / "file").write_text("clean")
    run(seed, "add", "file")
    run(seed, "commit", "-m", "base")
    run(seed, "clone", "--bare", ".", str(base / "bare"))
    run(seed, "remote", "add", "origin", str(base / "bare"))
    root = base / "code"
    root.mkdir()
    repos = {}
    for i in range(size):
        name = f"repo{i}"
        path = root if not i else root / ("repo1/child" if i == 2 else name)
        shutil.copytree(seed, path, dirs_exist_ok=True)
        if i % 5 != 2:
            owner, slug = ("alice", name) if i else ("lidefender", "code")
            url = f"git@github.com:{owner}/{slug}.git"
            run(path, "remote", "set-url", "origin", url)
            repos.setdefault(owner, {"repositories": {}})["repositories"][slug] = url
        if i % 3 == 1:
            (path / "file").write_text("dirty")
        if i % 10 == 2:
            run(path, "commit", "--allow-empty", "-m", "ahead")
    (root / "folder").mkdir()
    (root / catalog.FILENAME).write_text(json.dumps(repos))
    run(seed, "worktree", "add", "--detach", str(root / "linked"))
    return root


def measure(gui, root, size, n):
    settings = QSettings(str(root.parent / f"{n}.ini"), QSettings.IniFormat)
    plan_path = root.parent / f"scheduled-sync-{size}-{n}.json"
    key = app.hashlib.sha256(str(root).encode()).hexdigest()
    settings.setValue("ignored_v1/" + key, json.dumps([str(root / "repo7")]))
    for mode in ("cold", "hot"):
        with patch("subprocess.Popen", wraps=subprocess.Popen) as calls:
            first = gap = 0
            start = last = time.perf_counter()
            if mode == "cold":
                w = app.Window(str(root), settings, check_updates=False,
                               plan_path=plan_path, scheduled_tick_ms=0)
                w.show()
            else:
                w.rescan()
            while True:
                gui.processEvents()
                if not w.worker:
                    gui.processEvents()
                now = time.perf_counter()
                gap = max(gap, now - last)
                last = now
                if w.rows and not first:
                    first = now - start
                if not w.worker:
                    break
                assert now - start < 60
                time.sleep(.001)
            assert len(w.rows) == size - 1 and w.book and w.worktrees and w.folders
            print(size, n, mode, *(round(v * 1000, 1) for v in (first, now-start, gap)),
                  calls.call_count, flush=True)
    w.close()
    w.deleteLater()
    gui.processEvents()


if __name__ == "__main__":
    gui = QApplication([])
    gui.setStyle("Fusion")
    gui.setStyleSheet(app.CSS)
    for size in (30, 100):
        with tempfile.TemporaryDirectory() as tmp:
            root = fixture(Path(tmp).resolve(), size)
            for n in range(1, 4):
                measure(gui, root, size, n)
