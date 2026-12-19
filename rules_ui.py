"""RepoRelay 规则同步界面：来源示例、分段差异预览与执行汇总对话框。"""
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QMessageBox, QPushButton, QSplitter, QTabWidget, QTableWidget,
    QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

import rules

FILE_STATUS_LABELS = {
    "create": "新建",
    "onboard": "草稿接入",
    "update": "更新",
    "unchanged": "无需变更",
    "blocked": "暂停",
    "skipped": "跳过",
}

RESULT_STATUS_LABELS = {
    "written": "已写入",
    "unchanged": "无需变更",
    "skipped": "已跳过",
    "failed": "失败",
}


def _mono_edit(text="", *, readonly=True):
    edit = QTextEdit()
    edit.setReadOnly(readonly)
    edit.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
    edit.setPlainText(text)
    return edit


def _plain_label(text, obj_name="hint"):
    lbl = QLabel(text)
    lbl.setTextFormat(Qt.PlainText)
    lbl.setObjectName(obj_name)
    lbl.setWordWrap(True)
    return lbl


def show_source_error(parent, message):
    dlg = QDialog(parent)
    dlg.setWindowTitle("主规则文件未就绪")
    dlg.resize(720, 520)
    layout = QVBoxLayout(dlg)
    layout.setContentsMargins(22, 20, 22, 20)
    layout.setSpacing(12)
    layout.addWidget(_plain_label("无法预览规则同步", "title"))
    layout.addWidget(_plain_label(
        f"{message}\n\n请先由 AI 完成首次语义整理并经人工确认，将工作区根目录 CLAUDE.md "
        "调整为以下三段式格式后重试（主规则未确认前不会向子仓下发）："
    ))
    layout.addWidget(_mono_edit(rules.EXAMPLE_TEMPLATE), 1)
    row = QHBoxLayout()
    row.addStretch()
    ok = QPushButton("知道了")
    ok.setObjectName("primary")
    ok.clicked.connect(dlg.accept)
    row.addWidget(ok)
    layout.addLayout(row)
    dlg.exec()
    dlg.deleteLater()


def _format_repo_diff(rp: rules.RepoPlan) -> str:
    if not rp.files:
        return f"【{rp.rel_name}】{rp.status}\n原因：{rp.reason}"
    chunks = [f"【{rp.rel_name}】状态：{rp.kind_label}" + (f" · {rp.reason}" if rp.reason else "")]
    for fp in rp.files:
        label = FILE_STATUS_LABELS.get(fp.status, fp.status)
        chunks.append(f"\n── {fp.name} [{label}] · {fp.reason}")
        if fp.project_preview:
            preview_lines = fp.project_preview.splitlines()[:8]
            extra = " …" if len(fp.project_preview.splitlines()) > 8 else ""
            chunks.append("  保留项目专有段：" + " / ".join(preview_lines) + extra)
        if fp.diff:
            chunks.append(fp.diff.rstrip("\n"))
    return "\n".join(chunks)


