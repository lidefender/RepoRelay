"""GitHub SSH 密钥配置向导。"""
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QComboBox, QDialog, QHBoxLayout, QLabel,
                               QPushButton, QTextEdit, QVBoxLayout)

import ssh_setup
from relay import Stop


class KeyWizard(QDialog):
    def __init__(self, parent, worker_class):
        super().__init__(parent)
        self.accounts = parent.accounts
        self.worker_class = worker_class
        self.worker = None
        self.cancelled = False
        self.saved = False
        self.private = None
        self.setWindowTitle("GitHub 密钥配置向导")
        self.resize(735, 630)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)

        def label(text, style=""):
            widget = QLabel(text)
            widget.setTextFormat(Qt.PlainText)
            widget.setWordWrap(True)
            widget.setObjectName(style)
            layout.addWidget(widget)
            return widget

        def button(text, callback, row):
            widget = QPushButton(text)
            widget.setAutoDefault(False)
            widget.clicked.connect(callback)
            row.addWidget(widget)
            return widget

        label("GitHub 密钥配置向导", "title")
        label("1  ·  填写 GitHub 登录名，或选择已有账号复测")
        top = QHBoxLayout()
        layout.addLayout(top)
        self.login = QComboBox()
        self.login.setEditable(True)
        self.login.addItems(sorted(self.accounts.keys))
        self.login.setInsertPolicy(QComboBox.NoInsert)
        self.login.setCurrentIndex(-1)
        self.login.lineEdit().setPlaceholderText("GitHub 用户名，例如 lidefender")
        self.login.setMinimumHeight(36)
        top.addWidget(self.login, 1)
        self.create = button("一键创建并打开 GitHub", self.generate, top)
        self.create.setObjectName("primary")
        label("新密钥为无口令 Ed25519，保存在本机 ~/.ssh 下。仅复制公钥。需要口令保护时，请在「管理账号」导入已有加密私钥。", "hint")

        label("2  ·  在 GitHub 添加公钥")
        label("确认浏览器已登录目标账号，填写标题，选择 Authentication Key，将公钥粘贴到 Key 后点击 Add SSH key。", "hint")
        self.public = QTextEdit()
        self.public.setReadOnly(True)
        self.public.setPlaceholderText("创建后这里会显示公钥。关闭向导后，再次输入同一账号可继续配置。")
        self.public.setFixedHeight(87)
        layout.addWidget(self.public)
        middle = QHBoxLayout()
        layout.addLayout(middle)
        self.copy = button("复制公钥", self.copy_public, middle)
        self.open = button("打开 GitHub 添加页", self.open_page, middle)
        middle.addStretch()

        label("3  ·  添加完成后，检测 SSH 登录并保存账号")
        self.status = label("")
        self.status.setMinimumHeight(54)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        bottom = QHBoxLayout()
        layout.addLayout(bottom)
        bottom.addStretch()
        self.close_button = button("关闭", self.reject, bottom)
        self.check = button("检测配置", self.verify, bottom)
        self.check.setObjectName("primary")
        self.login.currentTextChanged.connect(self.reset_choice)
        self.reset_choice()

    def message(self, text, color="#48607c"):
        self.status.setStyleSheet(f"color:{color}")
        self.status.setText(text)

    def reset_choice(self):
        login = self.login.currentText().strip().lower()
        existing = self.accounts.keys.get(login)
        self.private = Path(existing) if existing else None
        self.close_button.setText("关闭")
        self.public.clear()
        self.copy.setEnabled(False)
        self.check.setEnabled(bool(existing))
        self.create.setEnabled(bool(login) and (not existing or self.private == ssh_setup.key_path(login)))
        self.create.setText("复制公钥并打开 GitHub" if existing and self.create.isEnabled()
                            else "一键创建并打开 GitHub")
        self.message(f"将使用已绑定的私钥检测 {login}。如需换钥，请在管理账号中操作。"
                     if existing else "检测成功后才会绑定账号。不会修改其他账号或自动提交 GitHub 表单。")

    def reject(self):
        if self.worker:
            self.cancelled = True
            self.message("已取消，正在等待本机 SSH 进程退出，不会保存绑定。")
        else:
            super().reject()

    def closeEvent(self, event):
        if self.worker:
            event.ignore()
            self.reject()
        else:
            super().closeEvent(event)

    def start(self, task, done):
        values = []
        can_generate = self.create.isEnabled()
        self.worker = self.worker_class(lambda emit: values.append(task()))
        self.login.setEnabled(False)
        self.create.setEnabled(False)
        self.check.setEnabled(False)
        self.close_button.setText("取消")
        def finish():
            error = self.worker.error
            self.worker.deleteLater()
            self.worker = None
            if self.cancelled:
                self.reject()
                return
            self.login.setEnabled(True)
            self.create.setEnabled(can_generate)
            self.check.setEnabled(bool(self.private))
            self.close_button.setText("关闭")
            try:
                if error:
                    raise error
                done(values[0])
            except (Stop, OSError) as exc:
                self.message(str(exc), "#b42318")
        self.worker.finished.connect(finish)
        self.worker.start()

    def generate(self):
        login = self.login.currentText()
        self.message("正在本机生成或核对密钥…")
        def ready(result):
            self.private, public = result
            self.public.setPlainText(public)
            self.copy.setEnabled(True)
            self.check.setEnabled(True)
            self.create.setText("重新复制并打开 GitHub")
            self.copy_public()
            self.open_page()
        self.start(lambda: ssh_setup.generate(login), ready)

    def copy_public(self):
        text = self.public.toPlainText()
        if text:
            QApplication.clipboard().setText(text)
            self.message("公钥已复制，请在浏览器中确认登录账号为 " + self.login.currentText().strip())

    def open_page(self):
        if not QDesktopServices.openUrl(QUrl(ssh_setup.ADD_KEY_URL)):
            self.message("无法自动打开浏览器，请手动访问 " + ssh_setup.ADD_KEY_URL, "#b42318")

    def verify(self):
        login = self.login.currentText()
        path = self.private
        self.message("正在连接 github.com 并核对账号…")
        def verified(name):
            self.accounts.add_verified(name, path)
            self.saved = True
            self.message(f"配置成功 · GitHub 已确认账号 {name}，本机已保存该账号的密钥路径。", "#08745e")
            self.close_button.setText("完成")
        self.start(lambda: ssh_setup.verify(login, path), verified)
