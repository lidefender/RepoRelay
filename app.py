"""RepoRelay 桌面入口。"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QSettings, QThread, Signal
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QDialog, QFileDialog, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QTableWidget, QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget,
)

import github_projects
import manifest
import project_ui
import projects
from relay import Stop, batch, inspect, preview, publish, pull, scan

CSS = """
QWidget {background:#f4f6fa;color:#182d45;font-size:14px;}
QLabel#title {font-size:26px;font-weight:700;}
QLabel#hint {color:#52677f;font-size:13px;}
QPushButton {padding:8px 14px;background:white;border:1px solid #ced9e6;border-radius:6px;}
QPushButton:hover {background:#e5eefb;}
QPushButton#primary {background:#1763cb;color:white;border:1px solid #1763cb;font-weight:bold;}
QPushButton#primary:hover {background:#0e50a9;}
QPushButton:disabled,QPushButton#primary:disabled {background:#e5eaf1;color:#8491a6;border-color:#dde4ee;}
QLineEdit, QTextEdit, QTableWidget {background:white;border:1px solid #d6dfe9;border-radius:7px;padding:6px;selection-background-color:#cfe3ff;selection-color:#12385a;}
QTableWidget {alternate-background-color:#f7faff;}
QHeaderView::section {background:#eaf0f7;color:#48607c;border:0;padding:9px;font-weight:600;}
QProgressBar {border:0;background:#dbe3ed;}
QProgressBar::chunk {background:#10836c;}
"""


def button(label, callback, primary=False):
    widget = QPushButton(label)
    if primary:
        widget.setObjectName("primary")
    widget.clicked.connect(callback)
    return widget


def line(layout, *widgets):
    row = QHBoxLayout()
    for w in widgets:
        if w is None:
            row.addStretch()
        else:
            row.addWidget(w)
    layout.addLayout(row)


def label(text, style="hint"):
    w = QLabel(text)
    w.setTextFormat(Qt.PlainText)
    w.setObjectName(style)
    return w


class Worker(QThread):
    item = Signal(object, object)

    def __init__(self, task):
        super().__init__()
        self.task = task
        self.error = None

    def run(self):
        try:
            self.task(self.item.emit)
        except Exception as e:
            self.error = e


def confirm(parent, title, hint, text, action, commit=False):
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.resize(800, 550)
    layout = QVBoxLayout(dlg)
    layout.addWidget(label(title, "title"))
    info = label(hint)
    info.setWordWrap(True)
    layout.addWidget(info)
    view = QTextEdit()
    view.setReadOnly(True)
    view.setPlainText(text)
    layout.addWidget(view)
    message = QLineEdit(datetime.now().strftime("同步工作区 %Y-%m-%d %H:%M"))
    ok = button(action, dlg.accept, True)
    if commit:
        line(layout, label("提交说明"), message)
        message.textChanged.connect(lambda s: ok.setEnabled(bool(s.strip())))
    cancel = button("取消", dlg.reject)
    line(layout, None, cancel, ok)
    cancel.setDefault(True)
    return message.text().strip() if dlg.exec() else None


class Window(QMainWindow):
    def __init__(self, initial="", settings=None):
        super().__init__()
        self.setWindowTitle("RepoRelay  ·  多仓库同步")
        self.resize(1040, 710)
        self.setMinimumSize(810, 540)
        self.settings = settings or QSettings("RepoRelay", "RepoRelay")
        self.worker = None
        self.root = None
        self.repos = {}
        self.worktrees = []
        self.rows = {}
        self.events = {}
        self.panel = QWidget()
        self.setCentralWidget(self.panel)
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        line(layout, label("RepoRelay", "title"), label("多仓库同步  /  0.3.0"), None,
             button("项目建仓", self.make_project), button("匹配 code 子仓库", self.match_code),
             button("导出清单", self.save_manifest), button("从清单恢复", self.load_manifest))
        self.folder = QLineEdit(initial or self.settings.value("root", ""))
        self.folder.setPlaceholderText("选择包含各个项目的 code 目录")
        self.folder.textChanged.connect(self.invalidate)
        self.folder.returnPressed.connect(self.rescan)
        self.key = QLineEdit(self.settings.value("key", ""))
        self.key.setPlaceholderText("留空使用默认 SSH 身份，HTTPS 使用 Git 已保存的凭据")
        self.key.setClearButtonEnabled(True)
        line(layout, label("工作目录"), self.folder, button("选择目录", self.choose_root),
             button("重新扫描", self.rescan))
        line(layout, label("SSH 私钥"), self.key, button("选择私钥", self.choose_key))
        self.summary = label("请选择工作目录")
        line(layout, self.summary, None, button("全选", lambda: self.select(True)),
             button("清空", lambda: self.select(False)), button("一键拉取", self.download),
             button("预览并推送", self.prepare, True))
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["仓库目录", "当前分支", "远端分支", "状态与结果"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for col, width in [(1, 115), (2, 155)]:
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Interactive)
            self.table.setColumnWidth(col, width)
        self.table.itemChanged.connect(self.count)
        layout.addWidget(self.table, 3)
        self.details = QTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlaceholderText("操作记录会显示在这里。拉取只允许快进，推送前可核对提交内容。")
        layout.addWidget(self.details, 1)
        if self.folder.text() and Path(self.folder.text()).is_dir():
            self.rescan()

    def warn(self, text):
        QMessageBox.warning(self, "RepoRelay", str(text))

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
            self.warn("任务仍在执行，请等待结束后关闭")
        else:
            event.accept()

    def invalidate(self):
        self.root = None
        self.rows.clear()
        self.worktrees.clear()
        self.repos.clear()
        self.table.setRowCount(0)
        self.summary.setText("请重新扫描工作目录")

    def choose_root(self):
        path = QFileDialog.getExistingDirectory(self, "选择工作目录", self.folder.text())
        if path:
            self.folder.setText(path)
            self.rescan()

    def choose_key(self):
        key = QFileDialog.getOpenFileName(self, "选择 SSH 私钥", str(Path.home() / ".ssh"))[0]
        if key:
            self.key.setText(key)
            self.settings.setValue("key", key)

    def identity(self):
        key = self.key.text().strip()
        self.settings.setValue("key", key)
        return key

    def selected(self):
        return [p for p, i in self.rows.items() if p in self.repos and
                self.table.item(i, 0).checkState() == Qt.Checked]

    def select(self, yes):
        for p in self.repos:
            self.table.item(self.rows[p], 0).setCheckState(Qt.Checked if yes else Qt.Unchecked)

    def count(self):
        if not self.worker and self.root:
            self.summary.setText(f"{len(self.rows)} 个仓库   ·   已选 {len(self.selected())} 个")

    def name(self, path):
        rel = path.relative_to(self.root).as_posix()
        return "根仓库  /" if rel == "." else rel

    def log(self, text):
        self.details.moveCursor(QTextCursor.End)
        self.details.insertPlainText(text + "\n")
        self.details.ensureCursorVisible()

    def start(self, title, task, total=0, after=None):
        self.title = title
        self.events = {}
        self.after = after
        self.summary.setText(title + "…")
        self.panel.setEnabled(False)
        self.progress.setRange(0, total)
        self.progress.setValue(0)
        self.worker = Worker(task)
        self.worker.item.connect(self.result)
        self.worker.finished.connect(self.finish)
        self.worker.start()

    def result(self, path, value):
        if path is None:
            self.log(str(value))
            return
        self.events[path] = value
        error = isinstance(value, Exception)
        if self.title == "扫描":
            row = len(self.rows)
            self.rows[path] = row
            self.table.insertRow(row)
            values = [self.name(path), "—", "—", "就绪"]
            if not error:
                self.repos[path] = value
                values[1:3] = [value.branch, value.remote + "/" + value.target]
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                if col == 0:
                    if error:
                        item.setFlags(Qt.ItemIsEnabled)
                    else:
                        item.setCheckState(Qt.Checked)
                self.table.setItem(row, col, item)
        if error:
            status = ("跳过 · " if self.title == "扫描" else "未完成 · ") + str(value)
        elif self.title == "预览":
            status = f"待提交 {len(value.changes)} 项 · 已有 {value.ahead} 个提交 · 排除 {len(value.skipped)} 项"
        elif self.title == "扫描":
            return
        else:
            status = str(value)
        if path in self.rows:
            cell = self.table.item(self.rows[path], 3)
            cell.setText(status.replace("\n", " "))
            cell.setToolTip(status)
            cell.setForeground(Qt.darkRed if error else Qt.darkGreen)
        self.log(f"【{self.name(path)}】{status}")
        self.progress.setValue(len(self.events))
        self.summary.setText(f"{self.title} · 已处理 {len(self.events)} 个")

    def finish(self):
        error = self.worker.error
        self.worker.deleteLater()
        self.worker = None
        self.panel.setEnabled(True)
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self.count()
        if error:
            self.log(f"{self.title}未完成 · {error}")
            self.warn(error)
            return
        failed = sum(isinstance(v, Exception) for v in self.events.values())
        if self.events or self.title == "扫描":
            self.log(f"{self.title}结束 · 共 {len(self.events)} 个仓库，未完成 {failed} 个")
        if self.after:
            self.after()

    def rescan(self):
        if self.worker:
            return
        self.invalidate()
        raw = self.folder.text()
        if not raw or not Path(raw).is_dir():
            self.warn("请选择已存在的目录")
            return
        self.root = Path(raw).resolve()
        self.settings.setValue("root", str(self.root))
        def task(emit):
            paths, errors = scan(self.root, worktrees=self.worktrees)
            for err in errors:
                emit(None, err)
            batch(paths, inspect, emit)
        self.start("扫描", task)

    def operate(self, title, fn, paths=None, after=None):
        paths = self.selected() if paths is None else paths
        if not paths:
            self.warn("请扫描目录并勾选可操作的仓库")
            return
        children = [*self.rows, *self.worktrees]
        key = self.identity()
        repos = self.repos.copy()
        def action(path):
            return fn(repos[path], children, key)
        def task(emit):
            batch(paths, action, emit, reverse=title == "推送")
            if title != "预览":
                for path in paths:
                    try:
                        updated = inspect(path)
                        if updated.branch == repos[path].branch and updated.url == repos[path].url:
                            repos[path] = updated
                    except (OSError, Stop):
                        pass
        def done():
            self.repos.update(repos)
            if after:
                after()
        self.start(title, task, len(paths), done)

    def download(self):
        self.operate("拉取", pull)

    def prepare(self):
        self.operate("预览", preview, after=self.approve)

    def approve(self):
        plans = {}
        lines = []
        for path, plan in sorted(self.events.items()):
            if isinstance(plan, Exception):
                lines.append(f"【{self.name(path)}】跳过 · {plan}\n")
                continue
            r = plan.repo
            lines.append(f"【{self.name(path)}】{r.branch} → {r.remote}/{r.target}   已有 {plan.ahead} 个待推提交")
            if re.match(r"^(?:https?|ssh)://", r.url) or re.match(r"^[^/]+@[^:]+:", r.url):
                safe_url = re.sub(r"(://)[^/]*@", r"\1", r.url).split("?")[0].split("#")[0]
                lines.append("  " + safe_url)
            lines.extend(f"  {op}   {name!r}" for name, op in plan.changes)
            lines.extend(f"  跳过   {name!r} · {why}" for name, why in plan.skipped)
            lines.append("")
            if plan.changes or plan.ahead:
                plans[path] = plan
        if not plans:
            self.log("没有可推送的内容。\n" + "\n".join(lines))
            return
        message = confirm(self, f"确认推送 {len(plans)} 个仓库",
            "请核对新增、修改与删除。常见产物目录和 Git 忽略项默认不列出。已有提交将原样推送，包含其中已提交的大文件。取消不会提交或推送。",
            "\n".join(lines), "确认提交并推送", any(p.changes for p in plans.values()))
        if message:
            self.operate("推送", lambda r, c, k: publish(plans[r.path], c, k, message), list(plans))
        else:
            self.log("已取消提交和推送")

    def single(self, title, fn, done):
        values = []
        def task(emit):
            values.append(fn())
        self.start(title, task, 1, lambda: done(values[0]))

    def match_code(self):
        def query():
            try:
                return github_projects.list_projects(), ""
            except (Stop, ValueError, OSError) as exc:
                return {}, "\n" + str(exc)
        def choose(result):
            choices, error = result
            selection = project_ui.mapping(self, choices, error)
            if selection is None:
                return
            try:
                entries = github_projects.matched(choices, selection)
                self.write_manifest(json.dumps(entries, indent=2, ensure_ascii=False))
            except (Stop, OSError) as exc:
                self.warn(exc)
        self.single("查询 GitHub 子仓库", query, choose)

    def make_project(self):
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        raw = QFileDialog.getExistingDirectory(self, "选择要独立建仓的项目文件夹",
            str(self.root), QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
        if not raw:
            return
        path = Path(raw)
        choice = project_ui.setup(self, path)
        if not choice:
            return
        destination, create = choice
        key = self.identity()
        self.single("检查项目快照",
                    lambda: projects.prepare(self.root, path, destination, create, key),
                    lambda project: self.send_project(project, key))

    def send_project(self, project, key):
        plan = project.plan
        repo = plan.repo
        parent = project.parent
        lines = [self.name(repo.path), f"{repo.branch} → {repo.url}  [{repo.target}]",
                 f"已有 {plan.ahead} 个提交将随历史推送，新增快照包含 {len(plan.changes)} 项。"]
        if parent and (parent.tracked or not parent.ignored):
            lines.append(f"推送成功后将单独询问是否移交父仓，涉及 {len(parent.tracked)} 个跟踪文件。")
        lines.extend(f"{op}  {n!r}" for n, op in plan.changes)
        lines.extend(f"跳过  {n!r} · {why}" for n, why in plan.skipped)
        message = confirm(self, "预览项目快照",
            "请核对文件与目标。已有提交将原样发送，历史中的大文件和密钥不会被过滤。",
            "\n".join(lines), "创建私有仓库并推送" if project.create else "确认提交并推送",
            bool(plan.changes))
        if not message:
            self.log("取消发布，保留本地仓库和排除规则")
            self.rescan()
            return
        self.single("发布项目快照", lambda: projects.send(project, key, message),
                    lambda repo: self.finish_project(project, repo, key))

    def finish_project(self, project, repo, key):
        self.log(f"【{self.name(repo.path)}】子仓远端已核验 {repo.head[:10]} · {repo.url}")
        parent = project.parent
        if parent and (parent.tracked or not parent.ignored):
            changes = [f"父仓库  {parent.path}"]
            if not parent.ignored:
                changes.append("追加忽略规则  " + projects.ignore_rule(parent.rel) + "/")
            changes.extend(f"停止跟踪  {parent.rel}/{name}" for name in parent.tracked)
            if confirm(self, "将目录移交给子仓库",
                       "仅在父仓本地提交以下变更，保留磁盘文件，不推送父仓。其他设备拉取父仓的删除提交前，请先备份并核对子仓内容。",
                       "\n".join(changes), "确认父仓本地提交"):
                def done(message):
                    self.log(message)
                    self.rescan()
                self.single("移交父仓跟踪范围",
                            lambda: projects.handover(project, repo, key), done)
                return
            self.log("已取消移交，父仓未修改。可用已有地址重新进入项目建仓。")
        self.rescan()

    def write_manifest(self, text):
        file = QFileDialog.getSaveFileName(self, "保存到工作目录外", "repos.json", "JSON (*.json)")[0]
        if file:
            Path(file).write_text(text, encoding="utf-8")
            self.log("已导出仓库清单 · " + file)

    def save_manifest(self):
        if not self.selected():
            return self.warn("请先勾选 SSH 或 GitHub HTTPS 仓库")
        try:
            text = manifest.export(self.root, [self.repos[p] for p in self.selected()])
            self.write_manifest(text)
        except (OSError, Stop) as e:
            self.warn(e)

    def load_manifest(self):
        if not self.root:
            return self.warn("请先选择并扫描目标目录，可以是空目录")
        file = QFileDialog.getOpenFileName(self, "选择可信的仓库清单", "", "JSON (*.json)")[0]
        if not file:
            return
        try:
            entries = manifest.validate(json.loads(Path(file).read_text(encoding="utf-8-sig")))
        except (Stop, OSError, ValueError) as e:
            return self.warn(e)
        text = "\n".join(f"{e['path']}  ←  {e['url']}  [{e['branch']}]" for e in entries)
        if confirm(self, "恢复缺失的仓库", f"目标目录为 {self.root}。仅导入可信清单，已有仓库不会被覆盖。",
                   text, "开始克隆"):
            key = self.identity()
            self.start("恢复", lambda emit: manifest.restore(self.root, entries, key, emit),
                       len(entries), self.rescan)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(CSS)
    window = Window(sys.argv[1] if len(sys.argv) > 1 else "")
    window.show()
    sys.exit(app.exec())
