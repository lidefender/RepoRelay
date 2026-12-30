"""worktrees.py 单元测试：关联工作树扫描、空闲时间判定、截断保护与安全清理。"""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import worktrees
from relay import Stop
from test_helpers import remove_tree


def init_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Tester"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    (path / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "base.txt"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "init"], check=True, capture_output=True)


def git_cmd(path: Path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True, capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()


def age_tree(path: Path, days_ago: float):
    ts = time.time() - days_ago * 86400.0
    for base, dirs, files in os.walk(path):
        bp = Path(base)
        for name in files:
            p = bp / name
            try:
                os.utime(p, (ts, ts))
            except OSError:
                pass
        for name in dirs:
            p = bp / name
            try:
                os.utime(p, (ts, ts))
            except OSError:
                pass
    os.utime(path, (ts, ts))


class WorktreeCleanupTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name).resolve()
        self.repo = self.base / "主仓库"
        init_repo(self.repo)

    def tearDown(self):
        self._tmp.cleanup()

    def test_scan_auto_select_and_safety_rules(self):
        now = time.time()
        old_ts = now - 10 * 86400.0
        old_env = os.environ.copy()
        old_env["GIT_AUTHOR_DATE"] = f"{int(old_ts)} +0800"
        old_env["GIT_COMMITTER_DATE"] = f"{int(old_ts)} +0800"

        # 1. 10 天前提交且干净的工作树（含中文空格路径）-> 应自动勾选
        wt_old = self.base / "过期 工作树"
        git_cmd(self.repo, "worktree", "add", "-b", "feat-old", str(wt_old))
        (wt_old / "old.txt").write_text("old\n", encoding="utf-8")
        git_cmd(wt_old, "add", "old.txt")
        subprocess.run(["git", "-C", str(wt_old), "commit", "-m", "old commit"],
                       check=True, capture_output=True, env=old_env)
        gd_old = Path(git_cmd(wt_old, "rev-parse", "--path-format=absolute", "--git-dir"))
        age_tree(wt_old, 10)
        age_tree(gd_old, 10)

        # 2. 10 天前提交但近期有文件改动（即使已提交或干净）-> 不自动勾选
        wt_recent = self.base / "recent_wt"
        git_cmd(self.repo, "worktree", "add", "--detach", str(wt_recent))
        (wt_recent / "base.txt").write_text("base\n", encoding="utf-8")  # 新 mtime

        # 3. 10 天前但有未跟踪草稿文件 -> 不自动勾选，且非强制清理拒绝
        wt_dirty = self.base / "dirty_wt"
        git_cmd(self.repo, "worktree", "add", "-b", "feat-dirty", str(wt_dirty))
        gd_dirty = Path(git_cmd(wt_dirty, "rev-parse", "--path-format=absolute", "--git-dir"))
        (wt_dirty / "draft.txt").write_text("wip\n", encoding="utf-8")
        age_tree(wt_dirty, 10)
        age_tree(gd_dirty, 10)

        # 4. 锁定工作树 -> 不自动勾选，且禁止清理
        wt_locked = self.base / "locked_wt"
        git_cmd(self.repo, "worktree", "add", "-b", "feat-lock", str(wt_locked))
        git_cmd(self.repo, "worktree", "lock", "--reason", "测试锁定", str(wt_locked))
        gd_lock = Path(git_cmd(wt_locked, "rev-parse", "--path-format=absolute", "--git-dir"))
        age_tree(wt_locked, 10)
        age_tree(gd_lock, 10)

        entries, errors = worktrees.scan_worktrees([self.repo, wt_old], now=now)
        self.assertEqual(errors, [])
        by_path = {e.wt_path.resolve(): e for e in entries}
        self.assertEqual(len(by_path), 4)
        self.assertNotIn(self.repo.resolve(), by_path)

        self.assertTrue(worktrees.is_auto_selected(by_path[wt_old.resolve()], days=7))
        self.assertFalse(worktrees.is_auto_selected(by_path[wt_recent.resolve()], days=7))
        self.assertFalse(worktrees.is_auto_selected(by_path[wt_dirty.resolve()], days=7))
        self.assertEqual(by_path[wt_dirty.resolve()].dirty_count, 1)
        self.assertTrue(by_path[wt_locked.resolve()].locked)
        self.assertFalse(worktrees.is_auto_selected(by_path[wt_locked.resolve()], days=7))

        # 清理脏工作树（force_dirty=False）必须被拒绝且文件完好
        with self.assertRaisesRegex(Stop, "未提交|未跟踪"):
            worktrees.remove_worktree(by_path[wt_dirty.resolve()], force_dirty=False)
        self.assertTrue((wt_dirty / "draft.txt").is_file())

        # 清理锁定工作树必须被拒绝
        with self.assertRaisesRegex(Stop, "锁定"):
            worktrees.remove_worktree(by_path[wt_locked.resolve()], force_dirty=True)
        self.assertTrue(wt_locked.is_dir())

        # 清理干净过期工作树成功，且分支 feat-old 与提交仍保留在主仓
        msg = worktrees.remove_worktree(by_path[wt_old.resolve()], force_dirty=False)
        self.assertIn("已清理工作树", msg)
        self.assertFalse(wt_old.exists())
        branches = git_cmd(self.repo, "branch", "--list", "feat-old")
        self.assertIn("feat-old", branches)

        # 文件遍历上限截断时不自动勾选
        trunc_entries, _ = worktrees.scan_worktrees([self.repo], now=now, max_walk_files=0)
        for e in trunc_entries:
            if not e.is_missing and e.dirty_count == 0 and not e.locked:
                self.assertTrue(e.activity_truncated)
                self.assertFalse(worktrees.is_auto_selected(e, days=7))

    def test_prunable_single_entry_does_not_affect_sibling(self):
        wt1 = self.base / "gone_1"
        wt2 = self.base / "gone_2"
        git_cmd(self.repo, "worktree", "add", "-b", "b1", str(wt1))
        git_cmd(self.repo, "worktree", "add", "-b", "b2", str(wt2))
        remove_tree(wt1)
        remove_tree(wt2)

        entries, _ = worktrees.scan_worktrees([self.repo])
        by_name = {e.wt_path.name: e for e in entries}
        self.assertTrue(by_name["gone_1"].is_missing)
        self.assertTrue(by_name["gone_2"].is_missing)
        self.assertTrue(worktrees.is_auto_selected(by_name["gone_1"], days=7))

        # 仅清理 gone_1，gone_2 的失效元数据仍必须保留
        msg = worktrees.remove_worktree(by_name["gone_1"])
        self.assertIn("失效记录", msg)
        after, _ = worktrees.scan_worktrees([self.repo])
        names_after = {e.wt_path.name for e in after}
        self.assertEqual(names_after, {"gone_2"})

    def test_mixed_batch_clean_turned_dirty_is_blocked(self):
        wt = self.base / "was_clean"
        git_cmd(self.repo, "worktree", "add", "-b", "b-clean", str(wt))
        entries, _ = worktrees.scan_worktrees([self.repo])
        entry = entries[0]
        self.assertEqual(entry.dirty_count, 0)
        # 扫描后外部写入新改动，按 force_dirty=False 应拒绝删除
        (wt / "new.txt").write_text("unsaved\n", encoding="utf-8")
        with self.assertRaisesRegex(Stop, "未提交|未跟踪"):
            worktrees.remove_worktree(entry, force_dirty=False)
        self.assertTrue((wt / "new.txt").is_file())


if __name__ == "__main__":
    unittest.main()
