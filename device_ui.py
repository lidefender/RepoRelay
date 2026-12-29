"""RepoRelay · 多设备同步状态总览界面（可独立集成到主窗口）。"""
from __future__ import annotations

import inspect
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

import device_status as ds
from device_status import DeviceOverview, DeviceSettings, DeviceSettingsError, redact

TABLE_HEADERS = ["仓库", "分支", "设备", "状态", "来源", "最后核验时间", "上报时间", "原因", "操作"]


def _plain(text, name="hint", *, wrap=True):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setObjectName(name)
    label.setWordWrap(wrap)
    return label


class RefreshGuard:
    """单次刷新代次的线程安全有效标记；新刷新、取消或关闭会使旧代失效。"""

    def __init__(self, token):
        self.token = token
        self._lock = threading.Lock()
        self._active = True

    def cancel(self):
        with self._lock:
            self._active = False

    def is_current(self):
        with self._lock:
            return self._active


class _OverviewWorker(QThread):
    loaded = Signal(int, object, object)

    def __init__(self, token, provider):
        super().__init__()
        self.token = token
        self.provider = provider

    def run(self):
        try:
            if callable(self.provider):
                result = self.provider()
            else:
                result = self.provider.load()
        except Exception as exc:  # provider 异常交给界面转中文提示
            self.loaded.emit(self.token, None, exc)
            return
        if not isinstance(result, DeviceOverview):
            self.loaded.emit(self.token, None, ValueError("数据源未返回 DeviceOverview"))
            return
        self.loaded.emit(self.token, result, None)


