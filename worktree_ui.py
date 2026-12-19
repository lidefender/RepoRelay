"""RepoRelay · 过期工作树扫描与清理对话框。"""
import os
import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QMenu, QMessageBox, QPushButton, QSpinBox, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout,
)

import worktrees
from relay import Stop, linked, open_in_file_manager


def _plain(text, obj="hint"):
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.PlainText)
    lbl.setObjectName(obj)
    lbl.setWordWrap(True)
    return lbl


def _fm_label():
    if os.name == "nt":
        return "在资源管理器中显示"
    if sys.platform == "darwin":
        return "在 Finder 中显示"
    return "在文件管理器中打开"


class WorktreeCleanDialog(QDialog):
    def __init__(self, parent, worker_cls, repo_paths, *, auto_scan=True):
        super().__init__(parent)
        self.worker_cls = worker_cls
        self.repo_paths = list(repo_paths)
        self.entries: list[worktrees.WorktreeEntry] = []
        self.worker = None
        self.changed = False
        self.setWindowTitle("清理过期工作树")
        self.resize(980, 620)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(10)
        layout.addWidget(_plain("清理过期工作树", "title"))
        layout.addWidget(_plain(
            "扫描当前工作区各独立仓库的关联工作树（linked worktrees），默认自动勾选「超过指定天数无操作且工作区干净」"
            "或「目录已失效」的记录。不删除主仓库、不删除分支或提交历史；含未提交/未跟踪改动或已锁定的工作树不会自动勾选。"
        ))

        top = QHBoxLayout()
        top.addWidget(_plain("空闲超过："))
        self._days_spin = QSpinBox()
        self._days_spin.setRange(1, 365)
        self._days_spin.setValue(worktrees.DEFAULT_IDLE_DAYS)
        self._days_spin.setSuffix(" 天")
        top.addWidget(self._days_spin)
        self._rescan_btn = QPushButton("重新扫描")
        self._select_safe_btn = QPushButton("全选安全项")
        self._clear_btn = QPushButton("清空")
        self._summary_lbl = _plain("准备扫描…")
        top.addWidget(self._summary_lbl, 1)
        top.addWidget(self._rescan_btn)
        top.addWidget(self._select_safe_btn)
        top.addWidget(self._clear_btn)
        layout.addLayout(top)

        self._table = QTableWidget(0, 6)
        self._table.setHorizontalHeaderLabels(["所属仓库", "工作树路径", "分支 / HEAD", "最后操作时间", "空闲天数", "状态"])
        self._table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._table.setAlternatingRowColors(True)
        self._table.verticalHeader().hide()
        self._table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self._table.setColumnWidth(0, 150)
        self._table.setColumnWidth(1, 250)
        self._table.setColumnWidth(2, 130)
        self._table.setColumnWidth(3, 135)
        self._table.setColumnWidth(4, 75)
        self._table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self._table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._table.customContextMenuRequested.connect(self._show_context_menu)
        layout.addWidget(self._table, 3)

        self._log = QTextEdit()
        self._log.setReadOnly(True)
        self._log.setPlaceholderText("扫描与清理记录会显示在这里。")
        layout.addWidget(self._log, 1)

        bottom = QHBoxLayout()
        bottom.addStretch()
        self._close_btn = QPushButton("关闭")
        self._clean_btn = QPushButton("清理勾选工作树")
        self._clean_btn.setObjectName("primary")
        self._clean_btn.setEnabled(False)
        bottom.addWidget(self._close_btn)
        bottom.addWidget(self._clean_btn)
        layout.addLayout(bottom)

        self._days_spin.valueChanged.connect(self._apply_auto_checks)
        self._rescan_btn.clicked.connect(self.start_scan)
        self._select_safe_btn.clicked.connect(self._apply_auto_checks)
        self._clear_btn.clicked.connect(self._clear_checks)
        self._table.itemChanged.connect(lambda _item: self._update_count())
        self._clean_btn.clicked.connect(self._clean_selected)
        self._close_btn.clicked.connect(self.reject)

        if auto_scan:
            self.start_scan()

    def _set_busy(self, busy):
        for w in (
            self._days_spin, self._rescan_btn, self._select_safe_btn,
            self._clear_btn, self._table, self._close_btn,
        ):
            w.setEnabled(not busy)
        self._clean_btn.setEnabled((not busy) and bool(self.selected_entries()))

    def _append(self, text):
        self._log.append(text)

    def _start(self, fn, on_done):
        if self.worker is not None:
            return
        self._set_busy(True)
        holder = []

        def run_task(_emit):
            holder.append(fn())

        worker = self.worker_cls(run_task)
        self.worker = worker

        def finished():
            err = worker.error
            self.worker = None
            worker.deleteLater()
            self._set_busy(False)
            if err is not None:
                self._append(f"操作失败 · {err}")
                QMessageBox.warning(self, "清理过期工作树", str(err))
                return
            on_done(holder[0])

        worker.finished.connect(finished)
        worker.start()

    def start_scan(self):
        self._summary_lbl.setText("正在扫描关联工作树…")
        repos = list(self.repo_paths)

        def done(outcome):
            entries, errors = outcome
            self.entries = entries
            self._populate_table()
            for err in errors:
                self._append(err)
            auto_n = sum(1 for e in entries if worktrees.is_auto_selected(e, self._days_spin.value()))
            self._append(f"扫描完成 · 发现 {len(entries)} 个关联工作树 · 自动勾选 {auto_n} 个")

        self._start(lambda: worktrees.scan_worktrees(repos), done)

    def _populate_table(self):
        days = self._days_spin.value()
        self._table.blockSignals(True)
        try:
            self._table.setRowCount(len(self.entries))
            for row, entry in enumerate(self.entries):
                branch_text = f"{entry.branch} ({entry.head[:7]})" if entry.head else entry.branch
                days_text = "—" if entry.idle_days is None else f"{entry.idle_days:.1f}"
                if entry.is_missing:
                    days_text = "失效"
                values = [
                    entry.repo_path.name,
                    str(entry.wt_path),
                    branch_text,
                    worktrees.format_timestamp(entry.last_activity_ts),
                    days_text,
                    entry.status_label,
                ]
                for col, text in enumerate(values):
                    item = QTableWidgetItem(text)
                    item.setToolTip(text)
                    if col == 0:
                        if entry.locked or entry.error:
                            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                        else:
                            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                            checked = worktrees.is_auto_selected(entry, days)
                            item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
                    else:
                        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if col == 5:
                        if entry.dirty_count > 0 or entry.error:
                            item.setForeground(Qt.darkRed)
                        elif entry.locked:
                            item.setForeground(Qt.darkGray)
                        elif worktrees.is_auto_selected(entry, days):
                            item.setForeground(Qt.darkGreen)
                    self._table.setItem(row, col, item)
        finally:
            self._table.blockSignals(False)
        self._update_count()

    def _apply_auto_checks(self):
        days = self._days_spin.value()
        self._table.blockSignals(True)
        try:
            for row, entry in enumerate(self.entries):
                item = self._table.item(row, 0)
                if item and (item.flags() & Qt.ItemIsUserCheckable):
                    checked = worktrees.is_auto_selected(entry, days)
                    item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
                cell = self._table.item(row, 5)
                if cell:
                    if entry.dirty_count > 0 or entry.error:
                        cell.setForeground(Qt.darkRed)
                    elif entry.locked:
                        cell.setForeground(Qt.darkGray)
                    elif worktrees.is_auto_selected(entry, days):
                        cell.setForeground(Qt.darkGreen)
                    else:
                        cell.setForeground(Qt.black)
        finally:
            self._table.blockSignals(False)
        self._update_count()

    def _clear_checks(self):
        self._table.blockSignals(True)
        try:
            for row in range(len(self.entries)):
                item = self._table.item(row, 0)
                if item and (item.flags() & Qt.ItemIsUserCheckable):
                    item.setCheckState(Qt.Unchecked)
        finally:
            self._table.blockSignals(False)
        self._update_count()

    def selected_entries(self) -> list[worktrees.WorktreeEntry]:
        chosen = []
        for row, entry in enumerate(self.entries):
            item = self._table.item(row, 0)
            if item and (item.flags() & Qt.ItemIsUserCheckable) and item.checkState() == Qt.Checked:
                chosen.append(entry)
        return chosen

    def _update_count(self):
        total = len(self.entries)
        picked = len(self.selected_entries())
        self._summary_lbl.setText(f"共 {total} 个关联工作树 · 已勾选 {picked} 个")
        self._clean_btn.setEnabled(picked > 0 and self.worker is None)
        self._clean_btn.setText(f"清理勾选工作树 ({picked})" if picked else "清理勾选工作树")

    def _show_context_menu(self, pos):
        row = self._table.indexAt(pos).row()
        if row < 0 or row >= len(self.entries):
            return
        entry = self.entries[row]
        menu = QMenu(self._table)
        can_open = entry.wt_path.is_dir() and not linked(entry.wt_path)
        fm_action = menu.addAction(_fm_label(), lambda: self._open_fm(entry.wt_path))
        fm_action.setEnabled(can_open)
        menu.addAction("复制路径", lambda: self._copy_path(entry.wt_path))
        menu.exec(self._table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def _open_fm(self, path):
        try:
            open_in_file_manager(path)
        except Stop as exc:
            QMessageBox.warning(self, "清理过期工作树", str(exc))

    def _copy_path(self, path):
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(str(path))
        self._append(f"已复制路径 · {path}")

    def _clean_selected(self):
        chosen = self.selected_entries()
        if not chosen:
            return
        dirty_entries = [e for e in chosen if e.dirty_count > 0 and not e.is_missing]
        force_set: set[str] = set()

        ans = QMessageBox.question(
            self,
            "确认清理工作树",
            f"确定清理已勾选的 {len(chosen)} 个关联工作树吗？\n\n"
            "仅移除工作树目录或失效元数据，不删除主仓库、分支或提交历史。",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if ans != QMessageBox.Yes:
            return

        if dirty_entries:
            preview = "\n".join(f"- {e.wt_path}（{e.dirty_count} 项未提交/未跟踪改动）" for e in dirty_entries)
            ans2 = QMessageBox.warning(
                self,
                "警告：包含未提交改动的工作树",
                f"以下 {len(dirty_entries)} 个工作树存在未提交或未跟踪文件，强制清理将丢失这些未提交内容：\n\n"
                f"{preview}\n\n确定强制清理这些工作树吗？（其余干净条目仍按非强制模式校验）",
                QMessageBox.Yes | QMessageBox.Cancel,
                QMessageBox.Cancel,
            )
            if ans2 != QMessageBox.Yes:
                return
            # 仅对明确二次确认过的脏条目传 force_dirty=True
            force_set = {str(e.wt_path) for e in dirty_entries}

        def do_clean():
            ok_list, fail_list = [], []
            for entry in chosen:
                try:
                    msg = worktrees.remove_worktree(entry, force_dirty=(str(entry.wt_path) in force_set))
                    ok_list.append(msg)
                except (Stop, OSError) as exc:
                    fail_list.append(f"【{entry.wt_path.name}】{exc}")
            return ok_list, fail_list

        def done(outcome):
            ok_list, fail_list = outcome
            if ok_list:
                self.changed = True
            for msg in ok_list:
                self._append(msg)
            for msg in fail_list:
                self._append(f"未清理 · {msg}")
            self._append(f"清理结束 · 成功 {len(ok_list)} 个 · 未清理 {len(fail_list)} 个")
            self.start_scan()

        self._start(do_clean, done)

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            QMessageBox.warning(self, "清理过期工作树", "任务仍在执行，请等待结束后关闭")
            return
        event.accept()

    def reject(self):
        if self.worker is not None:
            QMessageBox.warning(self, "清理过期工作树", "任务仍在执行，请等待结束后关闭")
            return
        super().reject()
