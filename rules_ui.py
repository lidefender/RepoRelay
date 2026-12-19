"""RepoRelay 规则同步界面：来源示例、分段差异预览与执行汇总对话框。"""
from PySide6.QtCore import Qt
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QHBoxLayout, QHeaderView, QLabel,
    QPushButton, QSplitter, QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout,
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

    def on_confirm():
        outcome["result"] = ("confirm", selected_paths())
        dlg.accept()

    table.itemChanged.connect(lambda _item: update_confirm())
    table.itemSelectionChanged.connect(on_select)
    switch_btn.clicked.connect(on_switch)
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