class DeviceStatusView(QWidget):
    """多设备同步状态总览面板：按仓库/分支/设备展示状态、来源、时间与原因。"""

    preview_requested = Signal(object, str)
    updated = Signal(object)
    workers_idle = Signal()

    CLOSE_WAIT_HINT = "后台刷新仍在进行，等待结束后自动关闭…"

    def __init__(self, parent=None, *, provider=None, provider_factory=None,
                 on_open_preview=None, auto_load=False):
        super().__init__(parent)
        self.provider = provider
        self.provider_factory = provider_factory
        self.on_open_preview = on_open_preview
        self.overview = None
        self._rows = []
        self._visible_rows = []
        self._token = 0
        self._pending_token = 0
        self._workers = set()
        self._guard = None
        self._closing = False
        self._close_pending = False
        self.last_error = ""
        self._build_ui()
        if auto_load:
            self.refresh()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(10)
        layout.addWidget(_plain("多设备同步状态总览", "title", wrap=False))
        layout.addWidget(_plain(
            "按仓库、分支与设备展示状态。本机行来自当前设备的远端实测；其他设备行来自其最后上报的设备快照，"
            "不是实时状态。离线、过期、授权失败、损坏或未核验的状态均显示为未知，不会显示为已同步。"))
        self.banner = _plain("尚未刷新：点击「刷新」读取设备与本机仓库状态")
        layout.addWidget(self.banner)

        filters = QHBoxLayout()
        filters.addWidget(_plain("设备", wrap=False))
        self.device_filter = QComboBox()
        self.device_filter.addItem("全部设备", "")
        self.device_filter.setMinimumWidth(140)
        filters.addWidget(self.device_filter)
        filters.addWidget(_plain("状态", wrap=False))
        self.status_filter = QComboBox()
        self.status_filter.addItem("全部状态", "any")
        self.status_filter.addItem("仅风险仓", "risk")
        for code in (ds.STATUS_CONFLICT, ds.STATUS_DIVERGED, ds.STATUS_DIRTY,
                     ds.STATUS_AHEAD, ds.STATUS_BEHIND, ds.STATUS_UNKNOWN, ds.STATUS_SYNCED):
            self.status_filter.addItem(ds.STATUS_LABELS[code], code)
        self.status_filter.addItem("已过期", "expired")
        self.status_filter.setMinimumWidth(130)
        filters.addWidget(self.status_filter)
        self.search = QLineEdit()
        self.search.setPlaceholderText("筛选仓库、分支、设备或中文原因")
        self.search.setClearButtonEnabled(True)
        filters.addWidget(self.search, 1)
        self.refresh_button = QPushButton("刷新")
        self.refresh_button.setToolTip("在后台重新测量本机仓库并读取设备快照；旧结果不会覆盖新结果")
        self.refresh_button.clicked.connect(self.refresh)
        filters.addWidget(self.refresh_button)
        layout.addLayout(filters)

        self.summary_label = _plain("尚未刷新")
        layout.addWidget(self.summary_label)

        self.table = QTableWidget(0, len(TABLE_HEADERS))
        self.table.setHorizontalHeaderLabels(TABLE_HEADERS)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(True)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        for col, width in ((0, 180), (1, 95), (2, 110), (3, 105), (4, 115),
                           (5, 145), (6, 145), (8, 110)):
            self.table.setColumnWidth(col, width)
        header.setSectionResizeMode(7, QHeaderView.Stretch)
        layout.addWidget(self.table, 1)

        self.device_filter.currentIndexChanged.connect(self._apply_filters)
        self.status_filter.currentIndexChanged.connect(self._apply_filters)
        self.search.textChanged.connect(self._apply_filters)
        self._render_rows([], "尚未刷新：点击「刷新」读取设备与本机仓库状态")

    @property
    def is_loading(self):
        return self._pending_token != 0

    @property
    def has_pending_workers(self):
        """仍有后台刷新线程尚未在界面线程完成收尾（含刚结束待处理的线程）。"""
        return bool(self._workers)

    def visible_rows(self):
        """当前筛选后可见的状态行列表。"""
        return list(self._visible_rows)

    def _cancel_guard(self):
        guard = self._guard
        self._guard = None
        if guard is not None:
            guard.cancel()

    def _create_provider(self, guard):
        factory = self.provider_factory
        try:
            signature = inspect.signature(factory)
        except (TypeError, ValueError):
            return factory()
        accepts_guard = False
        for parameter in signature.parameters.values():
            if parameter.kind == inspect.Parameter.VAR_KEYWORD:
                accepts_guard = True
                break
            if (parameter.name == "guard"
                    and parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                           inspect.Parameter.KEYWORD_ONLY)):
                accepts_guard = True
                break
        return factory(guard=guard) if accepts_guard else factory()

    def refresh(self):
        """后台刷新；返回本次刷新令牌（供测试/集成判断旧结果）。"""
        if self._closing:
            return 0
        self._token += 1
        token = self._token
        self._cancel_guard()
        if self.provider is None and self.provider_factory is None:
            self._pending_token = 0
            self.refresh_button.setText("刷新")
            self.last_error = "尚未配置设备状态数据源"
            self.banner.setText("尚未配置设备状态数据源，无法刷新")
            return 0
        guard = RefreshGuard(token)
        provider = self.provider
        if self.provider_factory is not None:
            try:
                provider = self._create_provider(guard)
            except Exception as exc:
                guard.cancel()
                self._pending_token = 0
                self.refresh_button.setText("刷新")
                self.last_error = redact(exc)
                self.banner.setText(f"刷新设备状态失败：{self.last_error}（保留上次结果）")
                self.summary_label.setText("刷新失败，未更新设备状态")
                return token
        if provider is None:
            guard.cancel()
            self._pending_token = 0
            self.refresh_button.setText("刷新")
            self.last_error = "尚未配置设备状态数据源"
            self.banner.setText("尚未配置设备状态数据源，无法刷新")
            return token
        self._guard = guard
        self._pending_token = token
        self.refresh_button.setText("刷新中…")
        worker = _OverviewWorker(token, provider)
        worker.loaded.connect(self._on_loaded)
        worker.finished.connect(self._on_worker_finished)
        self._workers.add(worker)
        worker.start()
        return token

    def cancel_refresh(self):
        """使在途刷新结果失效（不阻塞等待线程结束）。"""
        self._cancel_guard()
        self._token += 1
        self._pending_token = 0
        self.refresh_button.setText("刷新")

    def begin_close_wait(self):
        self._closing = True
        self.refresh_button.setEnabled(False)
        self.banner.setText(self.CLOSE_WAIT_HINT)

    def end_close_wait(self):
        was_closing = self._closing
        self._closing = False
        self.refresh_button.setEnabled(True)
        if was_closing:
            if self.overview is not None:
                self.banner.setText(self.overview.message)
            else:
                self.banner.setText("尚未刷新：点击「刷新」读取设备与本机仓库状态")

    def set_overview(self, overview):
        """直接从核心接口注入总览（不触网、不调用 provider）。"""
        self._cancel_guard()
        self._token += 1
        self._pending_token = 0
        self.refresh_button.setText("刷新")
        self._apply_overview(overview)

    def _on_worker_finished(self):
        worker = self.sender()
        if isinstance(worker, _OverviewWorker):
            self._worker_finished(worker)

    def _worker_finished(self, worker):
        self._workers.discard(worker)
        worker.deleteLater()
        if not self._workers:
            self.workers_idle.emit()
            if self._close_pending:
                self._close_pending = False
                self.end_close_wait()
                self.close()

    def _on_loaded(self, token, overview, error):
        if token != self._token:
            return
        self._pending_token = 0
        self.refresh_button.setText("刷新")
        if error is not None:
            self.last_error = redact(error)
            self.banner.setText(f"刷新设备状态失败：{self.last_error}（保留上次结果）")
            self.summary_label.setText("刷新失败，未更新设备状态")
            return
        self.last_error = ""
        self._apply_overview(overview)

    def _apply_overview(self, overview):
        self.overview = overview
        self._rows = list(overview.rows)
        self._rebuild_device_filter(overview)
        self.banner.setText(overview.message)
        self.summary_label.setText(
            f"共 {len(overview.rows)} 行 · 风险仓 {overview.risk_count} · "
            f"设备 {len(overview.devices)} · 状态：{overview.state_label} · "
            f"刷新时间 {ds.display_time(overview.generated_at)}")
        self._apply_filters()
        self.updated.emit(overview)

    def _rebuild_device_filter(self, overview):
        current = self.device_filter.currentData()
        options = []
        seen = set()
        for device in overview.devices:
            key = device.key
            if key and key not in seen:
                seen.add(key)
                options.append((device.device_name, key))
        for row in overview.rows:
            key = row.device_key
            if key and key not in seen:
                seen.add(key)
                options.append((row.device_name, key))
        self.device_filter.blockSignals(True)
        self.device_filter.clear()
        self.device_filter.addItem("全部设备", "")
        for text, key in options:
            self.device_filter.addItem(text, key)
        index = self.device_filter.findData(current) if current else 0
        self.device_filter.setCurrentIndex(index if index >= 0 else 0)
        self.device_filter.blockSignals(False)

    def _apply_filters(self):
        if self.overview is None:
            self._render_rows([], "尚未刷新：点击「刷新」读取设备与本机仓库状态")
            return
        device = self.device_filter.currentData() or ""
        status = self.status_filter.currentData() or "any"
        rows = ds.filter_rows(
            self._rows, risk_only=(status == "risk"), device=device,
            status=status if status not in ("any", "risk") else status,
            query=self.search.text())
        if not rows:
            if self.overview.rows:
                placeholder = "当前筛选条件下没有匹配的仓库状态"
            elif not self.overview.enabled:
                placeholder = "多设备同步状态交换未开启，暂无其他设备状态"
            else:
                placeholder = "当前没有可展示的设备仓库状态"
            self._render_rows([], placeholder)
        else:
            self._render_rows(rows, "")

    def _render_rows(self, rows, placeholder=""):
        self._visible_rows = list(rows)
        self.table.clearSpans()
        self.table.setRowCount(0)
        if not rows:
            self.table.setRowCount(1)
            item = QTableWidgetItem(placeholder or "暂无设备状态")
            item.setFlags(Qt.ItemIsEnabled)
            self.table.setItem(0, 0, item)
            self.table.setSpan(0, 0, 1, len(TABLE_HEADERS))
            return
        colors = {
            ds.STATUS_SYNCED: Qt.darkGreen,
            ds.STATUS_CONFLICT: Qt.darkRed,
            ds.STATUS_DIVERGED: Qt.darkRed,
            ds.STATUS_DIRTY: Qt.darkYellow,
            ds.STATUS_AHEAD: Qt.darkYellow,
            ds.STATUS_BEHIND: Qt.darkYellow,
            ds.STATUS_UNKNOWN: Qt.darkRed,
        }
        for row in rows:
            index = self.table.rowCount()
            self.table.insertRow(index)
            values = [
                row.repo_name,
                row.branch or "—",
                row.device_name,
                row.status_label,
                row.source_label,
                ds.display_time(row.last_verified),
                ds.display_time(row.reported_at) if row.reported_at else "—",
                row.reason,
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col == 0:
                    item.setData(Qt.UserRole, row)
                    if row.repo_path is not None:
                        item.setToolTip(str(row.repo_path))
                item.setToolTip(value)
                self.table.setItem(index, col, item)
            color = colors.get(row.status)
            if color is not None:
                self.table.item(index, 3).setForeground(color)
            self.table.item(index, 7).setToolTip(row.reason)
            self._install_action(index, row)

    def _install_action(self, index, row):
        if row.is_local and row.is_risk and row.repo_path is not None:
            path = Path(row.repo_path)
            if path.is_dir():
                button = QPushButton("进入预览")
                button.setObjectName("row_btn")
                button.setToolTip(
                    f"通过主窗口现有预览流程打开该仓库（建议模式：{row.suggested_mode}）")
                button.clicked.connect(lambda checked=False, r=row: self._trigger_preview(r))
                self.table.setCellWidget(index, 8, button)
                return
        if row.is_local:
            text = "仓库路径不可用" if row.is_risk else "无需操作"
        else:
            text = "仅本机可操作"
        item = QTableWidgetItem(text)
        item.setFlags(Qt.ItemIsEnabled)
        self.table.setItem(index, 8, item)

    def _trigger_preview(self, row):
        if not (row.is_local and row.is_risk and row.repo_path is not None):
            return
        path = Path(row.repo_path)
        if not path.is_dir():
            self.banner.setText("该仓库路径不可用，无法打开预览")
            return
        mode = row.suggested_mode
        self.preview_requested.emit(path, mode)
        if self.on_open_preview is not None:
            try:
                self.on_open_preview(path, mode)
            except Exception as exc:
                self.banner.setText(f"打开预览失败：{redact(exc)}")

    def hideEvent(self, event):
        self.cancel_refresh()
        super().hideEvent(event)

    def closeEvent(self, event):
        self.cancel_refresh()
        if self._workers:
            self._close_pending = True
            self.begin_close_wait()
            event.ignore()
            return
        self._close_pending = False
        self.end_close_wait()
        super().closeEvent(event)


class DeviceStatusDialog(QDialog):
    """非模态总览对话框：包装 DeviceStatusView，关闭时取消刷新并等待后台线程安全收尾。"""

    def __init__(self, parent=None, *, provider=None, provider_factory=None,
                 on_open_preview=None, on_open_settings=None, auto_load=True):
        super().__init__(parent)
        self.setWindowTitle("多设备状态总览")
        self.resize(1180, 720)
        self.setModal(False)
        self._close_pending = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.view = DeviceStatusView(
            self, provider=provider, provider_factory=provider_factory,
            on_open_preview=on_open_preview)
        self.view.workers_idle.connect(self._on_workers_idle)
        layout.addWidget(self.view, 1)
        bottom = QHBoxLayout()
        bottom.setContentsMargins(20, 0, 20, 14)
        if on_open_settings is not None:
            self.settings_button = QPushButton("多设备状态设置…")
            self.settings_button.clicked.connect(on_open_settings)
            bottom.addWidget(self.settings_button)
        bottom.addStretch()
        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.close)
        bottom.addWidget(self.close_button)
        layout.addLayout(bottom)
        if auto_load:
            self.view.refresh()

    def showEvent(self, event):
        self._close_pending = False
        self.view.end_close_wait()
        self.view.show()
        super().showEvent(event)

    def reopen(self):
        self._close_pending = False
        self.view.end_close_wait()
        self.show()
        self.raise_()
        self.activateWindow()
        self.view.show()
        self.view.refresh()

    def _on_workers_idle(self):
        if self._close_pending and not self.view.has_pending_workers:
            self._close_pending = False
            self.view.end_close_wait()
            self.close()

    def cancel_refresh(self, *, wait_close=False):
        """取消当前刷新 guard/结果；wait_close 时若仍有 worker 则进入延迟关闭。"""
        self.view.cancel_refresh()
        if wait_close and self.view.has_pending_workers:
            self._close_pending = True
            self.view.begin_close_wait()
            return False
        if not self.view.has_pending_workers:
            self._close_pending = False
            self.view.end_close_wait()
            return True
        return False

    def _prepare_close(self):
        return self.cancel_refresh(wait_close=True)

    def closeEvent(self, event):
        if not self._prepare_close():
            event.ignore()
            return
        super().closeEvent(event)

    def close(self):
        if not self._prepare_close():
            return False
        return super().close()

    def reject(self):
        if not self._prepare_close():
            return
        super().reject()

    def done(self, result):
        if not self._prepare_close():
            return
        super().done(result)

    def accept(self):
        if not self._prepare_close():
            return
        super().accept()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.reject()
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event):
        self.view.cancel_refresh()
        super().hideEvent(event)


