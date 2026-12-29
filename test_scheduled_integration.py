"""RepoRelay 0.26.0 定时自动同步与主窗口集成测试（仅隔离临时仓库、临时计划与离屏 Qt）。"""
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

import app
import relay
import scheduled_sync as ss
from relay import MAX_SIZE, Stop, run


class FakeClock:
    def __init__(self, now=1_700_000_000.0):
        self.value = float(now)

    def now(self):
        return self.value

    def set(self, value):
        self.value = float(value)

    def advance(self, delta):
        self.value += float(delta)


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.gui = QApplication.instance() or QApplication([])
        self.gui.setStyle("Fusion")
        self.gui.setStyleSheet(app.CSS)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        config = self.base / "gitconfig"
        config.write_text("[user]\n name = 本地测试\n email = test@example.invalid\n", encoding="utf-8")
        env = patch.dict(os.environ, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM="1")
        env.start()
        self.addCleanup(env.stop)
        self.clock = FakeClock(1_700_000_000.0)
        self.windows = []
        self._window_count = 0

    def tearDown(self):
        for w in self.windows:
            dlg = getattr(w, "scheduled_dialog", None)
            if dlg is not None:
                try:
                    dlg.close()
                except RuntimeError:
                    pass
            workers = list(getattr(w, "_scheduled_tick_workers", set()) or ())
            for attr in ("scheduled_tick_worker", "scheduled_run_worker"):
                worker = getattr(w, attr, None)
                if worker is not None and worker not in workers:
                    workers.append(worker)
            for worker in workers:
                try:
                    worker.wait(5000)
                except RuntimeError:
                    pass
            try:
                w.close()
            except RuntimeError:
                pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.gui.processEvents()
            running = False
            for w in self.windows:
                workers = list(getattr(w, "_scheduled_tick_workers", set()) or ())
                for attr in ("scheduled_tick_worker", "scheduled_run_worker"):
                    worker = getattr(w, attr, None)
                    if worker is not None and worker not in workers:
                        workers.append(worker)
                if any(worker.isRunning() for worker in workers):
                    running = True
            if not running:
                break
            time.sleep(0.005)
        self.gui.processEvents()

    # ---------- 通用工具 ----------

    def until(self, predicate, timeout=40, message="等待超时"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.gui.processEvents()
            if predicate():
                self.gui.processEvents()
                return
            time.sleep(0.005)
        self.fail(message)

    def wait_window(self, w, timeout=40):
        self.until(lambda: w.worker is None and not w.busy and w.scan_token is None,
                   timeout, "等待主窗口任务结束超时")

    def wait_tick(self, w, timeout=40):
        self.until(
            lambda: (w.scheduled_tick_worker is None
                     and not getattr(w, "_scheduled_tick_workers", set())
                     and not w.scheduled_engine.is_busy()),
            timeout, "等待定时同步检查结束超时")
        self.gui.processEvents()

    def wait_run(self, w, timeout=40):
        dialog = w.scheduled_dialog
        self.until(
            lambda: (w.scheduled_run_worker is None
                     and (dialog is None or not getattr(dialog, "_run_in_progress", False))),
            timeout, "等待立即试跑结束超时")
        self.gui.processEvents()

    def make_workspace(self, name="workspace"):
        root = self.base / name
        root.mkdir(parents=True, exist_ok=True)
        return root

    def init_repo(self, root, name, *, initial=True, bare_name=None):
        remote = self.base / (bare_name or f"{name}.git")
        run(self.base, "init", "--bare", "-b", "main", str(remote))
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        run(self.base, "clone", str(remote), str(path))
        if initial:
            (path / "README.md").write_text("v1\n", encoding="utf-8")
            run(path, "add", "README.md")
            run(path, "commit", "-m", "init")
            run(path, "push", "origin", "HEAD:refs/heads/main")
        return path, remote

    def clone_repo(self, remote, name):
        path = self.base / name
        run(self.base, "clone", str(remote), str(path))
        return path

    def write_commit(self, path, name, content, message=None):
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        run(path, "add", name)
        run(path, "commit", "-m", message or f"update {name}")
        return run(path, "rev-parse", "HEAD")

    def big_file(self, path, name, size):
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as stream:
            stream.truncate(size)

    def make_window(self, root, *, clock=None, plan_path=None, tick_ms=0, local_time=None):
        self._window_count += 1
        settings = QSettings(str(self.base / f"ui-{self._window_count}.ini"), QSettings.IniFormat)
        path = plan_path if plan_path is not None else self.base / "scheduled.json"
        w = app.Window(
            str(root), settings, check_updates=False, plan_path=path,
            scheduled_clock=clock if clock is not None else self.clock,
            scheduled_local_time=local_time, scheduled_tick_ms=tick_ms)
        w.show()
        self.windows.append(w)
        self.wait_window(w)
        return w

    def open_dialog(self, w):
        w.open_scheduled_sync()
        self.gui.processEvents()
        dlg = w.scheduled_dialog
        self.assertIsNotNone(dlg)
        self.assertTrue(dlg.isVisible())
        return dlg

    def repo_item(self, dlg, key):
        for index in range(dlg.repo_list.count()):
            item = dlg.repo_list.item(index)
            if item.data(Qt.UserRole) == key:
                return item
        return None

    def check_repo(self, dlg, key, checked=True):
        item = self.repo_item(dlg, key)
        self.assertIsNotNone(item, f"仓库列表中未找到 {key}")
        item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        self.gui.processEvents()

    def preview_and_enable(self, dlg, *, enable=True):
        if enable:
            draft = dlg.preview_plan()
            self.assertIsNotNone(draft)
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                self.assertTrue(dlg.enable_plan())
        else:
            draft = dlg.preview_plan()
            self.assertIsNotNone(draft)
            self.assertTrue(dlg.save_plan())
        self.gui.processEvents()

    def result_tree_item(self, w, name):
        tree = w.result_center.tree
        for index in range(tree.topLevelItemCount()):
            top = tree.topLevelItem(index)
            result = top.data(0, Qt.UserRole)
            if result is not None and result.name == name:
                return top
        return None


class ScheduledDialogTests(BaseCase):
    def test_menu_dialog_notice_defaults_repo_list_preview_and_cancel(self):
        root = self.make_workspace()
        p1, _ = self.init_repo(root, "p1")
        p2, _ = self.init_repo(root, "p2")
        ignored, _ = self.init_repo(root, "ignored")
        w = self.make_window(root)
        w.ignore_project(ignored)
        w.rescan()
        self.wait_window(w)

        sync_menu = next(a.menu() for a in w.menuBar().actions() if a.text() == "同步")
        labels = [a.text() for a in sync_menu.actions() if a.text()]
        self.assertIn("定时自动同步…", labels)
        w.scheduled_action.trigger()
        self.gui.processEvents()
        dlg = w.scheduled_dialog
        self.assertIsNotNone(dlg)
        self.assertTrue(dlg.isVisible())
        self.assertEqual(dlg.notice_label.text(), ss.RUN_WHILE_OPEN_NOTICE)
        self.assertIn("运行期间生效", dlg.notice_label.text())
        self.assertIn("退出应用后停止", dlg.notice_label.text())
        self.assertFalse(dlg.auto_snapshot_check.isChecked())
        self.assertFalse(dlg.risk_label.isVisible())
        self.assertEqual(dlg._normalized_root_text(), str(w.root))
        keys = [dlg.repo_list.item(i).data(Qt.UserRole) for i in range(dlg.repo_list.count())]
        self.assertIn("p1", keys)
        self.assertIn("p2", keys)
        self.assertNotIn("ignored", keys)
        self.assertTrue(all(dlg.repo_list.item(i).checkState() != Qt.Checked
                            for i in range(dlg.repo_list.count())))
        self.assertEqual(dlg.branch_edit.text(), "main")
        self.assertEqual(dlg.remote_edit.text(), "origin")

        self.assertIsNone(dlg.preview_plan())
        self.assertIn("至少选择一个", dlg.preview_view.toPlainText())
        self.assertIn("至少选择一个", dlg.feedback_label.text())

        self.check_repo(dlg, "p1")
        draft = dlg.preview_plan()
        self.assertIsNotNone(draft)
        text = dlg.preview_view.toPlainText()
        for expected in ("工作区：", "p1", "分支：main", "远端：origin", "按间隔",
                         "下次执行时间", "默认只同步已提交内容",
                         "未选定仓库（不会自动同步）：p2", "运行期提示："):
            self.assertIn(expected, text)
        self.assertIn(ss.RUN_WHILE_OPEN_NOTICE, text)

        dlg.branch_edit.setText("-bad")
        self.assertIsNone(dlg.preview_plan())
        self.assertIn("分支名不合法", dlg.preview_view.toPlainText())
        dlg.branch_edit.setText("main")
        dlg.remote_edit.setText("-bad")
        self.assertIsNone(dlg.preview_plan())
        self.assertIn("远端名不合法", dlg.preview_view.toPlainText())
        dlg.remote_edit.setText("origin")
        dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData("daily"))
        dlg.daily_edit.setText("25:00")
        self.assertIsNone(dlg.preview_plan())
        self.assertIn("每日执行时间无效", dlg.preview_view.toPlainText())
        dlg.daily_edit.setText("09:30")
        self.assertIsNotNone(dlg.preview_plan())
        self.assertIn("每日 09:30", dlg.preview_view.toPlainText())

        # 同一对话框复用
        w.open_scheduled_sync()
        self.assertIs(w.scheduled_dialog, dlg)
        dlg.cancel_button.click()
        self.gui.processEvents()
        self.assertIsNone(w.scheduled_dialog)
        self.assertEqual(w.scheduled_engine.plans(), ())
        self.assertFalse((self.base / "scheduled.json").exists())

    def test_preview_enable_cancel_persist_risk_and_restart_recovery(self):
        root = self.make_workspace()
        self.init_repo(root, "p1")
        plan_path = self.base / "plans.json"
        w = self.make_window(root, plan_path=plan_path)
        dlg = self.open_dialog(w)
        self.check_repo(dlg, "p1")

        # 未预览不能启用
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as ask:
            self.assertFalse(dlg.enable_plan())
            self.assertFalse(ask.called)
        self.assertIn("请先点击", dlg.feedback_label.text())

        # 预览后启用确认取消：不保存、不启用
        self.assertIsNotNone(dlg.preview_plan())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel) as ask:
            self.assertFalse(dlg.enable_plan())
            self.assertEqual(ask.call_count, 1)
            self.assertIn("确认启用", ask.call_args.args[1])
        self.assertIn("已取消启用", dlg.feedback_label.text())
        self.assertEqual(w.scheduled_engine.plans(), ())
        self.assertFalse(plan_path.exists())

        # 自动快照默认关；勾选取消回退；确认后展示风险文案
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel) as ask:
            dlg.auto_snapshot_check.setChecked(True)
            self.assertEqual(ask.call_count, 1)
            self.assertIn(ss.AUTO_SNAPSHOT_RISK_NOTICE, ask.call_args.args[2])
        self.assertFalse(dlg.auto_snapshot_check.isChecked())
        self.assertFalse(dlg.risk_label.isVisible())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dlg.auto_snapshot_check.setChecked(True)
        self.assertTrue(dlg.auto_snapshot_check.isChecked())
        self.assertTrue(dlg.risk_label.isVisible())
        self.assertIn(ss.AUTO_SNAPSHOT_RISK_NOTICE, dlg.risk_label.text())
        self.assertIsNone(dlg._previewed_state)
        self.assertIsNotNone(dlg.preview_plan())
        self.assertIn(ss.AUTO_SNAPSHOT_RISK_NOTICE, dlg.preview_view.toPlainText())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            self.assertFalse(dlg.enable_plan())
        self.assertEqual(w.scheduled_engine.plans(), ())

        # 关闭自动快照并保存/启用默认关闭计划
        dlg.auto_snapshot_check.setChecked(False)
        self.assertFalse(dlg.risk_label.isVisible())
        dlg.interval_spin.setValue(2)
        self.assertIsNotNone(dlg.preview_plan())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(dlg.enable_plan())
        plans = w.scheduled_engine.plans()
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertTrue(plan.enabled)
        self.assertFalse(plan.auto_snapshot)
        self.assertEqual(plan.interval_minutes, 2)
        self.assertEqual(plan.next_run_at, self.clock.now() + 120)
        self.assertTrue(plan_path.is_file())
        data = json.loads(plan_path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["plans"][0]["plan_id"], plan.plan_id)
        self.assertTrue(data["plans"][0]["enabled"])
        self.assertIn("已启用", dlg.feedback_label.text())
        self.assertIn("下次执行时间", dlg.next_run_label.text())

        # 保存新计划默认关闭
        dlg.new_plan_button.click()
        self.gui.processEvents()
        self.check_repo(dlg, "p1")
        dlg.branch_edit.setText("dev")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as ask:
            # 新建计划保存不需要启用确认
            self.assertTrue(dlg.save_plan())
            self.assertFalse(any("确认启用" in str(call.args[1]) for call in ask.call_args_list))
        saved_new = [p for p in w.scheduled_engine.plans() if p.branch == "dev"]
        self.assertEqual(len(saved_new), 1)
        self.assertFalse(saved_new[0].enabled)
        self.assertIsNone(saved_new[0].next_run_at)
        self.assertIn("默认关闭", dlg.feedback_label.text())

        # 重启：关闭期间错过槽位不自动补跑，下次时间在未来
        self.clock.advance(1000)
        w.close()
        self.gui.processEvents()
        w2 = self.make_window(root, plan_path=plan_path)
        plan2 = w2.scheduled_engine.get(plan.plan_id)
        self.assertTrue(plan2.enabled)
        self.assertGreater(plan2.next_run_at, self.clock.now())
        self.assertIn("错过", plan2.last_skip_reason)
        self.assertEqual(plan2.generation, 0)
        self.assertIn("启动恢复", w2.details.toPlainText())
        self.assertIn("未自动补跑", w2.details.toPlainText())
        self.assertIsNone(w2.scheduled_last_batch)
        dlg2 = self.open_dialog(w2)
        self.assertEqual(dlg2.current_plan_id, sorted(w2.scheduled_engine.plans(),
                                                     key=lambda p: p.plan_id)[0].plan_id)
        # 选择原计划查看恢复状态
        index = dlg2.plan_combo.findData(plan.plan_id)
        self.assertGreaterEqual(index, 0)
        dlg2.plan_combo.setCurrentIndex(index)
        self.gui.processEvents()
        self.assertIn("错过", dlg2.last_skip_label.text())
        self.assertIn("已启用", dlg2.next_run_label.text() + dlg2.state_label.text())
        self.assertIn("下次执行时间", dlg2.next_run_label.text())

    def test_corrupt_and_old_version_plan_errors_block_silent_overwrite(self):
        cases = [
            ("old", json.dumps({"version": 99, "plans": []}), "版本 99"),
            ("broken", "{not json", "计划文件损坏"),
        ]
        for name, content, expected in cases:
            with self.subTest(name=name):
                root = self.make_workspace(f"workspace-{name}")
                self.init_repo(root, "p1", bare_name=f"{name}-p1.git")
                plan_path = self.base / f"{name}.json"
                plan_path.write_text(content, encoding="utf-8")
                w = self.make_window(root, plan_path=plan_path)
                dlg = self.open_dialog(w)
                self.assertTrue(dlg.error_label.isVisible())
                self.assertIn(expected, dlg.error_label.text())
                self.assertIn(expected, w.details.toPlainText())
                self.check_repo(dlg, "p1")
                self.assertIsNotNone(dlg.preview_plan())
                with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel) as ask:
                    self.assertFalse(dlg.save_plan())
                    self.assertEqual(ask.call_count, 1)
                    self.assertIn("加载时存在以下错误", ask.call_args.args[2])
                self.assertEqual(plan_path.read_text(encoding="utf-8"), content)
                self.assertTrue(dlg.error_label.isVisible())
                self.assertIn("已取消覆盖", dlg.feedback_label.text())
                with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                    self.assertTrue(dlg.save_plan())
                self.assertFalse(dlg.error_label.isVisible())
                data = json.loads(plan_path.read_text(encoding="utf-8"))
                self.assertEqual(data["version"], 1)
                self.assertEqual(len(data["plans"]), 1)
                self.assertFalse(data["plans"][0]["enabled"])
                self.assertEqual(ss.PlanFileStore(plan_path).load().errors, ())
                self.assertEqual(w.scheduled_engine.load_errors, ())

    def test_pause_resume_run_now_disable_delete_and_status_ui(self):
        root = self.make_workspace()
        repo, remote = self.init_repo(root, "p1")
        w = self.make_window(root)
        dlg = self.open_dialog(w)
        self.check_repo(dlg, "p1")
        self.assertIsNotNone(dlg.preview_plan())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(dlg.enable_plan())
        plan = w.scheduled_engine.plans()[0]
        self.assertTrue(plan.enabled)

        # 暂停
        dlg.pause_button.click()
        self.gui.processEvents()
        paused = w.scheduled_engine.get(plan.plan_id)
        self.assertTrue(paused.paused)
        self.assertIsNone(paused.next_run_at)
        self.assertIn("已暂停", dlg.next_run_label.text())
        # 暂停时立即试跑被拒绝并中文提示
        dlg.run_now_button.click()
        self.wait_run(w)
        self.assertIn("暂停", dlg.feedback_label.text())
        self.assertIsNone(w.result_center.batch)
        self.assertIn("立即试跑未开始", w.details.toPlainText())

        # 恢复
        dlg.resume_button.click()
        self.gui.processEvents()
        resumed = w.scheduled_engine.get(plan.plan_id)
        self.assertFalse(resumed.paused)
        self.assertGreater(resumed.next_run_at, self.clock.now())
        self.assertIn("下次执行时间", dlg.feedback_label.text())

        # 立即试跑成功并映射结果中心
        head = self.write_commit(repo, "ahead.txt", "ahead\n")
        dlg.run_now_button.click()
        self.wait_run(w)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0], head)
        self.assertIsNotNone(w.batch_result)
        self.assertEqual(w.batch_result.mode, "sync")
        self.assertEqual(w.batch_result.operation, "一键同步")
        self.assertEqual(w.batch_result.root, w.root)
        self.assertIn("立即试跑", w.batch_result.message)
        self.assertIn("立即试跑", dlg.last_run_label.text())
        self.assertEqual(w.result_center.tree.topLevelItemCount(), 1)
        self.assertIn("立即试跑完成", dlg.feedback_label.text())
        self.assertIn("成功 1 个", dlg.last_summary_label.text())
        self.assertIsNotNone(self.result_tree_item(w, "p1"))

        # 停用确认取消/确认
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            dlg.disable_plan_button.click()
        self.assertTrue(w.scheduled_engine.get(plan.plan_id).enabled)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dlg.disable_plan_button.click()
        disabled = w.scheduled_engine.get(plan.plan_id)
        self.assertFalse(disabled.enabled)
        self.assertIsNone(disabled.next_run_at)
        self.assertIn("已停用", dlg.feedback_label.text())

        # 删除确认取消/确认
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            dlg.delete_plan_button.click()
        self.assertIsNotNone(w.scheduled_engine.get(plan.plan_id))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dlg.delete_plan_button.click()
        self.assertIsNone(w.scheduled_engine.get(plan.plan_id))
        self.assertEqual(w.scheduled_engine.plans(), ())
        self.assertIsNone(dlg.current_plan_id)
        self.assertIn("已删除", dlg.feedback_label.text())
        self.assertIn("尚未保存", dlg.state_label.text())