def preview_dialog(parent, plan: rules.RulePlan):
    dlg = QDialog(parent)
    mode_text = "首次接入" if plan.mode == "onboard" else "日常更新"
    dlg.setWindowTitle(f"同步规则预览 · {mode_text}")
    dlg.resize(980, 680)
    layout = QVBoxLayout(dlg)
    layout.setContentsMargins(22, 20, 22, 20)
    layout.setSpacing(10)
    layout.addWidget(_plain_label(f"同步规则预览 · {mode_text}", "title"))

    top_row = QHBoxLayout()
    top_row.addWidget(_plain_label(f"来源：{plan.source.path}"), 1)
    top_row.addWidget(_plain_label("模式："))
    mode_box = QComboBox()
    mode_box.addItem("日常更新（需已有校验值）", "daily")
    mode_box.addItem("首次接入（允许无校验三段式草稿）", "onboard")
    mode_box.setCurrentIndex(1 if plan.mode == "onboard" else 0)
    top_row.addWidget(mode_box)
    switch_btn = QPushButton("按所选模式重新预览")
    top_row.addWidget(switch_btn)
    edit_src_btn = QPushButton("编辑主规则…")
    edit_src_btn.setToolTip("打开规则编辑与预览窗口修改根目录 CLAUDE.md，完成后返回重新预览")
    top_row.addWidget(edit_src_btn)
    layout.addLayout(top_row)

    ready_n = sum(1 for rp in plan.repos if rp.actionable)
    unchanged_n = sum(1 for rp in plan.repos if rp.status == "unchanged")
    blocked_n = sum(1 for rp in plan.repos if rp.status == "blocked")
    excluded_n = sum(1 for rp in plan.repos if rp.status == "excluded")
    layout.addWidget(_plain_label(
        f"仅更新选中子仓库根目录的 CLAUDE.md 与 AGENTS.md，不改 Git 索引、不提交、不推送。"
        f"  可写入 {ready_n} · 无需变更 {unchanged_n} · 暂停 {blocked_n} · 已排除 {excluded_n}"
    ))

    splitter = QSplitter(Qt.Vertical)
    table = QTableWidget(len(plan.repos), 5)
    table.setHorizontalHeaderLabels(["子仓库", "类型", "CLAUDE.md", "AGENTS.md", "说明"])
    table.setEditTriggers(QAbstractItemView.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectRows)
    table.setSelectionMode(QAbstractItemView.SingleSelection)
    table.setAlternatingRowColors(True)
    table.verticalHeader().hide()
    table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Interactive)
    table.setColumnWidth(0, 200)
    table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Interactive)
    table.setColumnWidth(1, 130)
    table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Interactive)
    table.setColumnWidth(2, 95)
    table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Interactive)
    table.setColumnWidth(3, 95)
    table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Stretch)

    diff_view = _mono_edit("选择上方仓库查看分段差异。")
    splitter.addWidget(table)
    splitter.addWidget(diff_view)
    splitter.setStretchFactor(0, 2)
    splitter.setStretchFactor(1, 3)
    layout.addWidget(splitter, 1)

    for row, rp in enumerate(plan.repos):
        by_name = {f.name: f for f in rp.files}
        c_label = FILE_STATUS_LABELS.get(by_name["CLAUDE.md"].status, "—") if "CLAUDE.md" in by_name else "—"
        a_label = FILE_STATUS_LABELS.get(by_name["AGENTS.md"].status, "—") if "AGENTS.md" in by_name else "—"
        note = rp.reason or (" · ".join(
            f"{f.name}: {f.reason}" for f in rp.files if f.actionable
        ))
        values = [rp.rel_name, rp.kind_label, c_label, a_label, note]
        for col, text in enumerate(values):
            item = QTableWidgetItem(text)
            item.setToolTip(text)
            if col == 0:
                if rp.actionable:
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                    item.setCheckState(Qt.Checked)
                else:
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            else:
                item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            if rp.status == "blocked":
                item.setForeground(Qt.darkRed)
            elif rp.actionable:
                item.setForeground(Qt.darkGreen if col == 1 else Qt.black)
            table.setItem(row, col, item)

    btn_row = QHBoxLayout()
    btn_row.addStretch()
    cancel = QPushButton("取消")
    cancel.setDefault(True)
    cancel.clicked.connect(dlg.reject)
    confirm_btn = QPushButton("确认同步规则")
    confirm_btn.setObjectName("primary")
    btn_row.addWidget(cancel)
    btn_row.addWidget(confirm_btn)
    layout.addLayout(btn_row)

    outcome = {"result": None}

    def selected_paths():
        return [
            plan.repos[r].repo_path
            for r in range(len(plan.repos))
            if plan.repos[r].actionable and table.item(r, 0).checkState() == Qt.Checked
        ]

    def update_confirm():
        chosen = selected_paths()
        confirm_btn.setEnabled(bool(chosen))
        confirm_btn.setText(f"确认同步规则 ({len(chosen)})" if chosen else "确认同步规则")

    def on_select():
        items = table.selectedItems()
        if not items:
            return
        row = items[0].row()
        diff_view.setPlainText(_format_repo_diff(plan.repos[row]))

    def on_switch():
        outcome["result"] = ("switch_mode", mode_box.currentData())
        dlg.accept()

    def on_edit_source():
        outcome["result"] = ("edit_source", mode_box.currentData())
        dlg.accept()

    def on_confirm():
        outcome["result"] = ("confirm", selected_paths())
        dlg.accept()

    table.itemChanged.connect(lambda _item: update_confirm())
    table.itemSelectionChanged.connect(on_select)
    switch_btn.clicked.connect(on_switch)
    edit_src_btn.clicked.connect(on_edit_source)
    confirm_btn.clicked.connect(on_confirm)
    update_confirm()
    if plan.repos:
        table.selectRow(0)
        on_select()

    # 让测试和辅助代码可直接访问对话框内控件
    dlg._table = table
    dlg._diff_view = diff_view
    dlg._mode_box = mode_box
    dlg._switch_btn = switch_btn
    dlg._edit_src_btn = edit_src_btn
    dlg._confirm_btn = confirm_btn

    dlg.exec()
    dlg.deleteLater()
    return outcome["result"]


