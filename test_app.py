import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, QSettings, Qt, QTimer
from PySide6.QtGui import QFontMetrics
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QPushButton
import app
import rules
from relay import run
from test_helpers import remove_tree


class Desktop(unittest.TestCase):
    def setUp(self):
        self.gui = QApplication.instance() or QApplication([])
        self.gui.setStyle("Fusion")
        self.gui.setStyleSheet(app.CSS)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        settings = QSettings(str(self.base / "ui.ini"), QSettings.IniFormat)
        self.root = self.base / "代码"
        self.root.mkdir()
        run(self.base, "init", "--bare", "-b", "main", "remote")
        self.p = self.root / "项目一"
        run(self.base, "clone", "remote", str(self.p))
        run(self.p, "config", "user.name", "测试")
        run(self.p, "config", "user.email", "gui@example.invalid")
        (self.p / "source").write_text("source")
        run(self.root, "init", "无远端项目")
        self.w = app.Window(str(self.root), settings,
                            plan_path=self.base / "scheduled-sync.json", scheduled_tick_ms=0)
        self.w.show()
        self.wait()
        self.addCleanup(self.w.close)

    def wait(self):
        deadline = time.monotonic() + 40
        while self.w.worker is not None:
            self.gui.processEvents()
            time.sleep(.01)
            self.assertLess(time.monotonic(), deadline)
        self.gui.processEvents()

    def batch_repo(self, case_base, root, name, *, ahead=False, missing_remote=False):
        path = root / name
        if missing_remote:
            run(case_base, "init", "-b", "main", str(path))
            run(path, "config", "user.name", "测试")
            run(path, "config", "user.email", "gui@example.invalid")
            run(path, "remote", "add", "origin", str(case_base / (name + "-missing.git")))
            return path
        run(case_base, "init", "--bare", "-b", "main", name + ".git")
        run(case_base, "clone", name + ".git", str(path))
        run(path, "config", "user.name", "测试")
        run(path, "config", "user.email", "gui@example.invalid")
        if ahead:
            (path / "ahead.txt").write_text("ahead", encoding="utf-8")
            run(path, "add", "ahead.txt")
            run(path, "commit", "-m", "本地领先")
        return path

    def open_workspace(self, root):
        self.w.open_folder(root)
        self.wait()

    def accept_preview_with(self, mutate, message="确认"):
        def side_effect(*args, **kwargs):
            mutate()
            return message
        return patch("app.confirm", side_effect=side_effect)

    def _tree_detail(self, path):
        tree = self.w.result_center.tree
        for index in range(tree.topLevelItemCount()):
            top = tree.topLevelItem(index)
            result = top.data(0, Qt.UserRole)
            if result is not None and result.path == path:
                return top.child(0).text(0) if top.childCount() else ""
        return ""

    def result_item(self, path):
        tree = self.w.result_center.tree
        for index in range(tree.topLevelItemCount()):
            top = tree.topLevelItem(index)
            result = top.data(0, Qt.UserRole)
            if result is not None and result.path == path:
                return top
        return None

    def test_desktop(self):
        self.assertEqual(self.w.selected(), [self.p])
        self.assertEqual(self.w.table.rowCount(), 2)
        self.w.select(False)
        self.assertEqual(self.w.selected(), [])
        self.w.select(True)
        with patch("app.confirm", return_value=None) as modal:
            self.w.prepare()
            self.wait()
            self.assertIn("source", modal.call_args.args[3])
            self.assertFalse(run(self.p, "ls-files"))
        def accept_preview():
            dlg = self.gui.activeModalWidget()
            if not isinstance(dlg, QDialog):
                QTimer.singleShot(30, accept_preview)
                return
            for b in dlg.findChildren(QPushButton):
                if b.text() == "确认提交并推送":
                    b.click()
                    return
            dlg.reject()
        QTimer.singleShot(30, accept_preview)
        self.w.prepare()
        self.wait()
        self.assertIn("已推送并核对", self.w.details.toPlainText())
        self.assertEqual(run(self.base / "remote", "show", "main:source"), "source")
        work = self.p / "试验" / "临时工作树"
        run(self.p, "worktree", "add", "--detach", str(work))
        (work / "source").write_text("draft")
        self.w.rescan()
        self.wait()
        self.assertEqual(self.w.worktrees, [work])
        self.assertNotIn(work, self.w.rows)
        self.assertEqual(self.w.selected(), [self.p])
        self.w.download()
        self.wait()
        self.assertIn("已是最新", self.w.details.toPlainText())
        self.assertEqual((work / "source").read_text(), "draft")
        if os.environ.get("RELAY_SCREENSHOT"):
            self.w.grab().save(os.environ["RELAY_SCREENSHOT"])

    def test_sync_cancel_and_initial_push(self):
        with patch("app.confirm", return_value=None) as dlg:
            self.w.synchronize_with_snapshot()
            self.wait()
            self.assertIn("source", dlg.call_args.args[3])
        self.assertFalse(run(self.p, "ls-files"))
        self.assertFalse(run(self.base / "remote", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.dialog_click("确认同步")
        self.w.sync_snapshot_action.trigger()
        self.wait()
        self.assertIn("已同步并核对", self.w.details.toPlainText())
        self.assertEqual(run(self.base / "remote", "show", "main:source"), "source")

    def test_snapshot_button_and_plain_sync(self):
        (self.p / ".env").write_text("secret")
        with patch("app.confirm") as dlg:
            self.w.sync_button.click()
            self.wait()
            dlg.assert_not_called()
        self.assertIn("未自动提交", self.w.details.toPlainText())
        self.assertEqual(self.w.batch_result.message,
                         "没有可同步的已提交内容（工作区有未保存改动，未自动提交）")
        dirty_noop = self.w.batch_result.get_item(self.p)
        self.assertEqual((dirty_noop.category, dirty_noop.stage), ("无需同步", "预览阶段"))
        self.assertIn("未保存改动", dirty_noop.reason)
        self.assertIn("不自动提交", dirty_noop.reason)
        self.assertIn("保存当前快照", dirty_noop.suggestion)
        self.assertFalse(run(self.p, "ls-files"))
        self.assertFalse(run(self.base / "remote", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        with patch("app.confirm", return_value=None) as dlg:
            self.w.snapshot_button.click()
            self.wait()
            self.assertIn("source", dlg.call_args.args[3])
        self.assertFalse(run(self.p, "ls-files"))
        self.dialog_click("确认保存快照")
        self.w.snapshot_button.click()
        self.wait()
        self.assertIn("已保存快照", self.w.details.toPlainText())
        self.assertEqual(run(self.p, "ls-files"), "source")
        self.assertFalse(run(self.base / "remote", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        (self.p / "later").write_text("keep local")
        def check_no_commit_input(dlg):
            from PySide6.QtWidgets import QLineEdit
            self.assertFalse(dlg.findChildren(QLineEdit))
        self.dialog_click("确认同步", check_no_commit_input)
        self.w.sync_button.click()
        self.wait()
        self.assertIn("已同步并核对", self.w.details.toPlainText())
        self.assertEqual(run(self.base / "remote", "show", "main:source"), "source")
        self.assertFalse(run(self.base / "remote", "ls-tree", "main", "later"))
        self.assertEqual((self.p / "later").read_text(), "keep local")

    def test_sync_conflict_summary(self):
        self.conflict_batch(sync=True)

    def test_sync_partial_preview_failure(self):
        bad = self.root / "无远端项目"
        run(bad, "remote", "add", "origin", str(self.base / "missing.git"))
        self.w.rescan()
        self.wait()
        with patch("app.confirm", return_value="同步") as dlg:
            self.w.synchronize_with_snapshot()
            self.wait()
            self.assertIn("【无远端项目】跳过", dlg.call_args.args[3])
        details = self.w.details.toPlainText()
        self.assertIn("本次同步共 1 个仓库未完成", details)
        self.assertIn("同步结束 · 共 2 个仓库，未完成 1 个（预览失败 1 个，执行失败 0 个）", details)
        self.assertEqual(run(self.base / "remote", "show", "main:source"), "source")

    def test_pull_conflict_summary(self):
        self.conflict_batch(sync=False)

    def conflict_batch(self, sync):
        from PySide6.QtWidgets import QTextEdit
        run(self.p, "add", "source")
        run(self.p, "commit", "-m", "base")
        run(self.p, "push", "origin", "main")
        good = self.root / "正常"
        run(self.base, "clone", "remote", str(good))
        peer = self.base / "peer"
        run(self.base, "clone", "remote", str(peer))
        (peer / "source").write_text("remote")
        run(peer, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
            "commit", "-am", "remote")
        run(peer, "push", "origin", "main")
        (self.p / "source").write_text("local")
        self.w.rescan()
        self.wait()
        if sync:
            with patch("app.confirm", return_value="一次确认") as confirm:
                self.w.synchronize_with_snapshot()
                self.wait()
                confirm.assert_called_once()
                self.assertIn("待拉取 1", confirm.call_args.args[3])
            self.assertEqual(run(self.base / "remote", "show", "main:source"), "remote")
        else:
            self.w.download()
            self.wait()
        self.assertEqual((good / "source").read_text(), "remote")
        self.assertEqual(self.w.selected(), [good])
        details = self.w.details.toPlainText()
        if sync:
            self.assertIn("同步结束 · 共 2 个仓库，未完成 1 个（预览失败 0 个，执行失败 1 个）", details)
            self.assertIn("本次同步共 1 个仓库未完成（预览失败 0 个，执行失败 1 个）", details)
            batch = self.w.batch_result
            self.assertEqual((batch.mode, batch.operation, batch.status),
                             ("sync_snapshot", "一键提交本地快照并同步", "completed"))
            self.assertEqual(batch.counts, {"成功": 1, "无需同步": 0, "跳过": 0, "冲突": 1, "失败": 0})
            self.assertEqual((batch.total, batch.preview_failed, batch.execution_failed), (2, 0, 1))
            self.assertEqual(
                self.w.result_center.summary_label.text(),
                "一键提交本地快照并同步 · 成功 1 个 · 无需同步 0 个 · 跳过 0 个 · 冲突 1 个 · 失败 0 个"
                " · 共 2 个仓库 · 预览失败 0 个 · 执行失败 1 个",
            )
            conflict_item = batch.get_item(self.p)
            self.assertEqual((conflict_item.category, conflict_item.stage), ("冲突", "执行阶段"))
            self.assertFalse(conflict_item.preview_failed)
            self.assertTrue(conflict_item.execution_failed)
            self.assertIn("合并冲突", conflict_item.reason)
            self.assertIn("解决合并冲突", conflict_item.suggestion)
            self.assertIn("冲突文件：source", conflict_item.detail)
            good_item = batch.get_item(good)
            self.assertEqual((good_item.category, good_item.stage), ("成功", "预览阶段 → 执行阶段"))
            self.assertIn("快进", good_item.reason)
        else:
            self.assertIn("拉取结束 · 共 2 个仓库，未完成 1 个", details)
            self.assertNotIn("预览失败", details)
            self.assertIsNone(self.w.batch_result)
            self.assertEqual(self.w.result_center.summary_label.text(), "尚未执行批量操作")
        dlg = self.gui.activeModalWidget()
        self.assertIsInstance(dlg, QDialog)
        text = dlg.findChild(QTextEdit).toPlainText()
        for part in ["项目一", "source", run(self.p, "rev-parse", "HEAD")[:8]]:
            self.assertIn(part, text)
        self.assertNotIn("正常", text)
        self.assertIn("已暂停", self.w.table.item(self.w.rows[self.p], 4).text())
        if os.environ.get("PULL_SCREENSHOT"):
            dlg.grab().save(os.environ["PULL_SCREENSHOT"])
        dlg.accept()
        self.w.select(True)
        self.assertEqual(self.w.selected(), [good])
        self.w.rescan()
        self.wait()
        self.assertIn("合并冲突", self.w.table.item(self.w.rows[self.p], 4).text())
        run(self.p, "merge", "--abort")
        self.assertEqual((self.p / "source").read_text(), "local")
        self.w.rescan()
        self.wait()
        self.assertIn(self.p, self.w.selected())

    def dialog_click(self, text, configure=None):
        def click():
            dlg = self.gui.activeModalWidget()
            if not dlg:
                QTimer.singleShot(20, click)
                return
            if configure:
                configure(dlg)
            for b in dlg.findChildren(QPushButton):
                if b.text() == text:
                    b.click()
                    return
            dlg.reject()
        QTimer.singleShot(20, click)

    def test_code_folder_rows(self):
        from PySide6.QtCore import Qt
        run(self.p, "remote", "set-url", "origin", "ssh://git@github.com/lidefender/code.git")
        (self.p / ".gitignore").write_text("/ignored/\n")
        run(self.p, "add", "source", ".gitignore")
        run(self.p, "commit", "-m", "base")
        ignored, fresh = self.p / "ignored", self.p / "新项目"
        ignored.mkdir()
        fresh.mkdir()
        (fresh / "note").write_text("local")
        child = ignored / "nested"
        run(self.base, "clone", "remote", str(child))
        work = self.p / "linked"
        run(self.p, "worktree", "add", "--detach", str(work))
        self.w.rescan()
        self.wait()
        self.w.select(True)
        self.assertEqual(set(self.w.selected()), {self.p, child})
        self.assertEqual(set(self.w.folders), {ignored, fresh})
        self.assertNotIn(ignored, self.w.rows)
        self.assertNotIn(fresh, self.w.events)
        self.assertIn("2 个非仓库", self.w.summary.text())
        for path, state in [(ignored, "Git 已忽略"), (fresh, "已跳过")]:
            row = self.w.folders[path]
            self.assertFalse(self.w.table.item(row, 0).flags() & Qt.ItemIsUserCheckable)
            self.assertIn(state, self.w.table.item(row, 4).text())
            self.assertIn("非仓库", self.w.table.item(row, 4).text())
            with patch("app.project_ui.setup", return_value=None) as setup:
                self.w.table.cellWidget(row, 1).click()
                setup.assert_called_once_with(self.w, path)
            self.assertFalse((path / ".git").exists())
        self.assertFalse(run(self.p, "diff", "--cached", "--name-only"))

    def test_catalog_scan_and_restore_choices(self):
        import json
        import catalog
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QTableWidget
        file = self.root / catalog.FILENAME
        file.write_text(json.dumps({
            "alice": {"repositories": {"工具": "https://github.com/alice/tools",
                                      "项目一": "https://github.com/alice/mismatch"}},
            "lidefender": {"repositories": {"新代基础知识": "https://github.com/lidefender/syntecclub"}}
        }))
        key = self.base / "alice-key"
        key.touch()
        self.w.accounts.replace([("alice", str(key))])
        self.w.rescan()
        self.wait()
        self.w.select(True)
        self.assertEqual(self.w.selected(), [])
        self.assertIn("需要核对", self.w.table.item(self.w.rows[self.p], 4).text())
        self.assertEqual(set(self.w.missing), {self.root / "工具", self.base / "新代基础知识"})
        self.assertIn("alice", self.w.table.cellWidget(self.w.catalog_rows[self.root / "工具"], 3).currentText())
        checks = []
        def inspect_dialog(dlg):
            table = dlg.findChild(QTableWidget)
            checks.extend(table.item(row, 0).checkState() for row in range(table.rowCount()))
        with patch("catalog.restore") as restore:
            self.dialog_click("开始克隆", inspect_dialog)
            self.w.restore_button.click()
            self.wait()
            self.assertEqual(checks, [Qt.Checked, Qt.Unchecked])
            keys = restore.call_args.args[2]
            self.assertEqual([(e.name, key.login) for e, key in keys.items()], [("工具", "alice")])
            self.dialog_click("取消")
            self.w.table.cellWidget(self.w.catalog_rows[self.root / "工具"], 1).click()
            self.assertEqual(restore.call_count, 1)
        file.write_text("invalid")
        self.w.rescan()
        self.wait()
        self.assertFalse(self.w.missing)
        self.assertIn("格式异常", self.w.catalog_label.text())
        self.assertFalse(self.w.restore_button.isVisible())

    def test_branch_export_protects_catalog(self):
        import catalog
        file = self.root / catalog.FILENAME
        file.write_text('{"alice":{"repositories":{}}}')
        with patch("app.QFileDialog.getSaveFileName", return_value=(str(file), "")), patch.object(
                self.w, "warn") as warning:
            self.w.write_manifest("[]")
            warning.assert_called_once()
        self.assertEqual(file.read_text(), '{"alice":{"repositories":{}}}')

    def test_catalog_project_registration(self):
        import catalog
        from types import SimpleNamespace
        file = self.root / catalog.FILENAME
        file.write_text('{"alice":{"repositories":{}}}')
        self.w.rescan()
        self.wait()
        repo = SimpleNamespace(path=self.p, url="git@github.com:alice/name.git", head="abcdef123",
                               branch="develop", target="develop")
        key = self.w.accounts.identity(self.p, repo.url)
        plan = SimpleNamespace(repo=repo, ahead=1, changes=[], skipped=[])
        project = SimpleNamespace(plan=plan, parent=None, create=False)
        with patch("app.confirm", return_value="ok"), patch("projects.send", return_value=repo):
            self.w.send_project(project, key, "")
            self.wait()
        self.assertEqual(catalog.load(file).entries[0].name, "项目一")
        self.assertIn("已登记", self.w.details.toPlainText())

    def trigger_row_action(self, row, action_prefix):
        box = self.w.table.cellWidget(row, 5)
        if isinstance(box, QPushButton):
            box.click()
            return
        more = next(b for b in box.findChildren(QPushButton) if b.text() == "⋯")
        menu = more.menu()
        menu.aboutToShow.emit()
        action = next(a for a in menu.actions() if a.text().startswith(action_prefix))
        action.trigger()

    def test_ignore_and_restore(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QTableWidget
        import catalog
        before_status = run(self.p, "status", "--porcelain")
        before_tree = run(self.p, "write-tree")
        before_ls = run(self.p, "ls-files")
        before_disk = sorted(str(p.relative_to(self.p)) for p in self.p.rglob("*"))
        self.assertFalse((self.p / ".gitignore").exists())
        self.trigger_row_action(self.w.rows[self.p], "忽略")
        self.wait()
        self.assertNotIn(self.p, self.w.rows)
        self.assertIn(self.p, self.w.boundaries)
        self.assertNotIn(self.p, self.w.selected())
        self.assertEqual(run(self.p, "status", "--porcelain"), before_status)
        self.assertEqual(run(self.p, "write-tree"), before_tree)
        self.assertEqual(run(self.p, "ls-files"), before_ls)
        self.assertEqual(sorted(str(p.relative_to(self.p)) for p in self.p.rglob("*")), before_disk)
        self.assertFalse((self.p / ".gitignore").exists())
        run(self.p, "remote", "set-url", "origin", "git@github.com:alice/test.git")
        file = self.root / catalog.FILENAME
        file.write_text('{"alice":{"repositories":{"missing":"https://github.com/alice/second"}}}')
        keep = file.read_bytes()
        self.w.rescan()
        self.wait()
        missing = self.root / "missing"
        self.w.table.cellWidget(self.w.catalog_rows[missing], 5).click()
        self.wait()
        self.assertEqual(keep, file.read_bytes())
        other = self.base / "other"
        other.mkdir()
        self.w.open_folder(other)
        self.wait()
        self.assertFalse(self.w.ignored)
        self.w.close()
        self.w = app.Window(str(self.root), QSettings(str(self.base / "ui.ini"), QSettings.IniFormat),
                            plan_path=self.base / "scheduled-sync.json", scheduled_tick_ms=0)
        self.addCleanup(self.w.close)
        self.w.show()
        self.wait()
        self.assertEqual(self.w.ignored, {self.p, missing})
        self.assertFalse(self.w.missing)
        self.assertFalse(self.w.restore_button.isVisible())
        self.assertEqual(keep, file.read_bytes())
        self.assertEqual((self.p / "source").read_text(), "source")
        def restore_both(dlg):
            table = dlg.findChild(QTableWidget)
            for row in range(table.rowCount()):
                table.item(row, 0).setCheckState(Qt.Checked)
        self.dialog_click("恢复显示", restore_both)
        self.w.ignored_button.click()
        self.wait()
        self.assertEqual(self.w.selected(), [self.p])
        self.assertIn(missing, self.w.missing)
        self.assertFalse(missing.exists())
        self.assertIn("已按本地远端配置登记", self.w.details.toPlainText())
        self.assertEqual(len(catalog.load(file).entries), 2)
        self.assertEqual(run(self.p, "status", "--porcelain"), before_status)
        self.assertEqual(run(self.p, "ls-files"), before_ls)
        self.assertFalse((self.p / ".gitignore").exists())
        self.assertEqual((self.p / "source").read_text(), "source")

    def test_ignore_keeps_other_projects_unchecked(self):
        self.w.select(False)
        self.w.ignore_project(self.root / "无远端项目")
        self.wait()
        self.assertFalse(self.w.selected())
        with patch("project_ui.ignored_projects", return_value=set(self.w.ignored)):
            self.w.manage_ignored()
            self.wait()
        self.assertFalse(self.w.selected())
        self.assertIn(self.p, self.w.repos)

    def test_ignored_missing_filtered_in_both_import_formats(self):
        import catalog
        import json
        file = self.root / catalog.FILENAME
        file.write_text('{"alice":{"repositories":{"missing":"https://github.com/alice/project"}}}')
        self.w.rescan()
        self.wait()
        self.w.ignore_project(self.root / "missing")
        self.wait()
        legacy = self.base / "legacy.json"
        legacy.write_text(json.dumps([dict(path="missing", branch="main", url="git@github.com:alice/project.git")]))
        for target in (legacy, file):
            with patch("app.QFileDialog.getOpenFileName", return_value=(str(target), "")), patch.object(
                    self.w, "warn") as warn, patch("project_ui.restore_choices") as old, patch(
                    "project_ui.catalog_choices") as current:
                self.w.load_manifest()
                warn.assert_called_once()
                old.assert_not_called()
                current.assert_not_called()
        self.assertFalse((self.root / "missing").exists())

    def test_profile_matching(self):
        import json
        choices = {"Orca": ("git@github.com:lidefender/Orca.git", "master")}
        target = self.base / "repos.json"
        with patch("github_projects.list_projects", return_value=choices), patch(
                "app.QFileDialog.getSaveFileName", return_value=(str(target), "")):
            self.dialog_click("确认并导出清单")
            self.w.match_code()
            self.wait()
        entries = json.loads(target.read_text())
        self.assertEqual([e["path"] for e in entries], [".", "github/orca"])
        self.assertEqual(entries[-1]["branch"], "master")

    def test_cancel_project(self):
        from PySide6.QtWidgets import QComboBox
        path = self.root / "test-project"
        path.mkdir()
        (path / "code.py").write_text("snapshot")
        with patch("app.QFileDialog.getExistingDirectory", return_value=str(path)), patch(
                "app.confirm", return_value=None) as modal, patch("github_projects.gh") as gh:
            self.dialog_click("初始化并预览", lambda d: d.findChild(QComboBox).setCurrentIndex(1))
            self.w.make_project()
            self.wait()
            self.assertIn("code.py", modal.call_args.args[3])
            self.assertIn("lidefender/test-project", modal.call_args.args[3])
            gh.assert_not_called()
        self.assertTrue((path / ".git").is_dir())
        self.assertFalse(run(path, "remote"))
        self.assertFalse(run(path, "ls-files"))

    def test_account_management_and_binding(self):
        from PySide6.QtWidgets import QTableWidget
        from accounts import Accounts
        path = self.root / "second"
        run(self.root, "init", "-b", "main", "second")
        run(path, "remote", "add", "origin", "git@github.com:bob/project.git")
        run(self.p, "remote", "set-url", "origin", "https://github.com/alice/project.git")
        self.w.rescan()
        self.wait()
        def configure(dlg):
            from PySide6.QtCore import Qt
            table = dlg.findChild(QTableWidget)
            add = next(b for b in dlg.findChildren(QPushButton) if b.text() == "添加账号")
            add.click()
            for i, login in enumerate(["alice", "bob"]):
                key = self.base / login
                key.touch()
                table.item(i, 0).setText(login)
                table.item(i, 1).setText(str(key))
                gh_item = table.item(i, 3)
                self.assertIsNone(table.cellWidget(i, 3))
                self.assertEqual(gh_item.text(), "未授权")
                self.assertFalse(bool(gh_item.flags() & Qt.ItemIsEditable))
                self.assertFalse(table.cellWidget(i, 4).isEnabled())
        self.dialog_click("保存凭证", configure)
        self.w.manage_keys()
        self.assertEqual(set(self.w.accounts.keys), {"alice", "bob"})
        def menu(p):
            return self.w.table.cellWidget(self.w.rows[p], 3)
        self.assertIn("alice", menu(self.p).currentText())
        self.assertIn("bob", menu(path).currentText())
        if os.environ.get("ACCOUNT_SCREENSHOT"):
            self.gui.processEvents()
            self.w.grab().save(os.environ["ACCOUNT_SCREENSHOT"])
        menu(self.p).setCurrentIndex(menu(self.p).findData("bob"))
        self.assertEqual(Accounts(self.w.settings).identity(self.p, self.w.repos[self.p].url).login, "bob")
        self.dialog_click("取消", lambda d: d.findChild(QTableWidget).removeRow(0))
        self.w.manage_keys()
        self.assertEqual(len(self.w.accounts.keys), 2)
        self.w.rescan()
        self.wait()
        self.assertEqual(menu(self.p).currentData(), "bob")
        with patch("app.pull", return_value="done") as operation:
            self.w.download()
            self.wait()
            self.assertEqual(operation.call_count, 2)
            self.assertEqual([c.args[2].login for c in operation.call_args_list], ["bob", "bob"])

    def test_duplicate_repository_name(self):
        import project_ui
        from PySide6.QtWidgets import QComboBox
        choices = {f"{n}/Orca": (f"git@github.com:{n}/Orca.git", "main") for n in ["alice", "bob"]}
        def choose(dlg):
            for menu in dlg.findChildren(QComboBox):
                if menu.currentData() is not None and menu.currentData() != "":
                    dlg.reject()
                    return
        self.dialog_click("确认并导出清单", choose)
        selection = project_ui.mapping(self.w, choices)
        self.assertFalse(any(selection.values()))

    def test_update_check_and_install_prompt(self):
        import updater
        import version
        self.assertTrue(self.w.update_button.isHidden())
        release = updater.ReleaseInfo(
            "9.9.9", "v9.9.9",
            "https://github.com/lidefender/RepoRelay/releases/download/v9.9.9/RepoRelay-win64.zip",
            "a" * 64,
            "新增自动更新",
        )
        check = updater.UpdateCheck(True, version.APP_VERSION, release)
        with patch("updater.check_update", return_value=check):
            self.w.check_updates(silent=True)
            deadline = time.monotonic() + 10
            while self.w.update_worker is not None:
                self.gui.processEvents()
                time.sleep(0.01)
                self.assertLess(time.monotonic(), deadline)
            self.gui.processEvents()
        self.assertFalse(self.w.update_button.isHidden())
        self.assertEqual(self.w.update_button.text(), "更新到 v9.9.9")
        self.assertEqual(self.w.check_update_action.text(), "更新到 v9.9.9…")
        self.assertIn("发现新版本 v9.9.9", self.w.details.toPlainText())
        with patch("updater.self_update_target", return_value=(self.base, "")), \
                patch.object(self.w, "install_update") as install:
            self.dialog_click("立即下载并更新")
            self.w.update_button.click()
            install.assert_called_once_with(release, self.base)

    def test_no_remote_bind_and_publish_private_or_public(self):
        import json
        from PySide6.QtWidgets import QComboBox, QLineEdit
        no_remote = self.root / "无远端项目"
        row = self.w.rows[no_remote]
        bind_btn = self.w.table.cellWidget(row, 1)
        self.assertIsInstance(bind_btn, QPushButton)
        self.assertEqual(bind_btn.text(), "绑定并发布")
        (no_remote / "readme.txt").write_text("hello")
        run(no_remote, "config", "user.name", "测试")
        run(no_remote, "config", "user.email", "gui@example.invalid")
        key = self.base / "alice-key"
        key.touch()
        self.w.accounts.replace([("alice", str(key))])
        pub_remote = self.base / "pub-remote.git"
        run(self.base, "init", "--bare", "-b", "main", str(pub_remote))
        expected_url = "git@github.com:alice/pub-repo.git"

        def configure(dlg):
            combos = dlg.findChildren(QComboBox)
            self.assertEqual(combos[0].currentIndex(), 1)
            combos[0].setCurrentIndex(2)
            combos[1].setCurrentIndex(combos[1].findData("alice"))
            edit = dlg.findChild(QLineEdit)
            self.assertEqual(edit.text(), "alice/无远端项目")
            edit.setText("alice/pub-repo")

        def local_git(p, *args, **kwargs):
            if args[0] in ("ls-remote", "fetch", "push") and "--get-url" not in args:
                args = ("-c", f"url.{pub_remote.as_posix()}.insteadOf={expected_url}", *args)
            return run(p, *args, **kwargs)

        def confirm_public():
            dlg = self.gui.activeModalWidget()
            if not isinstance(dlg, QDialog) or dlg.windowTitle() != "预览项目快照":
                QTimer.singleShot(20, confirm_public)
                return
            for b in dlg.findChildren(QPushButton):
                if b.text() == "创建公开仓库并推送":
                    b.click()
                    return
            dlg.reject()

        data = json.dumps({"nameWithOwner": "alice/pub-repo", "isPrivate": False, "sshUrl": expected_url})
        self.dialog_click("预览并发布", configure)
        QTimer.singleShot(40, confirm_public)
        with patch("projects.run", side_effect=local_git), \
                patch("relay.run", side_effect=local_git), \
                patch("github_projects.gh", side_effect=["alice", "", data]) as gh:
            bind_btn.click()
            self.wait()
            while self.w.worker is not None:
                self.gui.processEvents()
                time.sleep(0.01)
            self.wait()
            self.assertEqual(gh.call_args_list[1].args, ("repo", "create", "alice/pub-repo", "--public"))
        branch = run(no_remote, "branch", "--show-current")
        self.assertEqual(run(pub_remote, "show", f"{branch}:readme.txt"), "hello")
        self.assertIn(no_remote, self.w.selected())
        self.assertEqual(self.w.accounts.selected(no_remote, expected_url), "alice")

    def test_menubar_actions_and_visibility(self):
        import catalog
        titles = [a.text() for a in self.w.menuBar().actions()]
        self.assertEqual(titles, ["仓库", "账号", "同步", "工具", "帮助"])
        repo_actions = {a.text(): a for a in self.w.menuBar().actions()[0].menu().actions() if a.text()}
        for name in ("选择工作目录…", "重新扫描", "新增其他目录项目…", "项目建仓…", "匹配 code 子仓库…", "导出清单…", "从清单恢复…"):
            self.assertIn(name, repo_actions)
        account_actions = {a.text(): a for a in self.w.menuBar().actions()[1].menu().actions() if a.text()}
        for name in ("管理账号…", "选择默认私钥…", "账号授权向导…"):
            self.assertIn(name, account_actions)
        self.assertTrue(self.w.match_action.isVisible())
        self.assertFalse(self.w.restore_action.isEnabled())
        file = self.root / catalog.FILENAME
        file.write_text('{"alice":{"repositories":{"missing":"https://github.com/alice/tools"}}}')
        self.w.rescan()
        self.wait()
        self.assertFalse(self.w.match_action.isVisible())
        self.assertTrue(self.w.restore_action.isEnabled())

    def test_add_and_remove_external_directory_projects(self):
        import json
        ext_remote = self.base / "ext-remote.git"
        run(self.base, "init", "--bare", "-b", "main", str(ext_remote))
        ext_git = self.base / "外部仓库"
        run(self.base, "clone", str(ext_remote), str(ext_git))
        run(ext_git, "config", "user.name", "测试")
        run(ext_git, "config", "user.email", "gui@example.invalid")
        (ext_git / "ext.txt").write_text("external code")

        ext_plain = self.base / "外部普通目录"
        ext_plain.mkdir()
        (ext_plain / "note.txt").write_text("plain")

        add_action = next(a for a in self.w.menuBar().actions()[0].menu().actions() if a.text() == "新增其他目录项目…")
        with patch("app.QFileDialog.getExistingDirectory", return_value=str(ext_git)):
            add_action.trigger()
            self.wait()
        with patch("app.QFileDialog.getExistingDirectory", return_value=str(ext_plain)):
            add_action.trigger()
            self.wait()

        self.assertIn(ext_git, self.w.selected())
        self.assertIn(ext_plain, self.w.folders)
        self.assertEqual(self.w.table.item(self.w.rows[ext_git], 0).text(), "外部 / 外部仓库")
        self.assertIn("外部目录", self.w.table.item(self.w.folders[ext_plain], 4).text())

        with patch("app.confirm", return_value="sync ext"):
            self.w.synchronize_with_snapshot()
            self.wait()
        self.assertEqual(run(ext_remote, "show", "main:ext.txt"), "external code")

        run(self.p, "remote", "set-url", "origin", "git@github.com:alice/p1.git")
        self.w.rescan()
        self.wait()
        exported = self.base / "exported.json"
        with patch("app.QFileDialog.getSaveFileName", return_value=(str(exported), "")):
            self.w.save_manifest()
        entries = json.loads(exported.read_text(encoding="utf-8"))
        self.assertEqual([e["path"] for e in entries], ["项目一"])

        self.trigger_row_action(self.w.rows[ext_git], "从列表移除")
        self.wait()
        self.assertNotIn(ext_git, self.w.rows)
        self.assertTrue((ext_git / "ext.txt").exists())

        self.w.table.cellWidget(self.w.folders[ext_plain], 5).click()
        self.wait()
        self.assertNotIn(ext_plain, self.w.folders)
        self.assertTrue((ext_plain / "note.txt").exists())

    def test_preview_prioritizes_active_changes_pushes_and_pulls(self):
        from relay import Plan, Repo, Stop
        base_repos = {}
        for name in ("a_clean", "b_dirty", "c_error", "d_pull", "e_push", "f_change"):
            p = self.root / name
            base_repos[name] = Repo(p, "main", "origin", "main", "git@github.com:u/r.git", "11111111")
        self.w.repos.update(base_repos)
        self.w.events = {
            base_repos["a_clean"].path: Plan(base_repos["a_clean"], "11111111", 0, "t", "t", (), ()),
            base_repos["b_dirty"].path: Plan(base_repos["b_dirty"], "11111111", 0, "t", "t", (), (), dirty=True),
            base_repos["c_error"].path: Stop("无网络"),
            base_repos["d_pull"].path: Plan(base_repos["d_pull"], "22222222", 0, "t", "t", (), (), behind=2),
            base_repos["e_push"].path: Plan(base_repos["e_push"], "00000000", 1, "t", "t", (), ()),
            base_repos["f_change"].path: Plan(base_repos["f_change"], "11111111", 0, "t", "t", (("m.py", "修改"),), ()),
        }
        ids = {r.path: self.w.accounts.identity(r.path, r.url) for r in base_repos.values()}
        with patch("app.confirm", return_value=None) as dlg:
            self.w.approve(ids, mode="sync_snapshot")
        text = dlg.call_args.args[3]
        positions = [text.index(f"【{name}】") for name in ("d_pull", "e_push", "f_change", "c_error", "b_dirty", "a_clean")]
        self.assertEqual(positions, sorted(positions))

        self.w.events = {
            base_repos["a_clean"].path: Plan(base_repos["a_clean"], "", 0, "t", "t", (), ()),
            base_repos["c_error"].path: Stop("异常"),
            base_repos["f_change"].path: Plan(base_repos["f_change"], "", 0, "t", "t", (("m.py", "新增"),), ()),
        }
        with patch("app.confirm", return_value=None) as dlg:
            self.w.approve(ids, mode="snapshot")
        snap_text = dlg.call_args.args[3]
        self.assertLess(snap_text.index("【f_change】"), snap_text.index("【c_error】"))
        self.assertLess(snap_text.index("【c_error】"), snap_text.index("【a_clean】"))

    def test_external_catalog_discover_and_restore_choices(self):
        import json
        import catalog
        import project_ui
        from PySide6.QtWidgets import QComboBox
        file = self.root / catalog.FILENAME
        file.write_text(json.dumps({
            "alice": {
                "repositories": {
                    "ext-rel": "https://github.com/alice/ext-rel",
                    "ext-cross": "https://github.com/alice/ext-cross",
                },
                "locations": {
                    "ext-rel": "external",
                    "ext-cross": "external",
                },
                "relative": {
                    "ext-rel": "../ext-rel",
                },
            }
        }))
        ext_live = self.base / "myagent"
        run(self.base, "init", "-b", "main", str(ext_live))
        run(ext_live, "remote", "add", "origin", "https://github.com/alice/myagent")
        self.w.rescan()
        self.wait()
        self.w.add_external_path(ext_live)
        self.wait()
        data = json.loads(file.read_text(encoding="utf-8"))
        self.assertEqual(data["alice"]["locations"]["myagent"], "external")
        self.assertEqual(data["alice"]["relative"]["myagent"], "../myagent")

        book = catalog.load(file)
        entries = [e for e in book.entries if e.name in ("ext-rel", "ext-cross")]
        manual_path = self.base / "manual-cross"
        def pick_manual(dlg):
            combos = dlg.findChildren(QComboBox)
            # ext-rel default relative, ext-cross pick manual
            rel_box = next(c for c in combos if c.count() >= 2 and "遵循相对位置" in c.itemText(0))
            self.assertIn("../ext-rel", rel_box.itemText(0))
            cross_box = next(c for c in combos if c.count() >= 1 and c.itemText(0) == "手动指定位置…")
            cross_box.activated.emit(0)
        with patch("project_ui.QFileDialog.getExistingDirectory", return_value=str(manual_path)):
            self.dialog_click("开始克隆", pick_manual)
            keys, targets = project_ui.catalog_choices(self.w, entries, return_targets=True)
        rel_entry = next(e for e in entries if e.name == "ext-rel")
        cross_entry = next(e for e in entries if e.name == "ext-cross")
        self.assertEqual(targets[rel_entry], self.base / "ext-rel")
        self.assertEqual(targets[cross_entry], manual_path)
        self.assertIn(rel_entry, keys)
        self.assertIn(cross_entry, keys)

    def test_custom_catalog_file_selection_and_reset(self):
        import json
        import catalog
        custom_dir = self.base / "shared"
        custom_dir.mkdir()
        custom_file = custom_dir / "custom-repos.json"
        custom_file.write_text(json.dumps({
            "alice": {"repositories": {"demo": "https://github.com/alice/demo"}}
        }), encoding="utf-8")
        run(self.p, "remote", "set-url", "origin", "https://github.com/alice/project-one")
        self.w.rescan()
        self.wait()

        repo_actions = {a.text(): a for a in self.w.menuBar().actions()[0].menu().actions() if a.text()}
        self.assertIn("选择地址清单 JSON…", repo_actions)
        self.assertFalse(self.w.reset_catalog_action.isEnabled())

        with patch("app.QFileDialog.getOpenFileName", return_value=(str(custom_file), "")):
            repo_actions["选择地址清单 JSON…"].trigger()
            self.wait()

        self.assertTrue(self.w.reset_catalog_action.isEnabled())
        self.assertIn("custom-repos.json（自定义）", self.w.catalog_label.text())
        saved = json.loads(custom_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["alice"]["repositories"]["项目一"], "https://github.com/alice/project-one")
        self.assertFalse((self.root / catalog.FILENAME).exists())

        with patch("app.QFileDialog.getSaveFileName", return_value=(str(custom_file), "")), \
                patch.object(self.w, "warn") as warn:
            self.w.write_manifest("[]")
            warn.assert_called_once()

        self.w.reset_catalog_action.trigger()
        self.wait()
        self.assertFalse(self.w.reset_catalog_action.isEnabled())
        self.assertEqual(self.w.catalog_file(), self.root / catalog.FILENAME)

    def test_rules_sync_ui_and_exclusions(self):
        from PySide6.QtCore import Qt
        import rules
        import test_rules

        # 工具栏与「同步」菜单均有入口
        self.assertEqual(self.w.rules_button.text(), "同步规则")
        sync_menu_actions = [a.text() for a in self.w.menuBar().actions()[2].menu().actions() if a.text()]
        self.assertIn("同步规则…", sync_menu_actions)

        # 准备第二个子仓和外部仓库
        p2 = self.root / "项目二"
        run(self.base, "init", "--bare", "-b", "main", "remote2")
        run(self.base, "clone", "remote2", str(p2))
        run(p2, "config", "user.name", "测试")
        run(p2, "config", "user.email", "gui@example.invalid")
        (p2 / "init.txt").write_text("ok\n", encoding="utf-8")
        run(p2, "add", "init.txt")
        run(p2, "commit", "-m", "init")

        ext = self.base / "外部项目"
        run(self.base, "init", "--bare", "-b", "main", "remote_ext")
        run(self.base, "clone", "remote_ext", str(ext))

        self.w.rescan()
        self.wait()
        self.w.add_external_path(ext)
        self.wait()

        # 排除外部目录与根仓
        self.assertIn(ext, self.w.selected())
        self.assertNotIn(ext, self.w.rule_targets())
        self.assertIn(self.p, self.w.rule_targets())
        self.assertIn(p2, self.w.rule_targets())

        # 主规则缺失时弹出带三段式结构示例的提示
        shown_error = []
        with patch("rules_ui.show_source_error", side_effect=lambda _p, msg: shown_error.append(msg)):
            self.w.sync_rules()
            self.wait()
        self.assertEqual(len(shown_error), 1)
        self.assertIn("CLAUDE.md", shown_error[0])

        # 写入合法主规则文件
        (self.root / "CLAUDE.md").write_bytes(test_rules.make_source(
            common="通用规则内容\n", dev="开发规则内容\n", project="主仓专有不外发\n"
        ))

        col4_before = self.w.table.item(self.w.rows[self.p], 4).text()

        # 取消预览不写入
        with patch("rules_ui.preview_dialog", return_value=None):
            self.w.sync_rules()
            self.wait()
        self.assertFalse((self.p / "CLAUDE.md").exists())
        self.assertFalse((p2 / "CLAUDE.md").exists())

        # 实际打开离屏预览对话框，取消勾选项目二，只确认项目一
        def interact_preview(dlg):
            self.assertIn("日常更新", dlg.windowTitle())
            table = dlg._table
            for row in range(table.rowCount()):
                if table.item(row, 0).text() == "项目二":
                    table.item(row, 0).setCheckState(Qt.Unchecked)
            self.assertEqual(dlg._confirm_btn.text(), "确认同步规则 (1)")

        results_seen = []
        with patch("rules_ui.result_dialog", side_effect=lambda _p, r: (results_seen.append(r), False)[1]):
            self.dialog_click("确认同步规则 (1)", interact_preview)
            self.w.sync_rules()
            self.wait()

        # wait() 会等待 preview_dialog 关闭后触发 apply 的 worker
        self.wait()
        self.assertEqual(len(results_seen), 1)
        self.assertEqual(results_seen[0].count("written"), 2)
        self.assertTrue((self.p / "CLAUDE.md").exists())
        self.assertTrue((self.p / "AGENTS.md").exists())
        self.assertFalse((p2 / "CLAUDE.md").exists())
        self.assertFalse((ext / "CLAUDE.md").exists())
        self.assertNotIn("主仓专有不外发", (self.p / "CLAUDE.md").read_text(encoding="utf-8"))
        # 不修改主表第 4 列仓库 Git 状态
        self.assertEqual(self.w.table.item(self.w.rows[self.p], 4).text(), col4_before)
        # 不修改 Git 索引
        self.assertIn("?? CLAUDE.md", run(self.p, "status", "--porcelain=v1"))
        self.assertIn("?? AGENTS.md", run(self.p, "status", "--porcelain=v1"))

    def test_rules_sync_with_repo_paths_and_custom_catalog(self):
        import json
        import test_rules

        # 准备自定义地址清单，登记 code、新代基础知识与外部 myagent
        custom_cat = self.base / "custom-rules-catalog.json"
        custom_cat.write_text(json.dumps({
            "lidefender": {
                "locations": {
                    "code": "root",
                    "新代基础知识": "sibling",
                    "myagent": "external",
                },
                "repositories": {
                    "code": "https://github.com/lidefender/code",
                    "新代基础知识": "https://github.com/lidefender/syntecclub",
                    "myagent": "https://github.com/lidefender/myagent",
                },
                "relative": {
                    "myagent": "../myagent",
                },
            }
        }, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.w.settings.setValue(self.w.catalog_key(), str(custom_cat))

        common = (
            "通用正文\n\n"
            "<!-- REPORelay:REPO_PATHS:BEGIN -->\n"
            "- `code`：`.`（主工作区）\n"
            "- `新代基础知识`：`../新代基础知识`（知识库）\n"
            "- `myagent`：`../myagent`（Agent 库）\n"
            "<!-- REPORelay:REPO_PATHS:END -->\n"
        )
        (self.root / "CLAUDE.md").write_bytes(test_rules.make_source(common=common))

        results_seen = []
        with patch("rules_ui.preview_dialog", side_effect=lambda _p, plan: ("apply", [self.p])), \
             patch("rules_ui.result_dialog", side_effect=lambda _p, r: (results_seen.append(r), False)[1]):
            self.w.sync_rules()
            self.wait()
            self.wait()

        self.assertEqual(len(results_seen), 1)
        self.assertFalse(results_seen[0].aborted)
        text = (self.p / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("- `code`：`..`（主工作区）\n", text)
        self.assertIn("- `新代基础知识`：`../../新代基础知识`（知识库）\n", text)
        self.assertIn("- `myagent`：`../../myagent`（Agent 库）\n", text)

    def test_rule_editor_and_preview_jump(self):
        from PySide6.QtWidgets import QMessageBox
        import rules
        import rules_ui
        import test_rules

        # 工具栏与「同步」菜单均有「编辑规则」入口
        self.assertEqual(self.w.edit_rules_button.text(), "编辑规则")
        sync_menu_actions = [a.text() for a in self.w.menuBar().actions()[2].menu().actions() if a.text()]
        self.assertIn("编辑规则…", sync_menu_actions)

        # 写入主规则并初始化子仓规则
        (self.root / "CLAUDE.md").write_bytes(test_rules.make_source(
            common="通用规则 A\n", dev="开发规则 A\n", project="主仓专有\n"
        ))
        plan = rules.preview(self.root, [self.p], mode="daily")
        rules.apply(plan)
        self.w.rescan()
        self.wait()

        # 编辑窗口：主规则编辑 COMMON，未保存切换弹出确认并可取消，保存并预览同步返回 sync
        dlg = rules_ui.RuleEditorDialog(self.w, self.root, [self.p])
        self.assertFalse(dlg._editors["COMMON"].isReadOnly())
        dlg._editors["COMMON"].setPlainText("# 通用规则\n\n通用规则 B")
        self.assertTrue(dlg.dirty)
        self.assertTrue(dlg.valid)
        self.assertIn("通用规则 B", dlg._diff_view.toPlainText())

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            dlg._target_box.setCurrentIndex(1)
            self.assertEqual(dlg._target_box.currentIndex(), 0)
            self.assertIn("通用规则 B", dlg._editors["COMMON"].toPlainText())

        dlg._save_sync_btn.click()
        self.assertEqual(dlg._action, "sync")
        self.assertTrue(dlg.saved_any)
        self.assertIn("通用规则 B", (self.root / "CLAUDE.md").read_text(encoding="utf-8"))
        dlg.deleteLater()

        # 切换子仓 CLAUDE.md：共享段只读，仅编辑 PROJECT 段后日常同步仍为 unchanged
        dlg2 = rules_ui.RuleEditorDialog(self.w, self.root, [self.p])
        dlg2._target_box.setCurrentIndex(1)
        self.assertTrue(dlg2._editors["COMMON"].isReadOnly())
        self.assertTrue(dlg2._editors["DEVELOPMENT"].isReadOnly())
        self.assertFalse(dlg2._editors["PROJECT"].isReadOnly())
        self.assertFalse(dlg2._save_sync_btn.isEnabled())
        dlg2._editors["PROJECT"].setPlainText("# 项目专有规则\n\n子仓新增专有说明")
        dlg2._save_btn.click()
        self.assertIn("子仓新增专有说明", (self.p / "CLAUDE.md").read_text(encoding="utf-8"))
        dlg2.deleteLater()

        # preview_dialog 含「编辑主规则…」按钮，点击返回 ("edit_source", mode)
        sync_plan = rules.preview(self.root, [self.p], mode="onboard")
        def click_edit_src(d):
            self.assertEqual(d._edit_src_btn.text(), "编辑主规则…")
            d._edit_src_btn.click()
        self.dialog_click("", click_edit_src)
        action = rules_ui.preview_dialog(self.w, sync_plan)
        self.assertEqual(action, ("edit_source", "onboard"))

        # 从 app.py sync_rules 跳转到 edit_rules 再回到 onboard 预览仅触发一次
        called_modes = []
        seq = iter([("edit_source", "onboard"), None])
        with patch("rules_ui.preview_dialog", side_effect=lambda _p, pl: (called_modes.append(pl.mode), next(seq))[1]), \
                patch("rules_ui.editor_dialog", return_value=("saved", True)) as mock_ed:
            self.w.sync_rules(mode="onboard")
            self.wait()
            self.wait()
        self.assertEqual(mock_ed.call_count, 1)
        self.assertEqual(called_modes, ["onboard", "onboard"])

    def test_dsh_pack_menu_and_dialog(self):
        import dsh_pack_ui
        import test_dsh_pack

        # 菜单栏包含「工具 → DSH 配置打包与同步…」
        menus = {a.text(): a.menu() for a in self.w.menuBar().actions()}
        self.assertIn("工具", menus)
        tool_actions = [a.text() for a in menus["工具"].actions() if a.text()]
        self.assertIn("DSH 配置打包与同步…", tool_actions)

        src_dsh = self.base / "dsh_src"
        dst_dsh = self.base / "dsh_dst"
        plugin_src = self.base / "dsh_plugin"
        sync_dir = self.base / "dsh_sync"
        test_dsh_pack.make_fixture_dsh(src_dsh, plugin_src)

        dlg = dsh_pack_ui.DshPackDialog(
            self.w, app.Worker, default_dsh_home=src_dsh, default_sync_dir=sync_dir
        )
        self.assertFalse(dlg._imp_overwrite_secrets.isChecked())

        def wait_dlg():
            deadline = time.monotonic() + 20
            while dlg.worker is not None:
                self.gui.processEvents()
                time.sleep(0.01)
                self.assertLess(time.monotonic(), deadline)
            self.gui.processEvents()

        dlg._export_btn.click()
        wait_dlg()
        self.assertEqual(dlg.last_result[0], "export")
        self.assertTrue((sync_dir / ".gitignore").is_file())
        self.assertFalse((sync_dir / "dsh" / ".credentials.yaml").exists())

        # 目标机已有密钥：导入默认不覆盖
        dst_dsh.mkdir()
        (dst_dsh / ".credentials.yaml").write_text("KEEP-EXISTING\n", encoding="utf-8")
        dlg._dsh_edit.setText(str(dst_dsh))
        dlg._import_btn.click()
        wait_dlg()
        self.assertEqual(dlg.last_result[0], "import")
        self.assertEqual((dst_dsh / ".credentials.yaml").read_text(encoding="utf-8"), "KEEP-EXISTING\n")
        dlg.deleteLater()

    def test_conflict_dialog_vscode_and_safe_abort(self):
        from PySide6.QtWidgets import QMessageBox
        (self.p / "source").write_text("base", encoding="utf-8")
        run(self.p, "add", "source")
        run(self.p, "commit", "-m", "base")
        run(self.p, "push", "-u", "origin", "main")

        other = self.base / "other"
        run(self.base, "clone", "remote", str(other))
        run(other, "config", "user.name", "另一端")
        run(other, "config", "user.email", "other@example.invalid")
        (other / "source").write_text("remote-side", encoding="utf-8")
        run(other, "add", "source")
        run(other, "commit", "-m", "remote edit")
        run(other, "push")

        (self.p / "source").write_text("local-side", encoding="utf-8")
        (self.p / "untracked.txt").write_text("keep-me", encoding="utf-8")
        self.w.rescan()
        self.wait()
        self.w.select(True)
        self.w.download()
        self.wait()

        dlg = self.gui.activeModalWidget()
        self.assertIsInstance(dlg, QDialog)
        buttons = {b.text(): b for b in dlg.findChildren(QPushButton)}
        self.assertIn("在 VS Code 中打开", buttons)
        self.assertIn("放弃合并（保留改动）", buttons)

        with patch("app.open_in_vscode") as mock_code:
            buttons["在 VS Code 中打开"].click()
            mock_code.assert_called_once_with(self.p)

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            buttons["放弃合并（保留改动）"].click()

        self.assertFalse((self.p / ".git/MERGE_HEAD").exists())
        self.assertEqual((self.p / "source").read_text(encoding="utf-8"), "local-side")
        self.assertEqual((self.p / "untracked.txt").read_text(encoding="utf-8"), "keep-me")
        self.assertFalse(buttons["放弃合并（保留改动）"].isEnabled())
        self.assertIn("就绪", self.w.table.item(self.w.rows[self.p], 4).text())
        self.assertIn(self.p, self.w.selected())
        dlg.accept()

    def test_row_actions_rescan_single_and_finish_merge(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QMessageBox

        # 准备第二个仓库并取消勾选，验证单仓重扫不影响其他行勾选状态
        p2 = self.root / "项目二"
        run(self.base, "init", "--bare", "-b", "main", "remote2")
        run(self.base, "clone", "remote2", str(p2))
        run(p2, "config", "user.name", "测试")
        run(p2, "config", "user.email", "gui@example.invalid")
        (p2 / "init").write_text("ok", encoding="utf-8")
        run(p2, "add", "init")
        run(p2, "commit", "-m", "init")

        (self.p / "source").write_text("base", encoding="utf-8")
        run(self.p, "add", "source")
        run(self.p, "commit", "-m", "base")
        run(self.p, "push", "-u", "origin", "main")

        other = self.base / "other2"
        run(self.base, "clone", "remote", str(other))
        run(other, "config", "user.name", "另一端")
        run(other, "config", "user.email", "other@example.invalid")
        (other / "source").write_text("remote-side", encoding="utf-8")
        run(other, "add", "source")
        run(other, "commit", "-m", "remote edit")
        run(other, "push")

        (self.p / "source").write_text("local-side", encoding="utf-8")
        self.w.rescan()
        self.wait()
        self.w.table.item(self.w.rows[p2], 0).setCheckState(Qt.Unchecked)
        self.w.table.item(self.w.rows[p2], 0).setCheckState(Qt.Unchecked)

        # 触发冲突
        self.w.download()
        self.wait()
        dlg = self.gui.activeModalWidget()
        if isinstance(dlg, QDialog):
            dlg.accept()
        self.assertNotIn(self.p, self.w.selected())

        # 本地解完冲突并 git add，但未 merge --continue（MergePending 态）
        (self.p / "source").write_text("resolved", encoding="utf-8")
        run(self.p, "add", "source")

        # 点击第 5 列「重扫」按钮 -> 识别为「合并待提交」且菜单出现「完成合并（提交）」
        box = self.w.table.cellWidget(self.w.rows[self.p], 5)
        rescan_btn = next(b for b in box.findChildren(QPushButton) if b.text() == "重扫")
        rescan_btn.click()
        self.assertIn("合并待提交", self.w.table.item(self.w.rows[self.p], 4).text())
        self.assertNotIn(self.p, self.w.selected())

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.trigger_row_action(self.w.rows[self.p], "完成合并（提交）")

        self.assertFalse((self.p / ".git/MERGE_HEAD").exists())
        self.assertIn("就绪", self.w.table.item(self.w.rows[self.p], 4).text())
        self.assertIn(self.p, self.w.selected())
        # 项目二的勾选状态保持未勾选
        self.assertNotIn(p2, self.w.selected())

    def test_row_context_menu_all_row_types(self):
        from PySide6.QtCore import Qt
        import catalog

        self.assertEqual(self.w.table.contextMenuPolicy(), Qt.CustomContextMenu)

        # 准备非仓库外部目录与清单缺失项（含跨盘未指定位置 Entry）
        ext_plain = self.base / "外部普通目录"
        ext_plain.mkdir()
        file = self.root / catalog.FILENAME
        file.write_text(
            '{"alice":{"repositories":{"missing_child":"https://github.com/alice/missing_child",'
            '"missing_ext":"https://github.com/alice/missing_ext"},'
            '"locations":{"missing_ext":"external"}}}',
            encoding="utf-8",
        )
        self.w.rescan()
        self.wait()
        self.w.add_external_path(ext_plain)
        self.wait()

        # 1) 仓库行右键菜单：打开文件管理器、VS Code、复制完整路径、重扫、忽略均可用
        repo_menu = self.w._build_row_menu(self.w.rows[self.p])
        actions = {a.text(): a for a in repo_menu.actions() if a.text()}
        fm_label = self.w._file_manager_label()
        self.assertIn(fm_label, actions)
        self.assertTrue(actions[fm_label].isEnabled())
        self.assertTrue(actions["在 VS Code 中打开"].isEnabled())
        self.assertTrue(actions["复制完整路径"].isEnabled())
        self.assertIn("重新扫描此仓库", actions)
        with patch("app.open_in_file_manager") as mock_fm, patch("app.open_in_vscode") as mock_code:
            actions[fm_label].trigger()
            actions["在 VS Code 中打开"].trigger()
            mock_fm.assert_called_once_with(self.p)
            mock_code.assert_called_once_with(self.p)
        actions["复制完整路径"].trigger()
        self.assertEqual(self.gui.clipboard().text(), str(self.p))
        repo_menu.deleteLater()

        # 2) 非仓库目录行：含「项目建仓…」「从列表移除」
        folder_menu = self.w._build_row_menu(self.w.folders[ext_plain])
        f_actions = {a.text(): a for a in folder_menu.actions() if a.text()}
        self.assertIn("项目建仓…", f_actions)
        self.assertIn("从列表移除", f_actions)
        folder_menu.deleteLater()

        # 3) 清单缺失行（本地路径不存在）：打开/VS Code 禁用，克隆可用；跨盘无路径项复制与忽略均不报错
        missing_child = self.root / "missing_child"
        mc_menu = self.w._build_row_menu(self.w.catalog_rows[missing_child])
        mc_actions = {a.text(): a for a in mc_menu.actions() if a.text()}
        self.assertFalse(mc_actions[fm_label].isEnabled())
        self.assertFalse(mc_actions["在 VS Code 中打开"].isEnabled())
        self.assertTrue(mc_actions["复制完整路径"].isEnabled())
        self.assertIn("克隆此仓库…", mc_actions)
        mc_menu.deleteLater()

        missing_entry = next(k for k in self.w.catalog_rows if not isinstance(k, Path))
        me_menu = self.w._build_row_menu(self.w.catalog_rows[missing_entry])
        me_actions = {a.text(): a for a in me_menu.actions() if a.text()}
        self.assertFalse(me_actions[fm_label].isEnabled())
        self.assertFalse(me_actions["在 VS Code 中打开"].isEnabled())
        self.assertFalse(me_actions["复制完整路径"].isEnabled())
        self.assertIn("克隆此仓库…", me_actions)
        self.assertNotIn("忽略（本机隐藏）", me_actions)
        me_menu.deleteLater()

    def test_worktree_clean_menu_and_dialog(self):
        from PySide6.QtWidgets import QMessageBox
        import worktree_ui
        import worktrees

        # 菜单栏「工具」下存在「清理过期工作树…」
        menus = {a.text(): a.menu() for a in self.w.menuBar().actions()}
        tool_actions = [a.text() for a in menus["工具"].actions() if a.text()]
        self.assertIn("清理过期工作树…", tool_actions)

        # 准备一个过期干净工作树 + 一个脏工作树
        import subprocess
        old_ts = time.time() - 10 * 86400.0
        old_env = os.environ.copy()
        old_env["GIT_AUTHOR_DATE"] = f"{int(old_ts)} +0800"
        old_env["GIT_COMMITTER_DATE"] = f"{int(old_ts)} +0800"
        (self.p / "source").write_text("base", encoding="utf-8")
        run(self.p, "add", "source")
        subprocess.run(["git", "-C", str(self.p), "commit", "-m", "base"],
                       check=True, capture_output=True, env=old_env)
        wt_old = self.base / "wt_old_clean"
        wt_dirty = self.base / "wt_dirty"
        run(self.p, "worktree", "add", "-b", "old-br", str(wt_old))
        run(self.p, "worktree", "add", "-b", "dirty-br", str(wt_dirty))
        (wt_dirty / "wip.txt").write_text("keep", encoding="utf-8")
        for wt in (wt_old, wt_dirty):
            gd = Path(run(wt, "rev-parse", "--path-format=absolute", "--git-dir"))
            for root_p in (wt, gd):
                for bp, dirs, files in os.walk(root_p):
                    for n in files + dirs:
                        try:
                            os.utime(Path(bp) / n, (old_ts, old_ts))
                        except OSError:
                            pass
                os.utime(root_p, (old_ts, old_ts))

        dlg = worktree_ui.WorktreeCleanDialog(self.w, app.Worker, [self.p])

        def wait_dlg():
            deadline = time.monotonic() + 20
            while dlg.worker is not None:
                self.gui.processEvents()
                time.sleep(0.01)
                self.assertLess(time.monotonic(), deadline)
            self.gui.processEvents()

        wait_dlg()
        selected_paths = {e.wt_path.resolve() for e in dlg.selected_entries()}
        self.assertIn(wt_old.resolve(), selected_paths)
        self.assertNotIn(wt_dirty.resolve(), selected_paths)

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dlg._clean_btn.click()
            wait_dlg()

        self.assertTrue(dlg.changed)
        self.assertFalse(wt_old.exists())
        self.assertTrue((wt_dirty / "wip.txt").is_file())
        self.assertIn("old-br", run(self.p, "branch", "--list", "old-br"))
        dlg.deleteLater()
        _ = worktrees

    def test_row_single_snapshot_and_sync_with_snapshot(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QLineEdit, QMessageBox
        import catalog

        # 准备第二个独立仓库（保持勾选）+ 非仓库外部目录 + 清单缺失项
        run(self.base, "init", "--bare", "-b", "main", "remote2")
        p2 = self.root / "项目二"
        run(self.base, "clone", "remote2", str(p2))
        run(p2, "config", "user.name", "测试")
        run(p2, "config", "user.email", "gui@example.invalid")
        (p2 / "other.txt").write_text("p2-local", encoding="utf-8")

        ext_plain = self.base / "普通目录"
        ext_plain.mkdir()
        (self.root / catalog.FILENAME).write_text(
            '{"alice":{"repositories":{"missing_repo":"https://github.com/alice/missing_repo"}}}',
            encoding="utf-8",
        )
        self.w.rescan()
        self.wait()
        self.w.add_external_path(ext_plain)
        self.wait()

        def menu_actions(row):
            menu = self.w._build_row_menu(row)
            acts = {a.text(): a for a in menu.actions() if a.text()}
            return menu, acts

        # 1) 菜单可见性与启禁用校验
        m_ok, a_ok = menu_actions(self.w.rows[self.p])
        self.assertIn("保存此仓快照", a_ok)
        self.assertIn("保存此仓快照并同步", a_ok)
        self.assertTrue(a_ok["保存此仓快照"].isEnabled())
        self.assertTrue(a_ok["保存此仓快照并同步"].isEnabled())
        m_ok.deleteLater()

        no_remote = self.root / "无远端项目"
        m_nr, a_nr = menu_actions(self.w.rows[no_remote])
        self.assertIn("保存此仓快照", a_nr)
        self.assertIn("保存此仓快照并同步", a_nr)
        self.assertFalse(a_nr["保存此仓快照"].isEnabled())
        self.assertFalse(a_nr["保存此仓快照并同步"].isEnabled())
        m_nr.deleteLater()

        m_dir, a_dir = menu_actions(self.w.folders[ext_plain])
        self.assertNotIn("保存此仓快照", a_dir)
        self.assertNotIn("保存此仓快照并同步", a_dir)
        m_dir.deleteLater()

        missing_path = self.root / "missing_repo"
        m_cat, a_cat = menu_actions(self.w.catalog_rows[missing_path])
        self.assertNotIn("保存此仓快照", a_cat)
        self.assertNotIn("保存此仓快照并同步", a_cat)
        m_cat.deleteLater()

        # 取消勾选项目一，保持项目二已勾选
        self.w.table.item(self.w.rows[self.p], 0).setCheckState(Qt.Unchecked)
        self.assertNotIn(self.p, self.w.selected())
        self.assertIn(p2, self.w.selected())

        def trigger_exact(row, label_text):
            box = self.w.table.cellWidget(row, 5)
            more = next(b for b in box.findChildren(QPushButton) if b.text() == "⋯")
            menu = more.menu()
            menu.aboutToShow.emit()
            action = next(a for a in menu.actions() if a.text() == label_text)
            action.trigger()

        # 2) 取消单仓保存快照：两仓均不提交
        with patch("app.confirm", return_value=None) as dlg:
            trigger_exact(self.w.rows[self.p], "保存此仓快照")
            self.wait()
            dlg.assert_called_once()
            self.assertIn("source", dlg.call_args.args[3])
            self.assertNotIn("other.txt", dlg.call_args.args[3])
        self.assertFalse(run(self.p, "ls-files"))
        self.assertFalse(run(p2, "ls-files"))

        # 3) 确认单仓保存快照：仅项目一本地提交，不推远端，项目二与勾选状态不变
        self.dialog_click("确认保存快照")
        trigger_exact(self.w.rows[self.p], "保存此仓快照")
        self.wait()
        self.assertEqual(run(self.p, "ls-files"), "source")
        self.assertFalse(run(self.base / "remote", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertFalse(run(p2, "ls-files"))
        self.assertNotIn(self.p, self.w.selected())
        self.assertIn(p2, self.w.selected())
        self.assertEqual((self.w.batch_result.mode, self.w.batch_result.total,
                          self.w.batch_result.get_item(self.p).category),
                         ("snapshot", 1, "成功"))
        self.assertIsNone(self.w.batch_result.get_item(p2))

        # 4) 无本地改动时单仓保存快照：不弹确认框
        with patch("app.confirm") as dlg:
            trigger_exact(self.w.rows[self.p], "保存此仓快照")
            self.wait()
            dlg.assert_not_called()
        self.assertIn("没有可保存的本地改动", self.w.details.toPlainText())
        self.assertEqual((self.w.batch_result.status, self.w.batch_result.message),
                         ("completed", "没有可保存的本地改动"))
        noop = self.w.batch_result.get_item(self.p)
        self.assertEqual((noop.category, noop.stage), ("无需同步", "预览阶段"))
        self.assertIn("无本地改动", noop.reason)

        # 5) 单仓保存快照并同步：仅项目一提交并推送，项目二与勾选状态不变
        (self.p / "second.txt").write_text("second", encoding="utf-8")
        self.dialog_click("确认同步")
        trigger_exact(self.w.rows[self.p], "保存此仓快照并同步")
        self.wait()
        self.assertEqual(run(self.base / "remote", "show", "main:source"), "source")
        self.assertEqual(run(self.base / "remote", "show", "main:second.txt"), "second")
        self.assertFalse(run(p2, "ls-files"))
        self.assertFalse(run(self.base / "remote2", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertNotIn(self.p, self.w.selected())
        self.assertIn(p2, self.w.selected())
        self.assertEqual((self.w.batch_result.mode, self.w.batch_result.total,
                          self.w.batch_result.get_item(self.p).category),
                         ("sync_snapshot", 1, "成功"))

        # 6) 已最新且无改动时单仓保存快照并同步：不弹确认框
        with patch("app.confirm") as dlg:
            trigger_exact(self.w.rows[self.p], "保存此仓快照并同步")
            self.wait()
            dlg.assert_not_called()
        self.assertIn("没有可同步的内容", self.w.details.toPlainText())
        self.assertEqual((self.w.batch_result.status, self.w.batch_result.message),
                         ("completed", "没有可同步的内容"))
        self.assertEqual(self.w.batch_result.get_item(self.p).category, "无需同步")

        # 7) 仅远端领先（本地无改动）单仓保存快照并同步：无提交说明输入框，快进成功且不影响项目二
        other = self.base / "other_clone"
        run(self.base, "clone", "remote", str(other))
        run(other, "config", "user.name", "远端")
        run(other, "config", "user.email", "other@example.invalid")
        (other / "remote_only.txt").write_text("from-remote", encoding="utf-8")
        run(other, "add", "remote_only.txt")
        run(other, "commit", "-m", "remote commit")
        run(other, "push")

        def check_no_commit_input(dlg):
            self.assertFalse(dlg.findChildren(QLineEdit))

        self.dialog_click("确认同步", check_no_commit_input)
        trigger_exact(self.w.rows[self.p], "保存此仓快照并同步")
        self.wait()
        self.assertEqual((self.p / "remote_only.txt").read_text(encoding="utf-8"), "from-remote")
        self.assertFalse(run(p2, "ls-files"))

        # 8) 单仓同步遇冲突：仅暂停项目一并禁用两项，放弃合并后自动恢复启用
        (other / "source").write_text("remote-conflict", encoding="utf-8")
        run(other, "add", "source")
        run(other, "commit", "-m", "remote edit")
        run(other, "push")
        (self.p / "source").write_text("local-conflict", encoding="utf-8")

        self.dialog_click("确认同步")
        trigger_exact(self.w.rows[self.p], "保存此仓快照并同步")
        self.wait()
        dlg = self.gui.activeModalWidget()
        if isinstance(dlg, QDialog):
            dlg.accept()
        conflict = self.w.batch_result.get_item(self.p)
        self.assertEqual((conflict.category, conflict.stage), ("冲突", "执行阶段"))
        self.assertIn("合并冲突", conflict.reason)
        self.assertIn("冲突文件：source", conflict.detail)
        self.assertEqual(self.w.batch_result.counts["冲突"], 1)
        self.assertNotIn(self.p, self.w.repos)
        self.assertIn(p2, self.w.selected())
        self.assertFalse(run(p2, "ls-files"))

        m_conf, a_conf = menu_actions(self.w.rows[self.p])
        self.assertFalse(a_conf["保存此仓快照"].isEnabled())
        self.assertFalse(a_conf["保存此仓快照并同步"].isEnabled())
        m_conf.deleteLater()

        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.trigger_row_action(self.w.rows[self.p], "放弃合并（保留改动）")
        m_rec, a_rec = menu_actions(self.w.rows[self.p])
        self.assertTrue(a_rec["保存此仓快照"].isEnabled())
        self.assertTrue(a_rec["保存此仓快照并同步"].isEnabled())
        m_rec.deleteLater()

        # 9) 重入与未就绪防御提示
        retained = self.w.batch_result
        with patch.object(self.w, "warn") as mock_warn:
            self.w.download_worker = object()
            try:
                self.w.snapshot_single(self.p)
                self.w.sync_with_snapshot_single(self.p)
            finally:
                self.w.download_worker = None
            self.assertEqual(mock_warn.call_count, 2)
            self.assertIsNone(self.w.worker)
        with patch.object(self.w, "warn") as mock_warn:
            self.w.snapshot_single(no_remote)
            self.w.sync_with_snapshot_single(no_remote)
            self.assertEqual(mock_warn.call_count, 2)
            self.assertIsNone(self.w.worker)
        self.assertIs(self.w.batch_result, retained)
        self.assertEqual(retained.get_item(self.p).category, "冲突")

    def test_batch_summary_push_failure(self):
        case = self.base / "push-case"
        root = case / "代码"
        root.mkdir(parents=True)
        bad = self.batch_repo(case, root, "预览失败 仓", missing_remote=True)
        (bad / ".env").write_text("secret", encoding="utf-8")
        run(bad, "add", ".env")
        fail = self.batch_repo(case, root, "执行失败 仓")
        (fail / "change.txt").write_text("v1", encoding="utf-8")
        ok = self.batch_repo(case, root, "正常 仓")
        (ok / "ok.txt").write_text("ok", encoding="utf-8")
        self.open_workspace(root)
        self.assertEqual(set(self.w.selected()), {bad, fail, ok})

        def mutate():
            (fail / "change.txt").write_text("v2", encoding="utf-8")

        with self.accept_preview_with(mutate, "提交推送") as dlg:
            self.w.prepare()
            self.wait()
            self.assertEqual(dlg.call_count, 1)
            self.assertIn("【预览失败 仓】跳过", dlg.call_args.args[3])
        details = self.w.details.toPlainText()
        self.assertIn("推送结束 · 共 3 个仓库，未完成 2 个（预览失败 1 个，执行失败 1 个）", details)
        self.assertIn("【预览失败 仓】未完成 ·", details)
        self.assertIn("【执行失败 仓】未完成 · 预览后文件或暂存区变化，请重新预览", details)
        self.assertIn("【正常 仓】已推送并核对", details)
        self.assertIn("未完成 ·", self.w.table.item(self.w.rows[bad], 4).text())
        self.assertIn("预览后文件或暂存区变化", self.w.table.item(self.w.rows[fail], 4).text())
        self.assertIn("已推送并核对", self.w.table.item(self.w.rows[ok], 4).text())
        self.assertEqual(run(case / "正常 仓.git", "show", "main:ok.txt"), "ok")
        self.assertFalse(run(case / "执行失败 仓.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertFalse(run(fail, "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertEqual((fail / "change.txt").read_text(encoding="utf-8"), "v2")
        self.assertFalse((case / "预览失败 仓-missing.git").exists())
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.operation, batch.status), ("push", "预览并推送", "completed"))
        self.assertEqual(batch.total, 3)
        self.assertEqual(batch.counts, {"成功": 1, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 2})
        self.assertEqual((batch.preview_failed, batch.execution_failed), (1, 1))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "预览并推送 · 成功 1 个 · 无需同步 0 个 · 跳过 0 个 · 冲突 0 个 · 失败 2 个"
            " · 共 3 个仓库 · 预览失败 1 个 · 执行失败 1 个",
        )
        bad_item = batch.get_item(bad)
        self.assertEqual((bad_item.category, bad_item.stage), ("失败", "预览阶段"))
        self.assertTrue(bad_item.preview_failed)
        self.assertFalse(bad_item.execution_failed)
        self.assertIn("Git fetch 失败", bad_item.reason)
        self.assertIn("检查远端", bad_item.suggestion)
        self.assertIn("预览失败 ·", bad_item.preview_result)
        self.assertEqual(bad_item.execution_result, "未执行（预览阶段失败）")
        self.assertIn("详情", self._tree_detail(bad))
        fail_item = batch.get_item(fail)
        self.assertEqual((fail_item.category, fail_item.stage), ("失败", "执行阶段"))
        self.assertFalse(fail_item.preview_failed)
        self.assertTrue(fail_item.execution_failed)
        self.assertIn("预览后文件或暂存区变化", fail_item.reason)
        self.assertIn("重新预览", fail_item.suggestion)
        self.assertIn("执行阶段", fail_item.detail)
        ok_item = batch.get_item(ok)
        self.assertEqual((ok_item.category, ok_item.stage), ("成功", "预览阶段 → 执行阶段"))
        self.assertFalse(ok_item.preview_failed)
        self.assertFalse(ok_item.execution_failed)
        self.assertIn("已推送并核对", ok_item.reason)
        self.assertTrue(ok_item.commit and ok_item.commit in ok_item.reason)
        self.assertIn("待提交 1 项", ok_item.reason)
        self.assertIn("新增   'ok.txt'", ok_item.detail)
        self.assertIn(f"提交哈希：{ok_item.commit}", ok_item.detail)
        self.assertEqual(ok_item.suggestion, "无需操作")
        tree = self.w.result_center.tree
        self.assertEqual([tree.topLevelItem(i).text(1) for i in range(tree.topLevelItemCount())],
                         ["成功", "失败", "失败"])
        for index in range(tree.topLevelItemCount()):
            top = tree.topLevelItem(index)
            self.assertEqual(top.childCount(), 1)
            self.assertTrue(top.child(0).text(0).startswith("详情："))
            self.assertEqual(top.isExpanded(), top.text(1) not in ("成功", "无需同步"))

    def test_batch_summary_snapshot_failure(self):
        case = self.base / "snapshot-case"
        root = case / "代码"
        root.mkdir(parents=True)
        bad = self.batch_repo(case, root, "预览失败 仓", missing_remote=True)
        (bad / ".env").write_text("secret", encoding="utf-8")
        run(bad, "add", ".env")
        fail = self.batch_repo(case, root, "执行失败 仓")
        (fail / "change.txt").write_text("v1", encoding="utf-8")
        ok = self.batch_repo(case, root, "正常 仓")
        (ok / "ok.txt").write_text("ok", encoding="utf-8")
        self.open_workspace(root)

        def mutate():
            (fail / "change.txt").write_text("v2", encoding="utf-8")

        with self.accept_preview_with(mutate, "保存快照") as dlg:
            self.w.snapshot_button.click()
            self.wait()
            self.assertEqual(dlg.call_count, 1)
            self.assertIn("【预览失败 仓】跳过 · 已暂存的排除项", dlg.call_args.args[3])
        details = self.w.details.toPlainText()
        self.assertIn("保存快照结束 · 共 3 个仓库，未完成 2 个（预览失败 1 个，执行失败 1 个）", details)
        self.assertIn("【预览失败 仓】未完成 · 已暂存的排除项", details)
        self.assertIn("【执行失败 仓】未完成 · 预览后文件或暂存区变化，请重新预览", details)
        self.assertIn("【正常 仓】已保存快照", details)
        self.assertIn("未完成 · 已暂存的排除项", self.w.table.item(self.w.rows[bad], 4).text())
        self.assertIn("预览后文件或暂存区变化", self.w.table.item(self.w.rows[fail], 4).text())
        self.assertIn("已保存快照", self.w.table.item(self.w.rows[ok], 4).text())
        self.assertEqual(run(ok, "show", "HEAD:ok.txt"), "ok")
        self.assertFalse(run(case / "正常 仓.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertFalse(run(fail, "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertEqual(run(bad, "ls-files"), ".env")
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.operation), ("snapshot", "保存快照"))
        self.assertEqual(batch.counts, {"成功": 1, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 2})
        self.assertEqual((batch.total, batch.preview_failed, batch.execution_failed), (3, 1, 1))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "保存快照 · 成功 1 个 · 无需同步 0 个 · 跳过 0 个 · 冲突 0 个 · 失败 2 个"
            " · 共 3 个仓库 · 预览失败 1 个 · 执行失败 1 个",
        )
        bad_item, fail_item, ok_item = batch.get_item(bad), batch.get_item(fail), batch.get_item(ok)
        self.assertEqual((bad_item.category, bad_item.stage), ("失败", "预览阶段"))
        self.assertIn("已暂存的排除项", bad_item.reason)
        self.assertIn("移出暂存区", bad_item.suggestion)
        self.assertEqual((fail_item.category, fail_item.stage), ("失败", "执行阶段"))
        self.assertIn("预览后文件或暂存区变化", fail_item.reason)
        self.assertEqual((ok_item.category, ok_item.stage), ("成功", "预览阶段 → 执行阶段"))
        self.assertIn("已保存快照", ok_item.reason)
        self.assertIn("待保存 1 项", ok_item.reason)
        self.assertTrue(ok_item.commit and ok_item.commit in ok_item.reason)
        self.assertIn("新增   'ok.txt'", ok_item.detail)

    def test_batch_summary_sync_snapshot_failure(self):
        case = self.base / "sync-snapshot-case"
        root = case / "代码"
        root.mkdir(parents=True)
        self.batch_repo(case, root, "预览失败 仓", missing_remote=True)
        fail = self.batch_repo(case, root, "执行失败 仓")
        (fail / "change.txt").write_text("v1", encoding="utf-8")
        ok = self.batch_repo(case, root, "正常 仓")
        (ok / "ok.txt").write_text("ok", encoding="utf-8")
        self.open_workspace(root)

        def mutate():
            (fail / "change.txt").write_text("v2", encoding="utf-8")

        with self.accept_preview_with(mutate, "确认同步") as dlg:
            self.w.sync_snapshot_action.trigger()
            self.wait()
            self.assertEqual(dlg.call_count, 1)
            self.assertIn("【预览失败 仓】跳过", dlg.call_args.args[3])
        details = self.w.details.toPlainText()
        self.assertIn("同步结束 · 共 3 个仓库，未完成 2 个（预览失败 1 个，执行失败 1 个）", details)
        self.assertIn("本次同步共 2 个仓库未完成（预览失败 1 个，执行失败 1 个）", details)
        self.assertIn("【执行失败 仓】未完成 · 预览后文件或暂存区变化，请重新预览", details)
        self.assertIn("【正常 仓】本地快照", details)
        self.assertIn("已同步并核对", details)
        self.assertIn("预览后文件或暂存区变化", self.w.table.item(self.w.rows[fail], 4).text())
        self.assertIn("已同步并核对", self.w.table.item(self.w.rows[ok], 4).text())
        self.assertEqual(run(case / "正常 仓.git", "show", "main:ok.txt"), "ok")
        self.assertFalse(run(case / "执行失败 仓.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertFalse(run(fail, "rev-parse", "--verify", "-q", "HEAD", optional=True))
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.operation), ("sync_snapshot", "一键提交本地快照并同步"))
        self.assertEqual(batch.counts, {"成功": 1, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 2})
        self.assertEqual((batch.total, batch.preview_failed, batch.execution_failed), (3, 1, 1))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "一键提交本地快照并同步 · 成功 1 个 · 无需同步 0 个 · 跳过 0 个 · 冲突 0 个 · 失败 2 个"
            " · 共 3 个仓库 · 预览失败 1 个 · 执行失败 1 个",
        )
        ok_item = batch.get_item(ok)
        self.assertEqual((ok_item.category, ok_item.stage), ("成功", "预览阶段 → 执行阶段"))
        self.assertIn("本地快照", ok_item.reason)
        self.assertIn("已同步并核对", ok_item.reason)
        self.assertIn("待提交 1 项", ok_item.reason)
        self.assertIn("待拉 0 个提交", ok_item.reason)
        self.assertTrue(ok_item.commit and ok_item.commit in ok_item.reason)
        self.assertIn("待提交 1 项 · 待推 0 个提交 · 待拉 0 个提交 · 排除 0 项", ok_item.preview_result)
        self.assertIn("新增   'ok.txt'", ok_item.detail)

    def test_batch_summary_plain_sync_failure(self):
        case = self.base / "plain-sync-case"
        root = case / "代码"
        root.mkdir(parents=True)
        self.batch_repo(case, root, "预览失败 仓", missing_remote=True)
        fail = self.batch_repo(case, root, "执行失败 仓", ahead=True)
        ok = self.batch_repo(case, root, "正常 仓", ahead=True)
        self.open_workspace(root)

        def mutate():
            (fail / "staged.txt").write_text("staged", encoding="utf-8")
            run(fail, "add", "staged.txt")

        with self.accept_preview_with(mutate, "确认同步") as dlg:
            self.w.synchronize()
            self.wait()
            self.assertEqual(dlg.call_count, 1)
            self.assertIn("【预览失败 仓】跳过", dlg.call_args.args[3])
        details = self.w.details.toPlainText()
        self.assertIn("同步结束 · 共 3 个仓库，未完成 2 个（预览失败 1 个，执行失败 1 个）", details)
        self.assertIn("本次同步共 2 个仓库未完成（预览失败 1 个，执行失败 1 个）", details)
        self.assertIn("【执行失败 仓】未完成 · 预览后暂存区变化，请重新预览", details)
        self.assertIn("【正常 仓】已同步并核对", details)
        self.assertIn("预览后暂存区变化", self.w.table.item(self.w.rows[fail], 4).text())
        self.assertIn("已同步并核对", self.w.table.item(self.w.rows[ok], 4).text())
        self.assertEqual(run(case / "正常 仓.git", "show", "main:ahead.txt"), "ahead")
        self.assertFalse(run(case / "执行失败 仓.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertIn("staged.txt", run(fail, "ls-files"))
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.operation), ("sync", "一键同步"))
        self.assertEqual(batch.counts, {"成功": 1, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 2})
        self.assertEqual((batch.total, batch.preview_failed, batch.execution_failed), (3, 1, 1))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "一键同步 · 成功 1 个 · 无需同步 0 个 · 跳过 0 个 · 冲突 0 个 · 失败 2 个"
            " · 共 3 个仓库 · 预览失败 1 个 · 执行失败 1 个",
        )
        fail_item = batch.get_item(fail)
        self.assertEqual((fail_item.category, fail_item.stage), ("失败", "执行阶段"))
        self.assertIn("预览后暂存区变化", fail_item.reason)
        self.assertIn("暂存区", fail_item.suggestion)
        ok_item = batch.get_item(ok)
        self.assertEqual((ok_item.category, ok_item.stage), ("成功", "预览阶段 → 执行阶段"))
        self.assertIn("已同步并核对", ok_item.reason)
        self.assertIn("待推 1 个提交", ok_item.reason)
        self.assertTrue(ok_item.commit and ok_item.commit in ok_item.reason)

    def test_batch_summary_success_no_plan_and_cancel(self):
        case = self.base / "success-case"
        root = case / "代码"
        root.mkdir(parents=True)
        one = self.batch_repo(case, root, "成功 一")
        (one / "one.txt").write_text("1", encoding="utf-8")
        two = self.batch_repo(case, root, "成功 二")
        (two / "two.txt").write_text("2", encoding="utf-8")
        self.open_workspace(root)
        with patch("app.confirm", return_value="推送") as dlg:
            self.w.prepare()
            self.wait()
            dlg.assert_called_once()
        details = self.w.details.toPlainText()
        self.assertIn("推送结束 · 共 2 个仓库，未完成 0 个", details)
        self.assertNotIn("未完成 0 个（预览失败", details)
        self.assertIn("【成功 一】已推送并核对", details)
        self.assertIn("【成功 二】已推送并核对", details)
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.operation, batch.status), ("push", "预览并推送", "completed"))
        self.assertEqual(batch.counts, {"成功": 2, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 0})
        self.assertEqual((batch.total, batch.preview_failed, batch.execution_failed), (2, 0, 0))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "预览并推送 · 成功 2 个 · 无需同步 0 个 · 跳过 0 个 · 冲突 0 个 · 失败 0 个"
            " · 共 2 个仓库 · 预览失败 0 个 · 执行失败 0 个",
        )
        for repo, name in ((one, "成功 一"), (two, "成功 二")):
            item = batch.get_item(repo)
            self.assertEqual((item.category, item.stage), ("成功", "预览阶段 → 执行阶段"))
            self.assertEqual(item.suggestion, "无需操作")
            self.assertIn("已推送并核对", item.reason)
            self.assertTrue(item.commit and item.commit in item.reason)
            self.assertIn("待提交 1 项", item.reason)
            self.assertIn("提交哈希：", item.detail)
            self.assertIn(f"详情：", self._tree_detail(repo))
        tree = self.w.result_center.tree
        self.assertEqual(tree.topLevelItemCount(), 2)
        self.assertTrue(all(not tree.topLevelItem(i).isExpanded() for i in range(2)))

        case2 = self.base / "allfail-case"
        root2 = case2 / "代码"
        root2.mkdir(parents=True)
        self.batch_repo(case2, root2, "全部失败 仓", missing_remote=True)
        uptodate = self.batch_repo(case2, root2, "已最新 仓")
        (uptodate / "done.txt").write_text("done", encoding="utf-8")
        run(uptodate, "add", "done.txt")
        run(uptodate, "commit", "-m", "base")
        run(uptodate, "push", "origin", "main")
        self.open_workspace(root2)
        with patch("app.confirm") as dlg:
            self.w.sync_snapshot_action.trigger()
            self.wait()
            dlg.assert_not_called()
        details = self.w.details.toPlainText()
        self.assertIn("同步快照预览结束 · 共 2 个仓库，未完成 1 个", details)
        self.assertIn("没有可同步的内容。", details)
        self.assertIn("本次同步共 1 个仓库未完成（预览失败 1 个，执行失败 0 个）", details)
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.status, batch.message), ("sync_snapshot", "completed", "没有可同步的内容"))
        self.assertEqual(batch.counts, {"成功": 0, "无需同步": 1, "跳过": 0, "冲突": 0, "失败": 1})
        self.assertEqual((batch.total, batch.preview_failed, batch.execution_failed), (2, 1, 0))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "一键提交本地快照并同步 · 没有可同步的内容 · 成功 0 个 · 无需同步 1 个"
            " · 跳过 0 个 · 冲突 0 个 · 失败 1 个 · 共 2 个仓库 · 预览失败 1 个 · 执行失败 0 个",
        )
        failed_item = next(i for i in batch.items if i.name == "全部失败 仓")
        self.assertEqual((failed_item.category, failed_item.stage), ("失败", "预览阶段"))
        self.assertTrue(failed_item.preview_failed)
        self.assertFalse(failed_item.execution_failed)
        noop_item = batch.get_item(uptodate)
        self.assertEqual((noop_item.category, noop_item.stage), ("无需同步", "预览阶段"))
        self.assertEqual(noop_item.reason, "已是最新，无需同步")
        self.assertEqual(noop_item.execution_result, "未执行（无需同步）")
        self.assertEqual(noop_item.suggestion, "无需操作")

        case3 = self.base / "cancel-case"
        root3 = case3 / "代码"
        root3.mkdir(parents=True)
        cancel = self.batch_repo(case3, root3, "取消 仓")
        (cancel / "cancel.txt").write_text("cancel", encoding="utf-8")
        self.open_workspace(root3)
        with patch("app.confirm", return_value=None) as dlg:
            self.w.snapshot_button.click()
            self.wait()
            dlg.assert_called_once()
        self.assertIn("已取消保存快照，未生成本地提交", self.w.details.toPlainText())
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.status), ("snapshot", "cancelled"))
        self.assertEqual(batch.message, "已取消保存快照，未生成本地提交")
        self.assertEqual(batch.counts, {"成功": 0, "无需同步": 0, "跳过": 1, "冲突": 0, "失败": 0})
        self.assertEqual((batch.total, batch.preview_failed, batch.execution_failed), (1, 0, 0))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "保存快照 · 已取消保存快照，未生成本地提交 · 成功 0 个 · 无需同步 0 个"
            " · 跳过 1 个 · 冲突 0 个 · 失败 0 个 · 共 1 个仓库 · 预览失败 0 个 · 执行失败 0 个",
        )
        cancel_item = batch.get_item(cancel)
        self.assertEqual((cancel_item.category, cancel_item.stage), ("跳过", "预览阶段"))
        self.assertEqual(cancel_item.reason, "已取消预览，未执行")
        self.assertEqual(cancel_item.execution_result, "未执行（已取消预览）")
        self.assertIn("预览成功 · 待保存 1 项 · 排除 0 项", cancel_item.detail)
        self.assertIn("说明：已取消保存快照，未生成本地提交", cancel_item.detail)
        with patch("app.confirm", return_value=None):
            self.w.sync_snapshot_action.trigger()
            self.wait()
        self.assertIn("已取消同步，未提交、合并或推送", self.w.details.toPlainText())
        self.assertEqual((self.w.batch_result.mode, self.w.batch_result.status,
                          self.w.batch_result.message),
                         ("sync_snapshot", "cancelled", "已取消同步，未提交、合并或推送"))
        self.assertEqual(self.w.batch_result.get_item(cancel).category, "跳过")
        with patch("app.confirm", return_value=None):
            self.w.prepare()
            self.wait()
        self.assertIn("已取消提交和推送", self.w.details.toPlainText())
        self.assertEqual((self.w.batch_result.mode, self.w.batch_result.status,
                          self.w.batch_result.message),
                         ("push", "cancelled", "已取消提交和推送"))
        self.assertEqual(self.w.batch_result.get_item(cancel).category, "跳过")
        self.assertFalse(run(cancel, "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertFalse(run(case3 / "取消 仓.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))

    def test_push_preview_lists_changes_exclusions_and_cancel(self):
        case = self.base / "preview-listing-case"
        root = case / "代码"
        root.mkdir(parents=True)
        repo = root / "中文 仓库"
        run(case, "init", "--bare", "-b", "main", "remote.git")
        run(case, "clone", "remote.git", str(repo))
        run(repo, "config", "user.name", "测试")
        run(repo, "config", "user.email", "gui@example.invalid")
        (repo / "modify.txt").write_text("old", encoding="utf-8")
        (repo / "delete.txt").write_text("del", encoding="utf-8")
        run(repo, "add", ".")
        run(repo, "commit", "-m", "base")
        run(repo, "push", "origin", "main")
        (repo / "ahead.txt").write_text("ahead", encoding="utf-8")
        run(repo, "add", "ahead.txt")
        run(repo, "commit", "-m", "ahead")
        (repo / "modify.txt").write_text("new", encoding="utf-8")
        (repo / "delete.txt").unlink()
        (repo / "added.txt").write_text("added", encoding="utf-8")
        (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        (repo / "ignored.txt").write_text("ignored", encoding="utf-8")
        (repo / ".env").write_text("secret", encoding="utf-8")
        with (repo / "large.bin").open("wb") as stream:
            stream.write(b"a" * 8192)
            stream.truncate(10 * 1024 * 1024 + 1)
        (repo / "app.dll").write_bytes(b"dll")
        (repo / "blob.dat").write_bytes(b"x\0y")
        (repo / "build").mkdir()
        (repo / "build" / "out.txt").write_text("out", encoding="utf-8")
        used_link = False
        if os.name != "nt":
            (repo / "link.txt").symlink_to("added.txt")
            used_link = True
        self.open_workspace(root)
        with patch("app.confirm", return_value=None) as dlg:
            self.w.prepare()
            self.wait()
            self.assertEqual(dlg.call_count, 1)
            text = dlg.call_args.args[3]
        for part in [
            "【中文 仓库】", "已有 1 个待推提交", "修改   'modify.txt'", "删除   'delete.txt'",
            "新增   'added.txt'", "跳过   'ignored.txt' · Git 忽略",
            "跳过   '.env' · 可能含密码或密钥", "跳过   'large.bin' · 超过 10 MiB",
            "跳过   'blob.dat' · 疑似二进制", "跳过   'app.dll' · 构建产物或压缩包",
            "跳过   'build/' · 构建产物或压缩包",
        ]:
            self.assertIn(part, text)
        if used_link:
            self.assertIn("跳过   'link.txt' · 链接或目录", text)
        self.assertIn("已取消提交和推送", self.w.details.toPlainText())
        self.assertEqual(run(repo, "show", "HEAD:modify.txt"), "old")
        self.assertEqual(run(repo, "show", "HEAD:delete.txt"), "del")
        self.assertNotIn("ahead.txt", run(case / "remote.git", "ls-tree", "-r", "--name-only", "main"))
        self.assertEqual((repo / "modify.txt").read_text(encoding="utf-8"), "new")
        self.assertEqual((repo / "added.txt").read_text(encoding="utf-8"), "added")
        self.assertFalse((repo / "delete.txt").exists())

    def test_ignored_not_in_manifest_export_and_match_code(self):
        import json
        case = self.base / "ignore-export-case"
        root = case / "代码"
        root.mkdir(parents=True)
        keep = self.batch_repo(case, root, "保留 仓")
        (keep / "k.txt").write_text("k", encoding="utf-8")
        run(keep, "remote", "set-url", "origin", "git@github.com:alice/keep.git")
        gone = self.batch_repo(case, root, "忽略 仓")
        (gone / "g.txt").write_text("g", encoding="utf-8")
        (root / "github" / "orca").mkdir(parents=True)
        self.open_workspace(root)
        self.w.ignore_project(gone)
        self.wait()
        self.w.ignore_project(root / "github" / "orca")
        self.wait()
        self.assertNotIn(gone, self.w.rows)
        self.assertNotIn(gone, self.w.repos)
        self.assertNotIn(gone, self.w.selected())
        self.assertEqual(self.w.selected(), [keep])

        target = self.base / "repos-export.json"
        with patch("app.QFileDialog.getSaveFileName", return_value=(str(target), "")):
            self.w.save_manifest()
        exported = [e["path"] for e in json.loads(target.read_text(encoding="utf-8"))]
        self.assertEqual(exported, ["保留 仓"])

        choices = {"Orca": ("git@github.com:lidefender/Orca.git", "main")}
        target2 = self.base / "code-mapping.json"
        with patch("github_projects.list_projects", return_value=choices), patch(
                "app.QFileDialog.getSaveFileName", return_value=(str(target2), "")):
            self.dialog_click("确认并导出清单")
            self.w.match_code()
            self.wait()
        entries = json.loads(target2.read_text(encoding="utf-8"))
        self.assertEqual([e["path"] for e in entries], ["."])

    def test_ignored_child_remains_parent_boundary(self):
        case = self.base / "boundary-case"
        root = case / "代码"
        root.mkdir(parents=True)
        run(case, "init", "--bare", "-b", "main", "parent.git")
        parent = root / "父仓"
        run(case, "clone", "parent.git", str(parent))
        run(parent, "config", "user.name", "测试")
        run(parent, "config", "user.email", "gui@example.invalid")
        (parent / ".gitignore").write_text("子仓/\n", encoding="utf-8")
        run(parent, "add", ".gitignore")
        run(parent, "commit", "-m", "base")
        run(parent, "push", "origin", "main")
        child = parent / "子仓"
        run(case, "init", "--bare", "-b", "main", "child.git")
        run(case, "clone", "child.git", str(child))
        run(child, "config", "user.name", "测试")
        run(child, "config", "user.email", "gui@example.invalid")
        (child / "keep.txt").write_text("keep", encoding="utf-8")
        run(child, "add", "keep.txt")
        run(child, "commit", "-m", "child")
        run(child, "push", "origin", "main")
        peer = case / "peer"
        run(case, "clone", "parent.git", str(peer))
        run(peer, "config", "user.name", "远端")
        run(peer, "config", "user.email", "peer@example.invalid")
        (peer / "子仓").mkdir()
        (peer / "子仓" / "remote.txt").write_text("remote", encoding="utf-8")
        run(peer, "add", "-f", "子仓/remote.txt")
        run(peer, "commit", "-m", "remote child path")
        run(peer, "push", "origin", "main")
        self.open_workspace(root)
        self.assertIn(parent, self.w.rows)
        self.assertIn(child, self.w.rows)
        self.w.ignore_project(child)
        self.wait()
        self.assertNotIn(child, self.w.rows)
        self.assertIn(child, self.w.boundaries)
        self.w.select(True)
        self.assertEqual(self.w.selected(), [parent])
        before_head = run(parent, "rev-parse", "HEAD")
        self.w.download()
        self.wait()
        details = self.w.details.toPlainText()
        self.assertIn("子仓/remote.txt", details)
        self.assertIn("重叠", details)
        self.assertIn("拉取结束 · 共 1 个仓库，未完成 1 个", details)
        self.assertEqual(run(parent, "rev-parse", "HEAD"), before_head)
        self.assertFalse((parent / "子仓" / "remote.txt").exists())
        self.assertEqual((child / "keep.txt").read_text(encoding="utf-8"), "keep")

    def test_result_center_mixed_update_and_retry_interface(self):
        case = self.base / "result-mixed-case"
        root = case / "代码"
        root.mkdir(parents=True)
        bad = self.batch_repo(case, root, "预览失败 仓", missing_remote=True)
        fail = self.batch_repo(case, root, "执行失败 仓")
        (fail / "change.txt").write_text("v1", encoding="utf-8")
        ok = self.batch_repo(case, root, "正常 仓")
        (ok / "ok.txt").write_text("ok", encoding="utf-8")
        noop = self.batch_repo(case, root, "已最新 仓")
        (noop / "done.txt").write_text("done", encoding="utf-8")
        run(noop, "add", "done.txt")
        run(noop, "commit", "-m", "base")
        run(noop, "push", "origin", "main")
        self.open_workspace(root)

        def mutate():
            (fail / "change.txt").write_text("v2", encoding="utf-8")

        with self.accept_preview_with(mutate, "确认同步") as dlg:
            self.w.sync_snapshot_action.trigger()
            self.wait()
            dlg.assert_called_once()
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.operation, batch.status),
                         ("sync_snapshot", "一键提交本地快照并同步", "completed"))
        self.assertEqual(batch.total, 4)
        self.assertEqual(batch.counts, {"成功": 1, "无需同步": 1, "跳过": 0, "冲突": 0, "失败": 2})
        self.assertEqual((batch.preview_failed, batch.execution_failed), (1, 1))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "一键提交本地快照并同步 · 成功 1 个 · 无需同步 1 个 · 跳过 0 个 · 冲突 0 个 · 失败 2 个"
            " · 共 4 个仓库 · 预览失败 1 个 · 执行失败 1 个",
        )
        self.assertEqual((batch.get_item(bad).category, batch.get_item(bad).stage), ("失败", "预览阶段"))
        self.assertEqual((batch.get_item(fail).category, batch.get_item(fail).stage), ("失败", "执行阶段"))
        self.assertEqual(batch.get_item(ok).category, "成功")
        noop_item = batch.get_item(noop)
        self.assertEqual((noop_item.category, noop_item.stage), ("无需同步", "预览阶段"))
        self.assertEqual(noop_item.reason, "已是最新，无需同步")
        tree = self.w.result_center.tree
        self.assertEqual([tree.topLevelItem(i).text(1) for i in range(tree.topLevelItemCount())],
                         ["成功", "无需同步", "失败", "失败"])
        for index in range(tree.topLevelItemCount()):
            top = tree.topLevelItem(index)
            self.assertEqual(top.childCount(), 1)
            self.assertTrue(top.child(0).text(0).startswith("详情："))
            self.assertEqual(top.isExpanded(), top.text(1) in ("失败", "冲突", "跳过"))

        old = batch.get_item(fail)
        replacement = app.RepoResult(
            path=old.path, name=old.name, mode=old.mode, operation=old.operation,
            stage=app.STAGE_BOTH, category=app.RESULT_SUCCESS, reason="已同步并核对 deadbeef",
            suggestion="无需操作", detail="重试结果详情", preview_result="预览成功 · 待提交 1 项",
            execution_result="已同步并核对 deadbeef", commit="deadbeef")
        updated = self.w.update_batch_item(replacement)
        self.assertIs(updated, batch)
        self.assertEqual(batch.counts, {"成功": 2, "无需同步": 1, "跳过": 0, "冲突": 0, "失败": 1})
        self.assertEqual((batch.preview_failed, batch.execution_failed), (1, 0))
        summary = self.w.result_center.summary_label.text()
        self.assertIn("成功 2 个", summary)
        self.assertIn("失败 1 个", summary)
        self.assertIn("执行失败 0 个", summary)
        self.assertEqual(self._tree_detail(fail), "详情：重试结果详情")

        ok_head = run(ok, "rev-parse", "HEAD")
        (ok / "cancel-me.txt").write_text("cancel", encoding="utf-8")
        before_counts = batch.counts.copy()
        with patch("app.confirm", return_value=None) as dlg:
            self.w.operate_mode("sync_snapshot", paths=[ok], batch_target=batch)
            self.wait()
            dlg.assert_called_once()
        self.assertIs(self.w.batch_result, batch)
        self.assertEqual(batch.counts, before_counts)
        self.assertEqual(batch.get_item(ok).category, "成功")
        self.assertEqual(run(ok, "rev-parse", "HEAD"), ok_head)
        self.assertNotIn("cancel-me.txt", run(ok, "ls-files"))
        self.assertIn("已取消同步，未提交、合并或推送", self.w.details.toPlainText())

        (bad / "fixed.txt").write_text("fixed", encoding="utf-8")
        run(case, "init", "--bare", "-b", "main", "预览失败 仓-missing.git")
        with self.accept_preview_with(lambda: None, "确认同步") as dlg:
            self.w.operate_mode("sync_snapshot", paths=[bad], batch_target=batch)
            self.wait()
            dlg.assert_called_once()
        self.assertIs(self.w.batch_result, batch)
        self.assertEqual(batch.total, 4)
        self.assertEqual(batch.counts, {"成功": 3, "无需同步": 1, "跳过": 0, "冲突": 0, "失败": 0})
        self.assertEqual((batch.preview_failed, batch.execution_failed), (0, 0))
        self.assertEqual(batch.get_item(bad).category, "成功")
        self.assertEqual(run(case / "预览失败 仓-missing.git", "show", "main:fixed.txt"), "fixed")

    def test_result_center_empty_cancel_failure_rescan_and_pull(self):
        for invoke, mode, operation in [
            (lambda: self.w.prepare(), "push", "预览并推送"),
            (lambda: self.w.snapshot_only(), "snapshot", "保存快照"),
            (lambda: self.w.synchronize(), "sync", "一键同步"),
            (lambda: self.w.synchronize_with_snapshot(), "sync_snapshot", "一键提交本地快照并同步"),
        ]:
            self.w.select(False)
            with patch.object(self.w, "warn") as warn:
                invoke()
                warn.assert_called_once_with("请扫描目录并勾选可操作的仓库")
            batch = self.w.batch_result
            self.assertEqual((batch.mode, batch.operation, batch.status), (mode, operation, "empty"))
            self.assertEqual(batch.total, 0)
            self.assertEqual(batch.counts, {"成功": 0, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 0})
            self.assertEqual((batch.preview_failed, batch.execution_failed), (0, 0))
            self.assertEqual(
                self.w.result_center.summary_label.text(),
                f"{operation} · 未选择可操作的仓库，未执行 · 成功 0 个 · 无需同步 0 个"
                " · 跳过 0 个 · 冲突 0 个 · 失败 0 个 · 共 0 个仓库 · 预览失败 0 个 · 执行失败 0 个",
            )
            tree = self.w.result_center.tree
            self.assertEqual(tree.topLevelItemCount(), 1)
            self.assertIn("（空批次）", tree.topLevelItem(0).text(0))

        case = self.base / "cancel-fail-case"
        root = case / "代码"
        root.mkdir(parents=True)
        bad = self.batch_repo(case, root, "预览失败 仓", missing_remote=True)
        planned = self.batch_repo(case, root, "计划 仓")
        (planned / "p.txt").write_text("p", encoding="utf-8")
        noop = self.batch_repo(case, root, "已最新 仓")
        (noop / "n.txt").write_text("n", encoding="utf-8")
        run(noop, "add", "n.txt")
        run(noop, "commit", "-m", "base")
        run(noop, "push", "origin", "main")
        self.open_workspace(root)
        with patch("app.confirm", return_value=None) as dlg:
            self.w.sync_snapshot_action.trigger()
            self.wait()
            dlg.assert_called_once()
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.status, batch.message),
                         ("sync_snapshot", "cancelled", "已取消同步，未提交、合并或推送"))
        self.assertEqual(batch.counts, {"成功": 0, "无需同步": 1, "跳过": 1, "冲突": 0, "失败": 1})
        self.assertEqual((batch.total, batch.preview_failed, batch.execution_failed), (3, 1, 0))
        bad_item = batch.get_item(bad)
        planned_item = batch.get_item(planned)
        noop_item = batch.get_item(noop)
        self.assertEqual((bad_item.category, bad_item.stage), ("失败", "预览阶段"))
        self.assertTrue(bad_item.preview_failed)
        self.assertEqual((planned_item.category, planned_item.stage), ("跳过", "预览阶段"))
        self.assertFalse(planned_item.preview_failed)
        self.assertEqual(planned_item.reason, "已取消预览，未执行")
        self.assertIn("说明：已取消同步，未提交、合并或推送", planned_item.detail)
        self.assertEqual((noop_item.category, noop_item.stage), ("无需同步", "预览阶段"))
        self.assertEqual(noop_item.execution_result, "未执行（无需同步）")

        self.w.rescan()
        self.wait()
        self.assertIs(self.w.batch_result, batch)
        self.assertIn("已取消同步，未提交、合并或推送", self.w.result_center.summary_label.text())
        self.w.select(False)
        self.w.table.item(self.w.rows[noop], 0).setCheckState(Qt.Checked)
        self.w.download()
        self.wait()
        self.assertIs(self.w.batch_result, batch)
        self.assertIn("已取消同步，未提交、合并或推送", self.w.result_center.summary_label.text())

        other_case = self.base / "other-root-case"
        other_root = other_case / "代码"
        other_root.mkdir(parents=True)
        self.open_workspace(other_root)
        self.assertIsNone(self.w.batch_result)
        self.assertEqual(self.w.result_center.summary_label.text(), "尚未执行批量操作")

    def test_result_center_pure_mapping_and_interfaces(self):
        from types import SimpleNamespace
        from relay import MergeConflict, MergePending, Plan, Repo, Stop

        def plan_at(path, *, ahead=1, behind=2, changes=(("a.txt", "修改"),),
                    skipped=(("b.env", "可能含密码或密钥"),), head="abcdef1234"):
            repo = Repo(path, "main", "origin", "main", "git@github.com:u/r.git", head)
            return Plan(repo, "upstream", ahead, "staged", "tree", changes, skipped, behind=behind)

        p_success = self.root / "a_成功"
        p_noop = self.root / "b_最新"
        p_preview = self.root / "c_预览失败"
        p_conflict = self.root / "d_冲突"
        p_pending = self.root / "e_待提交合并"
        p_failed = self.root / "f_执行失败"
        preview_events = {
            p_success: plan_at(p_success),
            p_noop: plan_at(p_noop, ahead=0, behind=0, changes=(), skipped=()),
            p_preview: Stop("Git fetch 失败 · 远端不可用"),
            p_conflict: plan_at(p_conflict),
            p_pending: plan_at(p_pending),
            p_failed: plan_at(p_failed),
        }
        execution_events = {
            p_success: "已同步并核对 abcdef1234 · 排除 1 项",
            p_conflict: MergeConflict("合并冲突 · a.txt、b.txt"),
            p_pending: MergePending("合并待提交，请核对后执行 git merge --continue"),
            p_failed: Stop("预览后文件或暂存区变化，请重新预览"),
        }
        batch = self.w._build_batch_result("sync_snapshot", preview_events, execution_events)
        self.assertEqual(batch.total, 6)
        self.assertEqual(batch.counts, {"成功": 1, "无需同步": 1, "跳过": 0, "冲突": 2, "失败": 2})
        self.assertEqual((batch.preview_failed, batch.execution_failed), (1, 3))
        self.assertEqual(sum(batch.counts.values()), batch.total)
        self.assertEqual(batch.execution_failed, batch.counts["冲突"] + sum(
            1 for item in batch.items if item.category == "失败" and item.stage == "执行阶段"))
        self.assertEqual(batch.preview_failed, sum(
            1 for item in batch.items if item.category == "失败" and item.stage == "预览阶段"))
        preview_item = batch.get_item(p_preview)
        self.assertEqual((preview_item.category, preview_item.stage), ("失败", "预览阶段"))
        self.assertTrue(preview_item.preview_failed)
        self.assertIn("检查远端", preview_item.suggestion)
        conflict_item = batch.get_item(p_conflict)
        self.assertEqual((conflict_item.category, conflict_item.stage), ("冲突", "执行阶段"))
        self.assertIn("冲突文件：a.txt、b.txt", conflict_item.detail)
        pending_item = batch.get_item(p_pending)
        self.assertEqual((pending_item.category, pending_item.stage), ("冲突", "执行阶段"))
        self.assertIn("完成合并", pending_item.suggestion)
        self.assertIn("不会自动重试", pending_item.suggestion)
        noop_item = batch.get_item(p_noop)
        self.assertEqual((noop_item.category, noop_item.stage), ("无需同步", "预览阶段"))
        self.assertEqual(noop_item.execution_result, "未执行（无需同步）")
        self.assertIn("待提交 1 项", batch.get_item(p_success).detail)

        pause = SimpleNamespace(
            category="失败", stage="预览阶段",
            reason="大文件检查暂停：提交 abc 中大文件 x 超过 10 MiB",
            suggestion="核对并确认大文件后再预览", detail="提交 abc 文件 x 12 MiB",
            preview_failed=True, execution_failed=False)
        ext = self.w._build_batch_result("push", {self.root / "g_大文件": pause}, {})
        item = ext.get_item(self.root / "g_大文件")
        self.assertEqual((item.category, item.stage), ("失败", "预览阶段"))
        self.assertIn("大文件检查暂停", item.reason)
        self.assertIn("大文件", item.suggestion)
        self.assertTrue(item.preview_failed)

        self.assertIsNone(self.w.batch_result)
        self.assertIsNone(batch.get_item(self.root / "missing"))
        new_item = app.RepoResult(
            path=self.root / "x", name="x", mode="push", operation="预览并推送",
            stage=app.STAGE_PREVIEW, category=app.RESULT_SUCCESS, reason="ok",
            suggestion="无需操作", detail="d")
        self.assertIsNone(batch.replace_item(new_item))
        self.assertEqual(batch.total, 7)
        self.assertEqual(batch.get_item(self.root / "x"), new_item)
        created = self.w.update_batch_item(new_item)
        self.assertIs(self.w.batch_result, created)
        self.assertEqual(created.total, 1)
        self.assertEqual(created.counts, {"成功": 1, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 0})
        self.assertIn("预览并推送 · 成功 1 个", self.w.result_center.summary_label.text())
        empty = app.BatchResult(
            operation="保存快照", mode="snapshot", status="empty", message="未选择可操作的仓库，未执行")
        self.assertEqual(
            empty.summary_text(),
            "保存快照 · 未选择可操作的仓库，未执行 · 成功 0 个 · 无需同步 0 个 · 跳过 0 个"
            " · 冲突 0 个 · 失败 0 个 · 共 0 个仓库 · 预览失败 0 个 · 执行失败 0 个",
        )

    def commit_large(self, path, name, size=10485761):
        (path / name).write_bytes(b"x" * size)
        run(path, "add", name)
        run(path, "commit", "-m", name)
        return run(path, "rev-parse", "HEAD")

    def test_large_history_pause_and_cancel(self):
        first = self.commit_large(self.p, "中文 文件.bin")
        second = self.commit_large(self.p, "图片.png")
        run(self.p, "rm", "中文 文件.bin", "图片.png")
        run(self.p, "commit", "-m", "删除")
        head = run(self.p, "rev-parse", "HEAD")
        ok = self.batch_repo(self.base, self.root, "正常")
        (ok / "file").write_text("ok")
        self.w.rescan()
        self.wait()
        for answer in (None, "确认"):
            with patch("app.confirm", return_value=answer) as dlg:
                self.w.operate_mode("push", [self.p, ok])
                self.wait()
            self.assertIn("确认推送 1 个仓库", dlg.call_args.args[1])
            self.assertIn("不会自动改写历史", dlg.call_args.args[2])
            for text in (dlg.call_args.args[3], self._tree_detail(self.p), self.w.details.toPlainText()):
                for token in ("项目一", first, second, "中文 文件.bin", "图片.png", "10,485,761 字节", "Git LFS"):
                    self.assertIn(token, text)
            batch = self.w.batch_result
            self.assertEqual((batch.get_item(self.p).category, batch.get_item(self.p).stage), ("跳过", "预览阶段"))
            self.assertEqual((batch.preview_failed, batch.execution_failed), (0, 0))
            self.assertEqual(run(self.p, "rev-parse", "HEAD"), head)
            self.assertFalse(run(self.p, "ls-remote", "origin", "refs/heads/main"))
            if not answer:
                self.assertEqual(batch.status, "cancelled")
                self.assertFalse(app.inspect(ok).head)
        self.assertEqual(batch.get_item(ok).category, "成功")
        self.assertEqual(run(self.base / "正常.git", "show", "main:file"), "ok")

    def test_large_increment_modes_and_snapshot(self):
        self.commit_large(self.p, "已有.bin")
        run(self.p, "push", "origin", "main")
        exact = self.commit_large(self.p, "边界.bin", 10485760)
        self.w.rescan()
        self.wait()
        with patch("app.confirm", return_value="确认"):
            self.w.operate_mode("sync", [self.p])
            self.wait()
        self.assertEqual(run(self.base / "remote", "rev-parse", "main"), exact)
        head = self.commit_large(self.p, "边界.bin")
        self.w.rescan()
        self.wait()
        for mode in ("push", "sync", "sync_snapshot"):
            with patch("app.confirm") as dlg:
                self.w.operate_mode(mode, [self.p])
                self.wait()
                dlg.assert_not_called()
            self.assertEqual(self.w.batch_result.counts["跳过"], 1)
            self.assertIn(head, self._tree_detail(self.p))
            self.assertNotIn("已有.bin", self._tree_detail(self.p))
            self.assertEqual(app.inspect(self.p).head, head)
        (self.p / "未提交.bin").write_bytes(b"x" * 10485761)
        with patch("large_files.check_committed_large_files") as check, patch("app.confirm", return_value="保存"):
            self.w.operate_mode("snapshot", [self.p])
            self.wait()
            check.assert_not_called()
        self.assertEqual(run(self.p, "show", "HEAD:source"), "source")
        self.assertFalse(run(self.p, "ls-tree", "HEAD", "未提交.bin"))
        self.assertEqual(run(self.base / "remote", "rev-parse", "main"), exact)

    def test_large_check_failure_retry_pauses(self):
        head = self.commit_large(self.p, "超限.bin")
        self.w.rescan()
        self.wait()
        with patch("large_files.check_committed_large_files", side_effect=app.Stop("已提交大文件检查失败")):
            self.w.operate_mode("push", [self.p])
            self.wait()
        batch = self.w.batch_result
        self.assertEqual(batch.preview_failed, 1)
        with patch("app.confirm") as dlg:
            self.w.retry_failed_item(self.p)
            self.wait()
            dlg.assert_not_called()
        self.assertEqual(batch.counts["跳过"], 1)
        self.assertIn(head, self._tree_detail(self.p))
        self.assertFalse(self.w.result_center.retry_failed_button.isEnabled())
        self.assertFalse(run(self.p, "ls-remote", "origin", "refs/heads/main"))

    def test_large_recheck_after_snapshot(self):
        def check(repo, upstream):
            self.assertEqual(upstream, "")
            items = () if not repo.head else (
                app.large_files.LargeFile(repo.path, repo.head, "新文件.bin", 10485761),)
            return app.large_files.LargeFileReport(repo.path, items)

        with patch("large_files.check_committed_large_files", side_effect=check), patch("app.confirm", return_value="提交"):
            self.w.operate_mode("sync_snapshot", [self.p])
            self.wait()
        head = run(self.p, "rev-parse", "HEAD")
        result = self.w.batch_result.get_item(self.p)
        self.assertEqual((result.category, result.stage), ("失败", "执行阶段"))
        for token in (head, "已保留", "新文件.bin", "10,485,761 字节", "Git LFS"):
            self.assertIn(token, self._tree_detail(self.p))
        self.assertFalse(run(self.p, "ls-remote", "origin", "refs/heads/main"))

    def test_retry_mixed_batch_only_retries_failed(self):
        case = self.base / "retry-mixed-case"
        root = case / "代码"
        root.mkdir(parents=True)
        bad = self.batch_repo(case, root, "预览失败 仓", missing_remote=True)
        fail = self.batch_repo(case, root, "执行失败 仓")
        (fail / "change.txt").write_text("v1", encoding="utf-8")
        ok = self.batch_repo(case, root, "正常 仓")
        (ok / "ok.txt").write_text("ok", encoding="utf-8")
        noop = self.batch_repo(case, root, "已最新 仓")
        (noop / "done.txt").write_text("done", encoding="utf-8")
        run(noop, "add", "done.txt")
        run(noop, "commit", "-m", "base")
        run(noop, "push", "origin", "main")
        conflict = self.batch_repo(case, root, "冲突 仓")
        (conflict / "base.txt").write_text("base", encoding="utf-8")
        run(conflict, "add", "base.txt")
        run(conflict, "commit", "-m", "base")
        run(conflict, "push", "origin", "main")
        peer = case / "冲突-peer"
        run(case, "clone", "冲突 仓.git", str(peer))
        run(peer, "config", "user.name", "测试")
        run(peer, "config", "user.email", "gui@example.invalid")
        (peer / "base.txt").write_text("remote", encoding="utf-8")
        run(peer, "commit", "-am", "remote")
        run(peer, "push", "origin", "main")
        (conflict / "base.txt").write_text("local", encoding="utf-8")
        run(conflict, "commit", "-am", "local")
        paused = self.batch_repo(case, root, "暂停 仓")
        self.commit_large(paused, "历史.bin")
        self.open_workspace(root)

        def mutate():
            (fail / "change.txt").write_text("v2", encoding="utf-8")

        with self.accept_preview_with(mutate, "确认同步") as dlg:
            self.w.sync_snapshot_action.trigger()
            self.wait()
            dlg.assert_called_once()
        conflict_dlg = self.gui.activeModalWidget()
        self.assertIsInstance(conflict_dlg, QDialog)
        conflict_dlg.accept()
        batch = self.w.batch_result
        self.assertEqual((batch.mode, batch.status), ("sync_snapshot", "completed"))
        self.assertEqual(batch.total, 6)
        self.assertIn("本次同步共 4 个仓库未完成（预览失败 1 个，执行失败 2 个）（大文件暂停 1 个）",
                      self.w.details.toPlainText())
        self.assertEqual(batch.counts, {"成功": 1, "无需同步": 1, "跳过": 1, "冲突": 1, "失败": 2})
        self.assertEqual((batch.preview_failed, batch.execution_failed), (1, 2))
        self.assertEqual((batch.get_item(bad).category, batch.get_item(bad).stage), ("失败", "预览阶段"))
        self.assertEqual((batch.get_item(fail).category, batch.get_item(fail).stage), ("失败", "执行阶段"))
        self.assertEqual(batch.get_item(conflict).category, "冲突")
        self.assertTrue((conflict / ".git" / "MERGE_HEAD").exists())

        tree = self.w.result_center.tree
        self.assertEqual(tree.columnCount(), 6)
        self.assertEqual([tree.headerItem().text(i) for i in range(6)],
                         ["仓库", "分类", "阶段", "原因", "建议", "操作"])
        retry_button = self.w.result_center.retry_failed_button
        self.assertEqual(retry_button.text(), "仅重试失败仓库")
        self.assertTrue(retry_button.isEnabled())
        self.assertIn("可重试失败仓库 2 个", self.w.result_center.retry_hint_label.text())
        fail_top = self.result_item(fail)
        fail_retry = tree.itemWidget(fail_top, 5)
        self.assertIsNotNone(fail_retry)
        self.assertEqual(fail_retry.text(), "重试")
        self.assertTrue(fail_retry.isEnabled())
        self.assertIsNotNone(tree.itemWidget(self.result_item(bad), 5))
        conflict_top = self.result_item(conflict)
        self.assertIsNone(tree.itemWidget(conflict_top, 5))
        self.assertEqual(conflict_top.text(5), "需人工处理冲突")
        self.assertIn("不会自动重试", conflict_top.toolTip(5))
        ok_top = self.result_item(ok)
        self.assertIsNone(tree.itemWidget(ok_top, 5))
        self.assertEqual(ok_top.text(5), "")
        self.assertEqual(self.result_item(noop).text(5), "")

        ok_head, ok_remote = run(ok, "rev-parse", "HEAD"), run(case / "正常 仓.git", "rev-parse", "main")
        noop_head = run(noop, "rev-parse", "HEAD")
        noop_remote = run(case / "已最新 仓.git", "rev-parse", "main")
        conflict_head = run(conflict, "rev-parse", "HEAD")
        conflict_remote = run(case / "冲突 仓.git", "rev-parse", "main")

        run(case, "init", "--bare", "-b", "main", "预览失败 仓-missing.git")
        (bad / "fixed.txt").write_text("fixed", encoding="utf-8")
        self.w.select(False)
        with self.accept_preview_with(lambda: None, "确认同步") as dlg:
            retry_button.click()
            self.wait()
            dlg.assert_called_once()
        preview_text = dlg.call_args.args[3]
        self.assertIn("预览失败 仓", preview_text)
        self.assertIn("执行失败 仓", preview_text)
        self.assertNotIn("暂停 仓", preview_text)
        self.assertIsNone(tree.itemWidget(self.result_item(paused), 5))
        self.assertNotIn("正常 仓", preview_text)
        self.assertNotIn("已最新 仓", preview_text)
        self.assertNotIn("冲突 仓", preview_text)
        self.assertIs(self.w.batch_result, batch)
        self.assertEqual(batch.total, 6)
        self.assertEqual(batch.counts, {"成功": 3, "无需同步": 1, "跳过": 1, "冲突": 1, "失败": 0})
        self.assertEqual((batch.preview_failed, batch.execution_failed), (0, 1))
        self.assertEqual(
            self.w.result_center.summary_label.text(),
            "一键提交本地快照并同步 · 成功 3 个 · 无需同步 1 个 · 跳过 1 个 · 冲突 1 个 · 失败 0 个"
            " · 共 6 个仓库 · 预览失败 0 个 · 执行失败 1 个",
        )
        self.assertEqual(batch.get_item(bad).category, "成功")
        self.assertEqual(batch.get_item(fail).category, "成功")
        self.assertIn("已同步并核对", batch.get_item(fail).reason)
        self.assertEqual(run(case / "预览失败 仓-missing.git", "show", "main:fixed.txt"), "fixed")
        self.assertEqual(run(case / "执行失败 仓.git", "show", "main:change.txt"), "v2")
        self.assertEqual(run(ok, "rev-parse", "HEAD"), ok_head)
        self.assertEqual(run(case / "正常 仓.git", "rev-parse", "main"), ok_remote)
        self.assertEqual(run(noop, "rev-parse", "HEAD"), noop_head)
        self.assertEqual(run(case / "已最新 仓.git", "rev-parse", "main"), noop_remote)
        self.assertEqual(run(conflict, "rev-parse", "HEAD"), conflict_head)
        self.assertEqual(run(case / "冲突 仓.git", "rev-parse", "main"), conflict_remote)
        self.assertTrue((conflict / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(batch.get_item(conflict).category, "冲突")

        self.assertFalse(retry_button.isEnabled())
        self.assertIn("冲突仓库需先人工解决", self.w.result_center.retry_hint_label.text())
        self.assertIsNone(tree.itemWidget(self.result_item(conflict), 5))
        with patch.object(self.w, "warn") as warn:
            self.w.retry_failed_batches()
            self.w.retry_failed_item(conflict)
            self.assertEqual(warn.call_count, 2)
            self.assertIn("没有失败仓库可重试", warn.call_args_list[0].args[0])
            self.assertIn("合并冲突", warn.call_args_list[1].args[0])
            self.assertIsNone(self.w.worker)
        self.assertEqual(batch.counts["冲突"], 1)
        self.assertTrue((conflict / ".git" / "MERGE_HEAD").exists())

    def test_retry_single_item_preserves_original_mode(self):
        scenarios = {
            "snapshot": ("确认保存快照 1 个仓库", "确认保存快照"),
            "push": ("确认推送 1 个仓库", "确认提交并推送"),
            "sync": ("确认同步 1 个仓库", "确认同步"),
            "sync_snapshot": ("确认同步 1 个仓库", "确认同步"),
        }
        for mode, (title, action_text) in scenarios.items():
            with self.subTest(mode=mode):
                case = self.base / f"retry-mode-{mode}"
                root = case / "代码"
                root.mkdir(parents=True)
                target = self.batch_repo(case, root, "目标 仓", missing_remote=(mode != "snapshot"))
                other = self.batch_repo(case, root, "其他 仓")
                if mode == "snapshot":
                    (target / ".env").write_text("secret", encoding="utf-8")
                    run(target, "add", ".env")
                    (other / "change.txt").write_text("v1", encoding="utf-8")

                    def mutate():
                        (other / "change.txt").write_text("v2", encoding="utf-8")
                elif mode == "push":
                    (target / "target.txt").write_text("target", encoding="utf-8")
                    (other / "change.txt").write_text("v1", encoding="utf-8")

                    def mutate():
                        (other / "change.txt").write_text("v2", encoding="utf-8")
                elif mode == "sync":
                    (target / "ahead.txt").write_text("ahead", encoding="utf-8")
                    run(target, "add", "ahead.txt")
                    run(target, "commit", "-m", "本地领先")
                    (other / "ahead.txt").write_text("ahead", encoding="utf-8")
                    run(other, "add", "ahead.txt")
                    run(other, "commit", "-m", "本地领先")

                    def mutate():
                        (other / "staged.txt").write_text("staged", encoding="utf-8")
                        run(other, "add", "staged.txt")
                else:
                    (target / "target.txt").write_text("target", encoding="utf-8")
                    (other / "change.txt").write_text("v1", encoding="utf-8")

                    def mutate():
                        (other / "change.txt").write_text("v2", encoding="utf-8")
                self.open_workspace(root)
                with self.accept_preview_with(mutate, "确认同步") as dlg:
                    if mode == "snapshot":
                        self.w.snapshot_button.click()
                    elif mode == "push":
                        self.w.prepare()
                    elif mode == "sync":
                        self.w.synchronize()
                    else:
                        self.w.sync_snapshot_action.trigger()
                    self.wait()
                    dlg.assert_called_once()
                batch = self.w.batch_result
                self.assertEqual((batch.mode, batch.operation), (mode, app.MODE_OPERATIONS[mode]))
                self.assertEqual(batch.counts["失败"], 2)
                self.assertEqual(batch.get_item(target).category, "失败")
                self.assertEqual(batch.get_item(other).category, "失败")
                other_item = batch.get_item(other)
                other_reason = other_item.reason
                other_head = run(other, "rev-parse", "--verify", "-q", "HEAD", optional=True)
                total_before = batch.total
                target_head_before = run(target, "rev-parse", "--verify", "-q", "HEAD", optional=True)

                if mode == "snapshot":
                    run(target, "reset", "--", ".env")
                    (target / "fixed.txt").write_text("fixed", encoding="utf-8")
                elif mode == "push":
                    run(case, "init", "--bare", "-b", "main", "目标 仓-missing.git")
                elif mode == "sync":
                    run(case, "init", "--bare", "-b", "main", "目标 仓-missing.git")
                    (target / "unsaved.txt").write_text("unsaved", encoding="utf-8")
                else:
                    run(case, "init", "--bare", "-b", "main", "目标 仓-missing.git")

                top = self.result_item(target)
                retry_btn = self.w.result_center.tree.itemWidget(top, 5)
                self.assertIsNotNone(retry_btn)
                self.assertEqual(retry_btn.text(), "重试")
                with self.accept_preview_with(lambda: None, "确认同步") as retry_dlg:
                    retry_btn.click()
                    self.wait()
                    retry_dlg.assert_called_once()
                self.assertEqual(retry_dlg.call_args.args[1], title)
                self.assertEqual(retry_dlg.call_args.args[4], action_text)
                preview_text = retry_dlg.call_args.args[3]
                self.assertIn("目标 仓", preview_text)
                self.assertNotIn("其他 仓", preview_text)
                if mode == "snapshot":
                    self.assertIn("fixed.txt", preview_text)
                    self.assertIn(".env", preview_text)
                    self.assertIn("待保存 1 项", preview_text)
                elif mode == "push":
                    self.assertIn("target.txt", preview_text)
                    self.assertIn("已有 0 个待推提交", preview_text)
                elif mode == "sync":
                    self.assertIn("已有 1 个待推提交", preview_text)
                    self.assertIn("待拉取 0 个提交", preview_text)
                    self.assertNotIn("unsaved.txt", preview_text)
                else:
                    self.assertIn("target.txt", preview_text)
                    self.assertIn("已有 0 个待推提交", preview_text)
                    self.assertIn("待拉取 0 个提交", preview_text)
                self.assertIs(self.w.batch_result, batch)
                self.assertEqual((batch.mode, batch.operation), (mode, app.MODE_OPERATIONS[mode]))
                self.assertEqual(batch.total, total_before)
                self.assertIs(batch.get_item(other), other_item)
                self.assertEqual(batch.get_item(other).reason, other_reason)
                self.assertEqual(batch.get_item(other).category, "失败")
                target_item = batch.get_item(target)
                self.assertEqual((target_item.mode, target_item.category, target_item.stage),
                                 (mode, "成功", app.STAGE_BOTH))
                self.assertEqual(batch.counts["失败"], 1)
                self.assertEqual(batch.counts["成功"], 1)
                self.assertEqual((batch.preview_failed, batch.execution_failed), (0, 1))
                self.assertEqual(run(other, "rev-parse", "--verify", "-q", "HEAD", optional=True), other_head)
                self.assertFalse(run(case / "其他 仓.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))
                remote = case / ("目标 仓.git" if mode == "snapshot" else "目标 仓-missing.git")
                if mode == "snapshot":
                    self.assertEqual(run(target, "ls-tree", "--name-only", "HEAD"), "fixed.txt")
                    self.assertEqual((target / "fixed.txt").read_text(encoding="utf-8"), "fixed")
                    self.assertTrue((target / ".env").exists())
                    self.assertFalse(run(remote, "rev-parse", "--verify", "-q", "HEAD", optional=True))
                    self.assertNotEqual(run(target, "rev-parse", "HEAD"), target_head_before)
                elif mode == "push":
                    self.assertEqual(run(remote, "show", "main:target.txt"), "target")
                    self.assertNotEqual(run(target, "rev-parse", "HEAD"), target_head_before)
                elif mode == "sync":
                    self.assertEqual(run(remote, "show", "main:ahead.txt"), "ahead")
                    self.assertEqual(run(target, "rev-parse", "HEAD"), target_head_before)
                    self.assertNotIn("unsaved.txt", run(remote, "ls-tree", "--name-only", "main"))
                    self.assertIn("unsaved.txt", run(target, "status", "--porcelain"))
                else:
                    self.assertEqual(run(remote, "show", "main:target.txt"), "target")
                    self.assertNotEqual(run(target, "rev-parse", "HEAD"), target_head_before)

    def test_retry_cancel_unavailable_and_preview_conflict(self):
        case = self.base / "retry-cancel-case"
        root = case / "代码"
        root.mkdir(parents=True)
        bad1 = self.batch_repo(case, root, "消失 仓", missing_remote=True)
        bad2 = self.batch_repo(case, root, "忽略 仓", missing_remote=True)
        bad3 = self.batch_repo(case, root, "损坏 仓", missing_remote=True)
        ok = self.batch_repo(case, root, "正常 仓")
        (ok / "ok.txt").write_text("ok", encoding="utf-8")
        self.open_workspace(root)
        with patch("app.confirm", return_value="确认提交并推送") as dlg:
            self.w.prepare()
            self.wait()
            dlg.assert_called_once()
        batch = self.w.batch_result
        self.assertEqual(batch.total, 4)
        self.assertEqual(batch.counts, {"成功": 1, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 3})
        self.assertEqual((batch.preview_failed, batch.execution_failed), (3, 0))
        ok_item = batch.get_item(ok)
        ok_head = run(ok, "rev-parse", "HEAD")
        ok_remote = run(case / "正常 仓.git", "rev-parse", "main")
        items_before = list(batch.items)

        run(case, "init", "--bare", "-b", "main", "消失 仓-missing.git")
        (bad1 / "fixed.txt").write_text("fixed", encoding="utf-8")
        snapshot_before = (batch.counts.copy(), batch.preview_failed, batch.execution_failed,
                           batch.summary_text(), batch.get_item(bad1).reason)
        with patch("app.confirm", return_value=None) as dlg:
            self.w.retry_failed_batches()
            self.wait()
            dlg.assert_called_once()
            self.assertIn("消失 仓", dlg.call_args.args[3])
        self.assertIs(self.w.batch_result, batch)
        self.assertEqual(list(batch.items), items_before)
        self.assertEqual((batch.counts, batch.preview_failed, batch.execution_failed,
                          batch.summary_text(), batch.get_item(bad1).reason), snapshot_before)
        self.assertIn("已取消提交和推送", self.w.details.toPlainText())
        self.assertFalse(run(bad1, "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertFalse(run(case / "消失 仓-missing.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertIs(batch.get_item(ok), ok_item)

        self.w.ignore_project(bad2)
        self.wait()
        self.assertIn(bad2, self.w.ignored)
        self.assertNotIn(bad2, self.w.rows)
        remove_tree(bad1)
        remove_tree(bad3 / ".git")
        for path, expected_reason, expected_suggestion in [
            (bad1, "不存在", "重新扫描"),
            (bad2, "已被忽略", "恢复显示"),
            (bad3, "无法读取仓库状态", "确认仓库路径"),
        ]:
            with patch("app.confirm") as dlg:
                self.w.retry_failed_item(path)
                self.wait()
                dlg.assert_not_called()
            item = batch.get_item(path)
            self.assertEqual((item.category, item.stage), ("失败", "预览阶段"))
            self.assertTrue(item.preview_failed)
            self.assertFalse(item.execution_failed)
            self.assertIn(expected_reason, item.reason)
            self.assertIn(expected_suggestion, item.suggestion)
            self.assertIn("预览失败 ·", item.preview_result)
            self.assertIn("建议：", item.detail)
        self.assertIn("子模块、关联工作树、链接或仓库已移动", batch.get_item(bad3).preview_result)
        self.assertIs(batch.get_item(ok), ok_item)
        self.assertEqual(batch.total, 4)
        self.assertEqual(batch.counts["失败"], 3)
        self.assertEqual((run(ok, "rev-parse", "HEAD"), run(case / "正常 仓.git", "rev-parse", "main")),
                         (ok_head, ok_remote))
        self.w.select(True)
        self.assertIn(ok, self.w.selected())

        pcase = self.base / "retry-preview-conflict-case"
        proot = pcase / "代码"
        proot.mkdir(parents=True)
        conflict = self.batch_repo(pcase, proot, "待解决 仓", missing_remote=True)
        good = self.batch_repo(pcase, proot, "正常 仓")
        (good / "ok.txt").write_text("ok", encoding="utf-8")
        self.open_workspace(proot)
        with patch("app.confirm", return_value="确认提交并推送") as dlg:
            self.w.prepare()
            self.wait()
            dlg.assert_called_once()
        conflict_batch = self.w.batch_result
        self.assertEqual(conflict_batch.get_item(conflict).category, "失败")
        good_item = conflict_batch.get_item(good)
        (conflict / "base.txt").write_text("base", encoding="utf-8")
        run(conflict, "add", "base.txt")
        run(conflict, "commit", "-m", "base")
        run(conflict, "checkout", "-b", "other")
        (conflict / "base.txt").write_text("other", encoding="utf-8")
        run(conflict, "commit", "-am", "other")
        run(conflict, "checkout", "main")
        (conflict / "base.txt").write_text("local", encoding="utf-8")
        run(conflict, "commit", "-am", "local")
        run(conflict, "merge", "other", optional=True)
        self.assertTrue((conflict / ".git" / "MERGE_HEAD").exists())
        conflict_head = run(conflict, "rev-parse", "HEAD")
        with patch("app.confirm") as dlg:
            self.w.retry_failed_item(conflict)
            self.wait()
            dlg.assert_not_called()
        item = conflict_batch.get_item(conflict)
        self.assertEqual((item.category, item.stage), ("冲突", "预览阶段"))
        self.assertFalse(item.preview_failed)
        self.assertTrue(item.execution_failed)
        self.assertTrue("合并冲突" in item.reason or "合并待提交" in item.reason)
        self.assertIn("人工解决合并冲突", item.suggestion)
        self.assertIn("不会自动重试", item.suggestion)
        self.assertIn("冲突 ·", item.preview_result)
        self.assertIn("预览阶段", item.detail)
        self.assertTrue((conflict / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(run(conflict, "rev-parse", "HEAD"), conflict_head)
        self.assertIs(conflict_batch.get_item(good), good_item)
        top = self.result_item(conflict)
        self.assertIsNone(self.w.result_center.tree.itemWidget(top, 5))
        self.assertEqual(top.text(5), "需人工处理冲突")
        self.assertFalse(self.w.result_center.retry_failed_button.isEnabled())
        self.assertIn("冲突仓库需先人工解决", self.w.result_center.retry_hint_label.text())
        with patch.object(self.w, "warn") as warn:
            self.w.retry_failed_item(conflict)
            self.assertIn("合并冲突", warn.call_args.args[0])

        scase = self.base / "retry-skip-case"
        sroot = scase / "代码"
        sroot.mkdir(parents=True)
        skipped_fail = self.batch_repo(scase, sroot, "失败 仓", missing_remote=True)
        planned = self.batch_repo(scase, sroot, "计划 仓")
        (planned / "p.txt").write_text("p", encoding="utf-8")
        self.open_workspace(sroot)
        with patch("app.confirm", return_value=None) as dlg:
            self.w.sync_snapshot_action.trigger()
            self.wait()
            dlg.assert_called_once()
        skip_batch = self.w.batch_result
        self.assertEqual(skip_batch.counts,
                         {"成功": 0, "无需同步": 0, "跳过": 1, "冲突": 0, "失败": 1})
        skip_top = self.result_item(planned)
        self.assertEqual(skip_top.text(1), "跳过")
        self.assertIsNone(self.w.result_center.tree.itemWidget(skip_top, 5))
        with patch.object(self.w, "warn") as warn:
            self.w.retry_failed_item(planned)
            self.assertIn("仅失败仓库可以重试", warn.call_args.args[0])
            self.assertIsNone(self.w.worker)
        run(scase, "init", "--bare", "-b", "main", "失败 仓-missing.git")
        (skipped_fail / "fixed.txt").write_text("fixed", encoding="utf-8")
        with self.accept_preview_with(lambda: None, "确认同步") as dlg:
            self.w.retry_failed_batches()
            self.wait()
            dlg.assert_called_once()
        self.assertIn("失败 仓", dlg.call_args.args[3])
        self.assertNotIn("计划 仓", dlg.call_args.args[3])
        self.assertEqual(skip_batch.get_item(skipped_fail).category, "成功")
        self.assertEqual(skip_batch.get_item(planned).category, "跳过")
        self.assertEqual(skip_batch.counts,
                         {"成功": 1, "无需同步": 0, "跳过": 1, "冲突": 0, "失败": 0})
        self.assertEqual((planned / "p.txt").read_text(encoding="utf-8"), "p")
        self.assertFalse(run(planned, "rev-parse", "--verify", "-q", "HEAD", optional=True))
        self.assertFalse(run(scase / "计划 仓.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))

    def test_retry_ui_states_and_reentry(self):
        rc = self.w.result_center
        self.assertEqual(rc.tree.columnCount(), 6)
        self.assertFalse(rc.retry_failed_button.isEnabled())
        self.assertIn("批量操作结束后", rc.retry_hint_label.text())
        with patch.object(self.w, "warn") as warn:
            self.w.retry_failed_batches()
            warn.assert_called_once_with("当前没有可重试的批量结果")
            self.assertIsNone(self.w.worker)
        self.w.select(False)
        with patch.object(self.w, "warn"):
            self.w.prepare()
        self.assertEqual(self.w.batch_result.status, "empty")
        self.assertFalse(rc.retry_failed_button.isEnabled())
        self.assertEqual(rc.retry_hint_label.text(), "当前批次没有可重试的仓库")
        self.w.select(True)
        with patch("app.confirm", return_value="推送"):
            self.w.prepare()
            self.wait()
        self.assertEqual(self.w.batch_result.counts,
                         {"成功": 1, "无需同步": 0, "跳过": 0, "冲突": 0, "失败": 0})
        self.assertFalse(rc.retry_failed_button.isEnabled())
        self.assertEqual(rc.retry_hint_label.text(), "当前没有失败仓库可重试")
        self.assertIsNone(rc.tree.itemWidget(self.result_item(self.p), 5))
        with patch.object(self.w, "warn") as warn:
            self.w.retry_failed_batches()
            self.assertEqual(warn.call_args.args[0], "当前没有失败仓库可重试")
            self.w.retry_failed_item(self.p)
            self.assertIn("仅失败仓库可以重试", warn.call_args.args[0])
            self.assertIsNone(self.w.worker)

        case = self.base / "retry-reentry-case"
        root = case / "代码"
        root.mkdir(parents=True)
        bad1 = self.batch_repo(case, root, "失败 一", missing_remote=True)
        bad2 = self.batch_repo(case, root, "失败 二", missing_remote=True)
        good = self.batch_repo(case, root, "正常 仓")
        (good / "ok.txt").write_text("ok", encoding="utf-8")
        self.open_workspace(root)
        with patch("app.confirm", return_value="确认提交并推送"):
            self.w.prepare()
            self.wait()
        batch = self.w.batch_result
        self.assertEqual(batch.counts["失败"], 2)
        self.assertTrue(rc.retry_failed_button.isEnabled())
        self.assertIn("可重试失败仓库 2 个", rc.retry_hint_label.text())
        run(case, "init", "--bare", "-b", "main", "失败 一-missing.git")
        (bad1 / "fixed.txt").write_text("fixed", encoding="utf-8")
        run(case, "init", "--bare", "-b", "main", "失败 二-missing.git")
        (bad2 / "fixed2.txt").write_text("fixed2", encoding="utf-8")
        with patch.object(self.w, "warn") as warn:
            self.w.download_worker = object()
            try:
                self.w.retry_failed_batches()
                self.w.retry_failed_item(bad1)
            finally:
                self.w.download_worker = None
            self.assertEqual(warn.call_count, 2)
            self.assertIsNone(self.w.worker)
        self.assertEqual(batch.counts["失败"], 2)

        def confirm_and_reenter(*args, **kwargs):
            self.assertTrue(self.w.confirming)
            self.assertFalse(rc.retry_failed_button.isEnabled())
            self.assertIn("任务正在执行或等待确认", rc.retry_hint_label.text())
            with patch.object(self.w, "warn") as inner:
                self.w.retry_failed_batches()
                self.w.retry_failed_item(bad2)
                self.assertEqual(inner.call_count, 2)
                self.assertIn("任务仍在执行或等待确认", inner.call_args.args[0])
            return "确认提交并推送"

        bad1_btn = rc.tree.itemWidget(self.result_item(bad1), 5)
        with patch("app.confirm", side_effect=confirm_and_reenter) as dlg:
            bad1_btn.click()
            self.wait()
            dlg.assert_called_once()
        self.assertEqual(batch.get_item(bad1).category, "成功")
        self.assertEqual(batch.get_item(bad2).category, "失败")
        self.assertEqual(batch.counts["失败"], 1)

        bad2_btn = rc.tree.itemWidget(self.result_item(bad2), 5)
        with patch("app.confirm", return_value="确认提交并推送") as dlg:
            bad2_btn.click()
            self.assertIsNotNone(self.w.worker)
            self.assertFalse(rc.retry_failed_button.isEnabled())
            self.assertFalse(bad2_btn.isEnabled())
            with patch.object(self.w, "warn") as warn:
                self.w.retry_failed_batches()
                self.w.retry_failed_item(bad2)
                self.assertEqual(warn.call_count, 2)
                self.assertIn("任务仍在执行或等待确认", warn.call_args.args[0])
            self.assertEqual(dlg.call_count, 0)
            self.wait()
            dlg.assert_called_once()
        self.assertEqual(batch.counts["失败"], 0)
        self.assertEqual(batch.counts["成功"], 3)
        self.assertFalse(rc.retry_failed_button.isEnabled())
        self.assertEqual(rc.retry_hint_label.text(), "当前没有失败仓库可重试")

    def test_retry_idempotent_when_already_committed_or_pushed(self):
        case = self.base / "retry-idempotent-snapshot"
        root = case / "代码"
        root.mkdir(parents=True)
        snap = self.batch_repo(case, root, "快照 仓")
        (snap / "s.txt").write_text("v1", encoding="utf-8")
        self.open_workspace(root)

        def mutate_snap():
            (snap / "s.txt").write_text("v2", encoding="utf-8")

        with self.accept_preview_with(mutate_snap, "确认") as dlg:
            self.w.snapshot_button.click()
            self.wait()
            dlg.assert_called_once()
        snap_batch = self.w.batch_result
        self.assertEqual(snap_batch.counts["失败"], 1)
        run(snap, "add", "s.txt")
        run(snap, "commit", "-m", "手动提交")
        snap_head = run(snap, "rev-parse", "HEAD")
        snap_count = run(snap, "rev-list", "--count", "HEAD")
        with patch("app.confirm") as dlg:
            self.w.retry_failed_item(snap)
            self.wait()
            dlg.assert_not_called()
        item = snap_batch.get_item(snap)
        self.assertEqual((item.category, item.stage), ("无需同步", "预览阶段"))
        self.assertIn("无本地改动", item.reason)
        self.assertIn("没有可保存的本地改动", self.w.details.toPlainText())
        self.assertEqual(run(snap, "rev-parse", "HEAD"), snap_head)
        self.assertEqual(run(snap, "rev-list", "--count", "HEAD"), snap_count)
        self.assertFalse(run(case / "快照 仓.git", "rev-parse", "--verify", "-q", "HEAD", optional=True))

        case2 = self.base / "retry-idempotent-push"
        root2 = case2 / "代码"
        root2.mkdir(parents=True)
        push = self.batch_repo(case2, root2, "推送 仓")
        (push / "p.txt").write_text("v1", encoding="utf-8")
        self.open_workspace(root2)

        def mutate_push():
            (push / "p.txt").write_text("v2", encoding="utf-8")

        with self.accept_preview_with(mutate_push, "确认推送") as dlg:
            self.w.prepare()
            self.wait()
            dlg.assert_called_once()
        push_batch = self.w.batch_result
        self.assertEqual(push_batch.counts["失败"], 1)
        run(push, "add", "p.txt")
        run(push, "commit", "-m", "手动提交")
        run(push, "push", "origin", "main")
        push_head = run(push, "rev-parse", "HEAD")
        push_count = run(push, "rev-list", "--count", "HEAD")
        push_remote = run(case2 / "推送 仓.git", "rev-parse", "main")
        with patch("app.confirm") as dlg:
            self.w.retry_failed_item(push)
            self.wait()
            dlg.assert_not_called()
        item = push_batch.get_item(push)
        self.assertEqual((item.category, item.stage), ("无需同步", "预览阶段"))
        self.assertIn("无待提交内容", item.reason)
        self.assertIn("没有可推送的内容", self.w.details.toPlainText())
        self.assertEqual(run(push, "rev-parse", "HEAD"), push_head)
        self.assertEqual(run(push, "rev-list", "--count", "HEAD"), push_count)
        self.assertEqual(run(case2 / "推送 仓.git", "rev-parse", "main"), push_remote)


class CatalogLayout(unittest.TestCase):
    """目录显示区排版、分隔条记忆、旧布局恢复与多行路径复制测试。"""

    LONG_FOLDERS = (
        "前端项目组-客户管理系统-新代版本-2026年度重构",
        "后端服务组-数据同步与对账平台-内部资料",
        "移动端应用组-安卓与苹果双端发布仓库-长期维护",
        "硬件驱动与固件升级工具-测试验证资料目录",
        "人工智能模型推理服务-本地部署与评测脚本集合",
        "文档归档-产品需求说明书与交付验收材料汇总",
    )

    def setUp(self):
        self.gui = QApplication.instance() or QApplication([])
        self.gui.setStyle("Fusion")
        self.gui.setStyleSheet(app.CSS)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "代码工作区"
        self.root.mkdir()
        run(self.root, "init", "-b", "main")
        run(self.root, "config", "user.name", "测试")
        run(self.root, "config", "user.email", "gui@example.invalid")
        run(self.root, "remote", "add", "origin", "ssh://git@github.com/lidefender/code.git")
        (self.root / ".gitignore").write_text("/归档资料/\n", encoding="utf-8")
        (self.root / "README.md").write_text("workspace", encoding="utf-8")
        run(self.root, "add", "README.md", ".gitignore")
        run(self.root, "commit", "-m", "基础")
        for name in ("客户订单同步服务", "本地数据归档工具"):
            repo = self.root / name
            repo.mkdir()
            run(repo, "init", "-b", "main")
            run(repo, "config", "user.name", "测试")
            run(repo, "config", "user.email", "gui@example.invalid")
            (repo / "a.txt").write_text("a", encoding="utf-8")
            run(repo, "add", "a.txt")
            run(repo, "commit", "-m", "init")
        self.long_repo = (self.root / "业务线" /
                          "门店库存盘点系统-华东区域-2026年度升级迁移项目-客户现场实施与验收资料归档-华东华东华南分公司")
        self.long_repo.mkdir(parents=True)
        run(self.long_repo, "init", "-b", "main")
        run(self.long_repo, "config", "user.name", "测试")
        run(self.long_repo, "config", "user.email", "gui@example.invalid")
        (self.long_repo / "b.txt").write_text("b", encoding="utf-8")
        run(self.long_repo, "add", "b.txt")
        run(self.long_repo, "commit", "-m", "init")
        self.long_folders = []
        for name in self.LONG_FOLDERS:
            folder = self.root / name
            folder.mkdir()
            (folder / "占位.txt").write_text("x", encoding="utf-8")
            self.long_folders.append(folder)
        (self.root / "归档资料").mkdir()
        (self.root / "归档资料" / "历史说明.txt").write_text("x", encoding="utf-8")
        self.settings_path = self.base / "ui.ini"
        self.w = self.make_window()

    def settle(self, ms=60):
        deadline = time.monotonic() + ms / 1000.0
        while time.monotonic() < deadline:
            self.gui.processEvents()
            time.sleep(.005)

    def wait_window(self, win):
        deadline = time.monotonic() + 40
        while win.worker is not None and time.monotonic() < deadline:
            self.gui.processEvents()
            time.sleep(.005)
        self.assertIsNone(win.worker)
        self.settle(120)

    def make_window(self, width=1366, height=768, ini=None, initial=None):
        settings = QSettings(str(ini or self.settings_path), QSettings.IniFormat)
        if initial is None:
            initial = str(self.root)
        win = app.Window(initial, settings, plan_path=self.base / "scheduled.json",
                         scheduled_tick_ms=0)
        self.addCleanup(lambda: win.close() if win.isVisible() else None)
        win.resize(width, height)
        win.show()
        self.wait_window(win)
        return win

    def visible_rows(self, table):
        table.scrollToTop()
        self.gui.processEvents()
        height = table.viewport().height()
        rows = []
        for row in range(table.rowCount()):
            item = table.item(row, 0)
            if item is None:
                continue
            rect = table.visualItemRect(item)
            if rect.top() >= 0 and rect.bottom() < height:
                rows.append(row)
        return rows

    def assert_controls_usable(self, win):
        names = ("snapshot_button", "edit_rules_button", "rules_button", "sync_button",
                 "sync_menu_button", "ignored_button", "manage")
        for name in names:
            widget = getattr(win, name)
            self.assertTrue(widget.isVisible(), name)
            self.assertGreaterEqual(widget.height(), widget.sizeHint().height(), name)
            point = widget.mapTo(win, widget.rect().topLeft())
            self.assertGreaterEqual(point.x(), 0, name)
            self.assertGreaterEqual(point.y(), 0, name)
            self.assertLessEqual(point.x() + widget.width(), win.width(), name)
            self.assertLessEqual(point.y() + widget.height(), win.height(), name)
        for widget in win.controls.findChildren(QPushButton):
            if not widget.isVisible():
                continue
            self.assertGreaterEqual(widget.height(), widget.sizeHint().height() - 1, widget.text())
            point = widget.mapTo(win, widget.rect().topLeft())
            self.assertGreaterEqual(point.x(), 0, widget.text())
            self.assertGreaterEqual(point.y(), 0, widget.text())
            self.assertLessEqual(point.x() + widget.width(), win.width(), widget.text())
            self.assertLessEqual(point.y() + widget.height(), win.height(), widget.text())
        self.assertGreater(win.result_center.height(), 0)
        self.assertGreaterEqual(win.details.height(), 18)

    def assert_result_tree_shows_full_row(self, win):
        tree = win.result_center.tree
        tree.doItemsLayout()
        self.assertGreaterEqual(tree.topLevelItemCount(), 1)
        self.assertGreaterEqual(tree.viewport().height(), 1)
        top_heights = []
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            rect = tree.visualItemRect(item)
            self.assertGreater(rect.height(), 0)
            top_heights.append(rect.height())
        self.assertGreaterEqual(tree.viewport().height(), max(top_heights))
        first = tree.topLevelItem(0)
        first_rect = tree.visualItemRect(first)
        self.assertGreaterEqual(first_rect.top(), 0)
        self.assertLess(first_rect.bottom(), tree.viewport().height())
        return tree

    def assert_result_retry_row_usable(self, win, result_path):
        tree = win.result_center.tree
        target = None
        for index in range(tree.topLevelItemCount()):
            item = tree.topLevelItem(index)
            result = item.data(0, Qt.UserRole)
            if result is not None and result.path == result_path:
                target = item
                break
        self.assertIsNotNone(target, result_path)
        tree.scrollToItem(target)
        self.settle(30)
        viewport = tree.viewport()
        rect = tree.visualItemRect(target)
        self.assertGreaterEqual(rect.top(), 0)
        self.assertLess(rect.bottom(), viewport.height())
        button = tree.itemWidget(target, 5)
        self.assertIsNotNone(button)
        self.assertTrue(button.isVisible())
        self.assertTrue(button.isEnabled())
        point = button.mapTo(viewport, button.rect().topLeft())
        self.assertGreaterEqual(point.x(), 0)
        self.assertGreaterEqual(point.y(), 0)
        self.assertLessEqual(point.x() + button.width(), viewport.width())
        self.assertLessEqual(point.y() + button.height(), viewport.height())
        calls = []
        original = win.result_center.on_retry_item
        win.result_center.on_retry_item = lambda path: calls.append(path)
        try:
            QTest.mouseClick(button, Qt.LeftButton)
            self.settle(20)
        finally:
            win.result_center.on_retry_item = original
        self.assertEqual(calls, [result_path])
        child = target.child(0)
        self.assertIsNotNone(child)
        target.setExpanded(True)
        self.settle(30)
        self.assertTrue(target.isExpanded())
        tree.scrollToItem(child)
        self.settle(30)
        child_rect = tree.visualItemRect(child)
        self.assertGreater(child_rect.height(), 0)
        self.assertGreaterEqual(child_rect.top(), 0)
        self.assertLess(child_rect.top(), viewport.height())
        self.assertTrue(child.text(0).startswith("详情："))

    def test_default_layout_visible_rows_controls_and_catalog_bar(self):
        win = self.w
        for width, height, minimum in ((1366, 768, 5), (1920, 1080, 5), (800, 600, 3)):
            win.resize(width, height)
            self.settle(100)
            rows = self.visible_rows(win.table)
            self.assertGreaterEqual(len(rows), minimum, (width, height, rows))
            self.assertFalse(win.table.horizontalScrollBar().isVisible(), (width, height))
            self.assertGreaterEqual(win.catalog_splitter.handleWidth(), 6)
            self.assert_controls_usable(win)

        (self.root / "github-仓库地址.json").write_text(json.dumps({
            "alice": {"repositories": {
                "missing-one": "https://github.com/alice/missing-one",
                "missing-two": "https://github.com/alice/missing-two",
            }}
        }, ensure_ascii=False), encoding="utf-8")
        win.rescan()
        self.wait_window(win)
        self.assertTrue(win.catalog_bar.isVisible())
        items = []
        for index in range(3):
            items.append(app.RepoResult(
                path=win.root / f"失败仓库{index}", name=f"很长名字的失败仓库{index}",
                mode="push", operation="预览并推送", stage=app.STAGE_EXECUTE,
                category=app.RESULT_FAILED,
                reason="远端拒绝推送：权限不足或分支保护", suggestion="检查账号权限后重试",
                detail="详细原因", preview_failed=False, execution_failed=True))
        win._publish_batch_result(app.BatchResult(
            operation="预览并推送", mode="push", status="completed", items=items, root=win.root))
        self.settle(80)
        for width, height, minimum in ((1366, 768, 5), (800, 600, 3)):
            win.resize(width, height)
            self.settle(100)
            rows = self.visible_rows(win.table)
            self.assertGreaterEqual(len(rows), minimum, (width, height, rows))
            self.assertFalse(win.table.horizontalScrollBar().isVisible(), (width, height))
            self.assertTrue(win.result_center.retry_failed_button.isVisible())
            self.assertTrue(win.result_center.retry_failed_button.isEnabled())
            self.assert_controls_usable(win)
        win.resize(800, 600)
        self.settle(120)
        self.assert_result_tree_shows_full_row(win)
        self.assert_result_retry_row_usable(win, items[0].path)
        self.assertGreaterEqual(len(self.visible_rows(win.table)), 3)

    def test_result_tree_first_row_and_retry_visible_at_800x600(self):
        win = self.w
        items = [
            app.RepoResult(
                path=win.root / "result-success", name="成功仓库-客户订单同步服务",
                mode="push", operation="预览并推送", stage="执行阶段",
                category=app.RESULT_SUCCESS, reason="本地与远端一致",
                suggestion="无需操作", detail="执行成功", preview_failed=False,
                execution_failed=False),
            app.RepoResult(
                path=win.root / "result-skip", name="跳过仓库-移动端发布",
                mode="push", operation="预览并推送", stage="预览阶段",
                category=app.RESULT_SKIPPED, reason="工作区存在未保存改动",
                suggestion="先保存快照或提交后再同步", detail="跳过原因详情",
                preview_failed=False, execution_failed=False),
            app.RepoResult(
                path=win.root / "result-conflict", name="冲突仓库-数据同步平台",
                mode="push", operation="预览并推送", stage="执行阶段",
                category=app.RESULT_CONFLICT, reason="合并冲突：文件 README.md 与远端冲突",
                suggestion="在 VS Code 中打开并人工解决冲突后完成合并",
                detail="冲突文件：README.md", preview_failed=False,
                execution_failed=False),
            app.RepoResult(
                path=win.root / "result-failed", name="失败仓库-门店库存盘点系统",
                mode="push", operation="预览并推送", stage="执行阶段",
                category=app.RESULT_FAILED,
                reason="远端拒绝推送：权限不足或分支保护，需要核对账号与分支",
                suggestion="检查账号权限后重新预览并推送",
                detail="git push 输出：rejected non-fast-forward\n请手工处理后再试",
                preview_failed=False, execution_failed=True),
        ]
        win._publish_batch_result(app.BatchResult(
            operation="预览并推送", mode="push", status="completed",
            items=items, root=win.root))
        win.resize(800, 600)
        self.settle(150)
        tree = self.assert_result_tree_shows_full_row(win)
        self.assertFalse(tree.horizontalScrollBar().isVisible())
        self.assertGreaterEqual(len(self.visible_rows(win.table)), 3)
        self.assertFalse(win.table.horizontalScrollBar().isVisible())
        self.assert_controls_usable(win)
        self.assertTrue(win.result_center.retry_failed_button.isVisible())
        self.assertTrue(win.result_center.retry_failed_button.isEnabled())
        self.assert_result_retry_row_usable(win, win.root / "result-failed")
        self.assertGreaterEqual(len(self.visible_rows(win.table)), 3)
        self.assertGreaterEqual(win.details.viewport().height(),
                                QFontMetrics(win.details.font()).lineSpacing())

    def test_splitter_drag_persist_reopen_and_clamp(self):
        win = self.w
        win.resize(1366, 768)
        self.settle(100)
        splitter = win.catalog_splitter
        before = splitter.sizes()
        handle = splitter.handle(1)
        start = handle.rect().center()
        QTest.mousePress(handle, Qt.LeftButton, Qt.NoModifier, start)
        QTest.mouseMove(handle, start + QPoint(0, 60), 40)
        QTest.mouseRelease(handle, Qt.LeftButton, Qt.NoModifier, start + QPoint(0, 60))
        self.settle(320)
        after = splitter.sizes()
        self.assertGreater(after[0], before[0] + 20)
        raw = QSettings(str(self.settings_path), QSettings.IniFormat).value("catalog_layout_v1")
        self.assertIsNotNone(raw)
        saved = json.loads(raw)
        self.assertLessEqual(abs(saved["catalog_height"] - after[0]), 2)
        win.settings.setValue("key", "保持设置")
        win.settings.setValue("ignored_v1/自定义", "[\"/tmp/工具\"]")
        win.settings.sync()
        win.close()
        self.settle(50)

        reopened = self.make_window(1366, 768)
        self.assertLessEqual(abs(reopened.catalog_splitter.sizes()[0] - after[0]), 2)
        self.assertEqual(reopened.settings.value("key"), "保持设置")
        self.assertEqual(reopened.settings.value("ignored_v1/自定义"), "[\"/tmp/工具\"]")
        reopened.resize(1920, 1080)
        self.settle(120)
        self.assertLessEqual(abs(reopened.catalog_splitter.sizes()[0] - saved["catalog_height"]), 2)
        reopened.resize(800, 600)
        self.settle(120)
        self.assertGreaterEqual(len(self.visible_rows(reopened.table)), 3)
        self.assertGreaterEqual(reopened.lower_panel.height(), reopened.lower_panel.minimumHeight())
        reopened.resize(1366, 768)
        self.settle(120)
        self.assertLessEqual(abs(reopened.catalog_splitter.sizes()[0] - saved["catalog_height"]), 2)

        target = min(220, reopened.catalog_splitter.height() // 2)
        sizes = reopened.catalog_splitter.sizes()
        reopened.catalog_splitter.setSizes([target, max(1, sum(sizes) - target)])
        reopened._on_catalog_splitter_moved(0, 1)
        self.settle(320)
        shrunk = reopened.catalog_splitter.sizes()[0]
        reopened.close()
        self.settle(50)
        again = self.make_window(1366, 768)
        self.assertLessEqual(abs(again.catalog_splitter.sizes()[0] - shrunk), 4)

    def test_path_delegate_paint_applies_horizontal_cell_offset_and_hscroll(self):
        from PySide6.QtGui import QColor, QImage, QPainter
        from PySide6.QtWidgets import (QAbstractItemView, QStyle, QStyleOptionViewItem,
                                       QTableWidget, QTableWidgetItem)
        long_text = "业务线/" + self.long_repo.name

        def differs(first, second):
            return (abs(((first >> 16) & 0xFF) - ((second >> 16) & 0xFF)) > 24
                    or abs(((first >> 8) & 0xFF) - ((second >> 8) & 0xFF)) > 24
                    or abs((first & 0xFF) - (second & 0xFF)) > 24)

        def render_cell(delegate, table, index, rect, state):
            image = QImage(560, 120, QImage.Format_RGB32)
            image.fill(QColor(255, 255, 255))
            painter = QPainter(image)
            option = QStyleOptionViewItem()
            option.rect = rect
            option.state = state
            option.font = table.font()
            option.palette = table.palette()
            option.widget = table
            delegate.paint(painter, option, index)
            painter.end()
            return image

        table = QTableWidget(1, 1)
        self.addCleanup(table.close)
        table.setShowGrid(False)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.horizontalHeader().hide()
        table.verticalHeader().hide()
        table.horizontalHeader().setSectionResizeMode(0, app.QHeaderView.Interactive)
        table.setColumnWidth(0, 280)
        item = QTableWidgetItem(long_text)
        item.setCheckState(Qt.Checked)
        table.setItem(0, 0, item)
        delegate = app.PathWrapDelegate(table, minimum_height=38, vertical_padding=6)
        table.setItemDelegateForColumn(0, delegate)
        table.resize(360, 110)
        table.show()
        self.settle(60)
        index = table.model().index(0, 0)
        width, height, offset = 280, 44, 180
        option0 = QStyleOptionViewItem()
        option0.rect = QRect(0, 5, width, height)
        option0.font = table.font()
        option0.widget = table
        option1 = QStyleOptionViewItem(option0)
        option1.rect = QRect(offset, 5, width, height)
        self.assertEqual(delegate.sizeHint(option1, index), delegate.sizeHint(option0, index))
        states = (
            ("enabled", QStyle.State_Enabled),
            ("selected", QStyle.State_Enabled | QStyle.State_Selected),
            ("disabled", QStyle.State_None),
            ("hover", QStyle.State_Enabled | QStyle.State_MouseOver),
            ("focus", QStyle.State_Enabled | QStyle.State_HasFocus),
        )
        for name, state in states:
            base = render_cell(delegate, table, index, QRect(0, 5, width, height), state)
            shifted = render_cell(delegate, table, index, QRect(offset, 5, width, height), state)
            diff = sum(1 for y in range(5, 5 + height) for x in range(width)
                       if differs(base.pixel(x, y), shifted.pixel(x + offset, y)))
            self.assertEqual(diff, 0, name)
            scrolled = render_cell(delegate, table, index, QRect(-60, 5, width, height), state)
            diff = sum(1 for y in range(5, 5 + height) for x in range(width - 60)
                       if differs(base.pixel(x + 60, y), scrolled.pixel(x, y)))
            self.assertEqual(diff, 0, name)
        table.close()

        scroll_table = QTableWidget(1, 3)
        self.addCleanup(scroll_table.close)
        scroll_table.setShowGrid(False)
        scroll_table.setSelectionMode(QAbstractItemView.NoSelection)
        scroll_table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        scroll_table.horizontalHeader().hide()
        scroll_table.verticalHeader().hide()
        for column, column_width in ((0, 280), (1, 900), (2, 300)):
            scroll_table.horizontalHeader().setSectionResizeMode(
                column, app.QHeaderView.Interactive)
            scroll_table.setColumnWidth(column, column_width)
        scroll_item = QTableWidgetItem(long_text)
        scroll_item.setCheckState(Qt.Checked)
        scroll_table.setItem(0, 0, scroll_item)
        scroll_table.setItem(0, 1, QTableWidgetItem("分支 / 操作"))
        scroll_table.setItem(0, 2, QTableWidgetItem("其他"))
        scroll_table.setItemDelegateForColumn(
            0, app.PathWrapDelegate(scroll_table, minimum_height=38, vertical_padding=6))
        scroll_table.setRowHeight(0, 40)
        scroll_table.resize(500, 120)
        scroll_table.show()
        self.settle(60)
        scrollbar = scroll_table.horizontalScrollBar()
        self.assertTrue(scrollbar.isVisible())
        self.assertGreater(scrollbar.maximum(), 0)
        scrollbar.setValue(0)
        self.settle(30)
        base_image = scroll_table.viewport().grab().toImage()
        base_rect = scroll_table.visualRect(scroll_table.model().index(0, 0))
        scrollbar.setValue(60)
        self.settle(30)
        scrolled_image = scroll_table.viewport().grab().toImage()
        scrolled_rect = scroll_table.visualRect(scroll_table.model().index(0, 0))
        self.assertEqual(scrolled_rect.x(), base_rect.x() - 60)
        visible_width = min(scrolled_rect.x() + scrolled_rect.width(),
                            scrolled_image.width(), base_rect.width() - 60)
        self.assertGreater(visible_width, 0)
        row_height = min(base_rect.height(), scrolled_image.height())
        diff = sum(1 for y in range(row_height) for x in range(visible_width)
                   if differs(base_image.pixel(base_rect.x() + 60 + x, y),
                              scrolled_image.pixel(x, y)))
        self.assertEqual(diff, 0)
        scrollbar.setValue(scrollbar.maximum() // 2)
        self.settle(20)
        self.assertEqual(scrollbar.value(), scrollbar.maximum() // 2)
        scrollbar.setValue(scrollbar.maximum())
        self.settle(20)
        self.assertEqual(scrollbar.value(), scrollbar.maximum())
        scroll_table.close()

        win = self.w
        win.resize(1366, 768)
        self.settle(120)
        app_table = win.table
        long_row = next(row for row in range(app_table.rowCount())
                        if self.long_repo.name in app_table.item(row, 0).text())
        original_mode = app_table.horizontalScrollMode()
        original_width = app_table.columnWidth(1)
        app_table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        app_table.horizontalHeader().setSectionResizeMode(1, app.QHeaderView.Interactive)
        app_table.setColumnWidth(1, original_width + app_table.viewport().width() + 160)
        self.settle(120)
        app_scrollbar = app_table.horizontalScrollBar()
        self.assertTrue(app_scrollbar.isVisible())
        self.assertGreater(app_scrollbar.maximum(), 0)
        app_scrollbar.setValue(app_scrollbar.maximum() // 2)
        self.settle(60)
        self.assertEqual(app_scrollbar.value(), app_scrollbar.maximum() // 2)
        app_scrollbar.setValue(app_scrollbar.maximum())
        self.settle(60)
        self.assertEqual(app_scrollbar.value(), app_scrollbar.maximum())
        self.assertEqual(app_table.item(long_row, 0).toolTip(), str(self.long_repo))
        app_scrollbar.setValue(0)
        app_table.setColumnWidth(1, original_width)
        app_table.setHorizontalScrollMode(original_mode)
        self.settle(120)

    def test_old_tiny_saved_layout_auto_recovers_default(self):
        one_row = json.dumps({"version": 1, "catalog_height": 60,
                              "row_height": 38, "dpi_scale": 1.0})
        cases = [
            ("invalid_json", {"catalog_layout_v1": "{not json"}),
            ("zero", {"catalog_layout_v1": json.dumps(
                {"version": 1, "catalog_height": 0, "row_height": 38, "dpi_scale": 1.0})}),
            ("negative", {"catalog_layout_v1": json.dumps(
                {"version": 1, "catalog_height": -80, "row_height": 38, "dpi_scale": 1.0})}),
            ("bool", {"catalog_layout_v1": json.dumps(
                {"version": 1, "catalog_height": True, "row_height": 38, "dpi_scale": 1.0})}),
            ("huge", {"catalog_layout_v1": json.dumps(
                {"version": 1, "catalog_height": 100000, "row_height": 38, "dpi_scale": 1.0})}),
            ("missing_fields", {"catalog_layout_v1": json.dumps(
                {"version": 1, "catalog_height": 300, "dpi_scale": 1.0})}),
            ("row_height_zero", {"catalog_layout_v1": json.dumps(
                {"version": 1, "catalog_height": 300, "row_height": 0, "dpi_scale": 1.0})}),
            ("one_row_new", {"catalog_layout_v1": one_row}),
            ("legacy_one", {"catalog_height": "1"}),
            ("legacy_negative", {"catalog_height": "-20"}),
            ("legacy_bad", {"catalog_height": "bad"}),
            ("legacy_list", {"catalog_height": "[1, 100]"}),
            # 旧版 2x DPI 下仅 1 行高度（60px 物理→30–60px 逻辑，远小于各平台
            # 最小 3 行高度），避免依赖离屏宿主 DPR 恰好为 1 或 2。
            ("old_dpi_small", {"catalog_layout_v1": json.dumps(
                {"catalog_height": 60, "dpi_scale": 2.0})}),
        ]
        for name, values in cases:
            ini = self.base / f"case-{name}.ini"
            settings = QSettings(str(ini), QSettings.IniFormat)
            settings.setValue("root", str(self.root))
            settings.setValue("key", "保留密钥")
            for key, value in values.items():
                settings.setValue(key, value)
            settings.sync()
            win = self.make_window(1366, 768, ini=ini, initial="")
            if name == "old_dpi_small":
                min_rows = win._catalog_rows_height(win.CATALOG_MIN_ROWS)
                self.assertLess(60 * 1.0 / 2.0, min_rows)
                self.assertLess(60 * 2.0 / 2.0, min_rows)
            self.assertIsNone(win._catalog_saved_layout, name)
            self.assertGreaterEqual(len(self.visible_rows(win.table)), 5, name)
            win.close()
            self.settle(30)
            after = QSettings(str(ini), QSettings.IniFormat)
            self.assertEqual(after.value("root"), str(self.root), name)
            self.assertEqual(after.value("key"), "保留密钥", name)

        self.assertIsNotNone(self.w._parse_saved_catalog_layout(
            json.dumps({"version": 1, "catalog_height": 300,
                        "row_height": 38, "dpi_scale": 1.0})))
        for raw in ("NaN", "[]", "{}", '{"version":1,"catalog_height":NaN,'
                    '"row_height":38,"dpi_scale":1.0}', None, 123, True):
            self.assertIsNone(self.w._parse_saved_catalog_layout(raw))

    def test_saved_layout_scales_with_row_height_and_dpi(self):
        scaled = self.base / "scaled.ini"
        settings = QSettings(str(scaled), QSettings.IniFormat)
        settings.setValue("root", str(self.root))
        settings.setValue("catalog_layout_v1", json.dumps({
            "version": 1, "catalog_height": 150, "row_height": 19, "dpi_scale": 1.0}))
        settings.sync()
        win = self.make_window(1366, 768, ini=scaled, initial="")
        self.assertGreaterEqual(win.catalog_splitter.sizes()[0], 290)
        self.assertGreaterEqual(len(self.visible_rows(win.table)), 5)
        win.resize(800, 600)
        self.settle(120)
        self.assertGreaterEqual(len(self.visible_rows(win.table)), 3)
        self.assertGreaterEqual(win.lower_panel.height(), win.lower_panel.minimumHeight())
        win.close()
        self.settle(30)

        tiny_dpi = self.base / "tiny-dpi.ini"
        settings = QSettings(str(tiny_dpi), QSettings.IniFormat)
        settings.setValue("root", str(self.root))
        settings.setValue("catalog_layout_v1", json.dumps({
            "version": 1, "catalog_height": 150, "row_height": 76, "dpi_scale": 2.0}))
        settings.sync()
        win = self.make_window(1366, 768, ini=tiny_dpi, initial="")
        self.assertIsNone(win._catalog_saved_layout)
        self.assertGreaterEqual(len(self.visible_rows(win.table)), 5)

    def test_worst_case_long_paths_keep_minimum_visible_rows(self):
        folders = (
            "前端项目组-客户管理系统-新代版本-2026年度重构-移动端与桌面端联合交付验收归档资料完整目录-华东华东华南分公司",
            "后端服务组-数据同步与对账平台-内部资料-跨区域多租户迁移演练与回归验证记录长期保存汇总目录-第一至第四季度",
            "移动端应用组-安卓与苹果双端发布仓库-长期维护-应用商店审核合规材料与版本发布记录归档目录-全量历史版本",
            "硬件驱动与固件升级工具-测试验证资料目录-产线烧录批量校准记录与现场问题跟踪文档完整汇总-含签名与校验记录",
            "人工智能模型推理服务-本地部署与评测脚本集合-模型权重校验与性能对比实验报告长期归档目录-多硬件平台结果",
            "文档归档-产品需求说明书与交付验收材料汇总-跨年度版本变更审批单与客户签字确认扫描件目录-最终归档版本",
        )
        case = self.base / "worst-case"
        root = case / "代码工作区"
        root.mkdir(parents=True)
        run(root, "init", "-b", "main")
        run(root, "config", "user.name", "测试")
        run(root, "config", "user.email", "gui@example.invalid")
        run(root, "remote", "add", "origin", "ssh://git@github.com/lidefender/code.git")
        (root / "README.md").write_text("workspace", encoding="utf-8")
        run(root, "add", "README.md")
        run(root, "commit", "-m", "基础")
        nested = (root / "业务线" /
                  "门店库存盘点系统-华东区域-2026年度升级迁移项目-客户现场实施与验收资料归档-最终交付版")
        nested.mkdir(parents=True)
        (root / "业务线" / ".keep").write_text("x", encoding="utf-8")
        run(root, "add", "业务线/.keep")
        run(root, "commit", "-m", "业务线")
        for repo in (nested, root / "客户订单同步服务-华东区域-2026年度升级迁移项目-客户现场实施与验收资料归档"):
            repo.mkdir(parents=True, exist_ok=True)
            run(repo, "init", "-b", "main")
            run(repo, "config", "user.name", "测试")
            run(repo, "config", "user.email", "gui@example.invalid")
            (repo / "a.txt").write_text("a", encoding="utf-8")
            run(repo, "add", "a.txt")
            run(repo, "commit", "-m", "init")
        folder_paths = []
        for name in folders:
            folder = root / name
            folder.mkdir()
            (folder / "占位.txt").write_text("x", encoding="utf-8")
            folder_paths.append(folder)

        win = self.make_window(1366, 768, ini=case / "ui.ini", initial=str(root))
        table = win.table
        metrics = QFontMetrics(table.font())
        single_baseline = table.rowHeight(win.rows[win.root])
        max_two_line = max(single_baseline + 2, 2 * metrics.lineSpacing() + 8)
        folder_rows = sorted(win.folders[path] for path in folder_paths if path in win.folders)
        self.assertGreaterEqual(len(folder_rows), 6)
        longest_run = current_run = 1
        for previous, current in zip(folder_rows, folder_rows[1:]):
            current_run = current_run + 1 if current == previous + 1 else 1
            longest_run = max(longest_run, current_run)
        self.assertGreaterEqual(longest_run, 4)
        for row in folder_rows:
            self.assertGreater(table.rowHeight(row), single_baseline)
            self.assertGreaterEqual(table.rowHeight(row), 2 * metrics.lineSpacing())
            self.assertLessEqual(table.rowHeight(row), max_two_line)
        text = table.item(folder_rows[0], 0).text()
        width = max(80, table.columnWidth(0) - 40)
        self.assertGreater(win._path_delegate.natural_lines(text, table.font(), width), 2)

        for width, height, minimum in ((1366, 768, 5), (1920, 1080, 5), (800, 600, 3)):
            win.resize(width, height)
            self.settle(120)
            rows = self.visible_rows(table)
            self.assertGreaterEqual(len(rows), minimum, (width, height, rows))
            self.assertFalse(table.horizontalScrollBar().isVisible(), (width, height))
            self.assert_controls_usable(win)

        (root / "github-仓库地址.json").write_text(json.dumps({
            "alice": {"repositories": {
                "missing-one": "https://github.com/alice/missing-one",
            }}
        }, ensure_ascii=False), encoding="utf-8")
        win.rescan()
        self.wait_window(win)
        self.assertTrue(win.catalog_bar.isVisible())
        failed = app.RepoResult(
            path=root / "失败仓库", name="很长名字的失败仓库", mode="push",
            operation="预览并推送", stage=app.STAGE_EXECUTE, category=app.RESULT_FAILED,
            reason="远端拒绝推送：权限不足或分支保护", suggestion="检查账号权限后重试",
            detail="详细原因", preview_failed=False, execution_failed=True)
        win._publish_batch_result(app.BatchResult(
            operation="预览并推送", mode="push", status="completed", items=[failed], root=root))
        self.settle(100)
        for width, height, minimum in ((1366, 768, 5), (800, 600, 3)):
            win.resize(width, height)
            self.settle(120)
            rows = self.visible_rows(table)
            self.assertGreaterEqual(len(rows), minimum, (width, height, rows))
            self.assertFalse(table.horizontalScrollBar().isVisible(), (width, height))
            self.assertTrue(win.result_center.retry_failed_button.isVisible())
            self.assert_controls_usable(win)

        win.resize(800, 600)
        self.settle(120)
        self.assert_result_tree_shows_full_row(win)
        self.assert_result_retry_row_usable(win, failed.path)
        self.assertGreaterEqual(len(self.visible_rows(win.table)), 3)
        self.assert_controls_usable(win)
        self.assertGreaterEqual(win.details.viewport().height(),
                                QFontMetrics(win.details.font()).lineSpacing())

        folder = next(path for path in folder_paths if path in win.folders)
        folder_row = win.folders[folder]
        self.assertEqual(table.item(folder_row, 0).toolTip(), str(folder))
        shown = win._path_delegate.display_text(table.item(folder_row, 0).text(), table.font(), 120)
        self.assertTrue(shown.endswith("…"))
        self.assertLess(len(shown), len(folder.name))
        menu = win._build_row_menu(folder_row)
        actions = {action.text(): action for action in menu.actions() if action.text()}
        self.assertTrue(actions["复制完整路径"].isEnabled())
        self.gui.clipboard().clear()
        actions["复制完整路径"].trigger()
        self.assertEqual(self.gui.clipboard().text(), str(folder))
        menu.deleteLater()
        table.selectRow(folder_row)
        table.setCurrentCell(folder_row, 0)
        self.settle(20)
        QTest.keyClick(table, Qt.Key_C, Qt.ControlModifier)
        self.settle(20)
        self.assertEqual(self.gui.clipboard().text(), str(folder))

    def test_multiline_chinese_paths_tooltip_and_full_copy(self):
        win = self.w
        win.resize(1366, 768)
        self.settle(100)
        table = win.table
        long_row = next(row for row in range(table.rowCount())
                        if self.long_repo.name in table.item(row, 0).text())
        metrics = QFontMetrics(table.font())
        single_baseline = table.rowHeight(win.rows[win.root])
        max_two_line = max(single_baseline + 2, 2 * metrics.lineSpacing() + 8)
        long_text = table.item(long_row, 0).text()
        width = max(80, table.columnWidth(0) - 40)
        self.assertGreaterEqual(win._path_delegate.natural_lines(long_text, table.font(), width), 2)
        self.assertGreater(table.rowHeight(long_row), single_baseline)
        self.assertGreaterEqual(table.rowHeight(long_row), 2 * metrics.lineSpacing())
        self.assertLessEqual(table.rowHeight(long_row), max_two_line)
        # 模拟 Windows 等行距较小字体：两行换行行高仍必须大于单行基准。
        from PySide6.QtGui import QFont
        from PySide6.QtWidgets import QStyleOptionViewItem
        index = table.model().index(long_row, 0)
        option = QStyleOptionViewItem()
        option.font = QFont(table.font())
        option.font.setPixelSize(8)
        option.rect = table.visualRect(index)
        path_delegate = win._path_delegate
        compact_hint = path_delegate.sizeHint(option, index)
        compact_metrics = QFontMetrics(option.font)
        compact_single = max(path_delegate.minimum_height,
                             compact_metrics.lineSpacing() + path_delegate.vertical_padding)
        self.assertGreater(compact_hint.height(), compact_single)
        self.assertEqual(table.item(long_row, 0).text(), "业务线/" + self.long_repo.name)
        self.assertEqual(table.item(long_row, 0).toolTip(), str(self.long_repo))
        self.assertEqual(table.item(win.rows[win.root], 0).toolTip(), str(win.root))
        folder = next(path for path in self.long_folders if path in win.folders)
        self.assertEqual(table.item(win.folders[folder], 0).toolTip(), str(folder))

        for row, path in ((long_row, self.long_repo),
                          (win.rows[win.root], win.root),
                          (win.folders[folder], folder)):
            menu = win._build_row_menu(row)
            actions = {action.text(): action for action in menu.actions() if action.text()}
            self.assertTrue(actions["复制完整路径"].isEnabled())
            self.gui.clipboard().clear()
            actions["复制完整路径"].trigger()
            self.assertEqual(self.gui.clipboard().text(), str(path))
            menu.deleteLater()

        table.selectRow(long_row)
        table.setCurrentCell(long_row, 0)
        self.settle(20)
        QTest.keyClick(table, Qt.Key_C, Qt.ControlModifier)
        self.settle(20)
        self.assertEqual(self.gui.clipboard().text(), str(self.long_repo))

        win.key.setText("原文本")
        win.key.selectAll()
        self.settle(20)
        QTest.keyClick(win.key, Qt.Key_C, Qt.ControlModifier)
        self.settle(20)
        self.assertEqual(self.gui.clipboard().text(), "原文本")

        delegate = win._path_delegate
        shown = delegate.display_text(long_text, table.font(), 120)
        self.assertTrue(shown.endswith("…"))
        self.assertLess(len(shown), len(long_text))
        self.assertLessEqual(delegate.natural_lines(shown, table.font(), 120), 2)

        header = table.horizontalHeader()
        header.setSectionResizeMode(0, app.QHeaderView.Interactive)
        table.setColumnWidth(0, 140)
        self.settle(100)
        self.assertGreater(table.rowHeight(long_row), single_baseline)
        self.assertGreaterEqual(table.rowHeight(long_row), 2 * metrics.lineSpacing())
        self.assertLessEqual(table.rowHeight(long_row), max_two_line)
        header.setSectionResizeMode(0, app.QHeaderView.Stretch)
        header.setSectionResizeMode(4, app.QHeaderView.Stretch)
        self.settle(100)

        (self.root / "github-仓库地址.json").write_text(json.dumps({
            "alice": {
                "repositories": {"missing_child": "https://github.com/alice/missing_child",
                                 "missing_ext": "https://github.com/alice/missing_ext"},
                "locations": {"missing_ext": "external"},
            }
        }), encoding="utf-8")
        win.rescan()
        self.wait_window(win)
        child_path = self.root / "missing_child"
        child_menu = win._build_row_menu(win.catalog_rows[child_path])
        child_actions = {action.text(): action for action in child_menu.actions() if action.text()}
        self.assertTrue(child_actions["复制完整路径"].isEnabled())
        self.gui.clipboard().clear()
        child_actions["复制完整路径"].trigger()
        self.assertEqual(self.gui.clipboard().text(), str(child_path))
        child_menu.deleteLater()
        missing_entry = next(key for key in win.catalog_rows if not isinstance(key, Path))
        entry_menu = win._build_row_menu(win.catalog_rows[missing_entry])
        entry_actions = {action.text(): action for action in entry_menu.actions() if action.text()}
        self.assertFalse(entry_actions["复制完整路径"].isEnabled())
        entry_menu.deleteLater()

        root_item = table.item(win.rows[win.root], 0)
        before_state = root_item.checkState()
        rect = table.visualItemRect(root_item)
        QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.NoModifier,
                         QPoint(rect.left() + 10, rect.center().y()))
        self.settle(30)
        self.assertNotEqual(root_item.checkState(), before_state)
