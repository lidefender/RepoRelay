"""多设备状态总览与主窗口的离屏集成测试：仅临时目录、临时 QSettings 与本地裸仓。"""
import contextlib
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

import app
import device_status as ds
import device_ui
import relay
from accounts import Accounts
from relay import Stop, run


class DeviceIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.gui = QApplication.instance() or QApplication([])
        self.gui.setStyle("Fusion")
        self.gui.setStyleSheet(app.CSS)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.windows = []

    def tearDown(self):
        for w in self.windows:
            dlg = getattr(w, "device_dialog", None)
            if dlg is not None:
                dlg.view.cancel_refresh()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and dlg.view.has_pending_workers:
                    self.gui.processEvents()
                    time.sleep(0.005)
                dlg.close()
            w.close()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.gui.processEvents()
            running = False
            for w in self.windows:
                dlg = getattr(w, "device_dialog", None)
                if dlg is not None and dlg.view.has_pending_workers:
                    running = True
            if not running:
                break
            time.sleep(0.005)
        self.gui.processEvents()

    # ---------- 基础工具 ----------

    def until(self, predicate, timeout=30, message="等待超时"):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.gui.processEvents()
            if predicate():
                self.gui.processEvents()
                return
            time.sleep(0.005)
        self.fail(message)

    def wait_window(self, w, timeout=30):
        self.until(lambda: w.worker is None and not w.busy and w.scan_token is None,
                   timeout, "等待主窗口任务结束超时")

    def wait_view(self, w, timeout=40):
        dlg = w.device_dialog
        self.assertIsNotNone(dlg)
        view = dlg.view
        self.until(
            lambda: (not view.is_loading and not view.has_pending_workers),
            timeout, "等待设备状态总览刷新超时")

    def make_window(self, root, name, *, store_dir):
        settings = QSettings(str(self.base / f"{name}.ini"), QSettings.IniFormat)
        w = app.Window(str(root), settings, check_updates=False,
                       device_store_dir=store_dir,
                       plan_path=self.base / (name + "-scheduled.json"), scheduled_tick_ms=0)
        w.show()
        self.windows.append(w)
        self.wait_window(w)
        return w, settings

    def clone_repo(self, case, root, name, *, commit=True):
        remote = case / f"{name}.git"
        run(case, "init", "--bare", "-b", "main", remote.name)
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        run(case, "clone", str(remote), str(path))
        run(path, "config", "user.name", "测试")
        run(path, "config", "user.email", "test@example.invalid")
        if commit:
            (path / "base.txt").write_text(f"{name} 初始内容\n", encoding="utf-8")
            run(path, "add", "base.txt")
            run(path, "commit", "-m", "初始提交")
            run(path, "push", "-u", "origin", "main")
        return path, remote

    def clone_existing(self, root, name, remote):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        run(self.base, "clone", str(remote), str(path))
        run(path, "config", "user.name", "测试")
        run(path, "config", "user.email", "test@example.invalid")
        return path

    def save_device_settings(self, settings, *, remote, device_name, store_dir,
                             expiry_seconds=3600, device_id=None, branch="main",
                             directory="devices", enabled=True):
        value = ds.DeviceSettings(
            enabled=enabled, remote=str(remote), branch=branch, directory=directory,
            device_id=device_id or ds.secrets.token_hex(8), device_name=device_name,
            expiry_seconds=expiry_seconds)
        value.save(settings)
        return value

    def repo_fingerprint(self, path):
        return {
            "branch": run(path, "branch", "--show-current"),
            "head": run(path, "rev-parse", "HEAD"),
            "url": run(path, "config", "--get", "remote.origin.url"),
            "log": run(path, "log", "--oneline", "--all"),
            "refs": run(path, "for-each-ref"),
            "status": run(path, "status", "--porcelain"),
            "files": sorted(item.name for item in path.iterdir()),
            "content": (path / "base.txt").read_text(encoding="utf-8"),
        }

    def remote_fingerprint(self, remote):
        return {
            "refs": run(remote, "for-each-ref"),
            "main": run(remote, "rev-parse", "main", optional=True),
        }

    def run_settings_dialog(self, w, configure, button_text="保存设置"):
        def click():
            dlg = self.gui.activeModalWidget()
            if dlg is None:
                QTimer.singleShot(20, click)
                return
            if isinstance(dlg, device_ui.DeviceSettingsDialog):
                configure(dlg)
                for b in dlg.findChildren(QPushButton):
                    if b.text() == button_text:
                        b.click()
                        return
            dlg.reject()
        QTimer.singleShot(20, click)
        w.open_device_settings()

    def find_view_button(self, view, repo_path):
        target = Path(repo_path).resolve()
        for index, row in enumerate(view.visible_rows()):
            if row.repo_path is not None and Path(row.repo_path).resolve() == target:
                widget = view.table.cellWidget(index, 8)
                if isinstance(widget, QPushButton):
                    return widget
                item = view.table.item(index, 8)
                return item.text() if item is not None else ""
        raise AssertionError(f"总览中未找到仓库行：{repo_path}")

    def view_row(self, view, *, repo_path=None, device_name=None, source=None):
        rows = view.visible_rows()
        for row in rows:
            if repo_path is not None:
                if row.repo_path is None or Path(row.repo_path).resolve() != Path(repo_path).resolve():
                    continue
            if device_name is not None and row.device_name != device_name:
                continue
            if source is not None and row.source != source:
                continue
            return row
        raise AssertionError(f"未找到总览行：{repo_path or device_name or source}")

    @contextlib.contextmanager
    def record_repo_calls(self, ignored_paths, *, blocked_gate=None):
        """记录工作区扫描/凭证/测量/fetch 调用；忽略仓若被调用 fetch 则阻塞并可断言失败。"""
        ignored = {Path(p).resolve() for p in ignored_paths}
        calls = {
            "scan": [], "inspect": [], "identity": [], "measure": [], "fetch": [],
            "measure_fetch": [], "events": [], "blocked": threading.Event(),
        }
        orig_scan = relay.scan
        orig_inspect = relay.inspect
        orig_identity = Accounts.identity
        orig_measure = ds.measure_repo
        orig_fetch = relay.fetch

        def scan(root, **kwargs):
            p = Path(root).resolve()
            calls["scan"].append(p)
            calls["events"].append(("scan", p))
            return orig_scan(root, **kwargs)

        def inspect(path, *args, **kwargs):
            p = Path(path).resolve()
            calls["inspect"].append(p)
            calls["events"].append(("inspect", p))
            return orig_inspect(path, *args, **kwargs)

        def identity(account, path, url, selection=None):
            p = Path(path).resolve()
            calls["identity"].append(p)
            calls["events"].append(("identity", p))
            return orig_identity(account, path, url, selection)

        def measure(path, key="", **kwargs):
            p = Path(path).resolve()
            calls["measure"].append(p)
            calls["measure_fetch"].append((p, kwargs.get("fetch")))
            calls["events"].append(("measure_repo", p))
            return orig_measure(path, key, **kwargs)

        def fetch(repo, key, **kwargs):
            p = Path(repo.path).resolve()
            calls["fetch"].append(p)
            calls["events"].append(("fetch", p))
            if p in ignored:
                calls["blocked"].set()
                if blocked_gate is not None:
                    blocked_gate.wait(5)
                raise AssertionError("忽略仓不应访问远端或解析凭证")
            return orig_fetch(repo, key, **kwargs)

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(relay, "scan", scan))
            stack.enter_context(patch.object(relay, "inspect", inspect))
            stack.enter_context(patch.object(app, "inspect", inspect))
            stack.enter_context(patch.object(Accounts, "identity", identity))
            stack.enter_context(patch.object(ds, "measure_repo", measure))
            stack.enter_context(patch.object(relay, "fetch", fetch))
            yield calls

    def make_device_snapshot_case(self, case_name, repo_names, *, device_id):
        case = self.base / case_name
        root = case / "代码"
        root.mkdir(parents=True)
        repos = {}
        for name in repo_names:
            repos[name], _ = self.clone_repo(case, root, name)
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        w, settings = self.make_window(root, case_name, store_dir=store_dir)
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id=device_id)
        return case, root, repos, snap, store_dir, w, settings

    def read_snapshot_overview(self, case, root, snap, *, remotes=(), reader_id="readerdevice0001"):
        settings = ds.DeviceSettings(
            enabled=True, remote=str(snap), branch="main", directory="devices",
            device_id=reader_id, device_name="读取方", expiry_seconds=3600)
        return ds.collect_overview(
            settings, [], workdir=case / f"{reader_id}-store",
            protected_remotes=[str(r) for r in remotes],
            protected_paths=[root])

    # ---------- 菜单、设置对话框与默认关闭隔离 ----------

    def test_menu_settings_dialog_and_disabled_isolation(self):
        case = self.base / "menu-case"
        root = case / "代码"
        root.mkdir(parents=True)
        repo, _remote = self.clone_repo(case, root, "项目一")
        store_dir = case / "device-store"
        w, settings = self.make_window(root, "menu", store_dir=store_dir)

        menus = {a.text(): a.menu() for a in w.menuBar().actions()}
        sync_actions = [a.text() for a in menus["同步"].actions() if a.text()]
        self.assertIn("多设备状态总览…", sync_actions)
        self.assertIn("多设备状态设置…", sync_actions)

        # 默认关闭：打开总览不访问网络、不构造快照存储、不创建缓存目录
        default_calls = []
        with patch("device_status.default_store_dir",
                   side_effect=lambda: default_calls.append(1) or case / "never"), \
                patch("device_status.SnapshotStore", side_effect=AssertionError("不应构造快照存储")), \
                patch("relay.fetch", side_effect=AssertionError("未开启不应 fetch 业务远端")):
            w.device_status_action.trigger()
            dlg = w.device_dialog
            self.assertIsNotNone(dlg)
            self.assertFalse(dlg.isModal())
            self.wait_view(w)
            self.assertEqual(default_calls, [])
            self.assertFalse(store_dir.exists())
            overview = dlg.view.overview
            self.assertEqual(overview.state, ds.DEVICE_DISABLED)
            self.assertIn("未开启", dlg.view.banner.text())
            self.assertIn("其他设备状态未知", dlg.view.banner.text())
            local_row = self.view_row(dlg.view, repo_path=repo)
            self.assertEqual(local_row.source, ds.SOURCE_LOCAL)
            self.assertEqual(local_row.source_label, "本机本地（未核验远端）")
            self.assertNotEqual(local_row.status, ds.STATUS_SYNCED)
            self.assertTrue(all(row.status != ds.STATUS_SYNCED for row in dlg.view.visible_rows()))
            self.assertIs(w.last_device_overview, overview)
            self.assertFalse(w.busy)

        # 设置对话框取消：不写 device_status_v1、不生成设备 ID、不改凭证绑定
        before_raw = settings.value(ds.SETTINGS_KEY, "")
        accounts_before = settings.value("accounts_v1", "")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)

        def configure_cancel(dlg):
            dlg.enabled_check.setChecked(True)
            dlg.remote_edit.setText(str(snap))
            dlg.device_name_edit.setText("取消设备")

        self.run_settings_dialog(w, configure_cancel, "取消")
        self.assertEqual(settings.value(ds.SETTINGS_KEY, ""), before_raw)
        self.assertEqual(settings.value("accounts_v1", ""), accounts_before)
        self.assertFalse(store_dir.exists())
        self.assertNotIn("多设备状态设置已保存", w.details.toPlainText())

        # 保存开启：写入设置并自动刷新已打开的总览；本机为远端实测
        def configure_enable(dlg):
            dlg.enabled_check.setChecked(True)
            dlg.remote_edit.setText(str(snap))
            dlg.branch_edit.setText("main")
            dlg.directory_edit.setText("devices")
            dlg.device_name_edit.setText("主设备")
            dlg.expiry_spin.setValue(1)

        self.run_settings_dialog(w, configure_enable, "保存设置")
        saved = json.loads(settings.value(ds.SETTINGS_KEY))
        self.assertTrue(saved["enabled"])
        self.assertRegex(saved["device_id"], r"^[a-f0-9]{16}$")
        self.assertEqual(saved["device_name"], "主设备")
        self.assertEqual(saved["expiry_seconds"], 3600)
        self.assertIn("多设备状态设置已保存 · 已开启 · 设备 主设备", w.details.toPlainText())
        self.wait_view(w)
        overview = dlg.view.overview
        self.assertTrue(overview.enabled)
        self.assertEqual(overview.state, ds.DEVICE_EMPTY)
        self.assertIn("暂无其他设备快照", dlg.view.banner.text())
        local_row = self.view_row(dlg.view, repo_path=repo)
        self.assertEqual(local_row.source, ds.SOURCE_LIVE)
        self.assertEqual(local_row.status, ds.STATUS_SYNCED)
        self.assertEqual(local_row.source_label, "远端实测")
        files = run(snap, "ls-tree", "-r", "--name-only", "main").splitlines()
        self.assertEqual(files, [f"devices/{saved['device_id']}.json"])
        # 内置快照内容不含工作区绝对路径与私钥信息
        blob = run(snap, "show", f"main:devices/{saved['device_id']}.json")
        self.assertNotIn(str(case), blob)
        self.assertNotIn(str(repo), blob)

        # 重复打开为同一实例并刷新
        same_dialog = w.device_dialog
        w.device_status_action.trigger()
        self.assertIs(w.device_dialog, same_dialog)
        self.wait_view(w)

    def test_settings_credential_selector_bind_and_cancel(self):
        settings = QSettings(str(self.base / "credential.ini"), QSettings.IniFormat)
        accounts = Accounts(settings)
        accounts.add_verified_gh("ghostuser")
        store = self.base / "credential-store"
        snap = self.base / "credential-snap.git"
        run(self.base, "init", "--bare", "-b", "main", snap.name)

        dialog = device_ui.DeviceSettingsDialog(
            settings, None, accounts=accounts, credential_path=store)
        self.assertIsNotNone(dialog.credential_combo)
        texts = [dialog.credential_combo.itemText(i)
                 for i in range(dialog.credential_combo.count())]
        self.assertTrue(any("ghostuser" in text for text in texts))
        dialog.enabled_check.setChecked(True)
        dialog.remote_edit.setText(str(snap))
        index = dialog.credential_combo.findData("ghostuser")
        self.assertGreaterEqual(index, 0)
        dialog.credential_combo.setCurrentIndex(index)
        dialog.cancel_button.click()
        self.assertIsNone(dialog.saved)
        self.assertEqual(accounts.selected(str(store), str(snap)), "")
        self.assertEqual(settings.value(ds.SETTINGS_KEY, ""), "")

        saved_dialog = device_ui.DeviceSettingsDialog(
            settings, None, accounts=accounts, credential_path=store)
        saved_dialog.enabled_check.setChecked(True)
        saved_dialog.remote_edit.setText(str(snap))
        index = saved_dialog.credential_combo.findData("ghostuser")
        saved_dialog.credential_combo.setCurrentIndex(index)
        saved_dialog.save_button.click()
        self.assertIsNotNone(saved_dialog.saved)
        self.assertEqual(accounts.selected(str(store), str(snap)), "ghostuser")

        reopened = device_ui.DeviceSettingsDialog(
            settings, None, accounts=accounts, credential_path=store)
        self.assertTrue(reopened.enabled_check.isChecked())
        self.assertEqual(reopened.credential_combo.currentData(), "ghostuser")
        reopened.credential_combo.setCurrentIndex(reopened.credential_combo.findData(""))
        reopened.save_button.click()
        self.assertEqual(accounts.selected(str(store), str(snap)), "")

    # ---------- 两模拟设备、独立快照远端与隔离 ----------

    def test_two_devices_remote_live_device_report_refresh_and_isolation(self):
        case = self.base / "two-devices"
        root_a, root_b = case / "devA", case / "devB"
        root_a.mkdir(parents=True)
        root_b.mkdir(parents=True)
        repo_a, remote = self.clone_repo(case, root_a, "仓库")
        repo_b = self.clone_existing(root_b, "仓库", remote)
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_a, store_b = case / "storeA", case / "storeB"

        w_a, settings_a = self.make_window(root_a, "deviceA", store_dir=store_a)
        w_b, settings_b = self.make_window(root_b, "deviceB", store_dir=store_b)
        dev_a = self.save_device_settings(
            settings_a, remote=snap, device_name="办公室电脑", store_dir=store_a)
        self.assertFalse(store_a.exists())
        dev_b = self.save_device_settings(
            settings_b, remote=snap, device_name="家中电脑", store_dir=store_b)

        before_a = self.repo_fingerprint(repo_a)
        before_b = self.repo_fingerprint(repo_b)
        before_business = self.remote_fingerprint(remote)

        w_a.open_device_status()
        self.wait_view(w_a)
        overview_a = w_a.device_dialog.view.overview
        self.assertEqual(overview_a.state, ds.DEVICE_EMPTY)
        self.assertEqual(self.view_row(w_a.device_dialog.view, repo_path=repo_a).source,
                         ds.SOURCE_LIVE)

        w_b.open_device_status()
        self.wait_view(w_b)
        view_b = w_b.device_dialog.view
        self.assertEqual(view_b.overview.state, ds.DEVICE_OK)
        self.assertIn("设备最后上报", view_b.banner.text())
        self.assertIn("非实时状态", view_b.banner.text())
        own_b = self.view_row(view_b, repo_path=repo_b)
        self.assertEqual((own_b.source, own_b.status), (ds.SOURCE_LIVE, ds.STATUS_SYNCED))
        self.assertEqual(own_b.device_name, "家中电脑")
        report_a = self.view_row(view_b, device_name="办公室电脑", source=ds.SOURCE_REPORTED)
        self.assertEqual(report_a.source_label, "设备最后上报")
        self.assertEqual(report_a.status, ds.STATUS_SYNCED)
        self.assertFalse(report_a.realtime)
        self.assertFalse(report_a.is_local)
        self.assertIsNone(report_a.repo_path)
        self.assertIn("非实时状态", report_a.reason)
        self.assertTrue(report_a.last_verified)
        self.assertTrue(report_a.reported_at)
        # 其他设备行不提供本机预览入口
        for index, row in enumerate(view_b.visible_rows()):
            if row.device_name == "办公室电脑":
                widget = view_b.table.cellWidget(index, 8)
                item = view_b.table.item(index, 8)
                self.assertIsNone(widget)
                self.assertIn("仅本机可操作", item.text())
        table_text = "\n".join(
            view_b.table.item(r, c).text()
            for r in range(view_b.table.rowCount()) for c in range(1, 8)
            if view_b.table.item(r, c) is not None)
        self.assertIn("远端实测", table_text)
        self.assertIn("设备最后上报", table_text)
        self.assertIn("办公室电脑", table_text)
        self.assertIn("家中电脑", table_text)

        files = sorted(run(snap, "ls-tree", "-r", "--name-only", "main").splitlines())
        self.assertEqual(files, sorted([
            f"devices/{dev_a.device_id}.json",
            f"devices/{dev_b.device_id}.json",
        ]))
        self.assertEqual(self.remote_fingerprint(remote), before_business)
        self.assertEqual(self.repo_fingerprint(repo_a), before_a)
        self.assertEqual(self.repo_fingerprint(repo_b), before_b)

        # 刷新感知工作区变化并重新上报；另一设备刷新后看到最新“设备最后上报”
        (repo_b / "未提交.txt").write_text("dirty", encoding="utf-8")
        view_b.refresh_button.click()
        self.wait_view(w_b)
        own_b = self.view_row(view_b, repo_path=repo_b)
        self.assertEqual(own_b.status, ds.STATUS_DIRTY)
        self.assertEqual(own_b.source, ds.SOURCE_LIVE)
        self.assertIn("1 项未提交", own_b.reason)
        report_a = self.view_row(view_b, device_name="办公室电脑", source=ds.SOURCE_REPORTED)
        self.assertEqual(report_a.status, ds.STATUS_SYNCED)

        w_a.open_device_status()
        self.wait_view(w_a)
        view_a = w_a.device_dialog.view
        report_b = self.view_row(view_a, device_name="家中电脑", source=ds.SOURCE_REPORTED)
        self.assertEqual(report_b.status, ds.STATUS_DIRTY)
        self.assertIn("非实时状态", report_b.reason)
        self.assertIn("本机未提交", report_b.reason)
        self.assertEqual(self.view_row(view_a, repo_path=repo_a).source, ds.SOURCE_LIVE)

        # 上报失败不阻断本机总览，中文原因追加到横幅
        with patch.object(
                ds.SnapshotStore, "publish",
                return_value=ds.PublishResult(
                    False, "conflict", "设备快照推送冲突：模拟其他设备并发更新")):
            view_b.refresh_button.click()
            self.wait_view(w_b)
        self.assertIn("本机快照上报未完成", view_b.banner.text())
        self.assertIn("模拟其他设备并发更新", view_b.banner.text())
        self.assertEqual(self.view_row(view_b, repo_path=repo_b).source, ds.SOURCE_LIVE)

        # 快照远端不得等于业务远端：invalid 且不向业务远端产生任何快照操作
        before_invalid = self.remote_fingerprint(remote)
        before_repo_b = self.repo_fingerprint(repo_b)
        self.save_device_settings(
            settings_b, remote=remote, device_name="家中电脑", store_dir=store_b,
            device_id=dev_b.device_id)
        view_b.refresh_button.click()
        self.wait_view(w_b)
        self.assertEqual(view_b.overview.state, ds.DEVICE_INVALID)
        self.assertIn("快照远端不能与业务代码远端相同", view_b.banner.text())
        self.assertNotIn("设备最后上报", view_b.banner.text())
        self.assertEqual(self.remote_fingerprint(remote), before_invalid)
        self.assertEqual(self.repo_fingerprint(repo_b), before_repo_b)

    # ---------- 过期、损坏、离线、授权失败、无效设置 ----------

    def test_honest_states_expired_corrupt_offline_auth_and_invalid(self):
        case = self.base / "honest"
        root = case / "代码"
        root.mkdir(parents=True)
        repo, remote = self.clone_repo(case, root, "项目一")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"

        # 预置一台 5 小时前的旧设备快照（过期阈值 1 小时）
        old_time = datetime.now(timezone.utc) - timedelta(hours=5)
        old_state = ds.RepoState(
            repo_key="github:old/repo", branch="main", status=ds.STATUS_SYNCED,
            verified_at=ds.utc_now_iso(old_time))
        old_snapshot = ds.DeviceSnapshot.from_states(
            [old_state], device_id="olddevice00000001", device_name="旧电脑", now=old_time)
        seed_settings = ds.DeviceSettings(
            enabled=True, remote=str(snap), branch="main", directory="devices",
            device_id="olddevice00000001", device_name="旧电脑", expiry_seconds=86400)
        seed_store = ds.SnapshotStore(seed_settings, case / "seed-store",
                                      protected_paths=[root])
        published = seed_store.publish(old_snapshot)
        self.assertTrue(published.ok, published.message)

        w, settings = self.make_window(root, "honest", store_dir=store_dir)
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="localdevice00001")
        w.open_device_status()
        self.wait_view(w)
        view = w.device_dialog.view
        self.assertEqual(view.overview.state, "partial")
        self.assertIn("过期", view.banner.text())
        self.assertIn("相关状态按未知处理", view.banner.text())
        expired = self.view_row(view, device_name="旧电脑", source=ds.SOURCE_REPORTED)
        self.assertEqual(expired.status, ds.STATUS_UNKNOWN)
        self.assertEqual(expired.status_label, "未知（已过期）")
        self.assertTrue(expired.expired)
        self.assertIn("已过期", expired.reason)
        self.assertIn("不能视为实时状态", expired.reason)
        self.assertEqual(self.view_row(view, repo_path=repo).source, ds.SOURCE_LIVE)

        # 损坏快照：生成未知占位行，不中断其他设备读取
        corrupt_clone = case / "corrupt-work"
        run(case, "clone", str(snap), str(corrupt_clone))
        run(corrupt_clone, "config", "user.name", "测试")
        run(corrupt_clone, "config", "user.email", "test@example.invalid")
        devices = corrupt_clone / "devices"
        devices.mkdir(exist_ok=True)
        (devices / "baddevice00000001.json").write_text("{not json", encoding="utf-8")
        run(corrupt_clone, "add", ".")
        run(corrupt_clone, "commit", "-m", "写入损坏设备快照")
        run(corrupt_clone, "push", "origin", "main")
        view.refresh_button.click()
        self.wait_view(w)
        self.assertEqual(view.overview.state, "partial")
        self.assertIn("损坏", view.banner.text())
        corrupt_row = [row for row in view.visible_rows()
                       if row.repo_key.startswith("snapshot-error:")][0]
        self.assertEqual(corrupt_row.status, ds.STATUS_UNKNOWN)
        self.assertIn("读取设备快照失败", corrupt_row.reason)
        self.assertIn("不视为已同步", corrupt_row.reason)
        self.assertFalse(any(row.source == ds.SOURCE_REPORTED and row.status == ds.STATUS_SYNCED
                             for row in view.visible_rows()))
        # 过期设备仍被读取
        self.assertEqual(
            self.view_row(view, device_name="旧电脑", source=ds.SOURCE_REPORTED).status,
            ds.STATUS_UNKNOWN)

        # 离线：快照远端不是 Git 仓库
        not_a_repo = case / "not-a-repo"
        not_a_repo.mkdir()
        self.save_device_settings(
            settings, remote=not_a_repo, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="localdevice00001")
        view.refresh_button.click()
        self.wait_view(w)
        self.assertEqual(view.overview.state, ds.DEVICE_OFFLINE)
        self.assertIn("无法访问设备快照远端", view.banner.text())
        self.assertIn("其他设备状态未知", view.banner.text())
        self.assertFalse(any(row.source == ds.SOURCE_REPORTED for row in view.visible_rows()))
        self.assertEqual(self.view_row(view, repo_path=repo).source, ds.SOURCE_LIVE)

        # 授权失败：显式凭证不适用于本地远端，不触网、不落盘 token
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="localdevice00001")
        w.accounts.add_verified_gh("ghostlogin")
        w.accounts.bind(str(store_dir), str(snap), "ghostlogin")
        view.refresh_button.click()
        self.wait_view(w)
        self.assertEqual(view.overview.state, ds.DEVICE_AUTH_FAILED)
        self.assertIn("授权失败", view.banner.text())
        self.assertIn("未保存任何 token", view.banner.text())
        self.assertNotIn("ghostlogin", view.banner.text())
        self.assertFalse(any(row.source == ds.SOURCE_REPORTED for row in view.visible_rows()))
        self.assertEqual(self.view_row(view, repo_path=repo).source, ds.SOURCE_LIVE)

        # 无效配置：启用但未填写远端 -> invalid，使用本地信息且不执行快照 Git 操作
        before_snap = self.remote_fingerprint(snap)
        ds.DeviceSettings(
            enabled=True, remote="", branch="main", directory="devices",
            device_id="localdevice00001", device_name="本机电脑",
            expiry_seconds=3600).save(settings)
        view.refresh_button.click()
        self.wait_view(w)
        self.assertEqual(view.overview.state, ds.DEVICE_INVALID)
        self.assertIn("设备快照设置无效", view.banner.text())
        self.assertIn("尚未填写快照远端", view.banner.text())
        local_row = self.view_row(view, repo_path=repo)
        self.assertEqual(local_row.source, ds.SOURCE_LOCAL)
        self.assertNotEqual(local_row.status, ds.STATUS_SYNCED)
        self.assertFalse(any(row.status == ds.STATUS_SYNCED for row in view.visible_rows()))
        self.assertEqual(self.remote_fingerprint(snap), before_snap)

    # ---------- 风险仓进入已有预览流程与 guard ----------

    def test_risk_preview_from_overview_cancel_confirm_and_guards(self):
        case = self.base / "preview-case"
        root = case / "代码"
        root.mkdir(parents=True)
        target, target_remote = self.clone_repo(case, root, "目标仓")
        other, other_remote = self.clone_repo(case, root, "其他仓")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        w, settings = self.make_window(root, "preview", store_dir=store_dir)
        self.save_device_settings(
            settings, remote=snap, device_name="预览设备", store_dir=store_dir,
            expiry_seconds=3600, device_id="previewdevice001")
        (target / "待保存.txt").write_text("new file", encoding="utf-8")
        w.open_device_status()
        self.wait_view(w)
        view = w.device_dialog.view
        self.assertIn("远端实测", view.banner.text() + "".join(
            row.source_label for row in view.visible_rows()))
        target_row = self.view_row(view, repo_path=target)
        self.assertEqual((target_row.status, target_row.source), (ds.STATUS_DIRTY, ds.SOURCE_LIVE))
        self.assertEqual(target_row.suggested_mode, "snapshot")
        button = self.find_view_button(view, target)
        self.assertIsInstance(button, QPushButton)
        self.assertEqual(button.text(), "进入预览")
        other_button = self.find_view_button(view, other)
        self.assertNotIsInstance(other_button, QPushButton)

        target_item = w.table.item(w.rows[target], 0)
        other_item = w.table.item(w.rows[other], 0)
        self.assertEqual(target_item.checkState(), Qt.Checked)
        other_item.setCheckState(Qt.Unchecked)
        self.assertEqual(other_item.checkState(), Qt.Unchecked)
        target_head = run(target, "rev-parse", "HEAD")
        target_remote_before = self.remote_fingerprint(target_remote)
        other_remote_before = self.remote_fingerprint(other_remote)
        signals = []
        view.preview_requested.connect(lambda path, mode: signals.append((Path(path), mode)))

        # 取消确认：不提交、不推送、走既有预览取消结果
        with patch("app.confirm", return_value=None) as dlg:
            button.click()
            self.wait_window(w)
            self.wait_view(w)
            self.assertEqual(dlg.call_count, 1)
            self.assertIn("确认保存快照", dlg.call_args.args[1])
            self.assertIn("待保存.txt", dlg.call_args.args[3])
            self.assertIn("取消不会生成提交", dlg.call_args.args[2])
        self.assertEqual(signals[-1], (target, "snapshot"))
        self.assertIn("已取消保存快照，未生成本地提交", w.details.toPlainText())
        self.assertEqual(run(target, "rev-parse", "HEAD"), target_head)
        self.assertFalse(run(target, "ls-files", "待保存.txt"))
        self.assertEqual((target / "待保存.txt").read_text(encoding="utf-8"), "new file")
        self.assertEqual(other_item.checkState(), Qt.Unchecked)
        self.assertEqual(target_item.checkState(), Qt.Checked)
        self.assertEqual(self.remote_fingerprint(target_remote), target_remote_before)
        self.assertEqual(self.remote_fingerprint(other_remote), other_remote_before)
        self.assertIsNotNone(w.batch_result)

        # 确认：复用现有保存快照执行并进入结果中心
        button = self.find_view_button(view, target)
        with patch("app.confirm", return_value="集成快照测试") as dlg:
            button.click()
            self.wait_window(w)
            self.wait_view(w)
            self.assertEqual(dlg.call_count, 1)
            self.assertIn("确认保存快照", dlg.call_args.args[1])
        self.assertNotEqual(run(target, "rev-parse", "HEAD"), target_head)
        tracked = [name for name in run(target, "ls-files", "-z").split("\0") if name]
        self.assertIn("待保存.txt", tracked)
        self.assertEqual(self.remote_fingerprint(target_remote), target_remote_before)
        self.assertEqual(other_item.checkState(), Qt.Unchecked)
        self.assertEqual(target_item.checkState(), Qt.Checked)
        batch = w.batch_result
        self.assertIsNotNone(batch)
        item = batch.get_item(target)
        self.assertIsNotNone(item)
        self.assertEqual((item.category, item.mode), ("成功", "snapshot"))
        tree = w.result_center.tree
        found = None
        for index in range(tree.topLevelItemCount()):
            top = tree.topLevelItem(index)
            result = top.data(0, Qt.UserRole)
            if result is not None and result.path == target:
                found = top
                break
        self.assertIsNotNone(found)
        self.assertEqual(found.text(1), "成功")

        # 待推送仓：按钮按 ahead -> push 模式进入既有预览
        (other / "待推送.txt").write_text("ahead", encoding="utf-8")
        run(other, "add", "待推送.txt")
        run(other, "commit", "-m", "本地领先")
        view.refresh_button.click()
        self.wait_view(w)
        ahead_row = self.view_row(view, repo_path=other)
        self.assertEqual(ahead_row.status, ds.STATUS_AHEAD)
        ahead_button = self.find_view_button(view, other)
        self.assertIsInstance(ahead_button, QPushButton)
        with patch("app.confirm", return_value=None) as dlg:
            ahead_button.click()
            self.wait_window(w)
            self.wait_view(w)
            self.assertEqual(dlg.call_count, 1)
            self.assertIn("确认推送", dlg.call_args.args[1])
            self.assertEqual(dlg.call_args.args[4], "确认提交并推送")
            self.assertIn("其他仓", dlg.call_args.args[3])
            self.assertIn("已有 1 个待推提交", dlg.call_args.args[3])
        self.assertIn("已取消提交和推送", w.details.toPlainText())
        self.assertEqual(self.remote_fingerprint(other_remote), other_remote_before)
        self.assertEqual(other_item.checkState(), Qt.Unchecked)
        self.assertEqual(target_item.checkState(), Qt.Checked)

        # 未就绪/已忽略/不存在/不在列表/非法模式/忙碌或扫描中：中文拒绝且不触发确认
        saved_repo = w.repos.pop(target)
        try:
            with patch("app.confirm") as dlg:
                with self.assertRaises(Stop) as ctx:
                    w.open_device_preview(target, "snapshot")
                self.assertIn("当前未就绪", str(ctx.exception))
                dlg.assert_not_called()
        finally:
            w.repos[target] = saved_repo
        with self.assertRaises(Stop) as ctx:
            w.open_device_preview(target, "bad-mode")
        self.assertIn("不支持的操作模式", str(ctx.exception))
        missing = case / "不存在目录"
        with self.assertRaises(Stop) as ctx:
            w.open_device_preview(missing, "sync")
        self.assertIn("不存在", str(ctx.exception))
        extra_repo, _ = self.clone_repo(case, case, "列表外仓")
        with self.assertRaises(Stop) as ctx:
            w.open_device_preview(extra_repo, "sync")
        self.assertIn("不在当前列表", str(ctx.exception))
        w.ignore_project(other)
        self.wait_window(w)
        self.wait_view(w)
        with self.assertRaises(Stop) as ctx:
            w.open_device_preview(other, "sync")
        self.assertIn("已被忽略", str(ctx.exception))
        event = threading.Event()
        w.scan_token = event
        try:
            with self.assertRaises(Stop) as ctx:
                w.open_device_preview(target, "snapshot")
            self.assertIn("扫描或任务正在进行", str(ctx.exception))
        finally:
            w.scan_token = None
        w.confirming = True
        try:
            with self.assertRaises(Stop) as ctx:
                w.open_device_preview(target, "snapshot")
            self.assertIn("扫描或任务正在进行", str(ctx.exception))
        finally:
            w.confirming = False

        # root 为空时提示先选择工作目录
        blank = app.Window("", QSettings(str(self.base / "blank.ini"), QSettings.IniFormat),
                           check_updates=False, device_store_dir=case / "blank-store",
                           plan_path=self.base / "blank-scheduled.json", scheduled_tick_ms=0)
        self.windows.append(blank)
        with self.assertRaises(Stop) as ctx:
            blank.open_device_preview(target, "snapshot")
        self.assertIn("请先选择并扫描工作目录", str(ctx.exception))
        self.assertFalse(blank.busy)

    # ---------- provider_factory 线程边界、异常与对话框关闭 ----------

    def test_provider_factory_thread_error_and_dialog_close(self):
        main_id = threading.get_ident()
        factory_threads = []
        provider_threads = []
        state = ds.RepoState(
            repo_key="github:me/repo", branch="main", status=ds.STATUS_UNKNOWN,
            verified_at=ds.utc_now_iso(), reason="未开启多设备状态交换且未核验远端，状态未知",
            verified_remote=False, realtime=False)
        overview = ds.build_overview(ds.DeviceSettings(enabled=False), [state])

        def factory():
            factory_threads.append(threading.get_ident())

            def provider():
                provider_threads.append(threading.get_ident())
                return overview

            return provider

        dialog = device_ui.DeviceStatusDialog(provider_factory=factory, auto_load=False)
        self.assertEqual(factory_threads, [])
        self.assertEqual(provider_threads, [])
        dialog.show()
        dialog.view.refresh()
        self.until(lambda: dialog.view.overview is overview and not dialog.view.is_loading)
        self.assertEqual(factory_threads, [main_id])
        self.assertEqual(len(provider_threads), 1)
        self.assertNotEqual(provider_threads[0], main_id)
        dialog.close()

        def broken_factory():
            raise ValueError("模拟工厂失败 token=ghp_secretvalue123456")

        broken = device_ui.DeviceStatusDialog(provider_factory=broken_factory, auto_load=False)
        broken.show()
        broken.view.refresh()
        self.assertFalse(broken.view.is_loading)
        self.assertIn("刷新设备状态失败", broken.view.banner.text())
        self.assertIn("模拟工厂失败", broken.view.banner.text())
        self.assertNotIn("ghp_secretvalue123456", broken.view.banner.text())
        broken.close()

        gate = threading.Event()
        entered = threading.Event()

        def slow_factory():
            def slow_provider():
                entered.set()
                gate.wait(10)
                return overview

            return slow_provider

        slowing = device_ui.DeviceStatusDialog(provider_factory=slow_factory, auto_load=False)
        slowing.show()
        slowing.view.refresh()
        self.assertTrue(entered.wait(5))
        started = time.monotonic()
        slowing.close()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertFalse(slowing.view.is_loading)
        self.assertTrue(slowing.isVisible())
        self.assertTrue(slowing.view.has_pending_workers)
        self.assertTrue(slowing._close_pending)
        self.assertIn("等待结束后自动关闭", slowing.view.banner.text())
        slowing.close()
        self.assertTrue(slowing.isVisible())
        ticks = []
        QTimer.singleShot(50, lambda: ticks.append(time.monotonic()))
        self.until(lambda: ticks)
        self.assertTrue(slowing.isVisible())
        try:
            gate.set()
            self.until(lambda: not slowing.isVisible()
                       and not slowing.view.has_pending_workers)
        finally:
            gate.set()
        self.assertFalse(any(worker.isRunning()
                             for worker in list(slowing.view._workers)))

    def test_overview_reopen_keeps_panel_visible_and_refresh_usable(self):
        case = self.base / "reopen-case"
        root = case / "代码"
        root.mkdir(parents=True)
        repo, _remote = self.clone_repo(case, root, "项目一")
        store_dir = case / "device-store"
        w, _settings = self.make_window(root, "reopen", store_dir=store_dir)
        dlg = None
        for _ in range(4):
            w.device_status_action.trigger()
            if dlg is None:
                dlg = w.device_dialog
            self.assertIsNotNone(dlg)
            self.assertIs(w.device_dialog, dlg)
            self.wait_view(w)
            self.assertTrue(dlg.isVisible())
            self.assertTrue(dlg.view.isVisible())
            self.assertTrue(dlg.view.table.isVisible())
            self.assertTrue(dlg.view.device_filter.isVisible())
            self.assertTrue(dlg.view.status_filter.isVisible())
            self.assertTrue(dlg.view.search.isVisible())
            self.assertTrue(dlg.view.refresh_button.isVisible())
            self.assertTrue(dlg.close_button.isVisible())
            self.assertEqual(len(dlg.view.visible_rows()), 1)
            self.assertEqual(dlg.view.visible_rows()[0].repo_path, repo)
            dlg.close()
            self.assertFalse(dlg.isVisible())
        w.device_status_action.trigger()
        self.wait_view(w)
        dlg.view.refresh_button.click()
        self.wait_view(w)
        self.assertEqual(len(dlg.view.visible_rows()), 1)
        dlg.close()
        w.close()
        self.assertFalse(w.isVisible())

    def test_window_close_delays_for_slow_device_refresh_then_auto_closes(self):
        case = self.base / "close-case"
        root = case / "代码"
        root.mkdir(parents=True)
        self.clone_repo(case, root, "项目一")
        store_dir = case / "device-store"
        w, _settings = self.make_window(root, "close", store_dir=store_dir)
        w.open_device_status()
        dlg = w.device_dialog
        self.wait_view(w)
        view = dlg.view
        overview = view.overview
        gate = threading.Event()
        entered = threading.Event()

        def slow():
            entered.set()
            gate.wait(10)
            return overview

        view.provider_factory = None
        view.provider = slow
        view.refresh()
        self.assertTrue(entered.wait(5))
        ticks = []
        QTimer.singleShot(100, lambda: ticks.append(time.monotonic()))
        try:
            with patch.object(w, "warn", side_effect=AssertionError("不应弹出阻塞提示")), \
                    patch.object(app.QMessageBox, "warning",
                                 side_effect=AssertionError("不应弹出模态框")):
                started = time.monotonic()
                w.close()
                self.assertLess(time.monotonic() - started, 1.0)
                self.assertTrue(w.isVisible())
                self.assertTrue(dlg.isVisible())
                self.assertTrue(view.has_pending_workers)
                self.assertIn("完成后将自动关闭", w.summary.text())
                self.assertIn("关闭已延迟", w.details.toPlainText())
                self.assertIn("等待结束后自动关闭", view.banner.text())
                self.assertFalse(view.refresh_button.isEnabled())
                deadline = time.monotonic() + 3.2
                while time.monotonic() < deadline:
                    self.gui.processEvents()
                    time.sleep(0.01)
                self.assertEqual(len(ticks), 1)
                self.assertTrue(w.isVisible())
                self.assertTrue(dlg.isVisible())
                self.assertTrue(view.has_pending_workers)
                w.close()
                self.assertTrue(w.isVisible())
                self.assertEqual(w.details.toPlainText().count("关闭已延迟"), 1)
                self.gui.processEvents()
        finally:
            gate.set()
        self.until(lambda: not w.isVisible() and not dlg.isVisible()
                   and not view.has_pending_workers)
        self.assertFalse(view.is_loading)

    def test_all_ignored_fallback_skips_inspect_identity_measure_fetch(self):
        case = self.base / "all-ignored"
        root = case / "代码"
        root.mkdir(parents=True)
        ignored_a, _ = self.clone_repo(case, root, "忽略仓A")
        ignored_b, _ = self.clone_repo(case, root, "忽略仓B")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        settings = QSettings(str(case / "window.ini"), QSettings.IniFormat)
        settings.setValue(
            "ignored_v1/" + app.hashlib.sha256(str(root).encode()).hexdigest(),
            json.dumps([str(ignored_a), str(ignored_b)]))
        w = app.Window(str(root), settings, check_updates=False, device_store_dir=store_dir,
                       plan_path=case / "all-ignored-scheduled.json", scheduled_tick_ms=0)
        w.show()
        self.windows.append(w)
        self.wait_window(w)
        self.assertEqual(w.rows, {})
        self.assertEqual(w.repos, {})
        self.assertEqual(w.ignored, {ignored_a, ignored_b})
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="ignoreddevice001")
        ignored = {ignored_a.resolve(), ignored_b.resolve()}
        gate = threading.Event()
        with self.record_repo_calls(ignored, blocked_gate=gate) as calls:
            try:
                started = time.monotonic()
                w.open_device_status()
                self.wait_view(w)
                elapsed = time.monotonic() - started
            finally:
                gate.set()
        self.assertLess(elapsed, 5.0)
        self.assertFalse(calls["blocked"].is_set())
        self.assertIn(root.resolve(), calls["scan"])
        for key in ("inspect", "identity", "measure", "fetch"):
            self.assertFalse(ignored & set(calls[key]), (key, calls[key]))
        view = w.device_dialog.view
        self.assertIsNotNone(view.overview)
        self.assertTrue(view.overview.enabled)
        self.assertEqual(view.overview.rows, ())
        self.assertEqual(view.visible_rows(), [])
        self.assertEqual(view.last_error, "")
        self.assertIn("未上报本机快照", view.banner.text())
        self.assertNotIn("已同步", view.banner.text())
        self.assertEqual(run(snap, "for-each-ref", "--format=%(refname)"), "")

    def test_partial_ignore_and_unscanned_fallback_filter_before_calls(self):
        case = self.base / "partial-ignore"
        root = case / "代码"
        root.mkdir(parents=True)
        ignored_repo, _ = self.clone_repo(case, root, "忽略仓")
        normal_repo, _ = self.clone_repo(case, root, "正常仓")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        settings = QSettings(str(case / "window.ini"), QSettings.IniFormat)
        settings.setValue(
            "ignored_v1/" + app.hashlib.sha256(str(root).encode()).hexdigest(),
            json.dumps([str(ignored_repo)]))
        w = app.Window(str(root), settings, check_updates=False, device_store_dir=store_dir,
                       plan_path=case / "partial-scheduled.json", scheduled_tick_ms=0)
        w.show()
        self.windows.append(w)
        self.wait_window(w)
        self.assertEqual(set(w.rows), {normal_repo})
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="partialdevice01")
        ignored = {ignored_repo.resolve()}
        with self.record_repo_calls(ignored) as calls:
            w.open_device_status()
            self.wait_view(w)
        view = w.device_dialog.view
        row = self.view_row(view, repo_path=normal_repo)
        self.assertEqual((row.source, row.status), (ds.SOURCE_LIVE, ds.STATUS_SYNCED))
        self.assertEqual(len(view.visible_rows()), 1)
        self.assertEqual(calls["scan"], [])
        for key in ("inspect", "identity", "measure", "fetch"):
            self.assertFalse(ignored & set(calls[key]), (key, calls[key]))
        self.assertIn(normal_repo.resolve(), calls["identity"])
        self.assertIn(normal_repo.resolve(), calls["measure"])
        self.assertIn(normal_repo.resolve(), calls["fetch"])
        w.device_dialog.close()

        # 未扫描/无当前 rows+repos 回退：只设置 root 与 ignored，走 discover 后过滤
        blank_settings = QSettings(str(case / "blank.ini"), QSettings.IniFormat)
        self.save_device_settings(
            blank_settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="blankdevice00001")
        blank = app.Window("", blank_settings, check_updates=False,
                           device_store_dir=store_dir,
                           plan_path=case / "blank-scheduled.json", scheduled_tick_ms=0)
        blank.root = root.resolve()
        blank.ignored = {ignored_repo}
        blank.worktrees = []
        blank.extras = set()
        blank.rows = {}
        blank.repos = {}
        blank.show()
        self.windows.append(blank)
        with self.record_repo_calls(ignored) as calls2:
            blank.open_device_status()
            self.wait_view(blank)
        view2 = blank.device_dialog.view
        row2 = self.view_row(view2, repo_path=normal_repo)
        self.assertEqual((row2.source, row2.status), (ds.SOURCE_LIVE, ds.STATUS_SYNCED))
        self.assertEqual(calls2["scan"], [root.resolve()])
        for key in ("inspect", "identity", "measure", "fetch"):
            self.assertFalse(ignored & set(calls2[key]), (key, calls2[key]))
        self.assertIn(normal_repo.resolve(), calls2["identity"])
        self.assertIn(normal_repo.resolve(), calls2["measure"])
        self.assertIn(normal_repo.resolve(), calls2["fetch"])
        repo_events = [
            (kind, path) for kind, path in calls2["events"]
            if path in {root.resolve(), ignored_repo.resolve(), normal_repo.resolve()}]
        self.assertEqual(repo_events[0], ("scan", root.resolve()))
        self.assertEqual([p for _, p in repo_events if p == ignored_repo.resolve()], [])
        idx_identity = repo_events.index(("identity", normal_repo.resolve()))
        idx_measure = repo_events.index(("measure_repo", normal_repo.resolve()))
        idx_fetch = repo_events.index(("fetch", normal_repo.resolve()))
        self.assertLess(0, idx_identity)
        self.assertLess(idx_identity, idx_measure)
        self.assertLess(idx_measure, idx_fetch)

    def test_fallback_disabled_and_invalid_skip_ignored_before_calls(self):
        case = self.base / "fallback-fetch-false"
        root = case / "代码"
        root.mkdir(parents=True)
        ignored_repo, _ = self.clone_repo(case, root, "忽略仓")
        normal_repo, _ = self.clone_repo(case, root, "正常仓")
        store_dir = case / "device-store"
        ignored = {ignored_repo.resolve()}

        def blank_window(settings):
            window = app.Window("", settings, check_updates=False,
                                device_store_dir=store_dir,
                                plan_path=case / "blank-window-scheduled.json",
                                scheduled_tick_ms=0)
            window.root = root.resolve()
            window.ignored = {ignored_repo}
            window.worktrees = []
            window.extras = set()
            window.rows = {}
            window.repos = {}
            window.show()
            self.windows.append(window)
            return window

        disabled_settings = QSettings(str(case / "disabled.ini"), QSettings.IniFormat)
        disabled = blank_window(disabled_settings)
        with self.record_repo_calls(ignored) as calls:
            disabled.open_device_status()
            self.wait_view(disabled)
        view = disabled.device_dialog.view
        self.assertFalse(view.overview.enabled)
        self.assertEqual(view.overview.state, ds.DEVICE_DISABLED)
        row = self.view_row(view, repo_path=normal_repo)
        self.assertEqual(row.source, ds.SOURCE_LOCAL)
        self.assertNotEqual(row.status, ds.STATUS_SYNCED)
        for key in ("inspect", "identity", "measure", "fetch"):
            self.assertFalse(ignored & set(calls[key]), (key, calls[key]))
        self.assertEqual(calls["fetch"], [])
        self.assertEqual(calls["measure_fetch"], [(normal_repo.resolve(), False)])
        self.assertEqual(calls["identity"], [normal_repo.resolve()])
        self.assertEqual(calls["scan"], [root.resolve()])
        disabled.device_dialog.close()

        invalid_settings = QSettings(str(case / "invalid.ini"), QSettings.IniFormat)
        ds.DeviceSettings(
            enabled=True, remote="", branch="main", directory="devices",
            device_id="invaliddevice001", device_name="本机电脑",
            expiry_seconds=3600).save(invalid_settings)
        invalid = blank_window(invalid_settings)
        with self.record_repo_calls(ignored) as calls2:
            invalid.open_device_status()
            self.wait_view(invalid)
        view2 = invalid.device_dialog.view
        self.assertEqual(view2.overview.state, ds.DEVICE_INVALID)
        self.assertIn("设备快照设置无效", view2.banner.text())
        row2 = self.view_row(view2, repo_path=normal_repo)
        self.assertEqual(row2.source, ds.SOURCE_LOCAL)
        self.assertNotEqual(row2.status, ds.STATUS_SYNCED)
        for key in ("inspect", "measure", "fetch"):
            self.assertFalse(ignored & set(calls2[key]), (key, calls2[key]))
        self.assertEqual(calls2["fetch"], [])
        self.assertEqual(calls2["measure_fetch"], [(normal_repo.resolve(), False)])
        repo_identity = [
            p for p in calls2["identity"]
            if p in {ignored_repo.resolve(), normal_repo.resolve()}]
        self.assertEqual(repo_identity, [normal_repo.resolve()])
        self.assertEqual(calls2["scan"], [root.resolve()])

    def test_fallback_ignored_extras_filtered_before_identity_measure_fetch(self):
        case = self.base / "fallback-extras"
        root = case / "代码"
        root.mkdir(parents=True)
        ext_ignored, _ = self.clone_repo(case, case, "extIgnored")
        ext_a, _ = self.clone_repo(case, case, "extA")
        ext_b, _ = self.clone_repo(case, case, "extB")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        settings = QSettings(str(case / "extras.ini"), QSettings.IniFormat)
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="extrasdevice001")
        w = app.Window("", settings, check_updates=False, device_store_dir=store_dir,
                       plan_path=case / "extras-scheduled.json", scheduled_tick_ms=0)
        w.root = root.resolve()
        w.ignored = {ext_ignored}
        w.worktrees = []
        w.extras = {ext_ignored, ext_a, ext_b}
        w.rows = {}
        w.repos = {}
        w.show()
        self.windows.append(w)
        ignored = {ext_ignored.resolve()}
        with self.record_repo_calls(ignored) as calls:
            w.open_device_status()
            self.wait_view(w)
        view = w.device_dialog.view
        expected = sorted([ext_a.resolve(), ext_b.resolve()], key=str)
        self.assertEqual(calls["scan"], [root.resolve()])
        for key in ("inspect", "identity", "measure", "fetch"):
            self.assertFalse(ignored & set(calls[key]), (key, calls[key]))
        self.assertEqual(calls["measure"], expected)
        self.assertEqual(calls["fetch"], expected)
        self.assertEqual(
            [p for p in calls["identity"] if p in set(expected) | ignored], expected)
        rows = [row.repo_path.resolve() for row in view.visible_rows()
                if row.repo_path is not None]
        self.assertEqual(set(rows), set(expected))
        for row in view.visible_rows():
            if row.repo_path is not None:
                self.assertEqual((row.source, row.status),
                                 (ds.SOURCE_LIVE, ds.STATUS_SYNCED))

    def test_duplicate_clones_and_external_clone_keep_local_rows_and_aggregate_snapshot(self):
        case = self.base / "dup-clones"
        root = case / "代码"
        root.mkdir(parents=True)
        repo_a, remote = self.clone_repo(case, root, "仓库A")
        external_dir = case / "外部" / "组"
        external_dir.mkdir(parents=True)
        repo_b = external_dir / "仓库B"
        run(case, "clone", str(remote), str(repo_b))
        run(repo_b, "config", "user.name", "测试")
        run(repo_b, "config", "user.email", "test@example.invalid")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        settings = QSettings(str(case / "window.ini"), QSettings.IniFormat)
        settings.setValue(
            "extra_v1/" + app.hashlib.sha256(str(root.resolve()).encode()).hexdigest(),
            json.dumps([str(external_dir.resolve())]))
        w = app.Window(str(root), settings, check_updates=False,
                       device_store_dir=store_dir,
                       plan_path=case / "partial-window-scheduled.json", scheduled_tick_ms=0)
        w.show()
        self.windows.append(w)
        self.wait_window(w)
        self.assertIn(repo_a, w.rows)
        self.assertIn(repo_b, w.rows)
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="dupdevice0000001")
        w.open_device_status()
        self.wait_view(w)
        view = w.device_dialog.view
        local_rows = [r for r in view.visible_rows() if r.is_local]
        self.assertEqual(len(local_rows), 2)
        self.assertEqual({r.repo_path for r in local_rows}, {repo_a, repo_b})
        self.assertTrue(all(r.status == ds.STATUS_SYNCED and r.source == ds.SOURCE_LIVE
                            for r in local_rows))
        blob = run(snap, "show", "main:devices/dupdevice0000001.json")
        payload = json.loads(blob)
        self.assertEqual(len(payload["repos"]), 1)
        self.assertEqual(payload["repos"][0]["status"], ds.STATUS_SYNCED)
        for forbidden in (str(case), str(repo_a), str(repo_b), "仓库A", "仓库B"):
            self.assertNotIn(forbidden, blob)
        other_settings = ds.DeviceSettings(
            enabled=True, remote=str(snap), branch="main", directory="devices",
            device_id="seconddevice0001", device_name="另一台", expiry_seconds=3600)
        overview = ds.collect_overview(
            other_settings, [], workdir=case / "other-store",
            protected_remotes=[str(remote)], protected_paths=[root, external_dir])
        reported = [r for r in overview.rows if r.source == ds.SOURCE_REPORTED]
        self.assertEqual(len(reported), 1)
        self.assertEqual(reported[0].status, ds.STATUS_SYNCED)
        (repo_a / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        view.refresh_button.click()
        self.wait_view(w)
        local_rows = [r for r in view.visible_rows() if r.is_local]
        self.assertEqual(len(local_rows), 2)
        self.assertEqual({r.repo_path: r.status for r in local_rows},
                         {repo_a: ds.STATUS_DIRTY, repo_b: ds.STATUS_SYNCED})
        payload = json.loads(run(snap, "show", "main:devices/dupdevice0000001.json"))
        self.assertEqual(len(payload["repos"]), 1)
        self.assertEqual(payload["repos"][0]["status"], ds.STATUS_UNKNOWN)
        self.assertEqual(payload["repos"][0]["summary"], ds.MULTI_COPY_SUMMARY)

    def test_slow_refresh_interleaving_does_not_overwrite_newer_snapshot(self):
        case = self.base / "interleave"
        root = case / "代码"
        root.mkdir(parents=True)
        repo_a, _ = self.clone_repo(case, root, "repoA")
        repo_b, _ = self.clone_repo(case, root, "repoB")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        w, settings = self.make_window(root, "interleave", store_dir=store_dir)
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="refreshdevice001")
        w.open_device_status()
        self.wait_view(w)
        view = w.device_dialog.view
        device_file = "devices/refreshdevice001.json"
        initial_head = run(snap, "rev-parse", "main")
        orig_measure = ds.measure_repo
        orig_report = ds.report_snapshot
        lock = threading.Lock()
        calls = {"measure_a": 0, "report": []}
        gate = threading.Event()
        entered = threading.Event()

        def slow_measure(path, key="", **kwargs):
            state = orig_measure(path, key, **kwargs)
            if Path(path).resolve() == repo_a.resolve():
                with lock:
                    calls["measure_a"] += 1
                    number = calls["measure_a"]
                if number == 1:
                    entered.set()
                    gate.wait(10)
            return state

        def track_report(*args, **kwargs):
            result = orig_report(*args, **kwargs)
            with lock:
                calls["report"].append(result)
            return result

        ds.measure_repo = slow_measure
        ds.report_snapshot = track_report
        try:
            view.refresh_button.click()
            self.assertTrue(entered.wait(5))
            (repo_a / "new.txt").write_text("dirty\n", encoding="utf-8")
            (repo_b / "new.txt").write_text("dirty\n", encoding="utf-8")
            view.refresh_button.click()
            self.until(lambda: view.overview is not None and not view.is_loading
                       and all(r.status == ds.STATUS_DIRTY
                               for r in view.overview.rows if r.is_local))
            self.until(lambda: len(calls["report"]) == 1)
            self.assertTrue(view.has_pending_workers)
            self.assertFalse(gate.is_set())
            head_after_b = run(snap, "rev-parse", "main")
            self.assertNotEqual(head_after_b, initial_head)
            gate.set()
            self.wait_view(w)
        finally:
            gate.set()
            ds.measure_repo = orig_measure
            ds.report_snapshot = orig_report
        self.assertEqual(len(calls["report"]), 1)
        self.assertTrue(calls["report"][0].ok)
        self.assertEqual(run(snap, "rev-parse", "main"), head_after_b)
        payload = json.loads(run(snap, "show", f"main:{device_file}"))
        self.assertEqual(len(payload["repos"]), 2)
        self.assertTrue(all(row["status"] == ds.STATUS_DIRTY for row in payload["repos"]))
        self.assertTrue(all(row["dirty"] and row["dirty_count"] == 1
                            for row in payload["repos"]))
        other_settings = ds.DeviceSettings(
            enabled=True, remote=str(snap), branch="main", directory="devices",
            device_id="readerdevice0001", device_name="读取方", expiry_seconds=3600)
        overview = ds.collect_overview(
            other_settings, [], workdir=case / "reader-store",
            protected_remotes=[str(case / "repoA.git"), str(case / "repoB.git")],
            protected_paths=[root])
        reported = [r for r in overview.rows if r.source == ds.SOURCE_REPORTED]
        self.assertEqual(len(reported), 2)
        self.assertTrue(all(r.status == ds.STATUS_DIRTY for r in reported))
        local_rows = [r for r in view.visible_rows() if r.is_local]
        self.assertEqual({r.status for r in local_rows}, {ds.STATUS_DIRTY})

    def test_cancel_and_close_slow_refresh_skip_stale_snapshot_write(self):
        case = self.base / "cancel-close"
        root = case / "代码"
        root.mkdir(parents=True)
        repo, _ = self.clone_repo(case, root, "repoA")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        w, settings = self.make_window(root, "cancel-close", store_dir=store_dir)
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="canceldevice001")
        w.open_device_status()
        self.wait_view(w)
        view = w.device_dialog.view
        initial_head = run(snap, "rev-parse", "main")
        orig_measure = ds.measure_repo
        orig_report = ds.report_snapshot
        reports = []
        state = {"gate": None, "entered": None}

        def slow_measure(path, key="", **kwargs):
            result = orig_measure(path, key, **kwargs)
            if Path(path).resolve() == repo.resolve():
                gate = state["gate"]
                entered = state["entered"]
                if gate is not None and not gate.is_set():
                    entered.set()
                    gate.wait(10)
            return result

        def track_report(*args, **kwargs):
            result = orig_report(*args, **kwargs)
            reports.append(result)
            return result

        ds.measure_repo = slow_measure
        ds.report_snapshot = track_report
        try:
            state["gate"] = threading.Event()
            state["entered"] = threading.Event()
            view.refresh_button.click()
            self.assertTrue(state["entered"].wait(5))
            view.cancel_refresh()
            self.assertFalse(view.is_loading)
            (repo / "edited1.txt").write_text("x\n", encoding="utf-8")
            state["gate"].set()
            self.wait_view(w)
            self.assertEqual(reports, [])
            self.assertEqual(run(snap, "rev-parse", "main"), initial_head)

            state["gate"] = threading.Event()
            state["entered"] = threading.Event()
            view.refresh_button.click()
            self.assertTrue(state["entered"].wait(5))
            w.close()
            self.assertTrue(w.isVisible())
            self.assertTrue(view.has_pending_workers)
            self.assertTrue(w.device_dialog._close_pending)
            state["gate"].set()
            self.until(lambda: not w.isVisible() and not view.has_pending_workers)
        finally:
            if state["gate"] is not None:
                state["gate"].set()
            ds.measure_repo = orig_measure
            ds.report_snapshot = orig_report
        self.assertEqual(reports, [])
        self.assertEqual(run(snap, "rev-parse", "main"), initial_head)

    def test_stale_guard_provider_returns_skip_without_measure_or_report(self):
        case = self.base / "stale-guard"
        root = case / "代码"
        root.mkdir(parents=True)
        self.clone_repo(case, root, "repoA")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        w, settings = self.make_window(root, "stale-guard", store_dir=store_dir)
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="staledevice00001")

        class StaleGuard:
            def is_current(self):
                return False

        provider = w._device_provider_factory(guard=StaleGuard())
        with patch.object(ds, "measure_workspace",
                          side_effect=AssertionError("过期代不应测量工作区")), \
                patch.object(ds, "measure_repo",
                             side_effect=AssertionError("过期代不应测量仓库")), \
                patch.object(ds, "report_snapshot",
                             side_effect=AssertionError("过期代不应上报快照")), \
                patch.object(relay, "fetch",
                             side_effect=AssertionError("过期代不应访问远端")):
            overview = provider()
        self.assertEqual(overview.rows, ())
        self.assertIn(ds.PUBLISH_STALE_MESSAGE, overview.message)
        self.assertEqual(overview.state, ds.DEVICE_UNKNOWN)

    def test_esc_cancels_slow_refresh_no_stale_snapshot_and_reopen_works(self):
        case, root, repos, snap, store_dir, w, settings = self.make_device_snapshot_case(
            "esc-cancel", ("repoA",), device_id="esccancel000001")
        repo_a = repos["repoA"]
        w.open_device_status()
        self.wait_view(w)
        dlg = w.device_dialog
        view = dlg.view
        initial_head = run(snap, "rev-parse", "main")
        (repo_a / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        orig_measure = ds.measure_repo
        orig_report = ds.report_snapshot
        gate = threading.Event()
        entered = threading.Event()
        guards = []
        reports = []
        calls = {"measure": 0}
        lock = threading.Lock()
        orig_factory = view.provider_factory

        def capture_factory(guard=None):
            guards.append(guard)
            return orig_factory(guard=guard)

        view.provider_factory = capture_factory

        def slow_measure(path, key="", **kwargs):
            state = orig_measure(path, key, **kwargs)
            if Path(path).resolve() == repo_a.resolve():
                with lock:
                    calls["measure"] += 1
                    number = calls["measure"]
                if number == 1:
                    entered.set()
                    gate.wait(10)
            return state

        def track_report(*args, **kwargs):
            result = orig_report(*args, **kwargs)
            with lock:
                reports.append(result)
            return result

        ds.measure_repo = slow_measure
        ds.report_snapshot = track_report
        try:
            view.refresh_button.click()
            self.assertTrue(entered.wait(5))
            (repo_a / "dirty.txt").unlink()
            QTest.keyClick(dlg, Qt.Key_Escape)
            self.gui.processEvents()
            self.assertTrue(dlg.isVisible())
            self.assertTrue(dlg._close_pending)
            self.assertTrue(view._closing)
            self.assertFalse(guards[-1].is_current())
            self.assertTrue(view.has_pending_workers)
            self.assertEqual(view.banner.text(), device_ui.DeviceStatusView.CLOSE_WAIT_HINT)
            self.assertFalse(view.refresh_button.isEnabled())
            ticks = []
            QTimer.singleShot(30, lambda: ticks.append(1))
            self.until(lambda: ticks)
            self.assertTrue(dlg.isVisible())
            gate.set()
            self.until(lambda: not dlg.isVisible() and not view.has_pending_workers)
            self.assertEqual(reports, [])
            self.assertEqual(run(snap, "rev-parse", "main"), initial_head)
            other = self.read_snapshot_overview(
                case, root, snap, remotes=[case / "repoA.git"])
            reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
            self.assertEqual(len(reported), 1)
            self.assertEqual(reported[0].status, ds.STATUS_SYNCED)

            w.device_status_action.trigger()
            self.wait_view(w)
            self.assertTrue(dlg.isVisible())
            self.assertFalse(dlg._close_pending)
            self.assertTrue(guards[-1].is_current())
            row = self.view_row(view, repo_path=repo_a)
            self.assertEqual((row.source, row.status), (ds.SOURCE_LIVE, ds.STATUS_SYNCED))
            self.assertGreaterEqual(len(reports), 1)
            self.assertTrue(reports[-1].ok)
            other = self.read_snapshot_overview(
                case, root, snap, remotes=[case / "repoA.git"],
                reader_id="readerdevice0002")
            reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
            self.assertEqual(reported[0].status, ds.STATUS_SYNCED)
            QTest.keyClick(dlg, Qt.Key_Escape)
            self.gui.processEvents()
            self.assertFalse(dlg.isVisible())
            self.assertFalse(guards[-1].is_current())
        finally:
            gate.set()
            view.provider_factory = orig_factory
            ds.measure_repo = orig_measure
            ds.report_snapshot = orig_report

    def test_esc_and_hidden_window_close_cancel_without_stale_write(self):
        for mode in ("esc", "hidden"):
            with self.subTest(mode=mode):
                case, root, repos, snap, store_dir, w, settings = (
                    self.make_device_snapshot_case(
                        f"window-close-{mode}", ("repoA",),
                        device_id=f"{mode}close0000001"))
                repo_a = repos["repoA"]
                w.open_device_status()
                self.wait_view(w)
                dlg = w.device_dialog
                view = dlg.view
                initial_head = run(snap, "rev-parse", "main")
                (repo_a / "dirty.txt").write_text("dirty\n", encoding="utf-8")
                orig_measure = ds.measure_repo
                orig_report = ds.report_snapshot
                gate = threading.Event()
                entered = threading.Event()
                guards = []
                reports = []
                orig_factory = view.provider_factory

                def capture_factory(guard=None):
                    guards.append(guard)
                    return orig_factory(guard=guard)

                view.provider_factory = capture_factory

                def slow_measure(path, key="", **kwargs):
                    state = orig_measure(path, key, **kwargs)
                    if not entered.is_set():
                        entered.set()
                        gate.wait(10)
                    return state

                def track_report(*args, **kwargs):
                    result = orig_report(*args, **kwargs)
                    reports.append(result)
                    return result

                ds.measure_repo = slow_measure
                ds.report_snapshot = track_report
                try:
                    view.refresh_button.click()
                    self.assertTrue(entered.wait(5))
                    (repo_a / "dirty.txt").unlink()
                    if mode == "esc":
                        QTest.keyClick(dlg, Qt.Key_Escape)
                        self.gui.processEvents()
                        self.assertTrue(dlg.isVisible())
                        self.assertTrue(dlg._close_pending)
                    else:
                        dlg.hide()
                        self.gui.processEvents()
                        self.assertFalse(dlg.isVisible())
                        self.assertFalse(dlg._close_pending)
                    self.assertFalse(guards[-1].is_current())
                    self.assertTrue(view.has_pending_workers)
                    w.close()
                    self.gui.processEvents()
                    self.assertTrue(w.isVisible())
                    self.assertTrue(w._close_after_device_refresh)
                    self.assertTrue(dlg._close_pending)
                    self.assertFalse(guards[-1].is_current())
                    ticks = []
                    QTimer.singleShot(30, lambda: ticks.append(1))
                    self.until(lambda: ticks)
                    self.assertTrue(w.isVisible())
                    gate.set()
                    self.until(lambda: not w.isVisible() and not dlg.isVisible()
                               and not view.has_pending_workers)
                    self.assertFalse(w._close_after_device_refresh)
                    self.assertFalse(dlg._close_pending)
                    self.assertEqual(reports, [])
                    self.assertEqual(run(snap, "rev-parse", "main"), initial_head)
                    other = self.read_snapshot_overview(
                        case, root, snap, remotes=[case / "repoA.git"],
                        reader_id=f"reader{mode}0001")
                    reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
                    self.assertEqual(len(reported), 1)
                    self.assertEqual(reported[0].status, ds.STATUS_SYNCED)
                finally:
                    gate.set()
                    view.provider_factory = orig_factory
                    ds.measure_repo = orig_measure
                    ds.report_snapshot = orig_report

    def test_disable_exchange_refresh_cancels_inflight_and_reenable_works(self):
        case, root, repos, snap, store_dir, w, settings = self.make_device_snapshot_case(
            "disable-exchange", ("repoA",), device_id="disabledevice001")
        repo_a = repos["repoA"]
        w.open_device_status()
        self.wait_view(w)
        dlg = w.device_dialog
        view = dlg.view
        initial_head = run(snap, "rev-parse", "main")
        (repo_a / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        orig_measure = ds.measure_repo
        orig_report = ds.report_snapshot
        gate = threading.Event()
        entered = threading.Event()
        guards = []
        reports = []
        orig_factory = view.provider_factory

        def capture_factory(guard=None):
            guards.append(guard)
            return orig_factory(guard=guard)

        view.provider_factory = capture_factory

        def slow_measure(path, key="", **kwargs):
            state = orig_measure(path, key, **kwargs)
            if Path(path).resolve() == repo_a.resolve() and not entered.is_set():
                entered.set()
                gate.wait(10)
            return state

        def track_report(*args, **kwargs):
            result = orig_report(*args, **kwargs)
            reports.append(result)
            return result

        ds.measure_repo = slow_measure
        ds.report_snapshot = track_report
        try:
            view.refresh_button.click()
            self.assertTrue(entered.wait(5))
            (repo_a / "dirty.txt").unlink()
            old_guard = guards[-1]
            ds.DeviceSettings(
                enabled=False, remote=str(snap), branch="main", directory="devices",
                device_id="disabledevice001", device_name="本机电脑",
                expiry_seconds=3600).save(settings)
            w._refresh_device_status_if_open()
            self.assertFalse(old_guard.is_current())
            self.until(lambda: view.overview is not None and not view.overview.enabled)
            gate.set()
            self.wait_view(w)
            self.assertEqual(reports, [])
            self.assertEqual(run(snap, "rev-parse", "main"), initial_head)
            other = self.read_snapshot_overview(
                case, root, snap, remotes=[case / "repoA.git"])
            reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
            self.assertEqual(reported[0].status, ds.STATUS_SYNCED)

            ds.DeviceSettings(
                enabled=True, remote=str(snap), branch="main", directory="devices",
                device_id="disabledevice001", device_name="本机电脑",
                expiry_seconds=3600).save(settings)
            w._refresh_device_status_if_open()
            self.wait_view(w)
            self.assertTrue(view.overview.enabled)
            row = self.view_row(view, repo_path=repo_a)
            self.assertEqual((row.source, row.status), (ds.SOURCE_LIVE, ds.STATUS_SYNCED))
            self.assertGreaterEqual(len(reports), 1)
            self.assertTrue(reports[-1].ok)
            other = self.read_snapshot_overview(
                case, root, snap, remotes=[case / "repoA.git"],
                reader_id="readerdevice0002")
            reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
            self.assertEqual(reported[0].status, ds.STATUS_SYNCED)
        finally:
            gate.set()
            view.provider_factory = orig_factory
            ds.measure_repo = orig_measure
            ds.report_snapshot = orig_report

    def test_refresh_device_status_hidden_and_busy_branches_cancel_inflight(self):
        case, root, repos, snap, store_dir, w, settings = self.make_device_snapshot_case(
            "hidden-busy", ("repoA",), device_id="hiddenbusy000001")
        repo_a = repos["repoA"]
        w.open_device_status()
        self.wait_view(w)
        dlg = w.device_dialog
        view = dlg.view
        initial_head = run(snap, "rev-parse", "main")
        orig_measure = ds.measure_repo
        orig_report = ds.report_snapshot
        guards = []
        reports = []
        orig_factory = view.provider_factory
        state = {"gate": None, "entered": None}

        def capture_factory(guard=None):
            guards.append(guard)
            return orig_factory(guard=guard)

        view.provider_factory = capture_factory

        def slow_measure(path, key="", **kwargs):
            result = orig_measure(path, key, **kwargs)
            if Path(path).resolve() == repo_a.resolve():
                gate = state["gate"]
                entered = state["entered"]
                if gate is not None and not gate.is_set():
                    entered.set()
                    gate.wait(10)
            return result

        def track_report(*args, **kwargs):
            result = orig_report(*args, **kwargs)
            reports.append(result)
            return result

        ds.measure_repo = slow_measure
        ds.report_snapshot = track_report
        try:
            # 隐藏对话框 + 在途刷新 + 设置关闭交换
            state["gate"] = threading.Event()
            state["entered"] = threading.Event()
            (repo_a / "dirty1.txt").write_text("dirty\n", encoding="utf-8")
            view.refresh_button.click()
            self.assertTrue(state["entered"].wait(5))
            (repo_a / "dirty1.txt").unlink()
            dlg.hide()
            self.gui.processEvents()
            self.assertFalse(dlg.isVisible())
            self.assertFalse(guards[-1].is_current())
            ds.DeviceSettings(
                enabled=False, remote=str(snap), branch="main", directory="devices",
                device_id="hiddenbusy000001", device_name="本机电脑",
                expiry_seconds=3600).save(settings)
            w._refresh_device_status_if_open()
            self.assertTrue(dlg._close_pending)
            self.assertTrue(view._closing)
            state["gate"].set()
            self.until(lambda: not view.has_pending_workers)
            self.assertFalse(dlg.isVisible())
            self.assertFalse(dlg._close_pending)
            self.assertEqual(reports, [])
            self.assertEqual(run(snap, "rev-parse", "main"), initial_head)
            other = self.read_snapshot_overview(
                case, root, snap, remotes=[case / "repoA.git"])
            reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
            self.assertEqual(reported[0].status, ds.STATUS_SYNCED)

            # 重新启用并打开；可见 + 主窗口忙碌 + 在途刷新时只取消 guard 不新刷新
            ds.DeviceSettings(
                enabled=True, remote=str(snap), branch="main", directory="devices",
                device_id="hiddenbusy000001", device_name="本机电脑",
                expiry_seconds=3600).save(settings)
            w.device_status_action.trigger()
            self.wait_view(w)
            self.assertTrue(dlg.isVisible())
            report_count = len(reports)
            head_before_busy = run(snap, "rev-parse", "main")
            (repo_a / "dirty2.txt").write_text("dirty\n", encoding="utf-8")
            state["gate"] = threading.Event()
            state["entered"] = threading.Event()
            view.refresh_button.click()
            self.assertTrue(state["entered"].wait(5))
            (repo_a / "dirty2.txt").unlink()
            guard_count = len(guards)
            w.busy = True
            ds.DeviceSettings(
                enabled=False, remote=str(snap), branch="main", directory="devices",
                device_id="hiddenbusy000001", device_name="本机电脑",
                expiry_seconds=3600).save(settings)
            try:
                w._refresh_device_status_if_open()
            finally:
                w.busy = False
            self.assertFalse(guards[-1].is_current())
            self.assertEqual(len(guards), guard_count)
            self.assertTrue(dlg.isVisible())
            self.assertFalse(dlg._close_pending)
            state["gate"].set()
            self.wait_view(w)
            self.assertEqual(len(reports), report_count)
            self.assertEqual(run(snap, "rev-parse", "main"), head_before_busy)
            w._refresh_device_status_if_open()
            self.wait_view(w)
            self.assertFalse(view.overview.enabled)
        finally:
            for key in ("gate", "entered"):
                if state[key] is not None:
                    state[key].set()
            view.provider_factory = orig_factory
            ds.measure_repo = orig_measure
            ds.report_snapshot = orig_report

    def test_workspace_change_invalidate_cancels_refresh_and_refreshes_new_root(self):
        case = self.base / "workspace-change"
        root1 = case / "工作区1"
        root2 = case / "工作区2"
        root1.mkdir(parents=True)
        root2.mkdir(parents=True)
        repo_a, _ = self.clone_repo(case, root1, "repoA")
        repo_b, _ = self.clone_repo(case, root2, "repoB")
        snap = case / "snapshots.git"
        run(case, "init", "--bare", "-b", "main", snap.name)
        store_dir = case / "device-store"
        w, settings = self.make_window(root1, "workspace-change", store_dir=store_dir)
        self.save_device_settings(
            settings, remote=snap, device_name="本机电脑", store_dir=store_dir,
            expiry_seconds=3600, device_id="workspace0000001")
        w.open_device_status()
        self.wait_view(w)
        view = w.device_dialog.view
        initial_head = run(snap, "rev-parse", "main")
        (repo_a / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        orig_measure = ds.measure_repo
        orig_report = ds.report_snapshot
        gate = threading.Event()
        entered = threading.Event()
        guards = []
        reports = []
        orig_factory = view.provider_factory

        def capture_factory(guard=None):
            guards.append(guard)
            return orig_factory(guard=guard)

        view.provider_factory = capture_factory

        def slow_measure(path, key="", **kwargs):
            state = orig_measure(path, key, **kwargs)
            if Path(path).resolve() == repo_a.resolve() and not entered.is_set():
                entered.set()
                gate.wait(10)
            return state

        def track_report(*args, **kwargs):
            result = orig_report(*args, **kwargs)
            reports.append(result)
            return result

        ds.measure_repo = slow_measure
        ds.report_snapshot = track_report
        try:
            view.refresh_button.click()
            self.assertTrue(entered.wait(5))
            (repo_a / "dirty.txt").unlink()
            w.folder.setText(str(root2))
            self.gui.processEvents()
            self.assertFalse(guards[-1].is_current())
            gate.set()
            self.until(lambda: not view.has_pending_workers)
            self.assertEqual(reports, [])
            self.assertEqual(run(snap, "rev-parse", "main"), initial_head)
            other = self.read_snapshot_overview(
                case, root1, snap, remotes=[case / "repoA.git"])
            reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
            self.assertEqual(reported[0].status, ds.STATUS_SYNCED)

            w.rescan()
            self.wait_window(w)
            self.wait_view(w)
            row = self.view_row(view, repo_path=repo_b)
            self.assertEqual((row.source, row.status), (ds.SOURCE_LIVE, ds.STATUS_SYNCED))
            self.assertGreaterEqual(len(reports), 1)
            self.assertTrue(reports[-1].ok)
            other = self.read_snapshot_overview(
                case, root2, snap, remotes=[case / "repoB.git"],
                reader_id="readerdevice0002")
            reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
            self.assertEqual(len(reported), 1)
            self.assertEqual(reported[0].status, ds.STATUS_SYNCED)
        finally:
            gate.set()
            view.provider_factory = orig_factory
            ds.measure_repo = orig_measure
            ds.report_snapshot = orig_report

    def test_reopen_during_pending_close_keeps_window_open_and_starts_new_refresh(self):
        case, root, repos, snap, store_dir, w, settings = self.make_device_snapshot_case(
            "reopen-pending", ("repoA",), device_id="reopendevice0001")
        repo_a = repos["repoA"]
        w.open_device_status()
        self.wait_view(w)
        dlg = w.device_dialog
        view = dlg.view
        initial_head = run(snap, "rev-parse", "main")
        (repo_a / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        orig_measure = ds.measure_repo
        orig_report = ds.report_snapshot
        gate = threading.Event()
        entered = threading.Event()
        guards = []
        reports = []
        calls = {"measure": 0}
        lock = threading.Lock()
        orig_factory = view.provider_factory

        def capture_factory(guard=None):
            guards.append(guard)
            return orig_factory(guard=guard)

        view.provider_factory = capture_factory

        def slow_measure(path, key="", **kwargs):
            state = orig_measure(path, key, **kwargs)
            if Path(path).resolve() == repo_a.resolve():
                with lock:
                    calls["measure"] += 1
                    number = calls["measure"]
                if number == 1:
                    entered.set()
                    gate.wait(10)
            return state

        def track_report(*args, **kwargs):
            result = orig_report(*args, **kwargs)
            reports.append(result)
            return result

        ds.measure_repo = slow_measure
        ds.report_snapshot = track_report
        try:
            view.refresh_button.click()
            self.assertTrue(entered.wait(5))
            (repo_a / "dirty.txt").unlink()
            QTest.keyClick(dlg, Qt.Key_Escape)
            self.gui.processEvents()
            self.assertTrue(dlg.isVisible())
            self.assertTrue(dlg._close_pending)
            old_guard = guards[-1]
            w.close()
            self.gui.processEvents()
            self.assertTrue(w._close_after_device_refresh)
            self.assertTrue(w.isVisible())
            w.device_status_action.trigger()
            self.gui.processEvents()
            self.assertFalse(w._close_after_device_refresh)
            self.assertTrue(dlg.isVisible())
            self.assertFalse(dlg._close_pending)
            self.assertFalse(old_guard.is_current())
            self.assertNotEqual(guards[-1], old_guard)
            self.assertTrue(guards[-1].is_current())
            gate.set()
            self.wait_view(w)
            self.assertTrue(w.isVisible())
            self.assertTrue(dlg.isVisible())
            self.assertTrue(view.overview.enabled)
            row = self.view_row(view, repo_path=repo_a)
            self.assertEqual((row.source, row.status), (ds.SOURCE_LIVE, ds.STATUS_SYNCED))
            self.assertGreaterEqual(len(reports), 1)
            self.assertTrue(reports[-1].ok)
            other = self.read_snapshot_overview(
                case, root, snap, remotes=[case / "repoA.git"])
            reported = [r for r in other.rows if r.source == ds.SOURCE_REPORTED]
            self.assertEqual(reported[0].status, ds.STATUS_SYNCED)
            QTest.keyClick(dlg, Qt.Key_Escape)
            self.gui.processEvents()
            self.assertFalse(dlg.isVisible())
            w.close()
            self.gui.processEvents()
            self.assertFalse(w.isVisible())
        finally:
            gate.set()
            view.provider_factory = orig_factory
            ds.measure_repo = orig_measure
            ds.report_snapshot = orig_report


    def test_all_window_constructions_use_temp_plan_and_disabled_timer(self):
        import re
        source = Path(__file__).read_text(encoding="utf-8")
        calls = []
        for match in re.finditer(r"app\.Window\(", source):
            index = match.end()
            depth = 1
            while index < len(source) and depth:
                if source[index] == "(":
                    depth += 1
                elif source[index] == ")":
                    depth -= 1
                index += 1
            calls.append(source[match.start():index])
        self.assertGreaterEqual(len(calls), 8)
        for call in calls:
            self.assertIn("plan_path=", call)
            self.assertIn("scheduled_tick_ms=0", call)
            self.assertNotIn("~/.reporelay", call)


if __name__ == "__main__":
    unittest.main()
