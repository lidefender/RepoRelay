import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QApplication

import app
import catalog
import relay
from relay import run
from test_helpers import remove_tree


class ScanPerformance(unittest.TestCase):
    def setUp(self):
        self.gui = QApplication.instance() or QApplication([])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "root"
        self.root.mkdir()
        self.p = self.root / "a"
        run(self.base, "init", "--bare", "-b", "main", "bare")
        run(self.base, "clone", "bare", str(self.p))
        run(self.p, "config", "user.name", "test")
        run(self.p, "config", "user.email", "test@example.invalid")
        self.file = self.p / "source"
        self.file.write_text("first")
        run(self.p, "add", ".")
        run(self.p, "commit", "-m", "first")
        self.other = self.root / "b"
        shutil.copytree(self.p, self.other)
        self.settings = QSettings(str(self.base / "ui.ini"), QSettings.IniFormat)
        self.w = app.Window(str(self.root), self.settings, check_updates=False,
                            plan_path=self.base / "scheduled-sync.json", scheduled_tick_ms=0)
        self.w.show()
        self.addCleanup(self.w.close)
        self.wait()

    def until(self, predicate):
        end = time.monotonic() + 10
        while not predicate():
            self.gui.processEvents()
            time.sleep(.001)
            self.assertLess(time.monotonic(), end)
        self.gui.processEvents()

    def wait(self):
        self.until(lambda: self.w.worker is None)

    def state(self):
        w = self.w
        return (w.repos.copy(), set(w.rows), set(w.folders), w.boundaries.copy(), w.worktrees.copy(),
                w.missing.copy(), w.book, {p: w.table.item(r, 4).text() for p, r in w.rows.items()})

    def compare(self, changed=None):
        old = self.w.repos.get(self.p)
        self.w.rescan()
        self.wait()
        current = self.state()
        if changed is not None:
            self.assertEqual(old is not self.w.repos[self.p], changed)
        self.w.rescan(full=True)
        self.wait()
        self.assertEqual(current, self.state())
        for path in current[0]:
            self.assertIsNot(current[0][path], self.w.repos[path])

    def test_cache_inputs_and_live_preview(self):
        self.compare(False)
        self.file.write_text("dirty")
        self.compare(True)
        self.file.unlink()
        self.compare(True)
        self.file.write_text("new")
        self.compare(True)
        run(self.p, "add", ".")
        self.compare(True)
        run(self.p, "commit", "-m", "second")
        self.compare(True)
        run(self.p, "switch", "-c", "next")
        self.compare(True)
        run(self.p, "pack-refs", "--all")
        run(self.p, "commit", "--allow-empty", "-m", "third")
        self.compare(True)
        lock = self.p / ".git/index.lock"
        lock.touch()
        self.compare()
        self.assertNotIn(self.p, self.w.repos)
        lock.unlink()
        run(self.p, "remote", "set-url", "origin", str(self.base / "new.git"))
        self.compare(True)
        with patch("relay.inspect", wraps=relay.inspect) as inspect, patch(
                "relay.fetch", return_value=self.w.repos[self.p].head) as fetch:
            relay.preview(self.w.repos[self.p], [], sync=True, take_snapshot=False)
            inspect.assert_called_once_with(self.p)
            fetch.assert_called_once()

    def test_boundaries_worktrees_and_scope(self):
        child = self.p / "child"
        shutil.copytree(self.other, child)
        self.compare(True)
        self.assertIn(child, self.w.rows)
        self.settings.setValue(self.w.ignored_key(), json.dumps([str(child)]))
        self.compare(True)
        self.assertNotIn(child, self.w.rows)
        self.assertIn(child, self.w.boundaries)
        self.settings.setValue(self.w.ignored_key(), "[]")
        self.compare(True)
        moved = self.root / "moved"
        child.rename(moved)
        self.compare(True)
        self.assertIn(moved, self.w.rows)
        remove_tree(moved)
        self.compare()
        self.assertNotIn(moved, self.w.scan_entries)
        linked = self.p / "linked"
        run(self.other, "worktree", "add", "--detach", str(linked))
        self.compare(True)
        self.assertEqual(self.w.worktrees, [linked])
        run(self.other, "worktree", "remove", str(linked))
        self.compare(True)
        self.w.folder.setText(str(self.other))
        self.compare()
        self.assertEqual(set(self.w.scan_entries), {self.other})

    def test_manifest_changed_and_conflict(self):
        file = self.root / catalog.FILENAME
        for name in ("missing", "a"):
            file.write_text(json.dumps({"owner": {"repositories": {name: "https://github.com/owner/a"}}}))
            self.compare()
            self.assertEqual(self.p in self.w.repos, name != "a")
        file.unlink()
        self.compare()
        self.assertIn(self.p, self.w.repos)

    def test_cancel_and_replace_late_results(self):
        original = app.inspect
        for replace in (False, True):
            entered, release = threading.Event(), threading.Event()

            def delayed(path, **kwargs):
                value = original(path, **kwargs)
                if path == self.other:
                    entered.set()
                    release.wait(5)
                return value

            with patch("app.inspect", delayed):
                self.w.rescan(full=True)
                try:
                    self.until(lambda: entered.is_set() and self.p in self.w.rows)
                    old = self.w.scan_token
                    self.assertTrue(self.w.cancel_button.isEnabled())
                    if replace:
                        self.w.folder.setText(str(self.p))
                        self.w.rescan()
                    else:
                        self.w.cancel_button.click()
                    self.assertTrue(old.is_set())
                finally:
                    release.set()
                self.wait()
                self.w.drain_scan(old)
                self.assertFalse(self.w.busy)
                if replace:
                    self.assertEqual(set(self.w.rows), {self.p})
                    self.assertEqual(set(self.w.scan_entries), {self.p})
                else:
                    self.assertFalse(self.w.rows or self.w.events or self.w.boundaries)
                    self.w.rescan()
                    self.wait()
                    self.assertIn(self.other, self.w.rows)

    def test_streaming_heartbeat_and_bounded_inspect(self):
        for n in range(10):
            shutil.copytree(self.other, self.root / f"c{n}")
        active = peak = 0
        lock = threading.Lock()
        gate = threading.Event()
        original = app.inspect

        def slow(path, **kwargs):
            nonlocal active, peak
            if path == self.p:
                return original(path, **kwargs)
            with lock:
                active += 1
                peak = max(peak, active)
            gate.wait(5)
            with lock:
                active -= 1
            return original(path, **kwargs)

        ticks = []
        with patch("app.LOCAL_WORKERS", 2), patch("app.inspect", slow):
            self.w.rescan(full=True)
            try:
                self.until(lambda: self.w.rows and peak == 2)
                QTimer.singleShot(0, lambda: ticks.append(len(self.w.rows)))
                self.until(lambda: ticks)
                self.assertEqual(ticks, [1])
                self.assertTrue(self.w.table.isEnabled())
            finally:
                gate.set()
            self.wait()
        self.assertEqual(peak, 2)
        self.assertEqual(len(self.w.rows), 12)

    def test_network_update_does_not_block_scan(self):
        entered, release = threading.Event(), threading.Event()

        def offline(*args, **kwargs):
            entered.set()
            release.wait(5)
            raise TimeoutError("模拟网络超时")

        with patch("relay.fetch", side_effect=AssertionError("扫描不应 fetch")) as fetch, \
                patch("app.updater.check_update", offline):
            self.w.check_updates(silent=True)
            try:
                self.assertTrue(entered.wait(2))
                self.w.rescan()
                self.wait()
                self.assertTrue(self.w.update_worker.isRunning())
                self.assertEqual(len(self.w.rows), 2)
                fetch.assert_not_called()
            finally:
                release.set()
                self.until(lambda: self.w.update_worker is None)

    def test_scan_bench_moved_to_tools_and_runs_isolated(self):
        repo = Path(__file__).resolve().parent
        self.assertFalse((repo / "scan_bench.py").exists())
        tool = repo / "tools" / "scan_bench.py"
        self.assertTrue(tool.is_file())
        spec_dir = repo / ".scratch" / "reporelay-sync"
        scan_spec = (spec_dir / "scan-performance.md").read_text(encoding="utf-8")
        device_spec = (spec_dir / "device-status.md").read_text(encoding="utf-8")
        self.assertIn("python tools/scan_bench.py", scan_spec)
        for needle in ("39ca3bd", "plan_path", "scheduled_tick_ms=0", "PR #13"):
            self.assertIn(needle, scan_spec)
        for needle in ("tools/scan_bench.py", "39ca3bd"):
            self.assertIn(needle, device_spec)

        with tempfile.TemporaryDirectory() as home:
            env = os.environ.copy()
            env["QT_QPA_PLATFORM"] = "offscreen"
            env["HOME"] = home
            env["USERPROFILE"] = home
            env.pop("GIT_CONFIG_COUNT", None)
            env.pop("GIT_CONFIG_PARAMETERS", None)
            proc = subprocess.run(
                [sys.executable, "tools/scan_bench.py"], cwd=repo, env=env,
                capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr[-4000:])
            self.assertFalse((Path(home) / ".reporelay").exists())

        rows = []
        for line in proc.stdout.splitlines():
            parts = line.split()
            if (len(parts) == 7 and parts[0] in ("30", "100")
                    and parts[1] in ("1", "2", "3")
                    and parts[2] in ("cold", "hot")):
                rows.append(parts)
        self.assertEqual(len(rows), 12)
        self.assertEqual(
            {(row[0], row[1], row[2]) for row in rows},
            {(str(size), str(n), mode)
             for size in (30, 100) for n in (1, 2, 3)
             for mode in ("cold", "hot")})
        for _size, _n, _mode, first, total, gap, calls in rows:
            self.assertEqual(calls, "3")
            self.assertGreater(float(first), 0)
            self.assertGreaterEqual(float(total), float(first))
            self.assertGreaterEqual(float(gap), 0)

    def test_scan_bench_isolated_plan_timer_and_no_sync(self):
        from tools import scan_bench
        bench_base = self.base / "bench"
        bench_base.mkdir()
        root = scan_bench.fixture(bench_base, 30)
        sentinel = self.base / "sentinel-home" / ".reporelay" / "scheduled-sync.json"
        sentinel.parent.mkdir(parents=True)
        sentinel_content = '{"version": 1, "plans": [{"sentinel": "must-not-read"}]}\n'
        sentinel.write_text(sentinel_content, encoding="utf-8")
        sentinel_stat = sentinel.stat()
        created = []
        instances = []
        default_calls = []
        store_paths = []
        real_window = app.Window
        real_store = app.scheduled.PlanFileStore

        class RecordingWindow(real_window):
            def __init__(self, *args, **kwargs):
                created.append({"args": args, "kwargs": dict(kwargs)})
                super().__init__(*args, **kwargs)
                instances.append(self)

        class TrackingStore(real_store):
            def __init__(self, path):
                store_paths.append(Path(path))
                super().__init__(path)

        def sentinel_default():
            default_calls.append(True)
            return sentinel

        with patch.object(app, "Window", RecordingWindow), \
                patch.object(app.scheduled, "PlanFileStore", TrackingStore), \
                patch.object(app.scheduled, "default_plan_path", side_effect=sentinel_default), \
                patch.object(app.scheduled, "execute_plan",
                             side_effect=AssertionError("扫描基准不应执行同步计划")), \
                patch.object(app.scheduled.ScheduledSyncEngine, "tick",
                             side_effect=AssertionError("扫描基准不应触发定时 tick")), \
                patch.object(app.scheduled.ScheduledSyncEngine, "run_now",
                             side_effect=AssertionError("扫描基准不应触发立即试跑")), \
                patch.object(relay, "publish",
                             side_effect=AssertionError("扫描基准不应推送")), \
                patch.object(relay, "save_snapshot",
                             side_effect=AssertionError("扫描基准不应提交快照")), \
                patch.object(relay, "fetch",
                             side_effect=AssertionError("扫描基准不应访问远端")), \
                patch("builtins.print"):
            for n in (1, 2):
                scan_bench.measure(self.gui, root, 30, n)

        self.assertEqual(len(created), 2)
        self.assertEqual(len(instances), 2)
        self.assertEqual(default_calls, [])
        self.assertEqual(len(store_paths), 2)
        self.assertEqual(len(set(store_paths)), 2)
        for item in created:
            kwargs = item["kwargs"]
            self.assertIn("plan_path", kwargs)
            self.assertEqual(kwargs.get("scheduled_tick_ms"), 0)
            plan_path = Path(kwargs["plan_path"])
            self.assertTrue(plan_path.is_absolute())
            self.assertTrue(plan_path.is_relative_to(self.base))
            self.assertNotEqual(plan_path, sentinel)
            self.assertFalse(plan_path.exists())
        for path in store_paths:
            self.assertTrue(path.is_relative_to(self.base))
            self.assertNotEqual(path, sentinel)
            self.assertFalse(path.exists())
        for w in instances:
            self.assertIsNone(w.scheduled_tick_timer)
            self.assertEqual(w.scheduled_engine.plans(), ())
            self.assertEqual(w.scheduled_engine.load_errors, ())
            self.assertEqual(Path(w.scheduled_store.path), Path(
                created[instances.index(w)]["kwargs"]["plan_path"]))
        self.assertEqual(sentinel.read_text(encoding="utf-8"), sentinel_content)
        after = sentinel.stat()
        self.assertEqual(after.st_mtime_ns, sentinel_stat.st_mtime_ns)
        self.assertEqual(after.st_size, sentinel_stat.st_size)