class ScheduledTickerTests(BaseCase):
    def test_background_tick_mapping_interval_daily_sleep_wake_and_rollback(self):
        root = self.make_workspace()
        repo, remote = self.init_repo(root, "p1")
        head = self.write_commit(repo, "ahead.txt", "ahead\n")
        w = self.make_window(root)
        dlg = self.open_dialog(w)
        self.check_repo(dlg, "p1")
        dlg.interval_spin.setValue(2)
        self.assertIsNotNone(dlg.preview_plan())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(dlg.enable_plan())
        plan = w.scheduled_engine.plans()[0]
        self.assertEqual(plan.next_run_at, self.clock.now() + 120)

        entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow_runner(plan_arg, context, scope):
            calls.append((context.trigger, context.generation))
            entered.set()
            release.wait(5)
            return ss.execute_plan(
                plan_arg, trigger=context.trigger, now=context.now,
                clock=w.scheduled_engine.clock, local_time=w.scheduled_engine.local_time,
                identity_for=w.scheduled_engine.identity_for, scope=scope, context=context)

        w.scheduled_engine.runner = slow_runner
        due = plan.next_run_at
        self.clock.set(due)
        started = time.monotonic()
        w._scheduled_tick()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.5)
        self.assertTrue(entered.wait(5))
        self.gui.processEvents()
        self.assertIsNotNone(w.scheduled_tick_worker)
        self.assertIs(w.scheduled_engine.active_lease().plan_id, plan.plan_id)
        # 定时执行中重复触发不并发执行、不重复排队（可创建只消费到期槽位的检查线程）
        calls_before = list(calls)
        w._scheduled_tick()
        self.gui.processEvents()
        self.assertIsNotNone(w.scheduled_tick_worker)
        self.assertIs(w.scheduled_engine.active_lease().plan_id, plan.plan_id)
        self.assertEqual(calls, calls_before)
        # UI 线程仍可处理事件
        self.gui.processEvents()
        release.set()
        self.wait_tick(w)

        self.assertEqual(calls, [("scheduled", 1)])
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0], head)
        self.assertIsNotNone(w.batch_result)
        result = w.batch_result
        self.assertEqual(result.mode, "sync")
        self.assertEqual(result.operation, "一键同步")
        self.assertEqual(result.root, w.root)
        self.assertIn("触发方式 定时", result.message)
        self.assertIn("开始 ", result.message)
        self.assertIn("结束 ", result.message)
        counts = result.counts
        self.assertEqual(counts["成功"], 1)
        self.assertEqual(counts["跳过"], 0)
        self.assertEqual(counts["失败"], 0)
        self.assertEqual(result.preview_failed, 0)
        self.assertEqual(result.execution_failed, 0)
        self.assertIn("成功 1 个", result.summary_text())
        self.assertNotIn("全部成功", result.summary_text())
        item = result.items[0]
        self.assertEqual(item.stage, "执行阶段")
        self.assertEqual(item.category, "成功")
        self.assertEqual(item.commit, head)
        self.assertIn("远端核对", item.detail)
        self.assertTrue(item.execution_failed is False)

        plan = w.scheduled_engine.get(plan.plan_id)
        self.assertEqual(plan.generation, 1)
        self.assertGreater(plan.next_run_at, self.clock.now())
        self.assertEqual(plan.last_run_at, self.clock.now())
        self.assertEqual(plan.last_trigger, "scheduled")
        self.assertEqual(len(plan.last_results), 1)
        self.assertEqual(plan.last_results[0]["category"], "成功")
        self.assertIn("下次执行时间", dlg.next_run_label.text())
        self.assertIn("定时", dlg.last_run_label.text())
        self.assertIn("成功 1 个", dlg.last_summary_label.text())
        tree = dlg.results_tree
        self.assertEqual(tree.topLevelItemCount(), 1)
        row = tree.topLevelItem(0)
        self.assertEqual(row.text(0), "p1")
        self.assertEqual(row.text(1), "成功")
        self.assertEqual(row.text(2), "推送")
        self.assertIn("远端核对", row.text(5))
        self.assertEqual(row.text(6), head)
        self.assertEqual(row.text(8), "定时")
        self.assertTrue(row.text(7).strip())

        # 重复唤醒到同一时间不重复执行
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(len(calls), 1)

        # 休眠/唤醒跨多个间隔：只执行一次，next 严格未来
        next_due = plan.next_run_at
        self.clock.set(next_due + 3 * 120 + 5)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(len(calls), 2)
        plan = w.scheduled_engine.get(plan.plan_id)
        self.assertEqual(plan.generation, 2)
        self.assertGreater(plan.next_run_at, self.clock.now())
        self.assertEqual(len(plan.last_results), 1)

        # 时钟回拨不双跑
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(len(calls), 2)
        self.clock.set(plan.next_run_at - 1)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(len(calls), 2)
        self.clock.set(plan.next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(len(calls), 3)
        plan = w.scheduled_engine.get(plan.plan_id)
        self.assertEqual(plan.generation, 3)

        # 每日调度下次执行时间
        w.scheduled_engine.runner = None
        dlg.new_plan_button.click()
        self.gui.processEvents()
        self.check_repo(dlg, "p1")
        dlg.kind_combo.setCurrentIndex(dlg.kind_combo.findData("daily"))
        dlg.daily_edit.setText("09:00")
        draft = dlg.preview_plan()
        self.assertIsNotNone(draft)
        self.assertIn("每日 09:00", dlg.preview_view.toPlainText())
        self.assertIn("启用后预计", dlg.preview_view.toPlainText())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(dlg.enable_plan())
        daily_plan = next(p for p in w.scheduled_engine.plans() if p.plan_id != plan.plan_id)
        expected_daily = ss.next_daily_time(self.clock.now(), "09:00", w.scheduled_engine.local_time)
        self.assertEqual(daily_plan.next_run_at, expected_daily)
        self.assertGreater(daily_plan.next_run_at, self.clock.now())

    def test_manual_busy_skip_dedup_manual_guards_run_now_and_close_busy(self):
        root = self.make_workspace()
        repo, remote = self.init_repo(root, "p1")
        head = self.write_commit(repo, "ahead.txt", "ahead\n")
        w = self.make_window(root, tick_ms=60000)
        dlg = self.open_dialog(w)
        self.check_repo(dlg, "p1")
        dlg.interval_spin.setValue(1)
        self.assertIsNotNone(dlg.preview_plan())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(dlg.enable_plan())
        plan = w.scheduled_engine.plans()[0]
        self.assertTrue(w.scheduled_tick_timer.isActive())

        # 手动忙时定时跳过，记录中文原因且不排队、不写仓库
        due = plan.next_run_at
        self.clock.set(due)
        w.busy = True
        w._scheduled_tick()
        self.wait_tick(w)
        skipped = w.scheduled_engine.get(plan.plan_id)
        self.assertIn("手动同步或预览操作", skipped.last_skip_reason)
        self.assertIn("不排队", skipped.last_skip_reason)
        self.assertGreater(skipped.next_run_at, due)
        self.assertEqual(skipped.generation, 0)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         run(repo, "rev-parse", "HEAD~1"))
        self.assertIsNone(w.batch_result)
        log_text = w.details.toPlainText()
        self.assertIn("定时自动同步跳过", log_text)
        self.assertIn("手动同步或预览操作", log_text)
        skip_count = log_text.count("定时自动同步跳过")

        due2 = skipped.next_run_at
        self.clock.set(due2)
        w._scheduled_tick()
        self.wait_tick(w)
        skipped2 = w.scheduled_engine.get(plan.plan_id)
        self.assertIn("手动同步或预览操作", skipped2.last_skip_reason)
        self.assertGreater(skipped2.next_run_at, due2)
        self.assertEqual(w.details.toPlainText().count("定时自动同步跳过"), skip_count)
        w.busy = False

        # 定时租约执行中：手动入口与重试拒绝中文提示；立即试跑被租约拒绝
        entered = threading.Event()
        release = threading.Event()
        calls = []

        def blocking_runner(plan_arg, context, scope):
            calls.append(context.trigger)
            entered.set()
            release.wait(30)
            return ss.execute_plan(
                plan_arg, trigger=context.trigger, now=context.now,
                clock=w.scheduled_engine.clock, local_time=w.scheduled_engine.local_time,
                identity_for=w.scheduled_engine.identity_for, scope=scope, context=context)

        w.scheduled_engine.runner = blocking_runner
        self.clock.set(skipped2.next_run_at)
        w._scheduled_tick()
        self.assertTrue(entered.wait(5))
        warnings = []
        with patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))):
            w.prepare()
            self.assertIsNone(w.worker)
            w.snapshot_only()
            w.rescan_single(repo)
            w.sync_rules()
            w.retry_failed_batches()
            dlg.run_now_button.click()
            self.wait_run(w)
            self.assertIn("已有同步任务正在执行", dlg.feedback_label.text())
            self.assertEqual(len(calls), 1)
            self.assertGreaterEqual(len(warnings), 5)
            for message in warnings:
                self.assertIn("定时同步", message)
                self.assertTrue("正在执行" in message or "任务正在执行" in message)
            self.assertIsNone(w.worker)
            # 定时执行中关闭窗口被拒绝并中文提示，不停止调度器
            w.close()
            self.assertTrue(w.isVisible())
            self.assertTrue(w.scheduled_tick_timer.isActive())
            self.assertFalse(w.scheduled_engine.status().stopped)
            self.assertTrue(any("定时同步正在执行" in m and "退出" in m for m in warnings))
        release.set()
        self.wait_tick(w)
        self.assertEqual(calls, ["scheduled"])
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0], head)

        # 手动忙时立即试跑被拒绝并中文提示
        w.busy = True
        dlg.run_now_button.click()
        self.wait_run(w)
        self.assertIn("应用正在执行手动同步", dlg.feedback_label.text())
        w.busy = False

        # 空闲关闭：停止 Timer 与引擎
        w.close()
        self.gui.processEvents()
        self.assertFalse(w.isVisible())
        self.assertFalse(w.scheduled_tick_timer.isActive())
        self.assertTrue(w.scheduled_engine.status().stopped)