def result_dialog(parent, report: rules.RuleReport) -> bool:
    dlg = QDialog(parent)
    dlg.setWindowTitle("规则同步结果")
    dlg.resize(760, 480)
    layout = QVBoxLayout(dlg)
    layout.setContentsMargins(22, 20, 22, 20)
    layout.setSpacing(12)

    written = report.count("written")
    unchanged = report.count("unchanged")
    skipped = report.count("skipped")
    failed = report.count("failed")

    heading = "规则同步已中止" if report.aborted else "规则同步完成"
    layout.addWidget(_plain_label(heading, "title"))
    summary = f"已写入 {written} · 无需变更 {unchanged} · 已跳过 {skipped} · 失败 {failed}"
    if report.aborted:
        summary = f"{report.abort_reason}\n{summary}"
    layout.addWidget(_plain_label(summary))

    lines = []
    for item in report.results:
        label = RESULT_STATUS_LABELS.get(item.status, item.status)
        lines.append(f"【{item.rel_name}】{item.file_name} · {label} · {item.detail}")
    if not lines and not report.aborted:
        lines.append("没有需要写入的规则文件。")
    layout.addWidget(_mono_edit("\n".join(lines)), 1)

    repreview = {"yes": False}
    row = QHBoxLayout()
    row.addStretch()
    again = QPushButton("重新预览")
    close = QPushButton("关闭")
    close.setObjectName("primary")
    again.clicked.connect(lambda: (repreview.__setitem__("yes", True), dlg.accept()))
    close.clicked.connect(dlg.accept)
    row.addWidget(again)
    row.addWidget(close)
    layout.addLayout(row)

    dlg.exec()
    dlg.deleteLater()
    return repreview["yes"]