class DeviceSettingsDialog(QDialog):
    """多设备快照设置：默认关闭；显式开启并填写独立私有远端后才允许读写快照。"""

    def __init__(self, settings, parent=None, *, accounts=None, credential_path=None):
        super().__init__(parent)
        self.qsettings = settings
        self.existing = DeviceSettings.load(settings)
        self.saved = None
        self.accounts = accounts
        if credential_path is not None:
            self.credential_path = Path(credential_path)
        elif accounts is not None:
            self.credential_path = ds.default_store_dir()
        else:
            self.credential_path = None
        self.credential_combo = None
        self.setWindowTitle("多设备状态设置")
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(10)
        layout.addWidget(_plain("多设备状态设置", "title", wrap=False))
        layout.addWidget(_plain(
            "默认关闭。开启后，RepoRelay 会把本机各仓库的最小状态（仅仓库键、分支、数量与时间，"
            "不含文件内容、文件路径、凭据或 token）上报到您指定的独立私有 Git 远端，并读取其他设备快照。"
            "未开启时不会访问快照网络，也不会创建快照远端或缓存。"))

        self.enabled_check = QCheckBox("开启多设备同步状态交换")
        self.enabled_check.setChecked(self.existing.enabled)
        layout.addWidget(self.enabled_check)

        self.remote_edit = QLineEdit(self.existing.remote)
        self.remote_edit.setPlaceholderText("独立私有 Git 远端，例如 git@github.com:you/reporelay-snapshots.git")
        layout.addWidget(_plain("快照远端（独立于业务代码仓库）", wrap=False))
        layout.addWidget(self.remote_edit)

        if accounts is not None:
            cred_row = QHBoxLayout()
            cred_row.addWidget(_plain("访问凭证", wrap=False))
            self.credential_combo = QComboBox()
            self.credential_combo.setMinimumWidth(220)
            cred_row.addWidget(self.credential_combo, 1)
            layout.addLayout(cred_row)
            self.remote_edit.textChanged.connect(self._refresh_credentials)
            self._refresh_credentials()

        row = QHBoxLayout()
        row.addWidget(_plain("分支", wrap=False))
        self.branch_edit = QLineEdit(self.existing.branch or "main")
        row.addWidget(self.branch_edit, 1)
        row.addWidget(_plain("目录", wrap=False))
        self.directory_edit = QLineEdit(self.existing.directory or "devices")
        row.addWidget(self.directory_edit, 1)
        layout.addLayout(row)

        row2 = QHBoxLayout()
        row2.addWidget(_plain("设备名", wrap=False))
        self.device_name_edit = QLineEdit(self.existing.device_name)
        self.device_name_edit.setPlaceholderText("如：办公室电脑（留空自动生成匿名名称）")
        row2.addWidget(self.device_name_edit, 1)
        row2.addWidget(_plain("过期阈值", wrap=False))
        self.expiry_spin = QSpinBox()
        self.expiry_spin.setRange(1, 720)
        self.expiry_spin.setSuffix(" 小时")
        self.expiry_spin.setValue(max(1, round(self.existing.expiry_seconds / 3600)))
        row2.addWidget(self.expiry_spin)
        layout.addLayout(row2)

        self.error_label = _plain("", wrap=True)
        layout.addWidget(self.error_label)

        buttons = QHBoxLayout()
        buttons.addStretch()
        self.cancel_button = QPushButton("取消")
        self.cancel_button.setDefault(True)
        self.cancel_button.clicked.connect(self.reject)
        self.save_button = QPushButton("保存设置")
        self.save_button.setObjectName("primary")
        self.save_button.clicked.connect(self._save)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.save_button)
        layout.addLayout(buttons)
        if self.existing.last_error:
            self.error_label.setText(self.existing.last_error)

    def _refresh_credentials(self, *_args):
        if self.credential_combo is None or self.accounts is None:
            return
        remote = self.remote_edit.text().strip()
        options = self.accounts.options(str(self.credential_path), remote)
        desired = self.accounts.selected(str(self.credential_path), remote)
        self.credential_combo.blockSignals(True)
        self.credential_combo.clear()
        for text, data in options:
            self.credential_combo.addItem(text, data)
        index = self.credential_combo.findData(desired if desired is not None else "")
        self.credential_combo.setCurrentIndex(index if index >= 0 else 0)
        self.credential_combo.blockSignals(False)

    def _save(self):
        candidate = DeviceSettings(
            enabled=self.enabled_check.isChecked(),
            remote=self.remote_edit.text().strip(),
            branch=self.branch_edit.text().strip() or "main",
            directory=self.directory_edit.text().strip() or "devices",
            device_id=self.existing.device_id,
            device_name=self.device_name_edit.text().strip(),
            expiry_seconds=self.expiry_spin.value() * 3600,
            extra=self.existing.extra,
        )
        try:
            if candidate.enabled:
                candidate = candidate.ensure_device()
            else:
                candidate = candidate.normalized(require_enabled=False)
        except DeviceSettingsError as exc:
            self.error_label.setText(str(exc))
            return
        try:
            candidate.save(self.qsettings)
        except Exception as exc:
            self.error_label.setText(f"保存设备状态设置失败：{redact(exc)}")
            return
        if (self.accounts is not None and self.credential_combo is not None
                and candidate.remote):
            try:
                self.accounts.bind(str(self.credential_path), candidate.remote,
                                   self.credential_combo.currentData() or "")
            except Exception as exc:
                self.error_label.setText(f"保存访问凭证绑定失败：{redact(exc)}")
                return
        self.saved = candidate
        self.accept()