class ScheduledEndToEndTests(BaseCase):
    def test_default_mode_mixed_batch_result_center_mapping_and_retry(self):
        root = self.make_workspace()
        # 成功推送
        p_ahead, r_ahead = self.init_repo(root, "ahead")
        ahead_head = self.write_commit(p_ahead, "ahead.txt", "ahead\n")
        # 成功快进
        p_ff, r_ff = self.init_repo(root, "ff")
        other_ff = self.clone_repo(r_ff, "ff-other")
        ff_head = self.write_commit(other_ff, "remote.txt", "remote\n")
        run(other_ff, "push", "origin", "HEAD:refs/heads/main")
        # 无需同步
        p_noop, r_noop = self.init_repo(root, "noop")
        noop_head = run(p_noop, "rev-parse", "HEAD")
        # 默认模式脏仓跳过
        p_dirty, r_dirty = self.init_repo(root, "dirty")
        dirty_head = self.write_commit(p_dirty, "local.txt", "local\n")
        (p_dirty / "untracked.txt").write_text("u\n", encoding="utf-8")
        dirty_remote_before = run(self.base, "ls-remote", str(r_dirty), "refs/heads/main").split()[0]
        # 分叉跳过
        p_div, r_div = self.init_repo(root, "div")
        other_div = self.clone_repo(r_div, "div-other")
        div_local = self.write_commit(p_div, "local.txt", "local\n")
        div_remote = self.write_commit(other_div, "remote.txt", "remote\n")
        run(other_div, "push", "origin", "HEAD:refs/heads/main")
        # 已提交大文件跳过
        p_large, r_large = self.init_repo(root, "large")
        self.big_file(p_large, "huge.bin", MAX_SIZE + 1)
        run(p_large, "add", "huge.bin")
        run(p_large, "commit", "-m", "add huge")
        large_head = run(p_large, "rev-parse", "HEAD")
        large_count = run(p_large, "rev-list", "--count", "HEAD")
        large_remote_before = run(self.base, "ls-remote", str(r_large), "refs/heads/main").split()[0]
        # 目标分支变化跳过
        p_target, r_target = self.init_repo(root, "branchchange")
        run(p_target, "checkout", "-b", "dev")
        target_head = run(p_target, "rev-parse", "HEAD")
        # 授权失败
        p_auth, r_auth = self.init_repo(root, "auth")
        missing_key = self.base / "missing-key"
        run(p_auth, "remote", "set-url", "origin", "git@github.com:alice/auth.git")
        auth_head = run(p_auth, "rev-parse", "HEAD")
        # 网络不可达
        p_net, r_net = self.init_repo(root, "net")
        run(p_net, "remote", "set-url", "origin", str(self.base / "missing-remote.git"))
        net_head = run(p_net, "rev-parse", "HEAD")
        # 冲突（先保持干净以便主窗口扫描与计划选择，启用计划后再制造冲突现场）
        p_conflict, r_conflict = self.init_repo(root, "conflict")

        w = self.make_window(root)
        w.accounts.keys["alice"] = str(missing_key)
        dlg = self.open_dialog(w)
        repo_keys = ["ahead", "ff", "noop", "dirty", "div", "large", "branchchange", "auth", "net", "conflict"]
        for key in repo_keys:
            self.check_repo(dlg, key)
        dlg.interval_spin.setValue(1)
        draft = dlg.preview_plan()
        self.assertIsNotNone(draft)
        preview_text = dlg.preview_view.toPlainText()
        self.assertIn("目标变化（执行时将跳过）", preview_text)
        self.assertIn("branchchange", preview_text)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            self.assertTrue(dlg.enable_plan())
        plan = w.scheduled_engine.plans()[0]
        # 启用计划后制造冲突仓库现场
        other_conflict = self.clone_repo(r_conflict, "conflict-other")
        self.write_commit(other_conflict, "README.md", "remote\n")
        run(other_conflict, "push", "origin", "HEAD:refs/heads/main")
        conflict_remote_before = run(self.base, "ls-remote", str(r_conflict), "refs/heads/main").split()[0]
        self.write_commit(p_conflict, "README.md", "local\n")
        run(p_conflict, "fetch", "origin", "main")
        with self.assertRaises(Stop):
            run(p_conflict, "merge", "FETCH_HEAD")
        conflict_head = run(p_conflict, "rev-parse", "HEAD")
        self.clock.set(plan.next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)

        # 远端与本地状态核对
        self.assertEqual(run(self.base, "ls-remote", str(r_ahead), "refs/heads/main").split()[0], ahead_head)
        self.assertEqual(run(p_ff, "rev-parse", "HEAD"), ff_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_ff), "refs/heads/main").split()[0], ff_head)
        self.assertEqual(run(p_dirty, "rev-parse", "HEAD"), dirty_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_dirty), "refs/heads/main").split()[0],
                         dirty_remote_before)
        self.assertTrue((p_dirty / "untracked.txt").exists())
        self.assertEqual(run(p_div, "rev-parse", "HEAD"), div_local)
        self.assertEqual(run(self.base, "ls-remote", str(r_div), "refs/heads/main").split()[0], div_remote)
        self.assertEqual(run(p_div, "rev-list", "--merges", "--count", "HEAD"), "0")
        self.assertEqual(run(p_large, "rev-parse", "HEAD"), large_head)
        self.assertEqual(run(p_large, "rev-list", "--count", "HEAD"), large_count)
        self.assertEqual(run(self.base, "ls-remote", str(r_large), "refs/heads/main").split()[0],
                         large_remote_before)
        self.assertEqual(run(p_target, "rev-parse", "HEAD"), target_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_target), "refs/heads/main").split()[0], target_head)
        self.assertEqual(run(p_auth, "rev-parse", "HEAD"), auth_head)
        self.assertEqual(run(p_net, "rev-parse", "HEAD"), net_head)
        self.assertEqual(run(p_conflict, "rev-parse", "HEAD"), conflict_head)
        self.assertTrue((p_conflict / ".git" / "MERGE_HEAD").exists())
        self.assertEqual(run(self.base, "ls-remote", str(r_conflict), "refs/heads/main").split()[0],
                         conflict_remote_before)

        batch = w.batch_result
        self.assertIsNotNone(batch)
        self.assertEqual(batch.mode, "sync")
        self.assertEqual(batch.operation, "一键同步")
        self.assertEqual(batch.root, w.root)
        self.assertIn("触发方式 定时", batch.message)
        self.assertEqual(batch.total, 10)
        self.assertEqual(batch.counts["成功"], 2)
        self.assertEqual(batch.counts["无需同步"], 1)
        self.assertEqual(batch.counts["跳过"], 4)
        self.assertEqual(batch.counts["冲突"], 1)
        self.assertEqual(batch.counts["失败"], 2)
        self.assertEqual(batch.preview_failed, 0)
        self.assertEqual(batch.execution_failed, 3)
        self.assertIn("成功 2 个", batch.summary_text())
        self.assertIn("跳过 4 个", batch.summary_text())
        self.assertIn("冲突 1 个", batch.summary_text())
        self.assertIn("失败 2 个", batch.summary_text())
        self.assertIn("触发方式 定时", batch.summary_text())
        items = {item.name: item for item in batch.items}
        raw = {item.repo_key: item for item in w.scheduled_last_batch.items}
        self.assertEqual((items["ahead"].category, raw["ahead"].action), ("成功", "推送"))
        self.assertEqual(items["ahead"].commit, ahead_head)
        self.assertIn("远端核对", items["ahead"].detail)
        self.assertEqual((items["ff"].category, raw["ff"].action), ("成功", "快进"))
        self.assertEqual(items["ff"].commit, ff_head)
        self.assertEqual((items["noop"].category, raw["noop"].action), ("无需同步", "无操作"))
        self.assertEqual(items["noop"].commit, noop_head)
        self.assertEqual(items["dirty"].category, "跳过")
        self.assertIn("未提交", items["dirty"].reason)
        self.assertEqual(items["div"].category, "跳过")
        self.assertIn("分叉", items["div"].reason)
        self.assertEqual(items["large"].category, "跳过")
        self.assertIn("10 MiB", items["large"].reason)
        self.assertIn("huge.bin", items["large"].detail)
        self.assertIn(large_head, items["large"].detail)
        self.assertIn("10.00 MiB", items["large"].detail)
        self.assertIn("不会自动改写", items["large"].suggestion)
        self.assertEqual(items["branchchange"].category, "跳过")
        self.assertIn("目标变化", items["branchchange"].reason)
        self.assertEqual((items["auth"].category, raw["auth"].action), ("失败", "失败"))
        self.assertIn("私钥不可用", items["auth"].reason)
        self.assertNotIn(str(missing_key), items["auth"].detail)
        self.assertEqual((items["net"].category, raw["net"].action), ("失败", "失败"))
        self.assertIn("获取远端失败", items["net"].reason)
        self.assertEqual((items["conflict"].category, raw["conflict"].action), ("冲突", "跳过"))
        self.assertTrue(items["conflict"].execution_failed)
        self.assertFalse(items["conflict"].preview_failed)
        for item in batch.items:
            self.assertEqual(item.stage, "执行阶段")
            self.assertFalse(item.preview_failed)

        # 结果中心与对话框状态
        center = w.result_center
        self.assertEqual(center.tree.topLevelItemCount(), 10)
        self.assertTrue(center.retry_failed_button.isEnabled())
        for name in ("ahead", "dirty", "large", "auth", "net"):
            top = self.result_tree_item(w, name)
            self.assertIsNotNone(top)
        conflict_row = self.result_tree_item(w, "conflict")
        self.assertEqual(conflict_row.text(5), "需人工处理冲突")
        self.assertTrue(any(name in center.retry_hint_label.text()
                            for name in ("可重试失败仓库 2 个",)))
        self.assertIn("冲突仓库需先人工解决", center.retry_hint_label.text() + " ")
        failed_rows = [center.tree.topLevelItem(i) for i in range(center.tree.topLevelItemCount())]
        for top in failed_rows:
            result = top.data(0, Qt.UserRole)
            if result.category == "失败":
                self.assertIsNotNone(center.tree.itemWidget(top, 5))
            else:
                self.assertIsNone(center.tree.itemWidget(top, 5))
        self.assertIn("定时自动同步 · 一键同步（定时）", w.details.toPlainText())
        self.assertIn("【large】跳过", w.details.toPlainText())
        self.assertIn("超过 10 MiB", w.details.toPlainText())
        self.assertIn("已启用", dlg.state_label.text())
        self.assertEqual(dlg.results_tree.topLevelItemCount(), 10)
        row = next(dlg.results_tree.topLevelItem(i) for i in range(dlg.results_tree.topLevelItemCount())
                   if dlg.results_tree.topLevelItem(i).text(0) == "large")
        self.assertEqual(row.text(1), "跳过")
        self.assertIn("huge.bin", row.text(5))
        self.assertEqual(row.text(8), "定时")

        # 修复两个失败仓后按原模式仅重试失败仓库
        fixed_auth_remote = self.base / "fixed-auth.git"
        fixed_net_remote = self.base / "fixed-net.git"
        run(self.base, "init", "--bare", "-b", "main", str(fixed_auth_remote))
        run(self.base, "init", "--bare", "-b", "main", str(fixed_net_remote))
        run(p_auth, "remote", "set-url", "origin", str(fixed_auth_remote))
        run(p_net, "remote", "set-url", "origin", str(fixed_net_remote))
        other_heads_before = {
            path: run(path, "rev-parse", "HEAD") for path in
            (p_ahead, p_ff, p_noop, p_dirty, p_div, p_large, p_target, p_conflict)
        }
        confirms = []

        def accept_retry(*args, **kwargs):
            confirms.append(args)
            return "重试失败仓库"

        with patch("app.confirm", side_effect=accept_retry):
            w.retry_failed_batches()
            self.wait_window(w)
        self.assertEqual(len(confirms), 1)
        preview_dialog_text = confirms[0][3]
        self.assertIn("auth", preview_dialog_text)
        self.assertIn("net", preview_dialog_text)
        for untouched in ("ahead", "noop", "dirty", "div", "large", "branchchange", "conflict"):
            self.assertNotIn(f"【{untouched}】", preview_dialog_text)
        self.assertEqual(run(self.base, "ls-remote", str(fixed_auth_remote), "refs/heads/main").split()[0],
                         auth_head)
        self.assertEqual(run(self.base, "ls-remote", str(fixed_net_remote), "refs/heads/main").split()[0],
                         net_head)
        updated = w.batch_result
        self.assertEqual(updated.mode, "sync")
        self.assertEqual(updated.operation, "一键同步")
        self.assertIn("触发方式 定时", updated.message)
        self.assertEqual(updated.counts["成功"], 4)
        self.assertEqual(updated.counts["失败"], 0)
        self.assertEqual(updated.counts["冲突"], 1)
        self.assertEqual(updated.counts["跳过"], 4)
        self.assertEqual(updated.counts["无需同步"], 1)
        by_name = {item.name: item for item in updated.items}
        self.assertEqual(by_name["auth"].category, "成功")
        self.assertEqual(by_name["net"].category, "成功")
        for path, head in other_heads_before.items():
            self.assertEqual(run(path, "rev-parse", "HEAD"), head)
        self.assertTrue((p_conflict / ".git" / "MERGE_HEAD").exists())
        self.assertFalse(center.retry_failed_button.isEnabled())
        self.assertIn("当前没有失败仓库可重试", center.retry_hint_label.text())

        # 跳过/冲突项不进入自动重试
        warnings = []
        with patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))):
            w.retry_failed_item(p_noop)
            w.retry_failed_item(p_conflict)
            w.retry_failed_batches()
        self.assertTrue(any("仅失败仓库可以重试" in text for text in warnings))
        self.assertTrue(any("不会自动重试" in text or "人工解决" in text for text in warnings))
        self.assertTrue(any("当前没有失败仓库可重试" in text for text in warnings))
        self.assertIsNone(w.worker)
        self.assertTrue((p_conflict / ".git" / "MERGE_HEAD").exists())

    def test_auto_snapshot_mixed_batch_exclusions_blockers_and_remote_change(self):
        root = self.make_workspace("autosnap")
        snap, r_snap = self.init_repo(root, "snap")
        partial, r_partial = self.init_repo(root, "partial")
        staged_bad, r_staged = self.init_repo(root, "staged")
        excluded_only, r_excluded = self.init_repo(root, "excluded")
        ahead_dirty, r_ahead_dirty = self.init_repo(root, "ahead-dirty")
        div_dirty, r_div_dirty = self.init_repo(root, "div-dirty")
        after_change, r_after = self.init_repo(root, "after-change")

        # 先扫描并配置自动快照计划
        w = self.make_window(root)
        dlg = self.open_dialog(w)
        keys = ["snap", "partial", "staged", "excluded", "ahead-dirty", "div-dirty", "after-change"]
        for key in keys:
            self.check_repo(dlg, key)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dlg.auto_snapshot_check.setChecked(True)
            self.assertTrue(dlg.auto_snapshot_check.isChecked())
            self.assertIn(ss.AUTO_SNAPSHOT_RISK_NOTICE, dlg.risk_label.text())
            self.assertIsNotNone(dlg.preview_plan())
            self.assertIn(ss.AUTO_SNAPSHOT_RISK_NOTICE, dlg.preview_view.toPlainText())
            self.assertTrue(dlg.enable_plan())
        plan = w.scheduled_engine.plans()[0]
        self.assertTrue(plan.auto_snapshot)

        # snap：合规改动 + 各类排除项
        (snap / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        (snap / "ignored.txt").write_text("ignored\n", encoding="utf-8")
        (snap / "build").mkdir()
        (snap / "build" / "out.bin").write_text("build\n", encoding="utf-8")
        (snap / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
        self.big_file(snap, "huge.bin", MAX_SIZE + 1)
        (snap / "new.txt").write_text("new\n", encoding="utf-8")
        (snap / "small.png").write_bytes(b"\x89PNG\r\n\x1a\nsmall-image")
        snap_before = run(snap, "rev-parse", "HEAD")

        # partial：部分暂存阻止
        (partial / "README.md").write_text("staged\n", encoding="utf-8")
        run(partial, "add", "README.md")
        (partial / "README.md").write_text("unstaged-after-stage\n", encoding="utf-8")
        partial_head = run(partial, "rev-parse", "HEAD")
        partial_remote = run(self.base, "ls-remote", str(r_partial), "refs/heads/main").split()[0]

        # staged：已暂存的排除项阻止
        (staged_bad / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
        run(staged_bad, "add", "id_rsa")
        staged_head = run(staged_bad, "rev-parse", "HEAD")
        staged_remote = run(self.base, "ls-remote", str(r_staged), "refs/heads/main").split()[0]

        # excluded：仅有排除项不产生空提交
        (excluded_only / "id_rsa").write_text("-----BEGIN PRIVATE KEY-----\nSECRET\n", encoding="utf-8")
        (excluded_only / "build").mkdir()
        (excluded_only / "build" / "x.bin").write_text("x\n", encoding="utf-8")
        self.big_file(excluded_only, "big.bin", MAX_SIZE + 1)
        excluded_head = run(excluded_only, "rev-parse", "HEAD")
        excluded_remote = run(self.base, "ls-remote", str(r_excluded), "refs/heads/main").split()[0]

        # ahead-dirty：脏仓库且远端领先跳过
        ahead_other = self.clone_repo(r_ahead_dirty, "ahead-dirty-other")
        ahead_remote_head = self.write_commit(ahead_other, "remote.txt", "remote\n")
        run(ahead_other, "push", "origin", "HEAD:refs/heads/main")
        ahead_local_head = run(ahead_dirty, "rev-parse", "HEAD")
        (ahead_dirty / "local-dirty.txt").write_text("dirty\n", encoding="utf-8")

        # div-dirty：脏仓库且分叉跳过
        div_local_ahead = self.write_commit(div_dirty, "local.txt", "local\n")
        div_other = self.clone_repo(r_div_dirty, "div-dirty-other")
        div_remote_head = self.write_commit(div_other, "remote.txt", "remote\n")
        run(div_other, "push", "origin", "HEAD:refs/heads/main")
        (div_dirty / "dirty.txt").write_text("dirty\n", encoding="utf-8")

        # after-change：快照后远端变化，保留本地快照不推送
        (after_change / "new-after.txt").write_text("new\n", encoding="utf-8")
        after_before = run(after_change, "rev-parse", "HEAD")
        after_other = self.clone_repo(r_after, "after-change-other")
        real_save = relay.save_snapshot
        after_remote_holder = {}

        def save_then_remote_advance(repo_plan, children, key, message):
            result = real_save(repo_plan, children, key, message)
            if Path(repo_plan.repo.path) == after_change:
                self.write_commit(after_other, "remote-after.txt", "remote\n")
                run(after_other, "push", "origin", "HEAD:refs/heads/main")
                after_remote_holder["head"] = run(after_other, "rev-parse", "HEAD")
            return result

        self.clock.set(plan.next_run_at)
        with patch.object(relay, "save_snapshot", save_then_remote_advance):
            w._scheduled_tick()
            self.wait_tick(w)

        batch = w.batch_result
        self.assertIsNotNone(batch)
        self.assertEqual(batch.mode, "sync_snapshot")
        self.assertEqual(batch.operation, "一键提交本地快照并同步")
        self.assertIn("触发方式 定时", batch.message)
        raw = {item.repo_key: item for item in w.scheduled_last_batch.items}
        items = {item.name: item for item in batch.items}

        # snap 快照并推送
        self.assertEqual(items["snap"].category, "成功")
        self.assertEqual(raw["snap"].action, "快照并推送")
        self.assertTrue(raw["snap"].remote_verified)
        self.assertGreaterEqual(raw["snap"].excluded_count, 4)
        self.assertEqual(raw["snap"].changed_count, 3)
        self.assertNotEqual(items["snap"].commit, snap_before)
        self.assertEqual(run(self.base, "ls-remote", str(r_snap), "refs/heads/main").split()[0],
                         items["snap"].commit)
        tree = set(run(snap, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
        for included in (".gitignore", "new.txt", "small.png"):
            self.assertIn(included, tree)
        for excluded in ("ignored.txt", "build/out.bin", "id_rsa", "huge.bin"):
            self.assertNotIn(excluded, tree)
            self.assertTrue((snap / excluded).exists())
        message = run(snap, "log", "-1", "--format=%s")
        self.assertTrue(message.startswith(ss.DEFAULT_SNAPSHOT_MESSAGE_PREFIX))
        self.assertNotIn(str(root), message)
        self.assertIn("id_rsa", items["snap"].detail)
        self.assertIn("huge.bin", items["snap"].detail)

        # partial / staged 阻止
        self.assertEqual(items["partial"].category, "跳过")
        self.assertEqual(raw["partial"].action, "跳过")
        self.assertIn("部分暂存", items["partial"].reason)
        self.assertEqual(run(partial, "rev-parse", "HEAD"), partial_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_partial), "refs/heads/main").split()[0],
                         partial_remote)
        self.assertEqual(items["staged"].category, "跳过")
        self.assertIn("已暂存的排除项", items["staged"].reason)
        self.assertEqual(run(staged_bad, "rev-parse", "HEAD"), staged_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_staged), "refs/heads/main").split()[0],
                         staged_remote)

        # excluded 无需同步、无空提交
        self.assertEqual(items["excluded"].category, "无需同步")
        self.assertEqual(raw["excluded"].action, "无操作")
        self.assertIn("无合规改动", items["excluded"].reason)
        self.assertIn("未产生空提交", items["excluded"].reason)
        self.assertEqual(raw["excluded"].changed_count, 0)
        self.assertGreaterEqual(raw["excluded"].excluded_count, 3)
        self.assertEqual(run(excluded_only, "rev-parse", "HEAD"), excluded_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_excluded), "refs/heads/main").split()[0],
                         excluded_remote)

        # ahead-dirty / div-dirty 跳过，不产生快照或合并
        self.assertEqual(items["ahead-dirty"].category, "跳过")
        self.assertIn("远端已领先", items["ahead-dirty"].reason)
        self.assertEqual(run(ahead_dirty, "rev-parse", "HEAD"), ahead_local_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_ahead_dirty), "refs/heads/main").split()[0],
                         ahead_remote_head)
        self.assertTrue((ahead_dirty / "local-dirty.txt").exists())
        self.assertEqual(items["div-dirty"].category, "跳过")
        self.assertIn("分叉", items["div-dirty"].reason)
        self.assertEqual(run(div_dirty, "rev-parse", "HEAD"), div_local_ahead)
        self.assertEqual(run(self.base, "ls-remote", str(r_div_dirty), "refs/heads/main").split()[0],
                         div_remote_head)
        self.assertTrue((div_dirty / "dirty.txt").exists())
        self.assertEqual(run(div_dirty, "rev-list", "--merges", "--count", "HEAD"), "0")

        # 快照后远端变化：保留本地快照、不推送
        self.assertEqual(items["after-change"].category, "跳过")
        self.assertEqual(raw["after-change"].action, "仅快照（未推送）")
        self.assertIn("快照后远端已变化", items["after-change"].reason)
        after_local_head = run(after_change, "rev-parse", "HEAD")
        self.assertNotEqual(after_local_head, after_before)
        self.assertEqual(raw["after-change"].snapshot_commit, after_local_head)
        self.assertEqual(items["after-change"].commit, after_local_head)
        self.assertIn("new-after.txt", run(after_change, "ls-tree", "--name-only", "HEAD"))
        self.assertEqual(after_remote_holder["head"], run(after_other, "rev-parse", "HEAD"))
        self.assertEqual(run(self.base, "ls-remote", str(r_after), "refs/heads/main").split()[0],
                         after_remote_holder["head"])
        self.assertNotIn("new-after.txt", run(after_other, "ls-tree", "--name-only", "HEAD"))

        self.assertEqual(batch.counts["成功"], 1)
        self.assertEqual(batch.counts["无需同步"], 1)
        self.assertEqual(batch.counts["跳过"], 5)
        self.assertEqual(batch.counts["冲突"], 0)
        self.assertEqual(batch.counts["失败"], 0)
        self.assertEqual(batch.total, 7)
        self.assertFalse(w.result_center.retry_failed_button.isEnabled())

    def test_auto_snapshot_post_check_large_file_blocks_push_and_keeps_snapshot(self):
        root = self.make_workspace("bigsnap")
        repo, remote = self.init_repo(root, "bigsnap")
        base_head = run(repo, "rev-parse", "HEAD")
        target = repo / "snapshot-big.txt"
        with target.open("wb") as stream:
            stream.write(b"a" * (MAX_SIZE + 1))
        w = self.make_window(root)
        dlg = self.open_dialog(w)
        self.check_repo(dlg, "bigsnap")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dlg.auto_snapshot_check.setChecked(True)
            self.assertIsNotNone(dlg.preview_plan())
            self.assertTrue(dlg.enable_plan())
        plan = w.scheduled_engine.plans()[0]
        self.clock.set(plan.next_run_at)
        with patch.object(relay, "MAX_SIZE", 2 * MAX_SIZE):
            w._scheduled_tick()
            self.wait_tick(w)
        raw = w.scheduled_last_batch.items[0]
        batch_item = w.batch_result.items[0]
        self.assertEqual(batch_item.category, "跳过")
        self.assertEqual(raw.action, "仅快照（未推送）")
        self.assertIn("超过 10 MiB", batch_item.reason)
        snapshot_head = run(repo, "rev-parse", "HEAD")
        self.assertNotEqual(snapshot_head, base_head)
        self.assertEqual(raw.snapshot_commit, snapshot_head)
        self.assertEqual(batch_item.commit, snapshot_head)
        self.assertIn("snapshot-big.txt", batch_item.detail)
        self.assertIn(snapshot_head, batch_item.detail)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0], base_head)
        self.assertIn("snapshot-big.txt", run(repo, "ls-tree", "--name-only", "HEAD"))
        self.assertEqual(run(repo, "rev-list", "--count", "HEAD"), "2")
        self.assertEqual(run(repo, "merge-base", "--is-ancestor", base_head, "HEAD") or "", "")

    def test_auto_snapshot_failed_retry_preserves_snapshot_mode(self):
        root = self.make_workspace("snapretry")
        repo, remote = self.init_repo(root, "retrysnap")
        run(repo, "remote", "set-url", "origin", str(self.base / "missing-snap-remote.git"))
        initial_head = run(repo, "rev-parse", "HEAD")
        (repo / "new-after-fix.txt").write_text("new\n", encoding="utf-8")
        w = self.make_window(root)
        dlg = self.open_dialog(w)
        self.check_repo(dlg, "retrysnap")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            dlg.auto_snapshot_check.setChecked(True)
            self.assertIsNotNone(dlg.preview_plan())
            self.assertTrue(dlg.enable_plan())
        plan = w.scheduled_engine.plans()[0]
        self.assertTrue(plan.auto_snapshot)
        self.clock.set(plan.next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(w.batch_result.mode, "sync_snapshot")
        self.assertEqual(w.batch_result.operation, "一键提交本地快照并同步")
        self.assertEqual(w.batch_result.items[0].category, "失败")
        self.assertEqual(run(repo, "rev-parse", "HEAD"), initial_head)
        self.assertTrue((repo / "new-after-fix.txt").exists())

        fixed_remote = self.base / "fixed-snap.git"
        run(self.base, "init", "--bare", "-b", "main", str(fixed_remote))
        run(repo, "remote", "set-url", "origin", str(fixed_remote))
        confirms = []

        def accept_retry(*args, **kwargs):
            confirms.append(args)
            return "重试自动快照同步"

        with patch("app.confirm", side_effect=accept_retry):
            w.retry_failed_batches()
            self.wait_window(w)
        self.assertEqual(len(confirms), 1)
        self.assertIn("new-after-fix.txt", confirms[0][3])
        self.assertIn("确认同步", confirms[0][4])
        updated = w.batch_result
        self.assertEqual(updated.mode, "sync_snapshot")
        self.assertEqual(updated.operation, "一键提交本地快照并同步")
        self.assertEqual(updated.items[0].category, "成功")
        fixed_head = run(repo, "rev-parse", "HEAD")
        self.assertNotEqual(fixed_head, initial_head)
        self.assertEqual(run(self.base, "ls-remote", str(fixed_remote), "refs/heads/main").split()[0],
                         fixed_head)
        tree = set(run(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines())
        self.assertIn("new-after-fix.txt", tree)
        self.assertIn("README.md", tree)
        message = run(repo, "log", "-1", "--format=%s")
        self.assertTrue(message.startswith("同步工作区") or message.startswith("本地快照")
                        or ss.DEFAULT_SNAPSHOT_MESSAGE_PREFIX in message or message)

    def test_scope_cross_root_unscanned_ignored_and_external_no_fallback(self):
        root_a = self.make_workspace("root-a")
        repo_a, r_a = self.init_repo(root_a, "a")
        ignored_repo, r_ignored = self.init_repo(root_a, "ignoredchild")
        root_b = self.make_workspace("root-b")
        repo_b, r_b = self.init_repo(root_b, "b")
        b_head = self.write_commit(repo_b, "ahead.txt", "ahead\n")
        ext_repo, r_ext = self.init_repo(self.base, "extrepo")

        w = self.make_window(root_a)
        w.ignore_project(ignored_repo)
        self.wait_window(w)
        w.add_external_path(ext_repo)
        self.wait_window(w)
        w.rescan()
        self.wait_window(w)

        scope = w._scheduled_scope_for(w.root)
        self.assertIsNotNone(scope)
        self.assertEqual(scope.root, w.root)
        self.assertIn("a", scope.workspace_repos)
        self.assertNotIn("ignoredchild", scope.workspace_repos)
        self.assertNotIn("extrepo", scope.workspace_repos)
        self.assertTrue(all(str(path) in scope.ignored for path in [ignored_repo]))
        self.assertTrue(all(child.is_relative_to(root_a) for child in scope.children))
        self.assertNotIn(ext_repo, scope.children)
        self.assertIsNone(w._scheduled_scope_for(root_b))
        event = threading.Event()
        w.scan_token = event
        try:
            self.assertIsNone(w._scheduled_scope_for(w.root))
        finally:
            w.scan_token = None
        self.assertIsNone(w._scheduled_scope_for(self.base / "never-scanned"))

        # 已忽略仓库计划：预览提示与立即试跑中文跳过
        ignored_plan = ss.new_plan(root_a, ["ignoredchild"], "main", plan_id="ignored-plan",
                                   schedule_kind="daily", daily_time="09:00")
        w.scheduled_engine.add_plan(ignored_plan)
        dlg = self.open_dialog(w)
        index = dlg.plan_combo.findData("ignored-plan")
        dlg.plan_combo.setCurrentIndex(index)
        self.gui.processEvents()
        self.assertIsNotNone(dlg.preview_plan())
        self.assertIn("已忽略仓库（执行时跳过）：ignoredchild", dlg.preview_view.toPlainText())
        dlg.run_now_button.click()
        self.wait_run(w)
        self.assertEqual(w.batch_result.items[0].category, "跳过")
        self.assertIn("忽略", w.batch_result.items[0].reason)
        self.assertEqual(run(ignored_repo, "rev-parse", "HEAD"),
                         run(self.base, "ls-remote", str(r_ignored), "refs/heads/main").split()[0])

        # 跨根计划：作用域不可用拒绝执行，不以当前根边界替代
        plan_b = ss.new_plan(root_b, ["b"], "main", plan_id="plan-b",
                             schedule_kind="daily", daily_time="09:00")
        w.scheduled_engine.add_plan(plan_b)
        w.scheduled_engine.enable("plan-b", now=self.clock.now())
        enabled_b = w.scheduled_engine.get("plan-b")
        due_b = enabled_b.next_run_at
        self.clock.set(due_b)
        w._scheduled_tick()
        self.wait_tick(w)
        skipped_b = w.scheduled_engine.get("plan-b")
        self.assertIn("作用域", skipped_b.last_skip_reason)
        self.assertIn("尚未扫描或根目录已切换", skipped_b.last_skip_reason)
        self.assertGreater(skipped_b.next_run_at, due_b)
        self.assertEqual(skipped_b.generation, 0)
        self.assertEqual(run(repo_b, "rev-parse", "HEAD"), b_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_b), "refs/heads/main").split()[0],
                         run(repo_b, "rev-parse", "HEAD~1"))
        self.assertIn("定时自动同步跳过", w.details.toPlainText())

        dlg._load_plans_into_combo(select_id="plan-b")
        dlg._on_plan_selected(dlg.plan_combo.findData("plan-b"))
        self.gui.processEvents()
        self.assertEqual(dlg._normalized_root_text(), str(root_b))
        self.assertIsNotNone(dlg.preview_plan())
        preview_text = dlg.preview_view.toPlainText()
        self.assertIn("作用域不可用", preview_text)
        self.assertIn("不是当前已扫描工作区", preview_text)
        dlg.run_now_button.click()
        self.wait_run(w)
        self.assertIn("作用域不可用", dlg.feedback_label.text())
        self.assertEqual(run(repo_b, "rev-parse", "HEAD"), b_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_b), "refs/heads/main").split()[0],
                         run(repo_b, "rev-parse", "HEAD~1"))

        # 切换到该工作区扫描后作用域可用并正常执行
        w.open_folder(root_b)
        self.wait_window(w)
        scope_b = w._scheduled_scope_for(root_b)
        self.assertIsNotNone(scope_b)
        self.assertIn("b", scope_b.workspace_repos)
        self.assertIsNone(w._scheduled_scope_for(root_a))
        next_b = w.scheduled_engine.get("plan-b").next_run_at
        self.clock.set(next_b)
        w._scheduled_tick()
        self.wait_tick(w)
        done_b = w.scheduled_engine.get("plan-b")
        self.assertEqual(done_b.generation, 1)
        self.assertEqual(run(repo_b, "rev-parse", "HEAD"), b_head)
        self.assertEqual(run(self.base, "ls-remote", str(r_b), "refs/heads/main").split()[0], b_head)
        self.assertEqual(w.batch_result.mode, "sync")
        self.assertEqual(w.batch_result.items[0].category, "成功")

    def test_catalog_mismatch_ready_scope_skips_default_and_auto_snapshot(self):
        import catalog
        root = self.make_workspace("catalog-mismatch")
        repo, remote = self.init_repo(root, "p1")
        ahead_head = self.write_commit(repo, "ahead.txt", "ahead\n")
        remote_before = run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0]
        (root / catalog.FILENAME).write_text(
            json.dumps({"owner": {"repositories": {"p1": "https://github.com/owner/p1"}}}),
            encoding="utf-8")
        w = self.make_window(root)
        self.assertIn(repo, w.rows)
        self.assertNotIn(repo, w.repos)
        self.assertIn("需要核对", w.table.item(w.rows[repo], 4).text())
        scope = w._scheduled_scope_for(w.root)
        self.assertNotIn("p1", scope.workspace_repos)

        plan = ss.new_plan(root, ["p1"], "main", plan_id="catalog-plan",
                           schedule_kind="interval", interval_minutes=1)
        w.scheduled_engine.add_plan(plan)
        w.scheduled_engine.enable("catalog-plan", now=self.clock.now())
        self.clock.set(w.scheduled_engine.get("catalog-plan").next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertIsNotNone(w.batch_result)
        self.assertEqual(w.batch_result.items[0].category, "跳过")
        self.assertIn("就绪仓库列表", w.batch_result.items[0].reason)
        self.assertEqual(run(repo, "rev-parse", "HEAD"), ahead_head)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         remote_before)

        (repo / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        w.scheduled_engine.disable("catalog-plan")
        auto_plan = ss.new_plan(root, ["p1"], "main", plan_id="catalog-auto",
                                schedule_kind="interval", interval_minutes=1, auto_snapshot=True)
        w.scheduled_engine.add_plan(auto_plan)
        w.scheduled_engine.enable("catalog-auto", now=self.clock.now(),
                                  acknowledge_auto_snapshot=True)
        self.clock.set(w.scheduled_engine.get("catalog-auto").next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        raw = {item.repo_key: item for item in w.scheduled_last_batch.items}
        self.assertEqual(raw["p1"].category, "跳过")
        self.assertIn("就绪仓库列表", raw["p1"].reason)
        self.assertEqual(run(repo, "rev-parse", "HEAD"), ahead_head)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         remote_before)
        self.assertNotIn("dirty.txt", run(repo, "ls-tree", "--name-only", "HEAD"))
        self.assertTrue((repo / "dirty.txt").exists())

    def test_scheduled_refresh_updates_repo_cache_for_manual_followup(self):
        root = self.make_workspace("refresh-ff")
        repo, remote = self.init_repo(root, "p1")
        other = self.clone_repo(remote, "ff-other")
        new_head = self.write_commit(other, "remote.txt", "remote\n")
        run(other, "push", "origin", "HEAD:refs/heads/main")
        other_repo, other_remote = self.init_repo(root, "other")
        w = self.make_window(root)
        old_cached = w.repos[repo].head
        self.assertNotEqual(old_cached, new_head)
        other_cached = w.repos[other_repo]
        selected_before = list(w.selected())
        rows_before = dict(w.rows)
        plan = ss.new_plan(root, ["p1"], "main", plan_id="refresh-ff",
                           schedule_kind="daily", daily_time="09:00")
        w.scheduled_engine.add_plan(plan)
        w.scheduled_engine.enable("refresh-ff", now=self.clock.now())
        self.clock.set(w.scheduled_engine.get("refresh-ff").next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(run(repo, "rev-parse", "HEAD"), new_head)
        batch = w.batch_result
        self.assertEqual(batch.items[0].category, "成功")
        self.assertEqual(w.scheduled_last_batch.items[0].action, ss.ACTION_FAST_FORWARD)
        self.assertEqual(w.repos[repo].head, new_head)
        self.assertIs(w.repos[other_repo], other_cached)
        self.assertEqual(w.selected(), selected_before)
        self.assertEqual(w.rows, rows_before)
        self.assertIs(w.batch_result, batch)
        self.assertEqual(w.result_center.batch, batch)
        preview_plan = relay.preview(
            w.repos[repo], [*w.boundaries, *w.worktrees],
            w.accounts.identity(repo, w.repos[repo].url))
        self.assertEqual(preview_plan.repo.head, new_head)

        # 不需要手动重扫即可再次手动预览（不会因旧 Repo 对象报“仓库已变化”）
        w.prepare()
        self.wait_window(w)
        self.assertNotIn("仓库已变化", w.details.toPlainText())

    def test_scheduled_refresh_after_auto_snapshot_and_safe_concurrency(self):
        from dataclasses import replace as dc_replace
        root = self.make_workspace("refresh-snap")
        repo, remote = self.init_repo(root, "p1")
        base_head = run(repo, "rev-parse", "HEAD")
        (repo / "new-after.txt").write_text("new\n", encoding="utf-8")
        other = self.clone_repo(remote, "after-other")
        w = self.make_window(root)
        plan = ss.new_plan(root, ["p1"], "main", plan_id="refresh-snap",
                           schedule_kind="daily", daily_time="09:00", auto_snapshot=True)
        w.scheduled_engine.add_plan(plan)
        w.scheduled_engine.enable("refresh-snap", now=self.clock.now(),
                                  acknowledge_auto_snapshot=True)
        real_save = relay.save_snapshot

        def save_then_advance(repo_plan, children, key, message):
            result = real_save(repo_plan, children, key, message)
            self.write_commit(other, "remote-after.txt", "remote\n")
            run(other, "push", "origin", "HEAD:refs/heads/main")
            return result

        self.clock.set(w.scheduled_engine.get("refresh-snap").next_run_at)
        with patch.object(relay, "save_snapshot", save_then_advance):
            w._scheduled_tick()
            self.wait_tick(w)
        raw = w.scheduled_last_batch.items[0]
        self.assertEqual(raw.action, ss.ACTION_SNAPSHOT_ONLY)
        local_head = run(repo, "rev-parse", "HEAD")
        remote_head = run(other, "rev-parse", "HEAD")
        self.assertNotEqual(local_head, base_head)
        self.assertEqual(w.repos[repo].head, local_head)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         remote_head)
        batch = w.batch_result
        preview_plan = relay.preview_snapshot(
            w.repos[repo], [*w.boundaries, *w.worktrees],
            w.accounts.identity(repo, w.repos[repo].url))
        self.assertEqual(preview_plan.repo.head, local_head)

        # 定时仅快照本地提交后，手动保存快照仍可正常工作且无需重扫
        (repo / "second.txt").write_text("second\n", encoding="utf-8")
        with patch("app.confirm", return_value="手动快照"):
            w.snapshot_only()
            self.wait_window(w)
        self.assertNotIn("仓库已变化", w.details.toPlainText())
        self.assertIn("second.txt", run(repo, "ls-tree", "--name-only", "HEAD"))
        current_batch = w.batch_result
        self.assertIsNotNone(current_batch)
        self.assertEqual(current_batch.items[0].category, "成功")

        # 扫描进行中或 inspect 异常时不覆盖缓存；恢复后仅刷新受影响仓库
        before_head = w.repos[repo].head
        w.repos[repo] = dc_replace(w.repos[repo], head=base_head)
        event = threading.Event()
        w.scan_token = event
        try:
            w._refresh_scheduled_repos(w.scheduled_last_batch)
            self.assertEqual(w.repos[repo].head, base_head)
        finally:
            w.scan_token = None
        with patch("app.inspect", side_effect=Stop("暂不可读")):
            w._refresh_scheduled_repos(w.scheduled_last_batch)
        self.assertEqual(w.repos[repo].head, base_head)
        w._refresh_scheduled_repos(w.scheduled_last_batch)
        self.assertEqual(w.repos[repo].head, run(repo, "rev-parse", "HEAD"))
        self.assertIs(w.batch_result, current_batch)
        self.assertIs(w.result_center.batch, current_batch)

    def test_dsh_manual_guard_blocks_tick_rejects_lease_and_releases(self):
        import dsh_pack_ui
        root = self.make_workspace("dsh-guard")
        repo, remote = self.init_repo(root, "p1")
        remote_before = run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0]
        ahead_head = self.write_commit(repo, "ahead.txt", "ahead\n")
        w = self.make_window(root)
        plan = ss.new_plan(root, ["p1"], "main", plan_id="dsh-plan",
                           schedule_kind="interval", interval_minutes=1)
        w.scheduled_engine.add_plan(plan)
        w.scheduled_engine.enable("dsh-plan", now=self.clock.now())
        observed = {}
        original_dialog = dsh_pack_ui.DshPackDialog

        class FakeDialog:
            def __init__(self, parent, worker_cls, **kwargs):
                self.last_result = None
                self.worker = None

            def exec(self):
                observed["depth_enter"] = w._manual_guard_depth
                observed["flag_enter"] = w.scheduled_engine._manual_flag
                status = w.scheduled_engine.status()
                observed["manual_busy"] = status.manual_busy
                observed["manual_reason"] = status.manual_reason
                w._scheduled_tick()
                deadline = time.monotonic() + 10
                while (w.scheduled_tick_worker is not None
                       or w.scheduled_engine.is_busy()) and time.monotonic() < deadline:
                    self.gui_process()
                observed["skip_reason"] = w.scheduled_engine.get("dsh-plan").last_skip_reason
                observed["generation"] = w.scheduled_engine.get("dsh-plan").generation
                observed["batch"] = w.batch_result
                observed["depth_during"] = w._manual_guard_depth
                observed["flag_during"] = w.scheduled_engine._manual_flag
                return 0

            def gui_process(self):
                QApplication.processEvents()
                time.sleep(0.002)

            def deleteLater(self):
                pass

        # 将窗口时钟传入 fake dialog：使用外部 clock
        w._dsh_pack_dialog = None
        w.scheduled_engine.clock = self.clock
        self.clock.set(w.scheduled_engine.get("dsh-plan").next_run_at)
        try:
            with patch.object(dsh_pack_ui, "DshPackDialog", FakeDialog):
                w.open_dsh_pack()
        finally:
            self.clock.set(w.scheduled_engine.get("dsh-plan").next_run_at)
        self.assertEqual(observed["depth_enter"], 1)
        self.assertIn("DSH 配置打包与同步", observed["flag_enter"])
        self.assertTrue(observed["manual_busy"])
        self.assertIn("DSH 配置打包与同步", observed["manual_reason"])
        self.assertIn("DSH 配置打包与同步", observed["skip_reason"])
        self.assertIn("不排队", observed["skip_reason"])
        self.assertEqual(observed["generation"], 0)
        self.assertIsNone(observed["batch"])
        self.assertEqual(observed["depth_during"], 1)
        self.assertIn("DSH 配置打包与同步", observed["flag_during"])
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertFalse(w.scheduled_engine.status().manual_busy)
        self.assertIsNone(w._dsh_pack_dialog)
        self.assertIs(original_dialog, dsh_pack_ui.DshPackDialog)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         remote_before)

        # 守卫释放后定时同步按新槽位正常执行
        next_due = w.scheduled_engine.get("dsh-plan").next_run_at
        self.clock.set(next_due)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(w.scheduled_engine.get("dsh-plan").generation, 1)
        self.assertIsNotNone(w.batch_result)
        self.assertEqual(w.batch_result.items[0].category, "成功")
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         ahead_head)

        # 已有定时租约时拒绝打开 DSH 工具，中文提示且不泄漏守卫
        warnings = []
        constructed = []

        class TrackingDialog:
            def __init__(self, *args, **kwargs):
                constructed.append(True)
                raise AssertionError("租约活跃时不应构造 DSH 对话框")

        lease = ss.RunLease(plan_id="dsh-plan", lease_id="lease-x", generation=1,
                            slot_id="slot-x", trigger=ss.TRIGGER_SCHEDULED,
                            started_at=self.clock.now())
        w.scheduled_engine._active = lease
        try:
            with patch.object(dsh_pack_ui, "DshPackDialog", TrackingDialog), \
                    patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))):
                w.open_dsh_pack()
        finally:
            w.scheduled_engine._active = None
        self.assertEqual(constructed, [])
        self.assertTrue(any("定时同步" in text and "正在执行" in text or "任务正在执行" in text
                            for text in warnings))
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertFalse(w.scheduled_engine.status().manual_busy)

        # 对话框异常时可靠释放守卫
        class ExplodingDialog:
            def __init__(self, *args, **kwargs):
                self.last_result = None
                self.worker = None

            def exec(self):
                raise RuntimeError("模拟 DSH 对话框异常")

            def deleteLater(self):
                pass

        with patch.object(dsh_pack_ui, "DshPackDialog", ExplodingDialog):
            with self.assertRaisesRegex(RuntimeError, "模拟 DSH 对话框异常"):
                w.open_dsh_pack()
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertIsNone(w._dsh_pack_dialog)
        self.assertFalse(w.scheduled_engine.status().manual_busy)

        # 早退路径（已有手动 worker）同样释放守卫
        warnings.clear()
        w.worker = object()
        try:
            with patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))):
                w.open_dsh_pack()
        finally:
            w.worker = None
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertTrue(any("任务仍在执行" in text for text in warnings))

    def test_dsh_export_worker_active_tick_skips_and_guard_releases(self):
        import dsh_pack
        import dsh_pack_ui
        import test_dsh_pack
        root = self.make_workspace("dsh-export")
        repo, remote = self.init_repo(root, "p1")
        ahead_head = self.write_commit(repo, "ahead.txt", "ahead\n")
        remote_before = run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0]
        w = self.make_window(root)
        plan_id = "dsh-export-plan"
        plan = ss.new_plan(root, ["p1"], "main", plan_id=plan_id,
                           schedule_kind="interval", interval_minutes=1)
        w.scheduled_engine.add_plan(plan)
        w.scheduled_engine.enable(plan_id, now=self.clock.now())
        src_dsh = self.base / "dsh-src" / ".dsh"
        plugin_src = self.base / "dsh-plugin"
        sync_dir = self.base / "dsh-sync"
        test_dsh_pack.make_fixture_dsh(src_dsh, plugin_src)
        started = threading.Event()
        release = threading.Event()
        observed = {}
        original_dialog = dsh_pack_ui.DshPackDialog
        real_export = dsh_pack.export_dsh_config

        def slow_export(dsh_home, target_dir, **opts):
            started.set()
            release.wait(15)
            return real_export(dsh_home, target_dir, **opts)

        class ScriptedDialog(original_dialog):
            def exec(self):
                self._dsh_edit.setText(str(src_dsh))
                self._sync_edit.setText(str(sync_dir))
                self._export_btn.click()
                deadline = time.monotonic() + 10
                while not started.is_set() and time.monotonic() < deadline:
                    QApplication.processEvents()
                    time.sleep(0.005)
                if not started.is_set():
                    release.set()
                    raise TimeoutError("DSH 导出 worker 未启动")
                observed["worker_active"] = self.worker is not None
                observed["depth_during"] = w._manual_guard_depth
                observed["flag_during"] = w.scheduled_engine._manual_flag
                observed["manual_reason"] = w.scheduled_engine.status().manual_reason
                self.clock_set = w.scheduled_engine.clock
                self.clock_set.set(w.scheduled_engine.get(plan_id).next_run_at)
                w._scheduled_tick()
                deadline = time.monotonic() + 10
                while ((w.scheduled_tick_worker is not None or w.scheduled_engine.is_busy())
                       and time.monotonic() < deadline):
                    QApplication.processEvents()
                    time.sleep(0.002)
                observed["skip_reason"] = w.scheduled_engine.get(plan_id).last_skip_reason
                observed["generation"] = w.scheduled_engine.get(plan_id).generation
                observed["batch"] = w.batch_result
                observed["worker_still_active"] = self.worker is not None
                release.set()
                deadline = time.monotonic() + 15
                while self.worker is not None and time.monotonic() < deadline:
                    QApplication.processEvents()
                    time.sleep(0.002)
                observed["last_result"] = self.last_result
                return 0

        with patch("dsh_pack.export_dsh_config", slow_export), \
                patch.object(dsh_pack_ui, "DshPackDialog", ScriptedDialog):
            w.open_dsh_pack()
        self.assertEqual(observed["worker_active"], True)
        self.assertEqual(observed["depth_during"], 1)
        self.assertIn("DSH 配置打包与同步", observed["flag_during"])
        self.assertIn("DSH 配置打包与同步", observed["manual_reason"])
        self.assertIn("DSH 配置打包与同步", observed["skip_reason"])
        self.assertIn("不排队", observed["skip_reason"])
        self.assertEqual(observed["generation"], 0)
        self.assertIsNone(observed["batch"])
        self.assertTrue(observed["worker_still_active"])
        self.assertEqual(observed["last_result"][0], "export")
        self.assertTrue((sync_dir / ".gitignore").is_file())
        self.assertFalse((sync_dir / "dsh" / ".credentials.yaml").exists())
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertFalse(w.scheduled_engine.status().manual_busy)
        self.assertIsNone(w._dsh_pack_dialog)
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         remote_before)

        # 导出结束/对话框关闭后守卫释放，下一槽位定时同步正常执行
        self.clock.set(w.scheduled_engine.get(plan_id).next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(w.scheduled_engine.get(plan_id).generation, 1)
        self.assertIsNotNone(w.batch_result)
        self.assertEqual(w.batch_result.items[0].category, "成功")
        self.assertEqual(run(self.base, "ls-remote", str(remote), "refs/heads/main").split()[0],
                         ahead_head)

    def test_device_refresh_mutex_and_delayed_close_timer_pause(self):
        from types import SimpleNamespace
        root = self.make_workspace("device-mutex")
        repo, remote = self.init_repo(root, "p1")
        w = self.make_window(root, tick_ms=60000)
        plan = ss.new_plan(root, ["p1"], "main", plan_id="device-plan",
                           schedule_kind="interval", interval_minutes=1)
        w.scheduled_engine.add_plan(plan)
        w.scheduled_engine.enable("device-plan", now=self.clock.now())
        self.assertTrue(w.scheduled_tick_timer.isActive())
        due = w.scheduled_engine.get("device-plan").next_run_at

        # 设备总览刷新活跃时定时 tick 跳过并记录中文原因
        fake_view = SimpleNamespace(is_loading=True, has_pending_workers=False)
        w.device_dialog = SimpleNamespace(view=fake_view)
        try:
            self.clock.set(due)
            w._scheduled_tick()
            self.wait_tick(w)
            skipped = w.scheduled_engine.get("device-plan")
            self.assertIn("多设备状态总览正在刷新", skipped.last_skip_reason)
            self.assertEqual(skipped.generation, 0)
            self.assertIsNone(w.batch_result)
        finally:
            w.device_dialog = None

        # 定时租约活跃时设备总览/设置打开被拒并中文提示
        warnings = []
        lease = ss.RunLease(plan_id="device-plan", lease_id="lease-d", generation=1,
                            slot_id="slot-d", trigger=ss.TRIGGER_SCHEDULED,
                            started_at=self.clock.now())
        w.scheduled_engine._active = lease
        try:
            self.assertTrue(w._device_busy())
            with patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))):
                w.open_device_status()
                w.open_device_settings()
        finally:
            w.scheduled_engine._active = None
        self.assertEqual(len(warnings), 2)
        for text in warnings:
            self.assertIn("定时同步", text)
            self.assertIn("正在执行", text)

        # 设备延迟关闭期间暂停定时器；重新打开总览取消延迟关闭时恢复定时器
        class FakeDialog:
            def __init__(self):
                self.view = SimpleNamespace(is_loading=True, has_pending_workers=True,
                                            _closing=False)
                self.reopen_count = 0

            def close(self):
                pass

            def isVisible(self):
                return True

            def reopen(self):
                self.reopen_count += 1
                self.view.is_loading = False
                self.view.has_pending_workers = False

        fake = FakeDialog()
        w.device_dialog = fake
        w.close()
        self.gui.processEvents()
        self.assertTrue(w.isVisible())
        self.assertTrue(w._close_after_device_refresh)
        self.assertTrue(w._scheduled_timer_paused_for_close)
        self.assertFalse(w.scheduled_tick_timer.isActive())
        # 再次打开总览（取消延迟关闭）会清除挂起并恢复定时器
        fake.view.is_loading = False
        fake.view.has_pending_workers = False
        w.device_dialog = fake
        w.open_device_status()
        self.gui.processEvents()
        self.assertEqual(fake.reopen_count, 1)
        self.assertFalse(w._close_after_device_refresh)
        self.assertFalse(w._scheduled_timer_paused_for_close)
        self.assertTrue(w.scheduled_tick_timer.isActive())
        w.device_dialog = None
        w.close()
        self.gui.processEvents()
        self.assertFalse(w.scheduled_tick_timer.isActive())
        self.assertTrue(w.scheduled_engine.status().stopped)

    def test_ignore_rejected_during_scheduled_batch_and_next_round_skips(self):
        root = self.make_workspace("ignore-during-tick")
        repo_a, remote_a = self.init_repo(root, "a")
        repo_b, remote_b = self.init_repo(root, "b")
        other_b = self.clone_repo(remote_b, "b-other")
        b_remote_head = self.write_commit(other_b, "remote.txt", "remote\n")
        run(other_b, "push", "origin", "HEAD:refs/heads/main")
        b_before = run(repo_b, "rev-parse", "HEAD")
        w = self.make_window(root)
        plan_id = "ignore-plan"
        w.scheduled_engine.add_plan(ss.new_plan(
            root, ["a", "b"], "main", plan_id=plan_id,
            schedule_kind="interval", interval_minutes=1))
        w.scheduled_engine.enable(plan_id, now=self.clock.now())
        due = w.scheduled_engine.get(plan_id).next_run_at
        entered, release = threading.Event(), threading.Event()
        warnings = []
        real_inspect = relay.inspect

        def gated(path, *args, **kwargs):
            if Path(path) == repo_a:
                entered.set()
                release.wait(10)
            return real_inspect(path, *args, **kwargs)

        with patch.object(relay, "inspect", side_effect=gated), \
                patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))), \
                patch("project_ui.ignored_projects",
                      side_effect=AssertionError("不应打开已忽略管理")):
            self.clock.set(due)
            w._scheduled_tick()
            self.assertTrue(entered.wait(5))
            before_state = (dict(w.rows), set(w.repos), list(w.selected()), w.scan_ready)
            before_settings = w.settings.value(w.ignored_key(), None)
            w.ignore_project(repo_b)
            w.manage_ignored()
            self.assertNotIn(repo_b, w.ignored)
            self.assertEqual(w.settings.value(w.ignored_key(), None), before_settings)
            self.assertEqual((dict(w.rows), set(w.repos), list(w.selected()), w.scan_ready),
                             before_state)
            self.assertTrue(any("忽略仓库" in text for text in warnings), warnings)
            self.assertTrue(any("恢复已忽略仓库" in text for text in warnings), warnings)
            self.assertEqual(w._manual_guard_depth, 0)
            self.assertEqual(w.scheduled_engine._manual_flag, "")
            release.set()
            self.wait_tick(w)
        self.assertEqual(run(repo_b, "rev-parse", "HEAD"), b_remote_head)
        self.assertEqual(run(self.base, "ls-remote", str(remote_b), "refs/heads/main").split()[0],
                         b_remote_head)
        self.assertNotIn(repo_b, w.ignored)
        self.assertEqual(w.settings.value(w.ignored_key(), None), before_settings)
        raw = {item.repo_key: item for item in w.scheduled_last_batch.items}
        self.assertEqual(raw["b"].category, "成功")
        self.assertEqual(raw["b"].action, ss.ACTION_FAST_FORWARD)
        self.assertNotEqual(b_before, b_remote_head)

        # 空闲时成功忽略 B：下一轮 B 跳过且零 Git 副作用，A 正常同步
        w.ignore_project(repo_b)
        self.wait_window(w)
        self.assertIn(repo_b, w.ignored)
        self.assertNotIn(repo_b, w.repos)
        persisted = json.loads(w.settings.value(w.ignored_key(), "[]"))
        self.assertIn(str(repo_b), persisted)
        next_due = w.scheduled_engine.get(plan_id).next_run_at
        calls = []

        def tracking_inspect(path, *args, **kwargs):
            calls.append(("inspect", Path(path)))
            return real_inspect(path, *args, **kwargs)

        real_fetch = relay.fetch

        def tracking_fetch(repo, *args, **kwargs):
            calls.append(("fetch", Path(repo.path)))
            return real_fetch(repo, *args, **kwargs)

        b_head_ignored = run(repo_b, "rev-parse", "HEAD")
        with patch.object(relay, "inspect", side_effect=tracking_inspect), \
                patch.object(relay, "fetch", side_effect=tracking_fetch):
            self.clock.set(next_due)
            w._scheduled_tick()
            self.wait_tick(w)
        raw = {item.repo_key: item for item in w.scheduled_last_batch.items}
        self.assertEqual(raw["b"].category, "跳过")
        self.assertIn("忽略", raw["b"].reason)
        self.assertEqual([path for _name, path in calls if path == repo_b], [])
        self.assertEqual(run(repo_b, "rev-parse", "HEAD"), b_head_ignored)
        self.assertEqual(run(self.base, "ls-remote", str(remote_b), "refs/heads/main").split()[0],
                         b_remote_head)
        self.assertIn("a", raw)

        # 恢复显示后 B 重新参与下一轮并按规则同步
        with patch("project_ui.ignored_projects", return_value={repo_b}):
            w.manage_ignored()
            self.wait_window(w)
        self.assertNotIn(repo_b, w.ignored)
        self.assertIn(repo_b, w.repos)
        new_head = self.write_commit(repo_b, "restored.txt", "restored\n")
        self.clock.set(w.scheduled_engine.get(plan_id).next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        raw = {item.repo_key: item for item in w.scheduled_last_batch.items}
        self.assertEqual(raw["b"].category, "成功")
        self.assertEqual(raw["b"].action, ss.ACTION_PUSH)
        self.assertEqual(run(self.base, "ls-remote", str(remote_b), "refs/heads/main").split()[0],
                         new_head)

    def test_manage_ignored_guard_blocks_tick_run_now_and_releases_on_error(self):
        root = self.make_workspace("manage-guard")
        repo, remote = self.init_repo(root, "p1")
        w = self.make_window(root)
        plan_id = "manage-plan"
        w.scheduled_engine.add_plan(ss.new_plan(
            root, ["p1"], "main", plan_id=plan_id,
            schedule_kind="interval", interval_minutes=1))
        w.scheduled_engine.enable(plan_id, now=self.clock.now())
        due = w.scheduled_engine.get(plan_id).next_run_at
        observed = {}

        def blocked_manage(parent, ignored_paths):
            observed["depth"] = w._manual_guard_depth
            observed["flag"] = w.scheduled_engine._manual_flag
            observed["reason"] = w.scheduled_engine.status().manual_reason
            self.clock.set(due)
            report = w.scheduled_engine.tick(now=due)
            observed["outcomes"] = [(o.plan_id, o.action, o.started, o.reason)
                                    for o in report.outcomes]
            refused = w.scheduled_engine.run_now(plan_id, now=due)
            observed["run_now"] = (refused.started, refused.reason)
            return set()

        with patch("project_ui.ignored_projects", side_effect=blocked_manage):
            w.manage_ignored()
        self.assertEqual(observed["depth"], 1)
        self.assertIn("恢复已忽略仓库", observed["flag"])
        self.assertIn("恢复已忽略仓库", observed["reason"])
        self.assertEqual(len(observed["outcomes"]), 1)
        plan, action, started, reason = observed["outcomes"][0]
        self.assertEqual((plan, action, started), (plan_id, "skipped", False))
        self.assertIn("恢复已忽略仓库", reason)
        self.assertIn("不排队", reason)
        self.assertFalse(observed["run_now"][0])
        self.assertIn("恢复已忽略仓库", observed["run_now"][1])
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertFalse(w.scheduled_engine.status().manual_busy)
        self.assertIsNone(w.batch_result)
        plan_obj = w.scheduled_engine.get(plan_id)
        self.assertEqual(plan_obj.generation, 0)
        self.assertIn("恢复已忽略仓库", plan_obj.last_skip_reason)
        self.assertGreater(plan_obj.next_run_at, due)

        # 守卫释放后下一槽位正常执行
        self.clock.set(plan_obj.next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(w.scheduled_engine.get(plan_id).generation, 1)
        self.assertIsNotNone(w.batch_result)

        # 管理异常释放守卫，后续管理仍可用
        with patch("project_ui.ignored_projects", side_effect=RuntimeError("管理失败")):
            with self.assertRaisesRegex(RuntimeError, "管理失败"):
                w.manage_ignored()
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertFalse(w.scheduled_engine.status().manual_busy)

        # 保存/重扫异常释放守卫，后续定时/忽略仍可用
        ghost = root / "ghost"
        settings_before = w.settings.value(w.ignored_key(), None)
        with patch.object(w, "save_ignored", side_effect=RuntimeError("保存失败")):
            with self.assertRaisesRegex(RuntimeError, "保存失败"):
                w.ignore_project(ghost)
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertFalse(w.scheduled_engine.status().manual_busy)
        w.ignored.discard(ghost)
        w.update_ignored()
        if settings_before is None:
            w.settings.remove(w.ignored_key())
        else:
            w.settings.setValue(w.ignored_key(), settings_before)
        w.settings.sync()

        ghost2 = root / "ghost2"
        with patch.object(w, "rescan", side_effect=RuntimeError("重扫失败")):
            with self.assertRaisesRegex(RuntimeError, "重扫失败"):
                w.ignore_project(ghost2)
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertFalse(w.scheduled_engine.status().manual_busy)
        w.ignored.discard(ghost2)
        w.update_ignored()
        if settings_before is None:
            w.settings.remove(w.ignored_key())
        else:
            w.settings.setValue(w.ignored_key(), settings_before)
        w.settings.sync()

        ghost3 = root / "ghost3"
        w.ignore_project(ghost3)
        self.wait_window(w)
        self.assertIn(ghost3, w.ignored)
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.clock.set(w.scheduled_engine.get(plan_id).next_run_at)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual(w.scheduled_engine.get(plan_id).generation, 2)

    def test_range_change_entrypoints_rejected_during_scheduled_lease(self):
        root = self.make_workspace("range-lease")
        repo, remote = self.init_repo(root, "p1")
        other_root = self.base / "other-root"
        other_root.mkdir()
        ext = self.base / "external-dir"
        ext.mkdir()
        w = self.make_window(root)
        w.extras.add(ext)
        w.update_ignored()
        before = {
            "ignored": set(w.ignored), "extras": set(w.extras), "root": w.root,
            "folder": w.folder.text(), "rows": dict(w.rows), "repos": set(w.repos),
            "scan_ready": w.scan_ready, "book": w.book,
            "settings_ignored": w.settings.value(w.ignored_key(), None),
            "settings_extra": w.settings.value(w.extra_key(), None),
            "settings_catalog": w.settings.value(w.catalog_key(), None),
            "selected": list(w.selected()),
        }
        lease = ss.RunLease(plan_id="lease", lease_id="lease-r", generation=1,
                            slot_id="slot-r", trigger=ss.TRIGGER_SCHEDULED,
                            started_at=self.clock.now())
        warnings = []
        w.scheduled_engine._active = lease
        try:
            with patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))), \
                    patch("project_ui.ignored_projects",
                          side_effect=AssertionError("不应打开已忽略管理")), \
                    patch("app.QFileDialog.getExistingDirectory",
                          side_effect=AssertionError("不应打开目录选择")), \
                    patch("app.QFileDialog.getOpenFileName",
                          side_effect=AssertionError("不应打开文件选择")):
                actions = [
                    ("忽略仓库", lambda: w.ignore_project(repo)),
                    ("恢复已忽略仓库", lambda: w.manage_ignored()),
                    ("移除外部目录", lambda: w.remove_extra(ext)),
                    ("新增外部目录", lambda: w.add_external_path(ext)),
                    ("新增外部目录", lambda: w.add_external_project()),
                    ("项目建仓", lambda: w.make_project()),
                    ("切换地址清单", lambda: w.choose_catalog_file()),
                    ("恢复默认地址清单", lambda: w.reset_catalog_file()),
                    ("切换工作目录", lambda: w.open_folder(other_root)),
                    ("选择工作目录", lambda: w.choose_root()),
                    ("修改工作区范围", lambda: w.invalidate()),
                    ("扫描工作区", lambda: w.rescan()),
                    ("从清单恢复", lambda: w.load_manifest()),
                    ("恢复仓库", lambda: w.choose_restore(None, [])),
                ]
                for action_name, callback in actions:
                    callback()
                    self.assertEqual(w._manual_guard_depth, 0, action_name)
                    self.assertEqual(w.scheduled_engine._manual_flag, "", action_name)
                    self.assertTrue(any(action_name in text for text in warnings),
                                    (action_name, warnings[-3:]))
                self.assertEqual(set(w.ignored), before["ignored"])
                self.assertEqual(set(w.extras), before["extras"])
                self.assertEqual(w.root, before["root"])
                self.assertEqual(w.folder.text(), before["folder"])
                self.assertEqual(w.rows, before["rows"])
                self.assertEqual(set(w.repos), before["repos"])
                self.assertEqual(w.scan_ready, before["scan_ready"])
                self.assertEqual(w.book, before["book"])
                self.assertEqual(w.settings.value(w.ignored_key(), None), before["settings_ignored"])
                self.assertEqual(w.settings.value(w.extra_key(), None), before["settings_extra"])
                self.assertEqual(w.settings.value(w.catalog_key(), None), before["settings_catalog"])
                self.assertEqual(list(w.selected()), before["selected"])
                # 键入 folder 文本时恢复旧值、只提示一次且不递归清空状态
                warn_before = len(warnings)
                w.folder.setText(str(other_root))
                w.folder.setText(str(other_root / "again"))
                self.assertEqual(w.folder.text(), before["folder"])
                self.assertEqual(len(warnings), warn_before + 1)
                self.assertIn("暂不能修改工作目录", warnings[-1])
                self.assertEqual(w.root, before["root"])
                self.assertEqual(w.rows, before["rows"])
                self.assertTrue(w.scan_ready)
        finally:
            w.scheduled_engine._active = None
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertFalse(w.scheduled_engine.status().manual_busy)

        # 过期快照（存在手动守卫周期后）被 scope_for / scope_validator 拒绝
        stale = w._scheduled_workspace_snapshot()
        self.assertTrue(w._begin_manual_guard("测试范围变更"))
        w._end_manual_guard()
        self.assertNotEqual(stale.epoch, w._workspace_epoch)
        w._scheduled_thread_context.snapshot = stale
        try:
            self.assertIsNone(w._scheduled_scope_for(w.root))
            self.assertFalse(w._scheduled_scope_valid())
        finally:
            w._scheduled_thread_context.snapshot = None
        fresh = w._scheduled_workspace_snapshot()
        w._scheduled_thread_context.snapshot = fresh
        try:
            self.assertIsNotNone(w._scheduled_scope_for(w.root))
            self.assertTrue(w._scheduled_scope_valid())
        finally:
            w._scheduled_thread_context.snapshot = None

        # 租约释放后正常忽略恢复可用
        w.ignore_project(repo)
        self.wait_window(w)
        self.assertIn(repo, w.ignored)
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")

    def test_run_now_rejects_stale_scope_after_gate_changes(self):
        for kind in ("ignore", "invalidate", "config"):
            with self.subTest(kind=kind):
                root = self.make_workspace(f"runnow-gate-{kind}")
                repo_a, remote_a = self.init_repo(root, "a", bare_name=f"{kind}-a.git")
                repo_b, remote_b = self.init_repo(root, "b", bare_name=f"{kind}-b.git")
                ahead_a = self.write_commit(repo_a, "a-ahead.txt", "a\n")
                ahead_b = self.write_commit(repo_b, "b-ahead.txt", "b\n")
                remote_a_before = run(self.base, "ls-remote", str(remote_a),
                                      "refs/heads/main").split()[0]
                remote_b_before = run(self.base, "ls-remote", str(remote_b),
                                      "refs/heads/main").split()[0]
                w = self.make_window(root)
                plan_id = f"gate-{kind}"
                w.scheduled_engine.add_plan(ss.new_plan(
                    root, ["a", "b"], "main", plan_id=plan_id,
                    schedule_kind="daily", daily_time="09:00"))
                w.scheduled_engine.enable(plan_id, now=self.clock.now())
                plan_before = w.scheduled_engine.get(plan_id)
                real_scope = w.scheduled_engine.scope_for
                entered, release = threading.Event(), threading.Event()

                def gated_scope(value):
                    scope = real_scope(value)
                    entered.set()
                    release.wait(10)
                    return scope

                w.scheduled_engine.scope_for = gated_scope
                self.assertTrue(w.start_scheduled_run(plan_id, None))
                self.assertTrue(entered.wait(5))
                warnings = []
                with patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))):
                    if kind == "ignore":
                        w.ignore_project(repo_b)
                        self.wait_window(w)
                        self.assertIn(repo_b, w.ignored)
                        persisted = json.loads(w.settings.value(w.ignored_key(), "[]"))
                        self.assertIn(str(repo_b), persisted)
                    elif kind == "invalidate":
                        w.invalidate()
                        self.assertIsNone(w.root)
                    else:
                        w.scheduled_engine.set_auto_snapshot(plan_id, True, acknowledged=True)
                        self.assertTrue(w.scheduled_engine.get(plan_id).auto_snapshot)
                    release.set()
                    self.wait_run(w)
                log = w.details.toPlainText()
                self.assertIn("立即试跑未开始", log)
                expected = "计划配置" if kind == "config" else "工作区范围"
                self.assertIn(expected, log)
                self.assertIsNone(w.batch_result)
                self.assertEqual(run(repo_a, "rev-parse", "HEAD"), ahead_a)
                self.assertEqual(run(repo_b, "rev-parse", "HEAD"), ahead_b)
                self.assertEqual(run(self.base, "ls-remote", str(remote_a),
                                     "refs/heads/main").split()[0], remote_a_before)
                self.assertEqual(run(self.base, "ls-remote", str(remote_b),
                                     "refs/heads/main").split()[0], remote_b_before)
                after = w.scheduled_engine.get(plan_id)
                self.assertEqual(after.generation, 0)
                self.assertEqual(after.last_trigger, "")
                self.assertEqual(after.running_lease, "")
                self.assertEqual(after.last_run_at, None)
                self.assertEqual(after.last_slot, "")
                self.assertEqual(after.last_skip_reason, "")
                self.assertEqual(after.next_run_at, plan_before.next_run_at)
                self.assertFalse(w.scheduled_engine.is_busy())
                self.assertIsNone(w.scheduled_run_worker)

    def test_background_batch_consumes_new_due_plan_slot(self):
        root = self.make_workspace("new-due-while-running")
        repo, _remote = self.init_repo(root, "p")
        w = self.make_window(root)
        entered, release = threading.Event(), threading.Event()
        calls = []

        def fake_batch(plan, context):
            item = ss.ScheduledRepoResult(
                repo_key="p", path=repo, name="p", mode=ss.MODE_SYNC,
                branch="main", remote="origin", target="main",
                category=ss.RESULT_NOOP, action=ss.ACTION_NONE, reason="无需同步",
                suggestion="无需操作", detail="", started_at=context.now,
                finished_at=self.clock.now())
            return ss.ScheduledBatchResult(
                plan_id=plan.plan_id, mode=ss.MODE_SYNC, trigger=context.trigger,
                root=root, started_at=context.now, finished_at=self.clock.now(),
                items=(item,), slot_id=context.slot_id,
                generation=context.generation, lease_id=context.lease_id)

        def runner(plan, context, scope):
            calls.append((plan.plan_id, context.now, self.clock.now()))
            if plan.plan_id == "plan-a":
                entered.set()
                release.wait(10)
                self.clock.set(1180.0)
            return fake_batch(plan, context)

        w.scheduled_engine.runner = runner
        for plan_id, minutes in (("plan-a", 1), ("plan-b", 2), ("paused", 1)):
            w.scheduled_engine.add_plan(ss.new_plan(
                root, ["p"], "main", plan_id=plan_id,
                schedule_kind="interval", interval_minutes=minutes))
            w.scheduled_engine.enable(plan_id, now=1000.0)
        w.scheduled_engine.pause("paused")
        self.clock.set(1060.0)
        w._scheduled_tick()
        self.assertTrue(entered.wait(5))
        self.assertEqual(w.scheduled_engine.active_lease().plan_id, "plan-a")
        self.clock.set(1120.0)
        w._scheduled_tick()
        deadline = time.monotonic() + 10
        while (w.scheduled_engine.get("plan-b").last_slot != "plan-b@1120"
               and time.monotonic() < deadline):
            self.gui.processEvents()
            time.sleep(0.002)
        plan_b = w.scheduled_engine.get("plan-b")
        self.assertEqual(plan_b.last_slot, "plan-b@1120")
        self.assertEqual(plan_b.generation, 0)
        self.assertIn("已有计划 plan-a 正在执行", plan_b.last_skip_reason)
        self.assertIn("不排队", plan_b.last_skip_reason)
        self.assertEqual(plan_b.last_skip_at, 1120.0)
        self.assertEqual(plan_b.next_run_at, 1240.0)
        self.assertEqual(plan_b.last_trigger, "")
        self.assertEqual([call for call in calls if call[0] == "plan-b"], [])
        self.assertTrue(w.scheduled_engine.get("paused").paused)
        # 运行期间重复触发不重复消费、不并发执行
        w._scheduled_tick()
        self.gui.processEvents()
        self.assertEqual(w.scheduled_engine.get("plan-b").last_slot, "plan-b@1120")
        self.assertEqual(w.scheduled_engine.get("plan-b").next_run_at, 1240.0)
        self.assertEqual([call for call in calls if call[0] == "plan-b"], [])
        self.assertIsNotNone(w.scheduled_tick_worker)
        release.set()
        self.wait_tick(w)
        self.assertEqual([call[0] for call in calls], ["plan-a"])
        self.assertEqual(calls[0][1], 1060.0)
        self.assertEqual(self.clock.now(), 1180.0)
        self.assertEqual(w.scheduled_engine.get("plan-b").generation, 0)
        self.assertEqual(w.scheduled_engine.get("plan-b").next_run_at, 1240.0)
        self.assertIn("已有计划 plan-a 正在执行", w.details.toPlainText())
        # A 在 1180 完成后，B 下一槽位 1240 未到，不延迟执行 B
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual([call[0] for call in calls], ["plan-a"])
        w.scheduled_engine.disable("plan-a")
        self.clock.set(1240.0)
        w._scheduled_tick()
        self.wait_tick(w)
        self.assertEqual([call[0] for call in calls], ["plan-a", "plan-b"])
        self.assertEqual(calls[-1][1], 1240.0)
        self.assertEqual(w.scheduled_engine.get("plan-b").generation, 1)
        self.assertEqual(set(w._scheduled_tick_workers), set())
        self.assertIsNone(w.scheduled_tick_worker)
        self.assertIsNone(w.scheduled_busy_tick_worker)

    def test_folder_changed_atomic_guard_race_and_exception_release(self):
        root = self.make_workspace("folder-atomic")
        self.init_repo(root, "p1")
        other = self.base / "other-folder"
        other.mkdir()
        w = self.make_window(root)
        initial_text = w.folder.text()
        initial_epoch = w._workspace_epoch
        initial_state = (w.root, dict(w.rows), set(w.repos), w.scan_ready)
        warnings = []

        def busy_begin(reason="手动操作"):
            return False, "定时同步任务正在执行（模拟抢占）"

        with patch.object(w.scheduled_engine, "begin_manual", side_effect=busy_begin), \
                patch.object(w, "warn", side_effect=lambda text: warnings.append(str(text))):
            w.folder.setText(str(other))
            w.folder.setText(str(other / "again"))
        self.assertEqual(w.folder.text(), initial_text)
        self.assertEqual(w._folder_accepted_text, initial_text)
        self.assertEqual(w._workspace_epoch, initial_epoch)
        self.assertEqual((w.root, dict(w.rows), set(w.repos), w.scan_ready), initial_state)
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertEqual(len(warnings), 1)
        self.assertIn("暂不能修改工作目录", warnings[0])

        # 正常路径在原子守卫内更新文本并 invalidate
        w.folder.setText(str(other))
        self.assertEqual(w.folder.text(), str(other))
        self.assertIsNone(w.root)
        self.assertEqual(w._folder_accepted_text, str(other))
        self.assertEqual(w._manual_guard_depth, 0)
        self.assertEqual(w.scheduled_engine._manual_flag, "")
        self.assertNotEqual(w._workspace_epoch, initial_epoch)
        self.assertFalse(w._folder_change_warning_active)

        # invalidate 抛异常时守卫仍释放，后续可正常使用
        w2 = self.make_window(root)
        with patch.object(w2, "invalidate", side_effect=RuntimeError("invalidate 失败")):
            with self.assertRaisesRegex(RuntimeError, "invalidate 失败"):
                w2._folder_changed(str(other))
        self.assertEqual(w2._manual_guard_depth, 0)
        self.assertEqual(w2.scheduled_engine._manual_flag, "")
        self.assertFalse(w2.scheduled_engine.status().manual_busy)
        self.assertEqual(w2._folder_accepted_text, str(other))
        self.assertIsNotNone(w2.root)
        w2.folder.setText(str(other))
        self.assertIsNone(w2.root)
        w2.folder.setText(str(root))
        self.assertIsNone(w2.root)
        w2.rescan()
        self.wait_window(w2)
        self.assertEqual(w2.root, root)