class RuleEditorDialog(QDialog):
    """三段式规则编辑与实时差异预览对话框。"""

    def __init__(self, parent, root, target_repos, *, initial_target=None):
        super().__init__(parent)
        self.root = root
        self.setWindowTitle("编辑规则与实时预览")
        self.resize(1020, 740)
        self.entry = None
        self.template_active = False
        self.dirty = False
        self.valid = False
        self.saved_any = False
        self._loading = False
        self._action = "closed"
        self._current_index = 0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 20)
        layout.setSpacing(10)
        layout.addWidget(_plain_label("编辑规则与实时预览", "title"))

        top = QHBoxLayout()
        top.addWidget(_plain_label("编辑对象："))
        self._target_box = QComboBox()
        self._target_box.addItem(f"主规则 · {rules.SOURCE_NAME}", (root, rules.SOURCE_NAME, True))
        for repo_path in sorted(target_repos, key=lambda p: p.relative_to(root).as_posix().casefold()):
            rel = repo_path.relative_to(root).as_posix()
            for fname in rules.TARGET_NAMES:
                self._target_box.addItem(f"{rel} · {fname}", (repo_path, fname, False))
        top.addWidget(self._target_box, 1)
        self._template_btn = QPushButton("使用示例模板创建")
        self._template_btn.hide()
        top.addWidget(self._template_btn)
        self._reload_btn = QPushButton("重新载入")
        top.addWidget(self._reload_btn)
        layout.addLayout(top)

        self._banner = _plain_label("")
        layout.addWidget(self._banner)

        splitter = QSplitter(Qt.Vertical)
        self._tabs = QTabWidget()
        self._editors = {}
        for sec_name in rules.SECTIONS:
            edit = _mono_edit("", readonly=True)
            edit.textChanged.connect(self._on_text_changed)
            self._editors[sec_name] = edit
            self._tabs.addTab(edit, f"{rules.SECTION_LABELS[sec_name]} ({sec_name})")
        splitter.addWidget(self._tabs)

        preview_widget = QWidget()
        preview_wrap = QVBoxLayout(preview_widget)
        preview_wrap.setContentsMargins(0, 4, 0, 0)
        preview_wrap.setSpacing(6)
        self._status_label = _plain_label("")
        self._diff_view = _mono_edit("", readonly=True)
        preview_wrap.addWidget(self._status_label)
        preview_wrap.addWidget(self._diff_view, 1)
        splitter.addWidget(preview_widget)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        layout.addWidget(splitter, 1)

        btn_row = QHBoxLayout()
        self._revert_btn = QPushButton("还原")
        self._save_btn = QPushButton("保存")
        self._save_sync_btn = QPushButton("保存并预览同步")
        self._save_sync_btn.setObjectName("primary")
        self._close_btn = QPushButton("关闭")
        btn_row.addWidget(self._revert_btn)
        btn_row.addStretch()
        btn_row.addWidget(self._close_btn)
        btn_row.addWidget(self._save_btn)
        btn_row.addWidget(self._save_sync_btn)
        layout.addLayout(btn_row)

        self._target_box.currentIndexChanged.connect(self._on_target_changed)
        self._template_btn.clicked.connect(self._activate_template)
        self._reload_btn.clicked.connect(self._reload_current)
        self._revert_btn.clicked.connect(self._revert)
        self._save_btn.clicked.connect(self._save_only)
        self._save_sync_btn.clicked.connect(self._save_and_sync)
        self._close_btn.clicked.connect(self.reject)

        if initial_target is not None:
            idx = self._target_box.findData(initial_target)
            if idx >= 0:
                self._target_box.blockSignals(True)
                self._target_box.setCurrentIndex(idx)
                self._target_box.blockSignals(False)
                self._current_index = idx
        self._load_index(self._current_index)

    def _confirm_discard(self, prompt="有未保存的规则改动，确定放弃当前修改吗？"):
        if not self.dirty:
            return True
        ans = QMessageBox.question(
            self, "未保存的改动", prompt,
            QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        return ans == QMessageBox.Discard

    def _current_sections(self):
        return {name: self._editors[name].toPlainText() for name in rules.SECTIONS}

    def _load_index(self, idx):
        repo_path, fname, is_source = self._target_box.itemData(idx)
        label = self._target_box.itemText(idx)
        entry = rules.load_editable_doc(self.root, repo_path, fname, is_source=is_source, label=label)
        self.entry = entry
        self.template_active = False
        self._loading = True
        try:
            for name in rules.SECTIONS:
                edit = self._editors[name]
                edit.setPlainText(entry.sections_lf.get(name, ""))
                edit.setReadOnly(not (entry.editable and name in entry.editable_sections))
        finally:
            self._loading = False

        self._template_btn.setVisible(entry.can_create_template)
        if entry.editable:
            if entry.is_source:
                self._banner.setStyleSheet("")
                self._banner.setText(
                    f"路径：{entry.path} · 可编辑全部三段；保存时仅修改变动段，保留原有 BOM、换行与权限。"
                )
            else:
                self._banner.setStyleSheet("")
                self._banner.setText(
                    f"路径：{entry.path} · 子仓库仅允许编辑「项目专有规则 (PROJECT)」段，"
                    "共享段只读（请在主规则 CLAUDE.md 统一维护）。"
                )
                self._tabs.setCurrentIndex(2)
        else:
            self._banner.setStyleSheet("color:#8b1a1a;")
            self._banner.setText(f"只读 · {entry.path} · {entry.reason}")
        self._refresh_preview()

    def _activate_template(self):
        if not self.entry or not self.entry.can_create_template:
            return
        self.template_active = True
        self._template_btn.hide()
        for name in rules.SECTIONS:
            self._editors[name].setReadOnly(False)
        self._banner.setStyleSheet("")
        self._banner.setText(
            f"新建模板草稿 · {self.entry.path}（点击「保存」或「保存并预览同步」后写入磁盘）"
        )
        self._refresh_preview()

    def _on_target_changed(self, new_idx):
        if new_idx == self._current_index:
            return
        if not self._confirm_discard("有未保存的规则改动，确定放弃并切换文件吗？"):
            self._target_box.blockSignals(True)
            self._target_box.setCurrentIndex(self._current_index)
            self._target_box.blockSignals(False)
            return
        self._current_index = new_idx
        self._load_index(new_idx)

    def _reload_current(self):
        if not self._confirm_discard("有未保存的规则改动，确定放弃并重新载入磁盘内容吗？"):
            return
        self._load_index(self._current_index)

    def _revert(self):
        if not self.entry:
            return
        self._loading = True
        try:
            for name in rules.SECTIONS:
                self._editors[name].setPlainText(self.entry.sections_lf.get(name, ""))
        finally:
            self._loading = False
        self._refresh_preview()

    def _on_text_changed(self):
        if not self._loading:
            self._refresh_preview()

    def _refresh_preview(self):
        entry = self.entry
        if entry is None:
            return
        can_edit = entry.editable or self.template_active
        if not can_edit:
            self.dirty = False
            self.valid = False
            self._status_label.setStyleSheet("color:#8b1a1a;")
            self._status_label.setText(f"只读状态 · {entry.reason}")
            self._diff_view.setPlainText("当前文件不可编辑。")
            self._revert_btn.setEnabled(False)
            self._save_btn.setEnabled(False)
            self._save_sync_btn.setEnabled(False)
            return

        sections = self._current_sections()
        if self.template_active:
            self.dirty = True
        else:
            self.dirty = any(
                rules.normalize_lf(sections[name]) != entry.sections_lf.get(name, "")
                for name in entry.editable_sections
            )

        try:
            after_raw, diff_text = rules.build_edited_bytes(entry, sections)
            parsed = rules.parse_document(after_raw, is_source=entry.is_source)
        except (rules.RuleError, ValueError) as exc:
            self.valid = False
            self._status_label.setStyleSheet("color:#8b1a1a;")
            self._status_label.setText(f"实时校验未通过 · {exc}")
            self._diff_view.setPlainText("")
            self._revert_btn.setEnabled(self.dirty)
            self._save_btn.setEnabled(False)
            self._save_sync_btn.setEnabled(False)
            return

        self.valid = True
        c_sec = parsed.sections["COMMON"]
        d_sec = parsed.sections["DEVELOPMENT"]
        c_bytes = len(rules.normalize_lf(c_sec.body).encode("utf-8"))
        d_bytes = len(rules.normalize_lf(d_sec.body).encode("utf-8"))
        state_note = "有未保存改动" if self.dirty else "与磁盘一致"
        self._status_label.setStyleSheet("color:#145a32;" if self.dirty else "")
        self._status_label.setText(
            f"实时校验：通过（{state_note}） · "
            f"COMMON {c_bytes} B ({c_sec.normalized_hash[:12]}) · "
            f"DEVELOPMENT {d_bytes} B ({d_sec.normalized_hash[:12]})"
        )
        self._diff_view.setPlainText(diff_text or "当前与磁盘文件一致（无未保存改动）。")
        self._revert_btn.setEnabled(self.dirty and not self.template_active)
        self._save_btn.setEnabled(self.dirty)
        self._save_sync_btn.setEnabled(entry.is_source and self.valid)

    def _do_save(self) -> bool:
        entry = self.entry
        if entry is None or not self.valid:
            return False
        try:
            rules.save_edited_doc(entry, self._current_sections())
        except (rules.RuleError, OSError) as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return False
        self.saved_any = True
        self._load_index(self._current_index)
        return True

    def _save_only(self):
        if self._do_save():
            self._status_label.setText("已保存到磁盘 · " + self._status_label.text())

    def _save_and_sync(self):
        if not self.entry or not self.entry.is_source:
            return
        if self.dirty:
            if not self._do_save():
                return
        self._action = "sync"
        self.accept()

    def reject(self):
        if not self._confirm_discard("有未保存的规则改动，确定放弃并关闭吗？"):
            return
        super().reject()

    def closeEvent(self, event):
        if not self._confirm_discard("有未保存的规则改动，确定放弃并关闭吗？"):
            event.ignore()
            return
        event.accept()


def editor_dialog(parent, root, target_repos, *, initial_target=None):
    dlg = RuleEditorDialog(parent, root, target_repos, initial_target=initial_target)
    dlg.exec()
    result = (dlg._action, dlg.saved_any)
    dlg.deleteLater()
    return result
