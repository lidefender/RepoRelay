"""device_ui.py 离屏界面测试：临时目录、临时 QSettings、注入 provider，不访问真实仓库或网络。"""
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QCloseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

import device_status as ds
import device_ui


class DeviceStatusUiTests(unittest.TestCase):
    def setUp(self):
        self.gui = QApplication.instance() or QApplication([])
        self.gui.setStyle("Fusion")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.t0 = datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc)
        self.t0_iso = ds.utc_now_iso(self.t0)
        self.views = []
        self.dialogs = []
        self.gates = []
        for name in ("脏仓", "待推仓", "同步仓", "无路径仓"):
            (self.base / name).mkdir()

    def tearDown(self):
        for gate in self.gates:
            gate.set()
        for dialog in list(self.dialogs):
            dialog.view.cancel_refresh()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and dialog.view.has_pending_workers:
                self.gui.processEvents()
                time.sleep(0.005)
            dialog.close()
        for view in self.views:
            view.cancel_refresh()
            view.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.gui.processEvents()
            workers = [w for v in self.views for w in list(v._workers)]
            workers += [w for d in self.dialogs for w in list(d.view._workers)]
            if not any(w.isRunning() for w in workers):
                break
            time.sleep(0.005)
        self.gui.processEvents()

    def track(self, view):
        self.views.append(view)
        return view

    def track_dialog(self, dialog):
        self.dialogs.append(dialog)
        return dialog

    def gate(self):
        event = threading.Event()
        self.gates.append(event)
        return event

    def wait_until(self, predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.gui.processEvents()
            if predicate():
                self.gui.processEvents()
                return
            time.sleep(0.005)
        self.fail("等待界面刷新超时")

    def wait_idle(self, view, timeout=15):
        self.wait_until(
            lambda: (not view.is_loading
                     and not any(w.isRunning() for w in list(view._workers))),
            timeout)
        self.gui.processEvents()

    def local_state(self, key, status, *, path_name=None, dirty=False, dirty_count=0,
                    ahead=0, behind=0, verified_at=None, reason=""):
        path = (self.base / path_name) if path_name else None
        return ds.RepoState(
            repo_key=key, branch="main", status=status, dirty=dirty,
            dirty_count=dirty_count, ahead=ahead, behind=behind,
            verified_at=verified_at or self.t0_iso, summary="",
            reason=reason, repo_path=path)

    def other_snapshot(self, *, device_id="otherdevice00001", name="另一台",
                       repo_key="github:other/repo", branch="main", status=ds.STATUS_BEHIND,
                       ahead=0, behind=2, verified_at=None, now=None):
        state = ds.RepoState(
            repo_key=repo_key, branch=branch, status=status, behind=behind, ahead=ahead,
            verified_at=verified_at or self.t0_iso)
        return ds.DeviceSnapshot.from_states(
            [state], device_id=device_id, device_name=name, now=now or self.t0)

    def make_overview(self, *, include_other=True, now=None, settings=None):
        settings = settings or ds.DeviceSettings(
            enabled=True, device_id="localdevice00001", device_name="本机电脑",
            expiry_seconds=86400)
        states = [
            self.local_state("github:me/脏仓", ds.STATUS_DIRTY, path_name="脏仓",
                             dirty=True, dirty_count=1,
                             reason="本机有 1 项未提交改动，未满足已同步条件"),
            self.local_state("github:me/待推仓", ds.STATUS_AHEAD, path_name="待推仓",
                             ahead=2, reason="本地领先远端 2 个提交，待推送"),
            self.local_state("github:me/同步仓", ds.STATUS_SYNCED, path_name="同步仓",
                             reason="已通过远端实测核验：与远端一致且本地无未提交改动"),
            self.local_state("github:me/无路径仓", ds.STATUS_UNKNOWN, path_name="无路径仓",
                             reason="远端核验失败：模拟失败；状态未知"),
        ]
        pull = None
        if settings.enabled:
            snapshots = (self.other_snapshot(),) if include_other else ()
            pull = ds.PullResult(True, ds.DEVICE_OK, snapshots=snapshots)
        return ds.build_overview(settings, states, pull_result=pull, now=now or self.t0)

    def table_cell(self, view, row_index, col):
        item = view.table.item(row_index, col)
        widget = view.table.cellWidget(row_index, col)
        return item, widget

    def button_for_row(self, view, repo_key):
        rows = view.visible_rows()
        for index, row in enumerate(rows):
            if row.repo_key == repo_key:
                widget = view.table.cellWidget(index, 8)
                if widget is not None:
                    return widget
                item = view.table.item(index, 8)
                return item.text() if item is not None else ""
        raise AssertionError(f"未找到行 {repo_key}")

    # ---------- 构造、后台刷新、列与来源 ----------

    def test_construct_does_not_call_provider_and_refresh_renders_chinese(self):
        calls = []

        def provider():
            calls.append(threading.get_ident())
            return self.make_overview()

        view = self.track(device_ui.DeviceStatusView(provider=provider))
        self.assertEqual(calls, [])
        self.assertFalse(view.is_loading)
        self.assertIn("尚未刷新", view.banner.text())
        self.assertEqual(view.visible_rows(), [])

        view.refresh()
        self.assertTrue(view.is_loading)
        self.wait_idle(view)
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(calls[0], threading.get_ident())
        self.assertEqual(view.overview.state, ds.DEVICE_OK)
        self.assertEqual(len(view.visible_rows()), 5)
        headers = [view.table.horizontalHeaderItem(i).text() for i in range(view.table.columnCount())]
        self.assertEqual(headers, ["仓库", "分支", "设备", "状态", "来源", "最后核验时间", "上报时间", "原因", "操作"])
        texts = []
        for index in range(view.table.rowCount()):
            for col in range(view.table.columnCount()):
                item, widget = self.table_cell(view, index, col)
                if item is not None:
                    texts.append(item.text())
                if isinstance(widget, QPushButton):
                    texts.append(widget.text())
        joined = "\n".join(texts)
        self.assertIn("本机未提交", joined)
        self.assertIn("待推送", joined)
        self.assertIn("已同步", joined)
        self.assertIn("远端实测", joined)
        self.assertIn("设备最后上报", joined)
        self.assertIn("另一台", joined)
        self.assertIn("风险仓", view.summary_label.text())
        self.assertIn("5 行", view.summary_label.text())
        sources = {row.repo_key: row.source_label for row in view.visible_rows()}
        self.assertEqual(sources["github:me/脏仓"], "远端实测")
        self.assertEqual(sources["github:other/repo"], "设备最后上报")
        other = [r for r in view.visible_rows() if r.repo_key == "github:other/repo"][0]
        self.assertIn("非实时状态", other.reason)
        self.assertTrue(other.last_verified and other.reported_at)
        # 其他设备行无本机预览按钮
        widget = self.button_for_row(view, "github:other/repo")
        self.assertNotIsInstance(widget, QPushButton)

    def test_refresh_updates_data_from_provider(self):
        overview_one = ds.build_overview(
            ds.DeviceSettings(enabled=False),
            [self.local_state("github:me/同步仓", ds.STATUS_SYNCED, path_name="同步仓")],
            pull_result=None, now=self.t0)
        overview_two = self.make_overview()
        sequence = [overview_one, overview_two]
        calls = {"n": 0}

        def provider():
            value = sequence[min(calls["n"], len(sequence) - 1)]
            calls["n"] += 1
            return value

        view = self.track(device_ui.DeviceStatusView(provider=provider))
        view.refresh()
        self.wait_idle(view)
        self.assertEqual(len(view.visible_rows()), 1)
        self.assertIn("未开启", view.banner.text())
        view.refresh()
        self.wait_idle(view)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(view.visible_rows()), 5)
        self.assertIn("设备最后上报", view.banner.text())

    # ---------- 筛选 ----------

    def test_filters_risk_device_status_and_query(self):
        view = self.track(device_ui.DeviceStatusView(provider=lambda: self.make_overview()))
        view.refresh()
        self.wait_idle(view)
        self.assertEqual(len(view.visible_rows()), 5)

        # 仅风险仓：dirty / ahead / unknown / behind，不含 synced
        view.status_filter.setCurrentIndex(view.status_filter.findData("risk"))
        risk_keys = {row.repo_key for row in view.visible_rows()}
        self.assertEqual(risk_keys, {
            "github:me/脏仓", "github:me/待推仓", "github:me/无路径仓", "github:other/repo"})
        self.assertTrue(all(row.is_risk for row in view.visible_rows()))

        # 指定状态
        view.status_filter.setCurrentIndex(view.status_filter.findData(ds.STATUS_SYNCED))
        self.assertEqual([r.repo_key for r in view.visible_rows()], ["github:me/同步仓"])

        # 指定设备
        view.status_filter.setCurrentIndex(view.status_filter.findData("any"))
        view.device_filter.setCurrentIndex(view.device_filter.findData("otherdevice00001"))
        self.assertEqual([r.repo_key for r in view.visible_rows()], ["github:other/repo"])

        # 关键字：仓库 / 分支 / 中文原因
        view.device_filter.setCurrentIndex(0)
        view.search.setText("待推")
        self.assertEqual([r.repo_key for r in view.visible_rows()], ["github:me/待推仓"])
        view.search.setText("本机有 1 项未提交")
        self.assertEqual([r.repo_key for r in view.visible_rows()], ["github:me/脏仓"])
        view.search.setText("不存在的关键字")
        self.assertEqual(view.visible_rows(), [])
        self.assertEqual(view.table.rowCount(), 1)
        self.assertIn("没有匹配", view.table.item(0, 0).text())
        view.search.clear()
        self.assertEqual(len(view.visible_rows()), 5)

    # ---------- 风险仓进入预览回调 ----------

    def test_risk_row_triggers_preview_callback_and_signal(self):
        callbacks = []
        signals = []
        view = self.track(device_ui.DeviceStatusView(
            provider=lambda: self.make_overview(),
            on_open_preview=lambda path, mode: callbacks.append((path, mode))))
        view.preview_requested.connect(lambda path, mode: signals.append((path, mode)))
        view.refresh()
        self.wait_idle(view)

        dirty_button = self.button_for_row(view, "github:me/脏仓")
        self.assertIsInstance(dirty_button, QPushButton)
        self.assertEqual(dirty_button.text(), "进入预览")
        dirty_button.click()
        self.assertEqual(callbacks[-1], (self.base / "脏仓", "snapshot"))
        self.assertEqual(signals[-1], (self.base / "脏仓", "snapshot"))

        ahead_button = self.button_for_row(view, "github:me/待推仓")
        self.assertIsInstance(ahead_button, QPushButton)
        ahead_button.click()
        self.assertEqual(callbacks[-1], (self.base / "待推仓", "push"))

        # 同步仓非风险、其他设备行非本机：均无「进入预览」按钮
        synced_widget = self.button_for_row(view, "github:me/同步仓")
        self.assertNotIsInstance(synced_widget, QPushButton)
        other_widget = self.button_for_row(view, "github:other/repo")
        self.assertNotIsInstance(other_widget, QPushButton)
        self.assertIn("仅本机可操作", other_widget)

    def test_preview_callback_error_and_missing_path(self):
        def boom(path, mode):
            raise RuntimeError("模拟回调失败")

        view = self.track(device_ui.DeviceStatusView(
            provider=lambda: self.make_overview(), on_open_preview=boom))
        view.refresh()
        self.wait_idle(view)
        self.button_for_row(view, "github:me/脏仓").click()
        self.assertIn("打开预览失败", view.banner.text())
        self.assertIn("模拟回调失败", view.banner.text())

        # 本机风险仓路径不存在：不提供按钮
        missing_state = self.local_state(
            "github:me/已删仓", ds.STATUS_DIRTY, path_name=None, dirty=True, dirty_count=1)
        missing_state = ds.RepoState(
            repo_key="github:me/已删仓", branch="main", status=ds.STATUS_DIRTY,
            dirty=True, dirty_count=1, verified_at=self.t0_iso,
            repo_path=self.base / "不存在目录")
        overview = ds.build_overview(
            ds.DeviceSettings(enabled=True, device_id="localdevice00001", device_name="本机电脑"),
            [missing_state], pull_result=ds.PullResult(True, ds.DEVICE_EMPTY), now=self.t0)
        second = self.track(device_ui.DeviceStatusView(provider=lambda: overview))
        second.refresh()
        self.wait_idle(second)
        widget = self.button_for_row(second, "github:me/已删仓")
        self.assertNotIsInstance(widget, QPushButton)
        self.assertIn("路径不可用", widget)

    # ---------- 旧刷新结果、取消与异常 ----------

    def test_old_refresh_result_and_error_ignored(self):
        old_overview = ds.build_overview(
            ds.DeviceSettings(enabled=False),
            [self.local_state("github:me/旧结果", ds.STATUS_SYNCED, path_name="同步仓")],
            pull_result=None, now=self.t0)
        new_overview = self.make_overview()
        gate = self.gate()
        calls = {"n": 0}

        def provider():
            calls["n"] += 1
            if calls["n"] == 1:
                gate.wait(10)
                return old_overview
            return new_overview

        view = self.track(device_ui.DeviceStatusView(provider=provider))
        view.refresh()
        view.refresh()
        self.wait_until(lambda: view.overview is new_overview and not view.is_loading)
        gate.set()
        self.wait_idle(view)
        self.assertIs(view.overview, new_overview)
        self.assertEqual(len(view.visible_rows()), 5)
        self.assertNotIn("旧结果", {r.repo_key for r in view.visible_rows()})

        # 旧的异常同样不得覆盖新结果
        gate2 = self.gate()
        calls2 = {"n": 0}

        def provider2():
            calls2["n"] += 1
            if calls2["n"] == 1:
                gate2.wait(10)
                raise RuntimeError("旧刷新异常")
            return new_overview

        view2 = self.track(device_ui.DeviceStatusView(provider=provider2))
        view2.refresh()
        view2.refresh()
        self.wait_until(lambda: view2.overview is new_overview and not view2.is_loading)
        gate2.set()
        self.wait_idle(view2)
        self.assertIs(view2.overview, new_overview)
        self.assertEqual(view2.last_error, "")
        self.assertNotIn("刷新设备状态失败", view2.banner.text())

    def test_cancel_refresh_and_provider_error(self):
        gate = self.gate()
        overview = self.make_overview()

        def slow_provider():
            gate.wait(10)
            return overview

        view = self.track(device_ui.DeviceStatusView(provider=slow_provider))
        view.refresh()
        self.assertTrue(view.is_loading)
        view.cancel_refresh()
        self.assertFalse(view.is_loading)
        gate.set()
        self.wait_idle(view)
        self.assertIsNone(view.overview)
        self.assertIn("尚未刷新", view.banner.text())

        def broken():
            raise ValueError("模拟数据源失败 token=ghp_secretvalue123456")

        view2 = self.track(device_ui.DeviceStatusView(provider=broken))
        view2.refresh()
        self.wait_idle(view2)
        self.assertIn("刷新设备状态失败", view2.banner.text())
        self.assertIn("模拟数据源失败", view2.banner.text())
        self.assertNotIn("ghp_secretvalue123456", view2.banner.text())
        self.assertIn("刷新失败", view2.summary_label.text())

        # 出错后仍可再次刷新恢复
        view2.provider = lambda: overview
        view2.refresh()
        self.wait_idle(view2)
        self.assertIs(view2.overview, overview)
        self.assertEqual(len(view2.visible_rows()), 5)

    def test_dialog_reopen_restores_panel_and_cancels_pending_close(self):
        overview = self.make_overview()
        gate = self.gate()
        entered = threading.Event()
        calls = {"n": 0}
        lock = threading.Lock()

        def provider():
            with lock:
                calls["n"] += 1
            entered.set()
            gate.wait(10)
            return overview

        dialog = self.track_dialog(device_ui.DeviceStatusDialog(
            provider=provider, auto_load=False))
        for _ in range(4):
            dialog.show()
            self.gui.processEvents()
            self.assertTrue(dialog.view.isVisible())
            self.assertTrue(dialog.view.table.isVisible())
            self.assertTrue(dialog.view.device_filter.isVisible())
            self.assertTrue(dialog.view.status_filter.isVisible())
            self.assertTrue(dialog.view.search.isVisible())
            self.assertTrue(dialog.view.refresh_button.isVisible())
            self.assertTrue(dialog.close_button.isVisible())
            dialog.close()
            self.assertFalse(dialog.isVisible())

        dialog.reopen()
        self.assertTrue(entered.wait(5))
        dialog.close()
        self.assertTrue(dialog.isVisible())
        self.assertTrue(dialog.view.has_pending_workers)
        self.assertTrue(dialog._close_pending)
        self.assertIn("等待结束后自动关闭", dialog.view.banner.text())
        self.assertFalse(dialog.view.refresh_button.isEnabled())
        self.assertEqual(dialog.view.refresh(), 0)

        dialog.reopen()
        self.assertFalse(dialog._close_pending)
        self.assertFalse(dialog.view._closing)
        self.assertTrue(dialog.view.refresh_button.isEnabled())
        self.assertTrue(dialog.isVisible())
        self.wait_until(lambda: calls["n"] == 2)
        gate.set()
        self.wait_until(lambda: dialog.view.overview is overview
                        and not dialog.view.has_pending_workers)
        self.assertTrue(dialog.isVisible())
        self.assertIn("共", dialog.view.summary_label.text())

    def test_slow_dialog_close_is_nonblocking_and_past_old_timeout(self):
        overview = self.make_overview()
        gate = self.gate()
        entered = threading.Event()

        def slow():
            entered.set()
            gate.wait(10)
            return overview

        dialog = self.track_dialog(device_ui.DeviceStatusDialog(
            provider=slow, auto_load=False))
        dialog.show()
        dialog.view.refresh()
        self.assertTrue(entered.wait(5))
        started = time.monotonic()
        dialog.close()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.view.is_loading)
        self.assertTrue(dialog.view.has_pending_workers)
        self.assertIn("等待结束后自动关闭", dialog.view.banner.text())
        self.assertFalse(dialog.view.refresh_button.isEnabled())
        self.assertEqual(dialog.view.refresh(), 0)

        # 旧实现等待 3 秒后仍接受关闭；现在保持超过 3 秒仍响应事件且不销毁运行线程
        ticks = []
        QTimer.singleShot(100, lambda: ticks.append(time.monotonic()))
        deadline = time.monotonic() + 3.2
        while time.monotonic() < deadline:
            self.gui.processEvents()
            time.sleep(0.01)
        self.assertEqual(len(ticks), 1)
        self.assertLess(ticks[0] - started, 1.5)
        self.assertTrue(dialog.isVisible())
        self.assertTrue(dialog.view.has_pending_workers)
        workers = list(dialog.view._workers)
        self.assertEqual(len(workers), 1)
        self.assertTrue(workers[0].isRunning())

        dialog.close()
        self.assertTrue(dialog.isVisible())
        gate.set()
        self.wait_until(lambda: not dialog.isVisible()
                        and not dialog.view.has_pending_workers)
        self.assertEqual(list(dialog.view._workers), [])
        self.assertIsNone(dialog.view.overview)

    def test_workers_idle_once_in_gui_thread_and_timeout_error_honest(self):
        overview = self.make_overview()
        gate = self.gate()
        entered = threading.Event()
        calls = {"n": 0}
        lock = threading.Lock()
        main_id = threading.get_ident()

        def slow():
            with lock:
                calls["n"] += 1
                if calls["n"] == 2:
                    entered.set()
            gate.wait(10)
            return overview

        view = self.track(device_ui.DeviceStatusView(provider=slow))
        idle_threads = []
        finished_threads = []
        view.workers_idle.connect(lambda: idle_threads.append(threading.get_ident()))
        original = device_ui.DeviceStatusView._worker_finished

        def spy(self, worker):
            finished_threads.append(threading.get_ident())
            return original(self, worker)

        with patch.object(device_ui.DeviceStatusView, "_worker_finished", spy):
            view.show()
            view.refresh()
            view.refresh()
            self.assertTrue(entered.wait(5))
            view.close()
            self.assertTrue(view.isVisible())
            self.assertTrue(view.has_pending_workers)
            self.assertFalse(view.refresh_button.isEnabled())
            gate.set()
            self.wait_until(lambda: not view.has_pending_workers and not view.isVisible())
        self.assertEqual(idle_threads, [main_id])
        self.assertEqual(finished_threads, [main_id, main_id])

        def timeout_provider():
            raise TimeoutError("模拟远端超时")

        broken = self.track(device_ui.DeviceStatusView(provider=timeout_provider))
        broken.refresh()
        self.wait_until(lambda: not broken.is_loading and not broken.has_pending_workers)
        self.assertEqual(broken.last_error, "模拟远端超时")
        self.assertIn("刷新设备状态失败：模拟远端超时", broken.banner.text())
        self.assertIn("保留上次结果", broken.banner.text())
        self.assertIn("刷新失败", broken.summary_label.text())
        self.assertIsNone(broken.overview)
        self.assertNotIn("已同步", broken.banner.text() + broken.summary_label.text())

    # ---------- 诚实语义横幅与占位 ----------

    def test_honest_semantics_banners_and_no_false_synced(self):
        # 未开启：仅有本机本地信息，来源不标远端实测
        disabled_states = [
            ds.RepoState(repo_key="github:me/local", branch="main", status=ds.STATUS_UNKNOWN,
                         verified_at=self.t0_iso, reason="未开启多设备状态交换且未核验远端，状态未知（本地干净）",
                         repo_path=self.base / "同步仓", verified_remote=False, realtime=False),
        ]
        disabled = ds.build_overview(
            ds.DeviceSettings(enabled=False), disabled_states, pull_result=None, now=self.t0)
        view = self.track(device_ui.DeviceStatusView(provider=lambda: disabled))
        view.refresh()
        self.wait_idle(view)
        self.assertIn("未开启", view.banner.text())
        self.assertIn("其他设备状态未知", view.banner.text())
        self.assertEqual(view.visible_rows()[0].source, ds.SOURCE_LOCAL)
        self.assertNotIn("已同步", self._status_texts(view))

        # 离线
        offline = ds.build_overview(
            ds.DeviceSettings(enabled=True, device_id="localdevice00001", device_name="本机电脑"),
            [self.local_state("github:me/同步仓", ds.STATUS_SYNCED, path_name="同步仓")],
            pull_result=ds.PullResult(False, ds.DEVICE_OFFLINE,
                                      message="无法访问设备快照远端：路径不存在（其他设备状态未知）"),
            now=self.t0)
        view.set_overview(offline)
        self.assertIn("无法访问设备快照远端", view.banner.text())
        self.assertIn("其他设备状态未知", view.banner.text())
        self.assertFalse(any(r.source == ds.SOURCE_REPORTED and r.status == ds.STATUS_SYNCED
                             for r in view.visible_rows()))

        # 授权失败
        auth = ds.build_overview(
            ds.DeviceSettings(enabled=True, device_id="localdevice00001", device_name="本机电脑"),
            [], pull_result=ds.PullResult(
                False, ds.DEVICE_AUTH_FAILED,
                message="设备快照授权失败：凭证不可用（其他设备状态未知，未保存任何 token）"),
            now=self.t0)
        view.set_overview(auth)
        self.assertEqual(view.overview.state, ds.DEVICE_AUTH_FAILED)
        self.assertIn("授权失败", view.banner.text())
        self.assertIn("未保存任何 token", view.banner.text())
        self.assertNotIn("已同步", self._status_texts(view))

        # 过期：其他设备行显示未知（已过期），保留上报时间与来源
        expired_snapshot = self.other_snapshot(
            status=ds.STATUS_SYNCED, behind=0, now=self.t0)
        expired = ds.build_overview(
            ds.DeviceSettings(enabled=True, device_id="localdevice00001", device_name="本机电脑",
                              expiry_seconds=3600),
            [], pull_result=ds.PullResult(True, ds.DEVICE_OK, snapshots=(expired_snapshot,)),
            now=self.t0 + timedelta(hours=2))
        view.set_overview(expired)
        self.assertIn("过期", view.banner.text())
        expired_rows = [r for r in view.visible_rows() if r.source == ds.SOURCE_REPORTED]
        self.assertEqual(len(expired_rows), 1)
        self.assertEqual(expired_rows[0].status_label, "未知（已过期）")
        self.assertNotEqual(expired_rows[0].status, ds.STATUS_SYNCED)
        table_text = self._all_table_text(view)
        self.assertIn("未知（已过期）", table_text)
        self.assertIn("设备最后上报", table_text)
        self.assertNotIn("已同步", self._status_texts(view))

        # 损坏快照：占位未知行
        corrupt = ds.build_overview(
            ds.DeviceSettings(enabled=True, device_id="localdevice00001", device_name="本机电脑"),
            [], pull_result=ds.PullResult(
                True, ds.DEVICE_OK, errors=(ds.SnapshotReadError(
                    "devices/bad.json", "bad", "未知设备（bad）", "快照格式无效：JSON 损坏"),)),
            now=self.t0)
        view.set_overview(corrupt)
        self.assertIn("损坏", view.banner.text())
        corrupt_row = [r for r in view.visible_rows() if r.repo_key.startswith("snapshot-error:")][0]
        self.assertEqual(corrupt_row.status, ds.STATUS_UNKNOWN)
        self.assertIn("读取设备快照失败", corrupt_row.reason)
        self.assertIn("不视为已同步", corrupt_row.reason)
        self.assertNotIn("已同步", self._status_texts(view))

        # 空存储
        empty = ds.build_overview(
            ds.DeviceSettings(enabled=True, device_id="localdevice00001", device_name="本机电脑"),
            [], pull_result=ds.PullResult(True, ds.DEVICE_EMPTY,
                                          message="快照远端暂无设备快照，其他设备状态未知"),
            now=self.t0)
        view.set_overview(empty)
        self.assertIn("暂无", view.banner.text())
        self.assertEqual(view.visible_rows(), [])
        self.assertIn("没有可展示", view.table.item(0, 0).text())

    def _all_table_text(self, view):
        texts = []
        for index in range(view.table.rowCount()):
            for col in range(view.table.columnCount()):
                item, widget = self.table_cell(view, index, col)
                if item is not None:
                    texts.append(item.text())
                if isinstance(widget, QPushButton):
                    texts.append(widget.text())
        return "\n".join(texts)

    def _status_texts(self, view):
        return [view.table.item(index, 3).text()
                for index in range(view.table.rowCount())
                if view.table.item(index, 3) is not None]

    # ---------- 设置对话框 ----------

    def test_settings_dialog_defaults_validation_save_cancel(self):
        settings = QSettings(str(self.base / "ui-settings.ini"), QSettings.IniFormat)
        dialog = device_ui.DeviceSettingsDialog(settings, None)
        self.assertFalse(dialog.enabled_check.isChecked())
        self.assertEqual(dialog.remote_edit.text(), "")
        self.assertEqual(dialog.branch_edit.text(), "main")
        self.assertEqual(dialog.directory_edit.text(), "devices")
        self.assertEqual(dialog.expiry_spin.value(), 24)
        self.assertEqual(dialog.device_name_edit.text(), "")

        # 启用但未填远端：中文错误，不保存
        dialog.enabled_check.setChecked(True)
        dialog.save_button.click()
        self.assertIn("尚未填写快照远端", dialog.error_label.text())
        self.assertIsNone(dialog.saved)
        self.assertEqual(settings.value(ds.SETTINGS_KEY, ""), "")

        # 分支、目录校验
        dialog.remote_edit.setText(str(self.base / "snap.git"))
        dialog.branch_edit.setText("bad branch")
        dialog.save_button.click()
        self.assertIn("分支名", dialog.error_label.text())
        self.assertIsNone(dialog.saved)
        dialog.branch_edit.setText("snapshots")
        dialog.directory_edit.setText("../escape")
        dialog.save_button.click()
        self.assertIn("目录", dialog.error_label.text())
        self.assertIsNone(dialog.saved)

        # 修复并保存：生成匿名 ID 与默认名称
        dialog.directory_edit.setText("devices")
        dialog.expiry_spin.setValue(2)
        dialog.save_button.click()
        self.assertIsNotNone(dialog.saved)
        self.assertTrue(dialog.saved.enabled)
        self.assertEqual(dialog.saved.branch, "snapshots")
        self.assertEqual(dialog.saved.expiry_seconds, 7200)
        self.assertRegex(dialog.saved.device_id, r"^[a-f0-9]{16}$")
        self.assertEqual(dialog.saved.device_name, f"设备-{dialog.saved.device_id[:6]}")
        stored = json.loads(settings.value(ds.SETTINGS_KEY))
        self.assertTrue(stored["enabled"])
        self.assertEqual(stored["device_id"], dialog.saved.device_id)
        self.assertEqual(stored["expiry_seconds"], 7200)

        # 重新打开回填；修改设备名后取消不改设置、不生成新 ID
        reopened = device_ui.DeviceSettingsDialog(settings, None)
        self.assertTrue(reopened.enabled_check.isChecked())
        self.assertEqual(reopened.branch_edit.text(), "snapshots")
        self.assertEqual(reopened.expiry_spin.value(), 2)
        self.assertEqual(reopened.device_name_edit.text(), dialog.saved.device_name)
        original = dict(stored)
        reopened.device_name_edit.setText("新名字")
        reopened.cancel_button.click()
        self.assertIsNone(reopened.saved)
        self.assertEqual(json.loads(settings.value(ds.SETTINGS_KEY)), original)

        # 自定义设备名并保存：保留设备 ID
        reopened.device_name_edit.setText("办公室电脑")
        reopened.save_button.click()
        self.assertEqual(reopened.saved.device_name, "办公室电脑")
        self.assertEqual(reopened.saved.device_id, original["device_id"])

        # 关闭后保存：允许空远端，不生成新 ID（保留原 ID）
        disabled_dialog = device_ui.DeviceSettingsDialog(settings, None)
        disabled_dialog.enabled_check.setChecked(False)
        disabled_dialog.remote_edit.setText("")
        disabled_dialog.save_button.click()
        self.assertFalse(disabled_dialog.saved.enabled)
        self.assertEqual(disabled_dialog.saved.remote, "")
        self.assertEqual(disabled_dialog.saved.device_id, original["device_id"])
        # 再次启用保持同一 ID
        reenabled = device_ui.DeviceSettingsDialog(settings, None)
        reenabled.enabled_check.setChecked(True)
        reenabled.remote_edit.setText(str(self.base / "snap2.git"))
        reenabled.save_button.click()
        self.assertEqual(reenabled.saved.device_id, original["device_id"])

    def test_settings_dialog_corrupt_settings_and_fresh_disabled(self):
        settings = QSettings(str(self.base / "ui-settings-corrupt.ini"), QSettings.IniFormat)
        settings.setValue(ds.SETTINGS_KEY, "{not json")
        dialog = device_ui.DeviceSettingsDialog(settings, None)
        self.assertFalse(dialog.enabled_check.isChecked())
        self.assertIn("格式无效", dialog.error_label.text())
        # 取消不改写损坏设置
        dialog.cancel_button.click()
        self.assertEqual(settings.value(ds.SETTINGS_KEY), "{not json")

        # 首次打开直接保存禁用设置：不生成设备 ID
        fresh = QSettings(str(self.base / "ui-settings-fresh.ini"), QSettings.IniFormat)
        first = device_ui.DeviceSettingsDialog(fresh, None)
        first.save_button.click()
        self.assertIsNotNone(first.saved)
        self.assertFalse(first.saved.enabled)
        self.assertEqual(first.saved.device_id, "")
        stored = json.loads(fresh.value(ds.SETTINGS_KEY))
        self.assertFalse(stored["enabled"])
        self.assertEqual(stored["device_id"], "")

    def test_refresh_guard_and_factory_guard_contract(self):
        guard = device_ui.RefreshGuard(7)
        self.assertEqual(guard.token, 7)
        self.assertTrue(guard.is_current())
        results = []
        start = threading.Event()

        def reader():
            start.wait(2)
            results.append(guard.is_current())

        threads = [threading.Thread(target=reader) for _ in range(4)]
        for thread in threads:
            thread.start()
        guard.cancel()
        guard.cancel()
        start.set()
        for thread in threads:
            thread.join(5)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(result is False for result in results))
        self.assertFalse(guard.is_current())

        overview = self.make_overview()
        guards = []

        def factory(guard=None):
            guards.append(guard)
            return lambda: overview

        view = self.track(device_ui.DeviceStatusView(provider_factory=factory))
        view.refresh()
        self.wait_idle(view)
        self.assertEqual(len(guards), 1)
        self.assertIsInstance(guards[0], device_ui.RefreshGuard)
        self.assertTrue(guards[0].is_current())
        view.refresh()
        self.wait_idle(view)
        self.assertEqual(len(guards), 2)
        self.assertFalse(guards[0].is_current())
        self.assertTrue(guards[1].is_current())
        view.set_overview(overview)
        self.assertFalse(guards[1].is_current())

        kwargs_guards = []

        def kwargs_factory(**kwargs):
            kwargs_guards.append(kwargs.get("guard"))
            return lambda: overview

        view2 = self.track(device_ui.DeviceStatusView(provider_factory=kwargs_factory))
        view2.refresh()
        self.wait_idle(view2)
        self.assertEqual(len(kwargs_guards), 1)
        self.assertIsInstance(kwargs_guards[0], device_ui.RefreshGuard)
        view2.cancel_refresh()
        self.assertFalse(kwargs_guards[0].is_current())

        pos_seen = []

        def posonly_factory(guard="default", /):
            pos_seen.append(guard)
            return lambda: overview

        view3 = self.track(device_ui.DeviceStatusView(provider_factory=posonly_factory))
        view3.refresh()
        self.wait_idle(view3)
        self.assertEqual(pos_seen, ["default"])

        plain_calls = []

        def plain_factory():
            plain_calls.append(1)
            return lambda: overview

        view4 = self.track(device_ui.DeviceStatusView(provider_factory=plain_factory))
        view4.refresh()
        self.wait_idle(view4)
        self.assertEqual(plain_calls, [1])
        with patch("device_ui.inspect.signature", side_effect=TypeError("no signature")):
            view5 = self.track(device_ui.DeviceStatusView(provider_factory=plain_factory))
            view5.refresh()
            self.wait_idle(view5)
        self.assertEqual(plain_calls, [1, 1])

        bare = self.track(device_ui.DeviceStatusView())
        token_before = bare._token
        self.assertEqual(bare.refresh(), 0)
        self.assertEqual(bare._token, token_before + 1)
        self.assertFalse(bare.is_loading)
        broken_guards = []

        def broken_factory(guard=None):
            broken_guards.append(guard)
            raise RuntimeError("模拟工厂失败")

        broken = self.track(device_ui.DeviceStatusView(provider_factory=broken_factory))
        broken.refresh()
        self.assertEqual(len(broken_guards), 1)
        self.assertFalse(broken_guards[0].is_current())

    def test_dialog_close_paths_cancel_refresh_and_delay_close(self):
        overview = self.make_overview()
        for action in ("esc", "reject", "done", "accept", "close", "close_event"):
            with self.subTest(action=action):
                gate = self.gate()
                entered = threading.Event()
                guards = []

                def factory(guard=None):
                    guards.append(guard)

                    def provider():
                        entered.set()
                        gate.wait(10)
                        return overview

                    return provider

                dialog = self.track_dialog(device_ui.DeviceStatusDialog(
                    provider_factory=factory, auto_load=False))
                rejected = []
                finished = []
                dialog.rejected.connect(lambda: rejected.append(1))
                dialog.finished.connect(lambda result: finished.append(result))
                dialog.show()
                dialog.view.refresh()
                self.assertTrue(entered.wait(5), action)
                if action == "esc":
                    QTest.keyClick(dialog, Qt.Key_Escape)
                elif action == "reject":
                    dialog.reject()
                elif action == "done":
                    dialog.done(0)
                elif action == "accept":
                    dialog.accept()
                elif action == "close":
                    self.assertFalse(dialog.close())
                else:
                    event = QCloseEvent()
                    QApplication.sendEvent(dialog, event)
                    self.assertFalse(event.isAccepted())
                self.gui.processEvents()
                self.assertFalse(guards[0].is_current(), action)
                self.assertTrue(dialog.isVisible(), action)
                self.assertTrue(dialog._close_pending, action)
                self.assertTrue(dialog.view._closing, action)
                self.assertEqual(dialog.view.banner.text(),
                                 device_ui.DeviceStatusView.CLOSE_WAIT_HINT)
                self.assertFalse(dialog.view.refresh_button.isEnabled(), action)
                self.assertTrue(dialog.view.has_pending_workers, action)
                self.assertEqual(rejected, [], action)
                self.assertEqual(finished, [], action)
                ticks = []
                QTimer.singleShot(20, lambda: ticks.append(1))
                self.wait_until(lambda: ticks)
                self.assertTrue(dialog.isVisible(), action)
                gate.set()
                self.wait_until(lambda: not dialog.isVisible()
                                and not dialog.view.has_pending_workers)
                self.assertFalse(dialog._close_pending, action)
                self.assertFalse(dialog.view._closing, action)
                self.assertLessEqual(len(finished), 1, action)

        # 无 worker 但已完成刷新仍有 guard 时，Esc/close 也取消 guard 并隐藏
        guards_done = []

        def fast_factory(guard=None):
            guards_done.append(guard)
            return lambda: overview

        dialog = self.track_dialog(device_ui.DeviceStatusDialog(
            provider_factory=fast_factory, auto_load=False))
        dialog.show()
        dialog.view.refresh()
        self.wait_idle(dialog.view)
        self.assertTrue(guards_done[0].is_current())
        self.assertTrue(dialog.close())
        self.assertFalse(dialog.isVisible())
        self.assertFalse(guards_done[0].is_current())
        dialog.show()
        dialog.view.refresh()
        self.wait_idle(dialog.view)
        self.assertTrue(guards_done[1].is_current())
        QTest.keyClick(dialog, Qt.Key_Escape)
        self.gui.processEvents()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(guards_done[1].is_current())

    def test_dialog_hide_only_cancels_guard_without_auto_close_and_hidden_close_waits(self):
        overview = self.make_overview()
        gate = self.gate()
        entered = threading.Event()
        guards = []

        def factory(guard=None):
            guards.append(guard)

            def provider():
                entered.set()
                gate.wait(10)
                return overview

            return provider

        dialog = self.track_dialog(device_ui.DeviceStatusDialog(
            provider_factory=factory, auto_load=False))
        dialog.show()
        dialog.view.refresh()
        self.assertTrue(entered.wait(5))
        dialog.hide()
        self.gui.processEvents()
        self.assertFalse(dialog.isVisible())
        self.assertFalse(guards[0].is_current())
        self.assertFalse(dialog._close_pending)
        self.assertTrue(dialog.view.has_pending_workers)
        gate.set()
        self.wait_until(lambda: not dialog.view.has_pending_workers)
        self.assertFalse(dialog.isVisible())
        self.assertFalse(dialog._close_pending)
        self.assertIsNone(dialog.view.overview)
        self.assertTrue(dialog.close())

        # 隐藏后 close()：仍有 worker 时进入等待关闭，释放后安全收尾
        gate2 = self.gate()
        entered2 = threading.Event()
        guards2 = []

        def factory2(guard=None):
            guards2.append(guard)

            def provider():
                entered2.set()
                gate2.wait(10)
                return overview

            return provider

        dialog2 = self.track_dialog(device_ui.DeviceStatusDialog(
            provider_factory=factory2, auto_load=False))
        dialog2.show()
        dialog2.view.refresh()
        self.assertTrue(entered2.wait(5))
        dialog2.hide()
        self.gui.processEvents()
        self.assertFalse(dialog2.isVisible())
        self.assertFalse(guards2[0].is_current())
        self.assertFalse(dialog2.close())
        self.assertTrue(dialog2._close_pending)
        self.assertTrue(dialog2.view._closing)
        gate2.set()
        self.wait_until(lambda: not dialog2.view.has_pending_workers)
        self.assertFalse(dialog2._close_pending)
        self.assertFalse(dialog2.isVisible())
        self.assertIsNone(dialog2.view.overview)


if __name__ == "__main__":
    unittest.main()
